#!/usr/bin/env python3
"""Consumi dei circuiti di casa dai sensori Emporia Vue: un servizio a parte.

Il Vue 2 di casa (16 sensori sulle linee del quadro) non manda niente in rete
locale: i dati vanno solo al cloud di Emporia, quello dell'app Emporia Energy.
Questo programma li riprende da li' con la libreria PyEmVue e:
  - scrive gli ultimi in emporia.json, che la pagina web mostra in /circuiti
    e il bot Telegram manda con /emporia;
  - tiene lo storico al minuto in emporia_storia/, per sempre, e ne
    recupera dal cloud i buchi degli ultimi 7 giorni (vedi Storia);
  - copia dal cloud le ore di ogni canale, dal giorno in cui c'e' il Vue
    (settembre 2022), per i grafici di 30 giorni, un anno e tutto (vedi Ore);
  - li pubblica su MQTT per Home Assistant (dispositivo "Emporia", con MQTT
    Discovery), che li usa anche nella dashboard Energia.

E' separato dal regolatore apposta: gira come emporia.service, nel suo
ambiente Python (venv-emporia/), con una connessione MQTT sua (client e
argomento di disponibilita' suoi), e il regolatore legge soltanto il file. Se
il cloud non risponde o questo servizio si ferma, la ricarica non ne sa niente.

Argomenti MQTT (QoS 1, retained):
  solare/emporia/online   'online' / 'offline' (Last Will)
  solare/emporia/stato    un JSON al minuto: <canale>_w, <canale>_kwh
  homeassistant/device/emporia_vue/config   MQTT Discovery

Configurazione nel .env (mai nel repo):
    EMPORIA_EMAIL=...       account dell'app Emporia Energy
    EMPORIA_PASSWORD=...
    MQTT_HOST, MQTT_PORT, MQTT_USER, MQTT_PASSWORD   gli stessi del regolatore;
                            senza MQTT_HOST (o senza paho-mqtt) niente MQTT
"""

import json
import os
import signal
import socket
import sys
import time

# pyemvue e paho si importano dove servono: i test provano il resto senza.

DIR_BASE = os.path.dirname(os.path.abspath(__file__))
FILE_ENV = os.path.join(DIR_BASE, '.env')
FILE_USCITA = os.path.join(DIR_BASE, 'emporia.json')
FILE_TOKEN = os.path.join(DIR_BASE, 'emporia_token.json')   # token di accesso, rinnovati da PyEmVue
FILE_GIORNO = os.path.join(DIR_BASE, 'emporia_giorno.json')  # massimi di oggi, vedi tieni_massimi()
DIR_STORIA = os.path.join(DIR_BASE, 'emporia_storia')       # un file al giorno, vedi Storia

INTERVALLO_S = 60          # potenza dei circuiti: media dell'ultimo minuto
SECONDO_DEL_GIRO = 15      # si legge al secondo 15 di ogni minuto, lontano dal cambio di minuto
# Il "minuto" che Emporia da' e' quello finito due minuti fa: provato il
# 28/11/2026, alle 18:28:05, :30 e :50 era sempre quello delle 18:26, uguale
# al grafico del cloud. Il minuto delle 18:27 era ancora incompleto.
RITARDO_MINUTO_S = 120
RECUPERO_PEZZO_S = 12 * 3600   # il cloud da' al massimo 13 h 20 min di minuti per richiesta
# I minuti il cloud li tiene circa 7 giorni (provato il 12/12/2026: 7 giorni fa
# c'erano, 8 no); le ore invece per sempre, dal 14/9/2022.
FINESTRA_GIORNI = 7        # oggi e i 6 giorni prima: i minuti che il giro tiene completi
MINUTI_NEL_CLOUD_S = 7 * 86400 - 3600
RICONTROLLA_MINUTI_S = 3600   # ogni ora si guarda se mancano minuti (un giro saltato)
CHIESTI_DA_S = 3600        # un minuto chiesto e non avuto si richiede solo se era recente
LAVORO_STORICO_S = 35      # in ogni giro, dopo la lettura, al piu' tanto per recupero e copia
CARTELLA_ORE = 'riassunti'    # in DIR_STORIA: le ore dal cloud, un file al mese (vedi Ore)
FILE_COPIA = 'copia.json'     # in CARTELLA_ORE: fin dove e' arrivata la copia delle ore vecchie
MARGINE_ORA_S = 600        # un'ora si chiede 10 minuti dopo che e' finita
RECENTI_GIORNI = 2         # ogni ora si richiedono le ore da 2 mezzanotti fa (vedi Ore)
MESI_VUOTI_PER_FINIRE = 2  # tanti mesi senza dati di fila: il Vue non c'era ancora
GIORNO_OGNI_S = 120        # kWh di oggi per circuito
ATTESA_MAX_S = 900         # dopo un errore si riprova a 1, 2, 4... fino a 15 minuti
CANALE_GENERALE = '1,2,3'  # il sensore sul generale
CANALE_NON_MISURATO = 'Balance'   # generale meno la somma dei circuiti
POTENZA_MAX_KW = 30.0      # oltre, un "kWh di oggi" e' impossibile per le ore passate

NODO = 'emporia_vue'
T_ONLINE = 'solare/emporia/online'
T_STATO = 'solare/emporia/stato'
T_DISCOVERY = f'homeassistant/device/{NODO}/config'
SCADENZA_S = 300           # senza dati nuovi per 5 minuti HA li mostra "non disponibili"

