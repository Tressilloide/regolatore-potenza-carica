#!/usr/bin/env python3
"""Consumi dei circuiti di casa dai sensori Emporia Vue: un servizio a parte.

Il Vue 2 di casa (16 sensori sulle linee del quadro) non manda niente in rete
locale: i dati vanno solo al cloud di Emporia, quello dell'app Emporia Energy.
Questo programma li riprende da li' con la libreria PyEmVue e:
  - scrive gli ultimi in emporia.json, che la pagina web mostra in /circuiti
    e il bot Telegram manda con /emporia;
  - tiene lo storico al minuto di oggi e di ieri in emporia_storia/, per i
    grafici della pagina (vedi Storia);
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
FINESTRA_6H_S = 6 * 3600       # i grafici vanno fino a 6 ore indietro, oppure da mezzanotte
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


def mezzanotte(adesso):
    t = time.localtime(adesso)
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


def giorno_di(t):
    return time.strftime('%Y-%m-%d', time.localtime(t))


class Storia:
    """Lo storico al minuto di ogni canale, per i grafici di /circuiti.

    Un file per giorno, emporia_storia/AAAA-MM-GG.jsonl, con una riga breve
    aggiunta in coda ogni minuto: {"t": inizio del minuto, "w": {canale: W}}.
    Sulla scheda SD del Pi si scrivono cosi' circa 300 byte al minuto, invece
    di riscrivere ogni volta un file intero. Si tengono oggi e ieri: bastano
    per il grafico di oggi e per le 6 ore a cavallo della mezzanotte.
    Un minuto gia' scritto non si riscrive: chi legge tiene l'ultima riga."""

    def __init__(self, cartella=DIR_STORIA, adesso=None):
        self.cartella = cartella
        self.minuti = set()
        os.makedirs(cartella, exist_ok=True)
        self.giorno = None
        self.pulisci(time.time() if adesso is None else adesso)
        for nome in sorted(os.listdir(cartella)):
            if not nome.endswith('.jsonl'):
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

    def pulisci(self, adesso):
        """Al cambio di giorno: via i file prima di ieri."""
        oggi = giorno_di(adesso)
        if oggi == self.giorno:
            return
        self.giorno = oggi
        da_tenere = mezzanotte(mezzanotte(adesso) - 3600)       # mezzanotte di ieri
        ieri = giorno_di(da_tenere)
        for nome in os.listdir(self.cartella):
            if nome.endswith('.jsonl') and nome[:-6] < ieri:
                os.remove(os.path.join(self.cartella, nome))
        self.minuti = {t for t in self.minuti if t >= da_tenere}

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
        """I minuti che servono ai grafici e non ci sono: da mezzanotte (o da 6
        ore fa, se e' prima) all'ultimo minuto che il cloud da' completo."""
        inizio = int(min(mezzanotte(adesso), adesso - FINESTRA_6H_S) // 60 * 60)
        fine = int(adesso // 60 * 60 - RITARDO_MINUTO_S)
        return [t for t in range(inizio, fine + 1, 60) if t not in self.minuti]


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


def recupera_mancanti(vue, canali, storia, adesso):
    """Riempie i buchi dello storico (avvio, cloud o rete fermi): una sola
    finestra, dal primo minuto mancante all'ultimo, a pezzi di 12 ore."""
    mancano = storia.mancanti(adesso)
    if not mancano:
        return 0
    scritti = storia.aggiungi(recupera(vue, canali, mancano[0], mancano[-1], adesso))
    log(f'Storico: recuperati dal cloud {scritti} minuti su {len(mancano)} mancanti '
        f'(dalle {time.strftime("%d/%m %H:%M", time.localtime(mancano[0]))}).')
    return scritti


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


def aggiorna_storia(storia, vue, canali, minuto, istante, recupero):
    """Lo storico non deve mai fermare il resto: un errore qui si scrive nel
    journal e basta, il buco lo riempie il recupero al prossimo accesso."""
    try:
        storia.pulisci(istante)
        t = minuto_di(istante)
        if t is not None:
            storia.aggiungi({t: per_storia(minuto)})
        if recupero:
            recupera_mancanti(vue, canali, storia, time.time())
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
    da_recuperare = False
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
                aggiorna_storia(storia, vue, canali, minuto, istante or time.time(), da_recuperare)
                da_recuperare = False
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