# Rete appesa: la libreria ha gia' i suoi timeout, questo vale per tutto il resto.
socket.setdefaulttimeout(30)


def log(messaggio):
    print(messaggio, flush=True)     # finisce nel journal di emporia.service


def leggi_env(percorso):
    valori = {}
    try:
        with open(percorso, encoding='utf-8') as f:
            for riga in f:
                riga = riga.strip()
                if riga and not riga.startswith('#') and '=' in riga:
                    chiave, valore = riga.split('=', 1)
                    valori[chiave.strip()] = valore.strip().strip('"').strip("'")
    except OSError:
        pass
    return valori


def scrivi_json(percorso, dati):
    """Scrittura atomica: chi legge trova sempre un file intero."""
    tmp = percorso + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(dati, f, ensure_ascii=False, indent=1)
    os.replace(tmp, percorso)


def leggi_json(percorso, predefinito):
    try:
        with open(percorso, encoding='utf-8') as f:
            dati = json.load(f)
        return dati if isinstance(dati, type(predefinito)) else predefinito
    except (OSError, ValueError):
        return predefinito


# --- Emporia -----------------------------------------------------------------

def accedi(email, password):
    from pyemvue import PyEmVue
    vue = PyEmVue()
    if not vue.login(username=email, password=password, token_storage_file=FILE_TOKEN):
        raise RuntimeError('accesso a Emporia rifiutato: controlla EMPORIA_EMAIL e EMPORIA_PASSWORD')
    if os.path.exists(FILE_TOKEN):
        os.chmod(FILE_TOKEN, 0o600)
    # I nomi dei circuiti sono quelli dati nell'app (P2-Luci, Frigo...)
    nomi, dispositivo, canali = {}, '', {}
    for d in vue.get_devices():
        dispositivo = dispositivo or d.device_name or ''
        for c in d.channels:
            nomi[(d.device_gid, c.channel_num)] = c.name
            canali[(d.device_gid, c.channel_num)] = c      # per recuperare lo storico
    return vue, nomi, dispositivo, canali


def leggi_uso(vue, gids, scala):
    """kWh per canale nell'intervallo della scala (ultimo minuto, oggi)."""
    from pyemvue.enums import Unit
    uso = vue.get_device_list_usage(deviceGids=gids, instant=None, scale=scala, unit=Unit.KWH.value)
    valori, istante = {}, None
    for gid, dispositivo in (uso or {}).items():
        if dispositivo.timestamp is not None:
            istante = dispositivo.timestamp.timestamp()
        for numero, canale in dispositivo.channels.items():
            valori[(gid, numero)] = canale.usage
    return valori, istante


def tieni_massimi(stato, letti, adesso):
    """I kWh di oggi che si pubblicano non scendono mai durante il giorno.

    Se il cloud rimandasse per un momento un valore piu' basso, Home
    Assistant leggerebbe il calo come l'azzeramento di mezzanotte e, al ritorno
    del valore giusto, conterebbe la giornata un'altra volta, per sempre nelle
    statistiche. Quindi per ogni canale si tiene il massimo del giorno (in
    `stato`, salvato su file: vale anche dopo un riavvio) e si riparte da zero
    solo quando cambia la data. Appena dopo mezzanotte si scartano i valori
    impossibili per le ore passate: sarebbero quelli di ieri, arrivati in
    ritardo, e terrebbero fermo il contatore di oggi.

    stato: {'giorno': 'AAAA-MM-GG', 'massimi': {'<gid>:<canale>': kWh}}
    letti: {(gid, canale): kWh o None}. Ritorna {(gid, canale): kWh}."""
    oggi = time.strftime('%Y-%m-%d', time.localtime(adesso))
    if stato.get('giorno') != oggi:
        stato['giorno'], stato['massimi'] = oggi, {}
    massimi = stato['massimi']
    t = time.localtime(adesso)
    ore_passate = (t.tm_hour * 3600 + t.tm_min * 60 + t.tm_sec) / 3600.0
    possibile = POTENZA_MAX_KW * ore_passate + 0.2
    risultato = {}
    for (gid, canale), valore in letti.items():
        chiave = f'{gid}:{canale}'
        if valore is not None and 0 <= valore <= possibile:
            massimi[chiave] = round(max(massimi.get(chiave, 0.0), valore), 4)
        if chiave in massimi:
            risultato[(gid, canale)] = massimi[chiave]
    return risultato


def watt(kwh_al_minuto):
    return None if kwh_al_minuto is None else round(kwh_al_minuto * 60_000)


def kwh(valore):
    return None if valore is None else round(valore, 3)


def ordine_canale(numero):
    return (0, int(numero)) if numero.isdigit() else (1, numero)


def componi(nomi, dispositivo, minuto, istante, oggi, oggi_t):
    """Il contenuto di emporia.json."""
    circuiti = []
    generale = {'w': None, 'kwh_oggi': None}
    non_misurato = {'w': None, 'kwh_oggi': None}
    for (gid, numero), valore in sorted(minuto.items(), key=lambda x: ordine_canale(x[0][1])):
        voce = {'w': watt(valore), 'kwh_oggi': kwh(oggi.get((gid, numero)))}
        if numero == CANALE_GENERALE:
            generale = voce
        elif numero == CANALE_NON_MISURATO:
            non_misurato = voce
        elif numero.isdigit():
            voce.update(canale=numero, nome=nomi.get((gid, numero)) or f'Circuito {numero}')
            circuiti.append(voce)
    return {
        'dispositivo': dispositivo,
        'aggiornato': time.time(),
        'misura': istante,
        'oggi_aggiornato': oggi_t,
        'generale': generale,
        'non_misurato': non_misurato,
        'circuiti': circuiti,
        'errore': None,
    }


# --- Storico al minuto, per i grafici ----------------------------------------------

def chiave_storia(numero):
    """Il nome di un canale nello storico: 'generale', 'altro' o il numero."""
    return {CANALE_GENERALE: 'generale', CANALE_NON_MISURATO: 'altro'}.get(numero, numero)


def per_storia(letti):
    """{(gid, canale): kWh nel minuto} -> {'generale': W, 'altro': W, '1': W...}.
    I canali senza valore non si scrivono."""
    valori = {}
    for (gid, numero), valore in letti.items():
        chiave = chiave_storia(numero)
        if valore is not None and (chiave in ('generale', 'altro') or chiave.isdigit()):
            valori[chiave] = watt(valore)
    return valori


def minuto_di(istante):
    """Il minuto (inizio, epoch) a cui appartiene la lettura "ultimo minuto"
    fatta all'istante dato. Vicino al cambio di minuto non si puo' sapere:
    None, e quel minuto lo riempie il recupero."""
    secondo = istante % 60
    if secondo < 5 or secondo > 55:
        return None
    return int(istante // 60 * 60 - RITARDO_MINUTO_S)


def mezzanotte(adesso, giorni=0):
    """La mezzanotte (ora di casa) del giorno di adesso, o di tanti giorni dopo."""
    t = time.localtime(adesso)
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday + giorni, 0, 0, 0, 0, 0, -1))


def giorno_di(t):
    return time.strftime('%Y-%m-%d', time.localtime(t))


class Storia:
    """Lo storico al minuto di ogni canale, per i grafici di /circuiti.

    Un file per giorno, emporia_storia/AAAA-MM-GG.jsonl, con una riga breve
    aggiunta in coda ogni minuto: {"t": inizio del minuto, "w": {canale: W}}:
    circa 300 byte al minuto invece di riscrivere un file intero. I file
    restano per sempre (~70 MB l'anno); in memoria solo i minuti degli ultimi
    FINESTRA_GIORNI giorni, quelli che il cloud ha ancora e che il giro tiene
    completi (vedi mancanti e prepara_recupero). Un minuto gia' scritto non
    si riscrive; quelli recuperati possono arrivare dopo quelli piu' nuovi:
    chi legge non conta sull'ordine."""

    def __init__(self, cartella=DIR_STORIA, adesso=None):
        self.cartella = cartella
        self.minuti = set()
        self.chiesti = set()        # chiesti al cloud, che non li aveva: non si richiedono
        self.coda = []              # pezzi da recuperare, il piu' recente per primo
        self.recupero = None        # [mancanti, primo, scritti finora] del recupero in corso
        os.makedirs(cartella, exist_ok=True)
        adesso = time.time() if adesso is None else adesso
        self.giorno = giorno_di(adesso)
        primo = giorno_di(mezzanotte(adesso, -(FINESTRA_GIORNI - 1)))
        for nome in sorted(os.listdir(cartella)):
            if not nome.endswith('.jsonl') or nome[:-6] < primo:
                continue
            percorso = os.path.join(cartella, nome)
            with open(percorso, 'rb') as f:
                contenuto = f.read()
            if contenuto and not contenuto.endswith(b'\n'):
                with open(percorso, 'ab') as f:        # riga lasciata a meta' da uno spegnimento
                    f.write(b'\n')
            for riga in contenuto.splitlines():
                try:
                    self.minuti.add(int(json.loads(riga)['t']))
                except (ValueError, KeyError, TypeError):
                    continue

    def scorri(self, adesso):
        """Al cambio di giorno la finestra va avanti: i minuti piu' vecchi
        escono dalla memoria (i file restano)."""
        oggi = giorno_di(adesso)
        if oggi == self.giorno:
            return
        self.giorno = oggi
        da_tenere = mezzanotte(adesso, -(FINESTRA_GIORNI - 1))
        self.minuti = {t for t in self.minuti if t >= da_tenere}
        self.chiesti = {t for t in self.chiesti if t >= da_tenere}

    def aggiungi(self, punti):
        """punti: {inizio del minuto: {canale: W}}. Ritorna quanti ne ha scritti."""
        per_giorno = {}
        for t in sorted(punti):
            if t in self.minuti or not punti[t]:
                continue
            riga = json.dumps({'t': int(t), 'w': punti[t]}, separators=(',', ':'))
            per_giorno.setdefault(giorno_di(t), []).append(riga + '\n')
            self.minuti.add(int(t))
        for giorno, righe in per_giorno.items():
            with open(os.path.join(self.cartella, giorno + '.jsonl'), 'a', encoding='utf-8') as f:
                f.writelines(righe)
        return sum(len(r) for r in per_giorno.values())

    def mancanti(self, adesso):
        """I minuti che mancano, dalla mezzanotte di FINESTRA_GIORNI - 1
        giorni fa (ma non prima di quelli che il cloud ha ancora) all'ultimo
        che il cloud da' completo; non quelli gia' chiesti invano."""
        inizio = int(max(mezzanotte(adesso, -(FINESTRA_GIORNI - 1)), adesso - MINUTI_NEL_CLOUD_S) // 60 * 60)
        fine = int(adesso // 60 * 60 - RITARDO_MINUTO_S)
        return [t for t in range(inizio, fine + 1, 60) if t not in self.minuti and t not in self.chiesti]

    def prepara_recupero(self, adesso):
        """All'avvio, dopo un errore e ogni ora: i minuti che mancano, in
        pezzi da chiedere al cloud (vedi pezzi), che il giro recupera un po'
        per volta (vedi lavora_storico). Ritorna quanti minuti mancano."""
        mancano = self.mancanti(adesso)
        self.coda = pezzi(mancano)
        self.recupero = [len(mancano), mancano[0], 0] if mancano else None
        return len(mancano)

    def recupera_pezzo(self, vue, canali, adesso):
        """Il primo pezzo della coda, dal cloud. I minuti che il cloud non ha
        non si richiedono piu', se erano gia' vecchi di CHIESTI_DA_S (quelli
        recenti potrebbero ancora arrivare). Finita la coda, una riga nel
        journal. Ritorna i minuti scritti."""
        inizio, fine = self.coda.pop(0)
        scritti = self.aggiungi(recupera(vue, canali, inizio, fine, adesso))
        vecchi = min(fine, adesso - CHIESTI_DA_S)
        self.chiesti.update(t for t in range(inizio, int(vecchi) + 1, 60) if t not in self.minuti)
        if self.recupero:
            self.recupero[2] += scritti
            if not self.coda:
                n, primo, tutti = self.recupero
                log(f'Storico: recuperati dal cloud {tutti} minuti su {n} mancanti '
                    f'(dalle {time.strftime("%d/%m %H:%M", time.localtime(primo))}).')
                self.recupero = None
        return scritti


def pezzi(mancano):
    """I minuti mancanti in pezzi da chiedere al cloud, dal piu' recente:
    ognuno va dal minuto mancante piu' nuovo al piu' vecchio entro 12 ore.
    Un pezzo e' una richiesta per canale, quanti che siano i buchi dentro."""
    out = []
    for t in sorted(mancano, reverse=True):
        if out and out[-1][1] - t < RECUPERO_PEZZO_S:
            out[-1][0] = t
        else:
            out.append([t, t])
    return [tuple(p) for p in out]


def recupera(vue, canali, inizio, fine, adesso=None):
    """I minuti da `inizio` a `fine` (compresi) dal grafico del cloud, per il
    generale e i circuiti: {t: {canale: W}}. "Non misurati" il grafico non ce
    l'ha: e' il generale meno la somma dei circuiti. Un circuito che nel cloud
    non ha il dato conta zero: Emporia lascia vuoti i circuiti che restano a
    0 W per ore (il 28/11/2026 il circuito 8 dalle 00:00 alle 08:48)."""
    import datetime
    from pyemvue.enums import Scale, Unit
    adesso = time.time() if adesso is None else adesso
    ultimo = min(fine, int(adesso // 60 * 60 - RITARDO_MINUTO_S))   # il minuto in corso e' incompleto
    da_chiedere = {k: c for k, c in canali.items() if k[1] == CANALE_GENERALE or k[1].isdigit()}
    circuiti = {chiave_storia(k[1]) for k in da_chiedere if k[1].isdigit()}
    punti = {}
    pezzo = inizio
    while pezzo <= ultimo:
        fine_pezzo = min(ultimo, pezzo + RECUPERO_PEZZO_S - 60)
        da = datetime.datetime.fromtimestamp(pezzo, datetime.timezone.utc)
        a = datetime.datetime.fromtimestamp(fine_pezzo + 60, datetime.timezone.utc)
        for (gid, numero), canale in sorted(da_chiedere.items()):
            uso, primo = vue.get_chart_usage(canale, da, a, scale=Scale.MINUTE.value, unit=Unit.KWH.value)
            if not uso or primo is None:
                continue
            t0 = int(primo.timestamp() // 60 * 60)
            for i, valore in enumerate(uso):
                t = t0 + 60 * i
                if valore is not None and inizio <= t <= ultimo:
                    punti.setdefault(t, {})[chiave_storia(numero)] = watt(valore)
        pezzo = fine_pezzo + 60
    for valori in punti.values():
        presenti = [valori[c] for c in circuiti if c in valori]
        if 'generale' in valori and presenti:
            valori['altro'] = valori['generale'] - sum(presenti)
    return punti


def lavora_storico(storia, ore, vue, canali, scadenza, orologio=time.time):
    """Il lavoro sullo storico di un giro, dopo la lettura e fino a scadenza
    (il giro dopo non deve slittare): prima i minuti che mancano, un pezzo
    per volta dal piu' recente, poi le ore (vedi Ore). Un errore si scrive e
    basta: non ferma il giro e non rifa' l'accesso; i minuti si richiedono al
    controllo dopo, le ore fra un quarto d'ora."""
    if storia is not None:
        try:
            while storia.coda and orologio() < scadenza:
                storia.recupera_pezzo(vue, canali, orologio())
        except Exception as e:
            log(f'Storico: {type(e).__name__}: {e}')
            storia.coda, storia.recupero = [], None
    if ore is not None and orologio() < scadenza:
        ore.lavora(vue, canali, orologio(), scadenza, orologio)


# --- Le ore dal cloud, per i grafici lunghi -------------------------------------

def mese_di(t):
    return time.strftime('%Y-%m', time.localtime(t))


def inizio_mese(mese, mesi=0):
    """La mezzanotte del primo giorno di un mese 'AAAA-MM', o di tanti mesi dopo."""
    return time.mktime((int(mese[:4]), int(mese[5:7]) + mesi, 1, 0, 0, 0, 0, 0, -1))


def mezzanotte_di(giorno):
    return time.mktime(time.strptime(giorno, '%Y-%m-%d'))


def ore_del_giorno(giorno):
    """24, o 23 e 25 nei giorni del cambio d'ora."""
    inizio = mezzanotte_di(giorno)
    return round((mezzanotte(inizio, 1) - inizio) / 3600)


def riassumi_ore(per_canale, giorno):
    """Le ore di un giorno {canale: [W...]} con "circuiti" (la somma dei
    circuiti che hanno il dato) e "altro" (il generale meno i circuiti),
    rifatti; e il riassunto del giorno di ogni canale: {"kwh", "n" ore col
    dato, "hi"/"thi" l'ora di piu' consumo e quando}."""
    inizio = mezzanotte_di(giorno)
    n = ore_del_giorno(giorno)
    ore = {k: v for k, v in per_canale.items() if k not in ('circuiti', 'altro') and isinstance(v, list)}
    circuiti = [k for k in ore if k.isdigit()]
    if circuiti:
        somma, altro = [], []
        for h in range(n):
            presenti = [ore[k][h] for k in circuiti if h < len(ore[k]) and ore[k][h] is not None]
            s = sum(presenti) if presenti else None
            g = ore['generale'][h] if 'generale' in ore and h < len(ore['generale']) else None
            somma.append(s)
            altro.append(g - s if g is not None and s is not None else None)
        ore['circuiti'], ore['altro'] = somma, altro
    giorni = {}
    for k, valori in ore.items():
        validi = [(h, w) for h, w in enumerate(valori) if w is not None]
        if not validi:
            continue
        h, hi = max(validi, key=lambda x: x[1])
        giorni[k] = {'kwh': round(sum(w for _, w in validi) / 1000, 3), 'n': len(validi),
                     'hi': hi, 'thi': int(inizio + 3600 * h)}
    return ore, giorni


def scrivi_compatto(percorso, dati):
    tmp = percorso + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(dati, f, separators=(',', ':'), sort_keys=True)
    os.replace(tmp, percorso)


class Ore:
    """Le ore di ogni canale dal cloud, per i grafici di 30 giorni, un anno e
    tutto: il cloud le tiene per sempre (i minuti solo 7 giorni), complete e
    uguali all'app. Un file al mese, emporia_storia/riassunti/AAAA-MM.json:
      "fino": fin dove il mese e' stato chiesto al cloud;
      "ore": {giorno: {canale: [W medi di ogni ora dalla mezzanotte, None
             dove il cloud non ha il dato]}}, 23 o 25 ore col cambio d'ora;
      "giorni": {giorno: {canale: riassunto}}, vedi riassumi_ore.
    Il giro, dopo la lettura e il recupero dei minuti (vedi lavora), chiede:
      - ogni ora, quelle da RECENTI_GIORNI mezzanotti fa all'ultima finita
        da 10 minuti (17 richieste: il generale e i 16 circuiti);
      - un mese per volta, dal piu' recente all'indietro, i mesi di cui
        mancano ore prima di quelle (17 richieste, ~8 s; la prima volta ~52
        mesi). Un mese passato in cui il generale non ha niente e' "vuoto"
        (in FILE_COPIA); dopo MESI_VUOTI_PER_FINIRE di fila la copia e'
        finita e in FILE_COPIA resta il primo giorno coi dati."""

    def __init__(self, cartella=os.path.join(DIR_STORIA, CARTELLA_ORE)):
        self.cartella = cartella
        os.makedirs(cartella, exist_ok=True)
        self.percorso_stato = os.path.join(cartella, FILE_COPIA)
        self.stato = leggi_json(self.percorso_stato, {})
        self.fatti = set()          # mesi chiesti per intero: non cambiano piu'
        self.ultima_ora = 0         # la fine dell'ultima ora chiesta con le recenti
        self.pausa_fino = 0.0

    def leggi(self, mese):
        dati = leggi_json(os.path.join(self.cartella, mese + '.json'), {})
        if not isinstance(dati.get('ore'), dict) or not isinstance(dati.get('giorni'), dict):
            dati = {'ore': {}, 'giorni': {}}
        return dati

    @staticmethod
    def da_chiedere(canali):
        """[(chiave, canale)]: prima il generale, poi i circuiti in ordine."""
        scelti = [(chiave_storia(n), c) for (_, n), c in canali.items() if n == CANALE_GENERALE or n.isdigit()]
        return sorted(scelti, key=lambda x: (x[0] != 'generale', int(x[0]) if x[0].isdigit() else 0))

    @staticmethod
    def chiedi(vue, scelti, da, a):
        """Le ore da `da` ad `a` (escluso) dei canali scelti: {canale:
        {inizio dell'ora: kWh}}. Il cloud da' anche l'ora che comincia ad `a`."""
        import datetime
        from pyemvue.enums import Scale, Unit
        utc = datetime.timezone.utc
        letti = {}
        for chiave, canale in scelti:
            uso, primo = vue.get_chart_usage(canale, datetime.datetime.fromtimestamp(da, utc),
                                             datetime.datetime.fromtimestamp(a, utc),
                                             scale=Scale.HOUR.value, unit=Unit.KWH.value)
            ore = letti.setdefault(chiave, {})
            if not uso or primo is None:
                continue
            t0 = int(primo.timestamp() // 3600 * 3600)
            for i, valore in enumerate(uso):
                t = t0 + 3600 * i
                if valore is not None and da <= t < a:
                    ore[t] = valore
        return letti

    def scrivi(self, mese, da, a, letti):
        """Mette nel file del mese le ore lette fra `da` e `a` (solo quelle del
        mese: un'ora che il cloud non da' resta com'era) e rifa' i giorni
        toccati; "fino" va avanti se il tratto chiesto si attacca a quello che
        c'era. Ritorna i giorni toccati."""
        m0, m1 = inizio_mese(mese), inizio_mese(mese, 1)
        da, a = max(da, m0), min(a, m1)
        dati = self.leggi(mese)
        toccati = set()
        for chiave, valori in letti.items():
            for t, kwh in valori.items():
                if not da <= t < a:
                    continue
                giorno = giorno_di(t)
                lista = dati['ore'].setdefault(giorno, {}).setdefault(chiave, [None] * ore_del_giorno(giorno))
                h = int((t - mezzanotte_di(giorno)) // 3600)
                if 0 <= h < len(lista):
                    lista[h] = round(kwh * 1000)
                    toccati.add(giorno)
        for giorno in toccati:
            dati['ore'][giorno], dati['giorni'][giorno] = riassumi_ore(dati['ore'][giorno], giorno)
        fino = dati.get('fino', m0)
        if da <= fino:
            dati['fino'] = max(fino, a)
        scrivi_compatto(os.path.join(self.cartella, mese + '.json'), dati)
        return toccati

    def lavora(self, vue, canali, adesso, scadenza, orologio=time.time):
        """Le ore recenti, se e' finita un'ora nuova, poi la copia dei mesi
        finche' c'e' tempo. Un errore si scrive e si riprova fra un quarto
        d'ora, senza fermare il giro."""
        if adesso < self.pausa_fino:
            return
        try:
            fine = int((adesso - MARGINE_ORA_S) // 3600 * 3600)
            if fine > self.ultima_ora:
                da = int(mezzanotte(adesso, -RECENTI_GIORNI))
                letti = self.chiedi(vue, self.da_chiedere(canali), da, fine)
                for mese in sorted({mese_di(da), mese_di(fine - 1)}):
                    self.scrivi(mese, da, fine, letti)
                self.ultima_ora = fine
            while orologio() < scadenza:
                mese = self.prossimo_mese(adesso)
                if mese is None:
                    break
                self.copia_mese(vue, canali, mese, adesso)
        except Exception as e:
            log(f'Ore dal cloud: {type(e).__name__}: {e}. Riprovo fra {ATTESA_MAX_S // 60} minuti.')
            self.pausa_fino = adesso + ATTESA_MAX_S

    def prossimo_mese(self, adesso):
        """Il mese piu' recente di cui mancano ore prima di quelle recenti
        (None: la copia e' finita, o arrivata ai mesi vuoti)."""
        recenti = mezzanotte(adesso, -RECENTI_GIORNI)
        primo = self.stato.get('primo_giorno')
        vuoti = set(self.stato.get('vuoti') or [])
        mese, di_fila = mese_di(adesso), 0
        while not (primo and mese < primo[:7]):
            if mese in vuoti:
                di_fila += 1
                if di_fila >= MESI_VUOTI_PER_FINIRE:
                    if not primo:
                        self.finisci(mese_di(inizio_mese(mese, di_fila)))
                    return None
            else:
                di_fila = 0
                if mese not in self.fatti:
                    m0, m1 = inizio_mese(mese), inizio_mese(mese, 1)
                    fino = self.leggi(mese).get('fino', m0)
                    if fino < min(m1, recenti):
                        return mese
                    if fino >= m1:
                        self.fatti.add(mese)
            mese = mese_di(inizio_mese(mese, -1))
        return None

    def copia_mese(self, vue, canali, mese, adesso):
        """Un mese intero (o fino all'ultima ora finita), prima il generale: se
        in un mese passato non ha niente, il mese e' vuoto e il resto non si
        chiede."""
        m0, m1 = inizio_mese(mese), inizio_mese(mese, 1)
        a = min(m1, int((adesso - MARGINE_ORA_S) // 3600 * 3600))
        scelti = self.da_chiedere(canali)
        letti = self.chiedi(vue, scelti[:1], m0, a)
        if not letti.get('generale') and m1 <= adesso:
            self.stato['vuoti'] = sorted(set(self.stato.get('vuoti') or []) | {mese})
            scrivi_json(self.percorso_stato, self.stato)
            log(f'Ore dal cloud: {mese[5:]}/{mese[:4]} non ha dati.')
            return
        if letti.get('generale'):
            letti.update(self.chiedi(vue, scelti[1:], m0, a))
        giorni = self.scrivi(mese, m0, a, letti)
        if a >= m1:
            self.fatti.add(mese)
        log(f'Ore dal cloud: copiato {mese[5:]}/{mese[:4]} ({len(giorni)} giorni).')

    def finisci(self, mese):
        """La copia e' arrivata ai mesi vuoti: il primo giorno coi dati e' nel
        mese dopo l'ultimo vuoto."""
        giorni = self.leggi(mese)['giorni']
        coi_dati = sorted(g for g, r in giorni.items() if isinstance(r, dict) and r.get('generale'))
        self.stato['primo_giorno'] = coi_dati[0] if coi_dati else mese + '-01'
        scrivi_json(self.percorso_stato, self.stato)
        p = self.stato['primo_giorno']
        log(f'Ore dal cloud: il Vue ha dati dal {p[8:]}/{p[5:7]}/{p[:4]}, copiato tutto.')


def attesa_giro(adesso):
    """Secondi fino al prossimo SECONDO_DEL_GIRO di un minuto."""
    prossimo = ((adesso - SECONDO_DEL_GIRO) // 60 + 1) * 60 + SECONDO_DEL_GIRO
    return max(1.0, prossimo - adesso)


# --- Home Assistant via MQTT ----------------------------------------------------

def stato_mqtt(dati):
    """Il JSON al minuto per Home Assistant: chiavi piatte, una per sensore."""
    piatto = {'misura': dati.get('misura')}
    voci = [('generale', dati.get('generale') or {}), ('altro', dati.get('non_misurato') or {})]
    voci += [('c' + c['canale'], c) for c in dati.get('circuiti', [])]
    for chiave, voce in voci:
        piatto[chiave + '_w'] = voce.get('w')
        piatto[chiave + '_kwh'] = voce.get('kwh_oggi')
    return piatto


def discovery(dati):
    """MQTT Discovery: il dispositivo "Emporia" con potenza e kWh di oggi di
    generale, non misurati e di ogni circuito. Gli unique_id usano il numero
    del canale, non il nome: se lo si cambia nell'app, in HA cambia solo il
    nome mostrato. I kWh di oggi sono total_increasing come quelli della
    Colonnina: HA somma da solo e riconosce l'azzeramento di mezzanotte."""
    def sensore(chiave, nome, energia):
        voce = {'p': 'sensor', 'name': nome, 'unique_id': f'{NODO}_{chiave}',
                'value_template': f"{{{{ value_json.get('{chiave}') }}}}",
                'expire_after': SCADENZA_S}
        if energia:
            voce.update(device_class='energy', unit_of_measurement='kWh',
                        state_class='total_increasing', suggested_display_precision=2)
        else:
            voce.update(device_class='power', unit_of_measurement='W', state_class='measurement')
        return voce

    componenti = {}
    voci = [('generale', 'Generale'), ('altro', 'Non misurati')]
    voci += [('c' + c['canale'], c['nome']) for c in dati.get('circuiti', [])]
    for chiave, nome in voci:
        componenti[chiave + '_w'] = sensore(chiave + '_w', nome, False)
        componenti[chiave + '_kwh'] = sensore(chiave + '_kwh', nome + ' oggi', True)
    return {
        'dev': {'ids': [NODO], 'name': 'Emporia', 'mf': 'Emporia Energy',
                'mdl': 'Vue 2, 16 circuiti (dal cloud)'},
        'o': {'name': 'regolatore-potenza-carica'},
        'state_topic': T_STATO,
        'availability_topic': T_ONLINE,
        'qos': 1,
        'cmps': componenti,
    }


class Pubblicatore:
    """La connessione MQTT di questo servizio, separata da quella del
    regolatore: client_id e argomento di disponibilita' suoi, cosi' se Emporia
    si ferma la Colonnina in Home Assistant resta disponibile."""

    def __init__(self, env):
        self.attivo = False
        self.client = None
        self._discovery = None
        host = env.get('MQTT_HOST')
        if not host:
            log('MQTT_HOST manca nel .env: niente dati verso Home Assistant.')
            return
        try:
            import paho.mqtt.client as mqtt
        except ImportError:
            log('paho-mqtt non installato in venv-emporia: niente dati verso Home Assistant.')
            return
        self.host = host
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f'emporia-{socket.gethostname()}')
        if env.get('MQTT_USER'):
            c.username_pw_set(env['MQTT_USER'], env.get('MQTT_PASSWORD'))
        c.will_set(T_ONLINE, 'offline', qos=1, retain=True)
        c.max_queued_messages_set(30)       # mezz'ora: dati vecchi non servono
        c.reconnect_delay_set(5, 120)
        c.on_connect = self._connesso
        c.on_disconnect = self._disconnesso
        c.connect_async(host, int(env.get('MQTT_PORT') or 1883), keepalive=60)
        c.loop_start()
        self.client = c
        self.attivo = True

    def _connesso(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log(f'MQTT: {self.host} ha rifiutato la connessione: {reason_code}')
            return
        log(f'MQTT: connesso a {self.host}')
        if self._discovery is not None:
            client.publish(T_DISCOVERY, json.dumps(self._discovery), qos=1, retain=True)
        client.publish(T_ONLINE, 'online', qos=1, retain=True)

    def _disconnesso(self, client, userdata, flags, reason_code, properties):
        log(f'MQTT: disconnesso da {self.host} ({reason_code}), riprovo')

    def pubblica(self, dati):
        if not self.attivo:
            return
        try:
            configurazione = discovery(dati)
            if configurazione != self._discovery:      # al primo giro o se cambia un nome
                self._discovery = configurazione
                self.client.publish(T_DISCOVERY, json.dumps(configurazione), qos=1, retain=True)
            self.client.publish(T_STATO, json.dumps(stato_mqtt(dati), separators=(',', ':')), qos=1, retain=True)
        except Exception as e:      # MQTT non deve mai fermare il resto
            log(f'MQTT: pubblicazione fallita: {e}')

    def chiudi(self):
        if not self.attivo:
            return
        try:
            self.client.publish(T_ONLINE, 'offline', qos=1, retain=True).wait_for_publish(3)
        except Exception:
            pass
        self.client.disconnect()
        self.client.loop_stop()


# --- Il giro ----------------------------------------------------------------------

def main():
    from pyemvue.enums import Scale
    env = leggi_env(FILE_ENV)
    email, password = env.get('EMPORIA_EMAIL'), env.get('EMPORIA_PASSWORD')
    if not email or not password:
        log('EMPORIA_EMAIL o EMPORIA_PASSWORD mancano nel .env: niente da fare.')
        return 1
    # systemctl stop: si esce dal giro e si dice "offline" a Home Assistant
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    mqtt = Pubblicatore(env)
    try:
        giro(email, password, mqtt, Scale)
    finally:
        mqtt.chiudi()
    return 0


def aggiorna_storia(storia, minuto, istante, controlla):
    """Il minuto appena letto nello storico e, se controlla (all'avvio, dopo
    un errore e ogni ora), i minuti che mancano da recuperare. Lo storico non
    deve mai fermare il resto: un errore qui si scrive nel journal e basta, il
    buco lo riempie il recupero al controllo dopo."""
    try:
        storia.scorri(istante)
        t = minuto_di(istante)
        if t is not None:
            storia.aggiungi({t: per_storia(minuto)})
        if controlla:
            storia.prepara_recupero(time.time())
    except Exception as e:
        log(f'Storico: {type(e).__name__}: {e}')


def giro(email, password, mqtt, Scale):
    vue = None
    ultimo = {}
    giorno = leggi_json(FILE_GIORNO, {})
    oggi, oggi_t = {}, None
    attesa = INTERVALLO_S
    try:
        storia = Storia()
    except OSError as e:            # i grafici non ci saranno, il resto si'
        log(f'Storico non disponibile: {e}')
        storia = None
    try:
        ore = Ore()
    except OSError as e:            # niente grafici lunghi, il resto si'
        log(f'Ore dal cloud non disponibili: {e}')
        ore = None
    da_recuperare = False
    prossimo_controllo = 0.0        # dei minuti mancanti
    while True:
        inizio = time.time()
        try:
            if vue is None:
                vue, nomi, dispositivo, canali = accedi(email, password)
                gids = sorted({gid for gid, _ in nomi})
                log(f"Collegato a Emporia: {dispositivo or 'Vue'}, {len(nomi)} canali.")
                da_recuperare = True        # all'avvio e dopo ogni errore
            if oggi_t is None or inizio - oggi_t >= GIORNO_OGNI_S:
                letti, _ = leggi_uso(vue, gids, Scale.DAY.value)
                oggi_t = time.time()
                oggi = tieni_massimi(giorno, letti, oggi_t)
                scrivi_json(FILE_GIORNO, giorno)
            minuto, istante = leggi_uso(vue, gids, Scale.MINUTE.value)
            if not minuto:
                raise RuntimeError('Emporia non ha mandato misure')
            ultimo = componi(nomi, dispositivo, minuto, istante, oggi, oggi_t)
            scrivi_json(FILE_USCITA, ultimo)
            mqtt.pubblica(ultimo)
            if attesa != INTERVALLO_S:
                log('Emporia risponde di nuovo.')
            attesa = INTERVALLO_S
            if storia is not None:
                controlla = da_recuperare or time.time() >= prossimo_controllo
                aggiorna_storia(storia, minuto, istante or time.time(), controlla)
                if controlla:
                    prossimo_controllo = time.time() + RICONTROLLA_MINUTI_S
            da_recuperare = False
            lavora_storico(storia, ore, vue, canali, inizio + LAVORO_STORICO_S)
        except Exception as e:      # rete, cloud, credenziali: si riprova, piu' piano
            messaggio = f'{type(e).__name__}: {e}'
            log(f'Errore: {messaggio}. Riprovo fra {attesa} s.')
            if ultimo:
                ultimo.update(errore=messaggio, errore_dal=ultimo.get('errore_dal') or time.time())
            else:
                ultimo = {'aggiornato': None, 'errore': messaggio, 'errore_dal': time.time()}
            try:
                scrivi_json(FILE_USCITA, ultimo)
            except OSError as e2:
                log(f'Scrittura di {FILE_USCITA} fallita: {e2}')
            vue = None              # al prossimo giro si rifa' l'accesso da capo
            time.sleep(attesa)
            attesa = min(ATTESA_MAX_S, attesa * 2)
            continue
        time.sleep(attesa_giro(time.time()))


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
