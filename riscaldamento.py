#!/usr/bin/env python3
"""Riscaldamento solare di casa: la cisterna in garage e la sua centralina RESOL.

L'impianto: pannelli solari termici sul tetto scaldano una grande cisterna
d'acqua in garage, e il calore accumulato scalda la casa d'inverno. Lo
comanda una centralina RESOL DeltaSol MX (sonde di temperatura, portata,
pressione, pompe e valvole), collegata a un datalogger RESOL DL2 in rete di
casa (RESOL_URL nel .env). Questo programma, ogni minuto:
  - legge dal DL2 le misure in diretta (/dlx/download/live, JSON);
  - le scrive in riscaldamento.json, che la pagina web mostra in /riscaldamento;
  - tiene lo storico al minuto in riscaldamento_storia/, per i grafici (vedi
    Storia), per sempre; all'avvio e dopo un'interruzione riempie i buchi
    degli ultimi giorni con lo storico che il DL2 registra da se' (vedi
    recupera_giorno);
  - in un thread a parte copia lo storico vecchio del DL2, che ha un punto
    ogni 5 minuti dal 10/7/2024, e tiene i riassunti di ogni giorno per i
    grafici di 30 giorni, un anno e tutto (vedi StoricoVecchio);
  - dai riassunti fa il bilancio della cisterna (calore dentro, entrato,
    uscito, per quanti giorni basta: vedi cisterna.py) e lo scrive in
    riscaldamento_storia/bilancio.json, ogni 10 minuti;
  - le pubblica su MQTT per Home Assistant (dispositivo "Riscaldamento
    solare", con MQTT Discovery).

E' separato dal regolatore della ricarica apposta, come emporia.py: gira come
riscaldamento.service, con una connessione MQTT sua, e il regolatore legge
soltanto il file. Usa solo la libreria standard (paho-mqtt se c'e'), e i
percorsi partono dalla sua cartella: si sposta su un altro computer copiando
la cartella e il .env.

Il DL2 e' lento (un PC del 2013): una lettura in diretta costa ~4,5 s, un
giorno di storico al minuto un paio di minuti. Lo storico in JSON si tronca a
64 KB, in CSV no: per questo il recupero usa il CSV. Un "giorno" del CSV
sono 24 ore dalla mezzanotte: il 29/3 arriva con la prima ora del 30, e il
giorno del ritorno all'ora solare ripete le 2:00-2:59 e non ha le 23 (quella
ora manca nello storico copiato dal DL2).

Argomenti MQTT (QoS 1, retained):
  solare/riscaldamento/online   'online' / 'offline' (Last Will)
  solare/riscaldamento/stato    un JSON al minuto, una chiave per sensore
  homeassistant/device/riscaldamento_solare/config   MQTT Discovery

Configurazione nel .env (mai nel repo):
    RESOL_URL=http://192.168.1.30   il datalogger DL2
    RESOL_UTENTE=...                utente e password della sua pagina web
    RESOL_PASSWORD=...
    MQTT_HOST, MQTT_PORT, MQTT_USER, MQTT_PASSWORD   gli stessi del regolatore;
                            senza MQTT_HOST (o senza paho-mqtt) niente MQTT
"""

import csv
import datetime
import io
import json
import os
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import cisterna

DIR_BASE = os.path.dirname(os.path.abspath(__file__))
FILE_ENV = os.path.join(DIR_BASE, '.env')
FILE_USCITA = os.path.join(DIR_BASE, 'riscaldamento.json')
DIR_STORIA = os.path.join(DIR_BASE, 'riscaldamento_storia')    # un file al giorno, vedi Storia
CARTELLA_RIASSUNTI = 'riassunti'   # in DIR_STORIA: un file al mese, vedi aggiorna_riassunti
FILE_COPIA = 'storico_vecchio.json'   # in DIR_STORIA: a che punto e' la copia, vedi copia_storico_vecchio
FILE_BILANCIO = 'bilancio.json'    # in DIR_STORIA: il bilancio della cisterna, vedi aggiorna_bilancio

INTERVALLO_S = 60          # una lettura al minuto: le temperature cambiano piano
SECONDO_DEL_GIRO = 40      # lontano dal giro di emporia (secondo 15)
TIMEOUT_S = 30             # una lettura in diretta ne prende ~4,5
TIMEOUT_STORICO_S = 600    # un giorno di storico al minuto: un paio di minuti
ATTESA_MAX_S = 900         # dopo un errore si riprova a 1, 2, 4... fino a 15 minuti
FINESTRA_GIORNI = 8        # oggi e i 7 giorni prima: i buchi si riempiono dal DL2 nel giro
QUANTO_DL2_S = 300         # il DL2 registra un punto ogni 5 minuti
RECUPERO_MIN_BUCHI = 3     # un giorno con meno di 15 minuti mancanti non si riscarica
PACCHETTO_VECCHIO_S = 300  # la centralina non parla col DL2 da 5 minuti: lo si dice
# Lo storico vecchio del DL2 (prima della finestra), in un thread a parte
PAUSA_COPIA_S = 20         # fra un giorno e l'altro: il DL2 intanto risponde al giro
ATTESA_ERRORE_COPIA_S = 900
RICOPIA_OGNI_S = 6 * 3600  # poi si ricontrolla ogni tanto (dopo una lunga interruzione)
VUOTI_PER_FINIRE = 60      # tanti giorni vuoti di fila: lo storico del DL2 comincia dopo
RIASSUNTI_OGNI_S = 600     # i riassunti dei giorni cambiati (oggi cresce) ogni 10 minuti

# I pacchetti VBus della centralina, come li chiama il DL2
REGOLATORE = '00_0010_7E11_0100'      # DeltaSol MX [Regler]: sonde, pompe, ora, errori
CONTACALORIE = '00_0010_7E31_0100'    # DeltaSol MX [WMZ #1]: calore dai pannelli

UNITA = {'temperatura': '°C', 'portata': 'l/h', 'pressione': 'bar', 'rele': '%'}

# Le sonde collegate, con il ruolo che hanno nello schema dell'impianto su
# VBus.net ("Schema impianto", le posizioni dei valori sul disegno). Per la
# cisterna dall'alto in basso. La sigla e' il numero sulla centralina: T6 e'
# "Temperature sensor 6", R1 "Pump speed relay 1", F19 "Flow rate sensor 19".
# (chiave, pacchetto, campo, gruppo, nome, sigla, tipo)
SENSORI = [
    ('t1', REGOLATORE, '000_2_0', 'solare', 'Pannelli solari', 'T1', 'temperatura'),
    ('t19', REGOLATORE, '036_2_0', 'solare', 'Ritorno ai pannelli', 'T19', 'temperatura'),
    ('f19', REGOLATORE, '060_4_0', 'solare', 'Portata del circuito solare', 'F19', 'portata'),
    ('r1', REGOLATORE, '076_1_0', 'solare', 'Pompa solare', 'R1', 'rele'),
    ('r2', REGOLATORE, '077_1_0', 'solare', 'Valvola a tre vie', 'R2', 'rele'),
    ('t6', REGOLATORE, '010_2_0', 'cisterna', 'Cisterna in cima', 'T6', 'temperatura'),
    ('t2', REGOLATORE, '002_2_0', 'cisterna', 'Cisterna alta', 'T2', 'temperatura'),
    ('t10', REGOLATORE, '018_2_0', 'cisterna', 'Cisterna medio-alta', 'T10', 'temperatura'),
    ('t9', REGOLATORE, '016_2_0', 'cisterna', 'Cisterna a metà', 'T9', 'temperatura'),
    ('t8', REGOLATORE, '014_2_0', 'cisterna', 'Cisterna medio-bassa', 'T8', 'temperatura'),
    ('t7', REGOLATORE, '012_2_0', 'cisterna', 'Cisterna bassa', 'T7', 'temperatura'),
    ('t4', REGOLATORE, '006_2_0', 'cisterna', 'Cisterna in fondo', 'T4', 'temperatura'),
    ('t5', REGOLATORE, '008_2_0', 'casa', 'Mandata dalla cisterna', 'T5', 'temperatura'),
    ('t3', REGOLATORE, '004_2_0', 'casa', 'Mandata al riscaldamento', 'T3', 'temperatura'),
    ('t17', REGOLATORE, '032_2_0', 'casa', 'Ritorno dal riscaldamento', 'T17', 'temperatura'),
    ('p17', REGOLATORE, '068_2_0', 'casa', 'Pressione del circuito', 'P17', 'pressione'),
    ('r3', REGOLATORE, '078_1_0', 'casa', 'Pompa del riscaldamento', 'R3', 'rele'),
    # Acceso insieme alla pompa solare, ma non e' nello schema di VBus.net
    ('r8', REGOLATORE, '083_1_0', 'altro', 'Relè 8', 'R8', 'rele'),
]
# Calore portato dai pannelli nella cisterna (Wh), dal contacalorie della centralina
CALORE = [
    ('oggi', CONTACALORIE, '008_4_0'),
    ('settimana', CONTACALORIE, '012_4_0'),
    ('totale', CONTACALORIE, '000_4_0'),
]
ORA_CENTRALINA = (REGOLATORE, '092_4_0')   # secondi dal 1/1/2001, ora dell'orologio della centralina
ERRORI = (REGOLATORE, '096_4_0')           # maschera degli errori: 0 se va tutto bene

NODO = 'riscaldamento_solare'
T_ONLINE = 'solare/riscaldamento/online'
T_STATO = 'solare/riscaldamento/stato'
T_DISCOVERY = f'homeassistant/device/{NODO}/config'
SCADENZA_S = 300           # senza dati nuovi per 5 minuti HA li mostra "non disponibili"

socket.setdefaulttimeout(TIMEOUT_S)


def log(messaggio):
    print(messaggio, flush=True)     # finisce nel journal di riscaldamento.service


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


# --- Il datalogger ------------------------------------------------------------------

class Datalogger:
    """Il DL2 via HTTP. Utente e password vanno nei parametri dell'indirizzo
    (cosi' vuole il DL2): l'indirizzo quindi non si scrive mai nel journal."""

    def __init__(self, url, utente, password):
        self.url = url.rstrip('/')
        self.utente, self.password = utente or '', password or ''

    def _chiedi(self, percorso, parametri, timeout):
        q = dict(parametri, sessionAuthUsername=self.utente, sessionAuthPassword=self.password)
        indirizzo = f'{self.url}{percorso}?{urllib.parse.urlencode(q)}'
        try:
            with urllib.request.urlopen(indirizzo, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise RuntimeError(f'il DL2 rifiuta utente e password (HTTP {e.code}): '
                                   'controlla RESOL_UTENTE e RESOL_PASSWORD') from None
            raise RuntimeError(f'il DL2 risponde HTTP {e.code}') from None

    def live(self):
        return json.loads(self._chiedi('/dlx/download/live', {'dataLanguage': 'en'}, TIMEOUT_S))

    def storico(self, giorno_t):
        """Lo storico di un giorno, al minuto, nel CSV del DL2."""
        data = time.strftime('%m/%d/%Y', time.localtime(giorno_t))
        parametri = {'source': 'log', 'inputType': 'packets', 'outputType': 'text-csv-lf',
                     'sieveInterval': 60, 'dataLanguage': 'en', 'startDate': data, 'endDate': data}
        return self._chiedi('/dlx/download/download', parametri, TIMEOUT_STORICO_S).decode('utf-8', 'replace')


def leggi_live(dati):
    """Il JSON in diretta del DL2 -> (valori, tempi, nomi, istante).
    valori: {(pacchetto, campo): valore grezzo}; tempi: {pacchetto: epoch
    dell'ultimo arrivo}; nomi: {(pacchetto, campo): (gruppo, nome)} come li
    scrive il CSV dello storico; istante: quando il DL2 ha risposto."""
    headers = dati.get('headers') or []
    valori, tempi, nomi, istante = {}, {}, {}, None
    for i, h in enumerate(headers):
        gruppo = f"{h.get('destination_name')} <= {h.get('source_name')}"
        for campo in h.get('fields') or []:
            nomi[(h.get('id'), campo.get('id'))] = (gruppo, campo.get('name'))
    for hs in dati.get('headersets') or []:
        istante = hs.get('timestamp', istante)
        for p in hs.get('packets') or []:
            i = p.get('header_index')
            if not isinstance(i, int) or not 0 <= i < len(headers):
                continue
            h = headers[i]
            campi = h.get('fields') or []
            tempi[h.get('id')] = p.get('timestamp')
            for fv in p.get('field_values') or []:
                j = fv.get('field_index')
                if isinstance(j, int) and 0 <= j < len(campi):
                    valori[(h.get('id'), campi[j].get('id'))] = fv.get('raw_value')
    return valori, tempi, nomi, istante


def interpreta(tipo, grezzo):
    """(valore, stato). La centralina scrive certi numeri al posto della
    misura: 888.8 sonda o cavo interrotti, -888.8 in cortocircuito, 999.9
    ingresso non usato; 99.99 bar sensore di pressione assente."""
    if not isinstance(grezzo, (int, float)) or isinstance(grezzo, bool):
        return None, 'assente'
    if tipo == 'temperatura':
        if grezzo >= 999.8:
            return None, 'assente'
        if grezzo >= 888.7:
            return None, 'interrotta'
        if grezzo <= -888.7:
            return None, 'cortocircuito'
        return round(grezzo, 1), 'ok'
    if tipo == 'pressione':
        return (None, 'assente') if grezzo >= 99.98 else (round(grezzo, 2), 'ok')
    if tipo == 'portata':
        return round(grezzo), 'ok'
    return round(grezzo), 'ok'          # rele': velocita' in %


def ora_della_centralina(grezzo, misura):
    """Di quanti secondi l'orologio della centralina e' avanti (+) o indietro
    rispetto al DL2. Il campo "System date" e' l'ora del suo orologio, in
    secondi dal 1/1/2001, senza fuso."""
    if not isinstance(grezzo, (int, float)) or not misura or grezzo <= 0:
        return None
    centralina = datetime.datetime(2001, 1, 1) + datetime.timedelta(seconds=grezzo)
    vera = datetime.datetime.fromtimestamp(misura)
    return round((centralina - vera).total_seconds())


def componi(valori, tempi, istante, adesso=None):
    """Il contenuto di riscaldamento.json."""
    adesso = time.time() if adesso is None else adesso
    misura = tempi.get(REGOLATORE) or istante
    sensori = []
    for chiave, pacchetto, campo, gruppo, nome, sigla, tipo in SENSORI:
        valore, stato = interpreta(tipo, valori.get((pacchetto, campo)))
        sensori.append({'chiave': chiave, 'nome': nome, 'sigla': sigla, 'gruppo': gruppo,
                        'tipo': tipo, 'unita': UNITA[tipo], 'valore': valore, 'stato': stato})
    calore = {}
    for nome, pacchetto, campo in CALORE:
        wh = valori.get((pacchetto, campo))
        calore[nome + '_kwh'] = round(wh / 1000, 3) if isinstance(wh, (int, float)) else None
    errori = valori.get(ERRORI)
    avviso = None
    if istante and misura and istante - misura > PACCHETTO_VECCHIO_S:
        avviso = (f'La centralina non manda dati al DL2 dalle '
                  f'{time.strftime("%H:%M", time.localtime(misura))}: i numeri sono quelli di allora.')
    return {
        'centralina': 'RESOL DeltaSol MX',
        'aggiornato': adesso,
        'misura': misura,
        'sensori': sensori,
        'calore': calore,
        'scarto_orologio_s': ora_della_centralina(valori.get(ORA_CENTRALINA), misura),
        'errori_centralina': int(errori) if isinstance(errori, (int, float)) else None,
        'avviso': avviso,
        'errore': None,
    }


# --- Storico al minuto, per i grafici ----------------------------------------------

def per_storia(dati):
    """{'t1': 65.4, ..., 'calore': kWh di oggi}: solo i valori che ci sono."""
    valori = {s['chiave']: s['valore'] for s in dati.get('sensori', []) if s.get('valore') is not None}
    oggi = (dati.get('calore') or {}).get('oggi_kwh')
    if oggi is not None:
        valori['calore'] = oggi
    return valori


def mezzanotte(adesso, giorni=0):
    t = time.localtime(adesso)
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday + giorni, 0, 0, 0, 0, 0, -1))


def giorno_di(t):
    return time.strftime('%Y-%m-%d', time.localtime(t))


class Storia:
    """Lo storico al minuto delle sonde, per i grafici di /riscaldamento.

    Un file per giorno, riscaldamento_storia/AAAA-MM-GG.jsonl, con una riga
    breve aggiunta in coda ogni minuto: {"t": inizio del minuto, "v": {sonda:
    valore}}: ~300 byte al minuto invece di riscrivere un file intero. I file
    restano per sempre (~100 MB l'anno al minuto, ~20 dal DL2); in memoria
    solo i minuti degli ultimi FINESTRA_GIORNI giorni, quelli che il giro
    controlla e riempie. Un minuto gia' scritto non si riscrive; le righe
    recuperate dal DL2 possono arrivare dopo quelle piu' nuove: chi legge non
    conta sull'ordine."""

    def __init__(self, cartella=DIR_STORIA, adesso=None):
        self.cartella = cartella
        self.minuti = set()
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

    def aggiungi(self, punti):
        """punti: {inizio del minuto: {sonda: valore}}. Ritorna quanti ne ha scritti."""
        per_giorno = {}
        for t in sorted(punti):
            if t in self.minuti or not punti[t]:
                continue
            riga = json.dumps({'t': int(t), 'v': punti[t]}, separators=(',', ':'))
            per_giorno.setdefault(giorno_di(t), []).append(riga + '\n')
            self.minuti.add(int(t))
        for giorno, righe in per_giorno.items():
            with open(os.path.join(self.cartella, giorno + '.jsonl'), 'a', encoding='utf-8') as f:
                f.writelines(righe)
        return sum(len(r) for r in per_giorno.values())

    def giorni_con_buchi(self, adesso):
        """I giorni (dal piu' recente) in cui manca qualcosa: si guarda a
        tratti di 5 minuti, come registra il DL2, dalla mezzanotte di
        FINESTRA_GIORNI - 1 giorni fa a 5 minuti fa."""
        coperti = {t // QUANTO_DL2_S for t in self.minuti}
        inizio = int(mezzanotte(adesso, -(FINESTRA_GIORNI - 1)))
        fine = int(adesso // QUANTO_DL2_S * QUANTO_DL2_S - QUANTO_DL2_S)
        buchi = {}
        for t in range(inizio, fine, QUANTO_DL2_S):
            if t // QUANTO_DL2_S not in coperti:
                giorno = giorno_di(t)
                buchi[giorno] = buchi.get(giorno, 0) + 1
        return sorted((g for g, n in buchi.items() if n >= RECUPERO_MIN_BUCHI), reverse=True)


def istante_locale(st, ripetuta=False):
    """L'epoch di un'ora locale (struct_time). Nel giorno del ritorno all'ora
    solare le 2:00-2:59 ci sono due volte: la prima e' ancora ora legale, la
    seconda (ripetuta) e' ora solare, un'ora dopo."""
    legale, solare = time.mktime(st[:8] + (1,)), time.mktime(st[:8] + (0,))
    if solare - legale == 3600:
        a, b = time.localtime(legale), time.localtime(solare)
        if a.tm_isdst == 1 and b.tm_isdst == 0 and a.tm_hour == b.tm_hour == st.tm_hour:
            return int(solare if ripetuta else legale)
    return int(time.mktime(st[:8] + (-1,)))


def leggi_csv(testo, nomi):
    """Lo storico CSV del DL2 -> {inizio del minuto: {sonda: valore}}.

    Prima riga: il pacchetto di ogni colonna ("DFA <= DeltaSol MX [Regler]",
    scritto solo sulla prima colonna del gruppo); seconda: i nomi dei campi;
    poi una riga per istante, "AAAA-MM-GG hh:mm:ss" nell'ora locale del DL2,
    in ordine: se l'ora torna indietro e' il ritorno all'ora solare.
    nomi: {(pacchetto, campo): (gruppo, nome)}, da leggi_live."""
    righe = csv.reader(io.StringIO(testo), delimiter=';')
    try:
        gruppi_riga, nomi_riga = next(righe), next(righe)
    except StopIteration:
        return {}
    colonne, gruppo = {}, ''
    for i, nome in enumerate(nomi_riga):
        if i < len(gruppi_riga) and gruppi_riga[i]:
            gruppo = gruppi_riga[i]
        colonne.setdefault((gruppo, nome), i)
    da_leggere = []
    for chiave, pacchetto, campo, _, _, _, tipo in SENSORI:
        i = colonne.get(nomi.get((pacchetto, campo)))
        if i is not None:
            da_leggere.append((chiave, tipo, i))
    _, pacchetto, campo = CALORE[0]
    i_calore = colonne.get(nomi.get((pacchetto, campo)))
    punti, prima, ripetuta = {}, '', False
    for riga in righe:
        try:
            st = time.strptime(riga[0], '%Y-%m-%d %H:%M:%S')
        except (ValueError, IndexError):
            continue
        if riga[0] < prima:            # l'orologio e' tornato indietro di un'ora
            ripetuta = True
        prima = riga[0]
        t = istante_locale(st, ripetuta) // 60 * 60
        valori = {}
        for chiave, tipo, i in da_leggere:
            try:
                valore, _ = interpreta(tipo, float(riga[i]))
            except (ValueError, IndexError):
                continue
            if valore is not None:
                valori[chiave] = valore
        try:
            valori['calore'] = round(float(riga[i_calore]) / 1000, 3)
        except (TypeError, ValueError, IndexError):
            pass
        if valori:
            punti[t] = valori
    return punti


def recupera_giorno(dl2, storia, nomi, giorno):
    """Riempie i buchi di un giorno dello storico (avvio, DL2 o rete fermi)
    con quello che il DL2 registra da se' ogni 5 minuti. Ritorna i minuti
    scritti."""
    inizio = time.time()
    punti = leggi_csv(dl2.storico(time.mktime(time.strptime(giorno, '%Y-%m-%d'))), nomi)
    scritti = storia.aggiungi(punti)
    log(f'Storico del {giorno[8:]}/{giorno[5:7]}: dal DL2 {len(punti)} punti, {scritti} nuovi, '
        f'in {time.time() - inizio:.0f} s.')
    return scritti


# --- Lo storico vecchio del DL2 e i riassunti dei giorni ---------------------------

def scrivi_giorno(cartella, giorno, punti):
    """Un giorno copiato dal DL2, in un file nuovo scritto tutto in una volta
    (accanto, poi rinominato). I punti di altri giorni si lasciano: il CSV del
    29/3 arriva con la prima ora del 30, che sta nel file del 30. Un file che
    c'e' gia' non si tocca. Ritorna i punti scritti."""
    percorso = os.path.join(cartella, giorno + '.jsonl')
    righe = [json.dumps({'t': int(t), 'v': punti[t]}, separators=(',', ':')) + '\n'
             for t in sorted(punti) if punti[t] and giorno_di(t) == giorno]
    if not righe or os.path.exists(percorso):
        return 0
    tmp = percorso + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.writelines(righe)
    os.replace(tmp, percorso)
    return len(righe)


def copia_storico_vecchio(dl2, cartella, nomi, adesso, pausa=PAUSA_COPIA_S, dormi=time.sleep, dopo=None):
    """Copia dal DL2 i giorni prima della finestra del giro che non hanno
    ancora un file: dal piu' recente all'indietro, uno per volta, con una
    pausa in mezzo (il DL2 intanto risponde anche al giro). In FILE_COPIA
    restano i giorni che il DL2 non ha ("vuoti", non si richiedono piu') e,
    dopo VUOTI_PER_FINIRE giorni vuoti di fila, il primo giorno che ha: piu'
    indietro non si va. Una copia interrotta riparte da dove era, perche' i
    giorni con un file si saltano. dopo(): dopo ogni giorno chiesto al DL2.
    Ritorna quanti giorni ha copiato."""
    percorso_stato = os.path.join(cartella, FILE_COPIA)
    try:
        with open(percorso_stato, encoding='utf-8') as f:
            stato = json.load(f)
    except (OSError, ValueError):
        stato = {}
    if not isinstance(stato, dict):
        stato = {}
    vuoti = set(stato.get('vuoti') or [])
    primo = stato.get('primo_giorno')
    for nome in os.listdir(cartella):           # avanzi di una copia interrotta
        if nome.endswith('.jsonl.tmp'):
            os.remove(os.path.join(cartella, nome))
    giorno_t = mezzanotte(adesso, -FINESTRA_GIORNI)    # il giorno prima della finestra
    copiati = vuoti_di_fila = 0
    while not (primo and giorno_di(giorno_t) < primo):
        giorno = giorno_di(giorno_t)
        if os.path.exists(os.path.join(cartella, giorno + '.jsonl')):
            vuoti_di_fila = 0
        elif giorno in vuoti:
            vuoti_di_fila += 1
        else:
            inizio = time.time()
            scritti = scrivi_giorno(cartella, giorno, leggi_csv(dl2.storico(giorno_t), nomi))
            data = f'{giorno[8:]}/{giorno[5:7]}/{giorno[:4]}'
            if scritti:
                copiati += 1
                vuoti_di_fila = 0
                log(f'Storico vecchio del {data}: dal DL2 {scritti} punti in {time.time() - inizio:.0f} s.')
            else:
                vuoti.add(giorno)
                vuoti_di_fila += 1
                stato['vuoti'] = sorted(vuoti)
                scrivi_json(percorso_stato, stato)
                log(f'Storico vecchio del {data}: il DL2 non ha niente.')
            if dopo:
                dopo()
            dormi(pausa)
        if vuoti_di_fila >= VUOTI_PER_FINIRE and not primo:
            primo = stato['primo_giorno'] = giorno_di(mezzanotte(giorno_t, VUOTI_PER_FINIRE))
            scrivi_json(percorso_stato, stato)
            log(f'Storico vecchio: il DL2 ha dati dal {primo[8:]}/{primo[5:7]}/{primo[:4]}, copiati tutti.')
        giorno_t = mezzanotte(giorno_t, -1)
    return copiati


def cifre_di(chiave):
    """Decimali dei riassunti, come le misure: il calore in kWh con 3."""
    return 3 if chiave == 'calore' else {'t': 1, 'p': 2, 'f': 0, 'r': 1}.get(chiave[:1], 2)


def arrotonda(valore, cifre):
    return round(valore) if cifre == 0 else round(valore, cifre)


def riassumi_giorno(percorso, giorno):
    """Il riassunto di un giorno dello storico, per i grafici lunghi:
      "f": i byte letti del file (se il file cambia, il riassunto si rifa');
      "ore": {sonda: [media di ogni ora dalla mezzanotte, None dove manca]},
             23 o 25 ore nei giorni del cambio d'ora;
      "giorno": {sonda: {"n": campioni, "m": media, "lo"/"tlo": minimo e
             quando, "hi"/"thi": massimo e quando, "on": parte del tempo in
             cui era accesa (solo pompe e valvola)}}.
    Il calore e' il contatore di oggi della centralina: il suo massimo e' il
    totale del giorno."""
    inizio = time.mktime(time.strptime(giorno, '%Y-%m-%d'))
    n_ore = round((mezzanotte(inizio, 1) - inizio) / 3600)
    with open(percorso, 'rb') as f:
        letti = os.fstat(f.fileno()).st_size
        contenuto = f.read(letti)
    per_ora, campioni = {}, {}
    for riga in contenuto.splitlines():
        try:
            d = json.loads(riga)
            t, valori = int(d['t']), d['v']
        except (ValueError, KeyError, TypeError):
            continue
        ora = (t - inizio) // 3600
        if not isinstance(valori, dict) or not 0 <= ora < n_ore:
            continue
        for k, v in valori.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                per_ora.setdefault(k, {}).setdefault(int(ora), []).append(v)
                campioni.setdefault(k, []).append((t, v))
    ore, del_giorno = {}, {}
    for k, cc in campioni.items():
        c = cifre_di(k)
        ore[k] = [arrotonda(sum(vv) / len(vv), c) if (vv := per_ora[k].get(h)) else None for h in range(n_ore)]
        valori = [v for _, v in cc]
        tlo, lo = min(cc, key=lambda x: x[1])
        thi, hi = max(cc, key=lambda x: x[1])
        s = {'n': len(valori), 'm': arrotonda(sum(valori) / len(valori), c), 'lo': lo, 'tlo': tlo, 'hi': hi, 'thi': thi}
        if k[:1] == 'r':
            s['on'] = round(sum(1 for v in valori if v > 0) / len(valori), 3)
        del_giorno[k] = s
    return {'f': letti, 'ore': ore, 'giorno': del_giorno}


def aggiorna_riassunti(cartella, adesso):
    """I riassunti dei giorni, per i grafici di 30 giorni, un anno e tutto:
    in riscaldamento_storia/riassunti/AAAA-MM.json, un file al mese,
    {"giorni": {giorno: {"f": byte, "s": riassunto["giorno"]}}, "ore":
    {giorno: riassunto["ore"]}}. La pagina legge solo questi, cosi' il
    regolatore non legge anni di storico al minuto. Si rifanno i giorni il
    cui file e' cambiato: oggi cresce ogni minuto, il giro riempie i buchi,
    la copia aggiunge i giorni vecchi. Ritorna quanti giorni ha rifatto."""
    cartella_r = os.path.join(cartella, CARTELLA_RIASSUNTI)
    os.makedirs(cartella_r, exist_ok=True)
    oggi = giorno_di(adesso)
    per_mese = {}
    for nome in os.listdir(cartella):
        giorno = nome[:-6]
        if nome.endswith('.jsonl') and len(giorno) == 10 and giorno <= oggi:
            per_mese.setdefault(giorno[:7], []).append(giorno)
    rifatti = 0
    for mese, giorni in sorted(per_mese.items()):
        percorso = os.path.join(cartella_r, mese + '.json')
        try:
            with open(percorso, encoding='utf-8') as f:
                dati = json.load(f)
            giorni_r, ore_r = dati['giorni'], dati['ore']
        except (OSError, ValueError, KeyError, TypeError):
            giorni_r, ore_r = {}, {}
        if not isinstance(giorni_r, dict) or not isinstance(ore_r, dict):
            giorni_r, ore_r = {}, {}
        cambiati = 0
        for giorno in sorted(giorni):
            file_giorno = os.path.join(cartella, giorno + '.jsonl')
            try:
                vecchio = giorni_r.get(giorno)
                if isinstance(vecchio, dict) and vecchio.get('f') == os.path.getsize(file_giorno):
                    continue
                r = riassumi_giorno(file_giorno, giorno)
            except (OSError, ValueError) as e:
                log(f'Riassunto del {giorno}: {type(e).__name__}: {e}')
                continue
            giorni_r[giorno] = {'f': r['f'], 's': r['giorno']}
            ore_r[giorno] = r['ore']
            cambiati += 1
        if cambiati:
            tmp = percorso + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump({'giorni': giorni_r, 'ore': ore_r}, f, separators=(',', ':'), sort_keys=True)
            os.replace(tmp, percorso)
            rifatti += cambiati
    return rifatti


BILANCIO = {}       # l'ultimo bilancio della cisterna, per Home Assistant (vedi aggiorna_bilancio)


def leggi_json_o_niente(percorso):
    try:
        with open(percorso, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def aggiorna_bilancio(cartella, adesso):
    """Il bilancio della cisterna dai riassunti di tutti i mesi (cisterna.py):
    lo scrive in bilancio.json, che il regolatore mostra in /riscaldamento e
    su Telegram, e lo tiene per Home Assistant. Pochi decimi di secondo."""
    global BILANCIO
    mesi = cisterna.leggi_mesi(os.path.join(cartella, CARTELLA_RIASSUNTI), leggi_json_o_niente)
    bilancio = cisterna.bilancio(cisterna.giorni_da_riassunti(mesi), giorno_di(adesso))
    bilancio['aggiornato'] = int(adesso)
    scrivi_json(os.path.join(cartella, FILE_BILANCIO), bilancio)
    BILANCIO = bilancio
    return bilancio


FINESTRA_PRONTA = threading.Event()     # il giro ha riempito i buchi degli ultimi giorni


class StoricoVecchio(threading.Thread):
    """In sottofondo, accanto al giro: ogni RIASSUNTI_OGNI_S i riassunti dei
    giorni cambiati e, appena il giro ha riempito i buchi degli ultimi giorni,
    la copia dello storico vecchio del DL2 (~85 s per giorno: la prima volta
    ~875 giorni, una giornata intera); poi la ricontrolla ogni RICOPIA_OGNI_S.
    Un errore si scrive e si riprova piu' tardi; il giro non aspetta mai."""

    def __init__(self, dl2, cartella=DIR_STORIA):
        super().__init__(name='storico-vecchio', daemon=True)
        self.dl2, self.cartella = dl2, cartella
        self.ultimi_riassunti = 0.0

    def riassunti(self):
        if time.time() - self.ultimi_riassunti < RIASSUNTI_OGNI_S:
            return
        self.ultimi_riassunti = time.time()
        try:
            aggiorna_riassunti(self.cartella, time.time())
        except Exception as e:
            log(f'Riassunti dello storico: {type(e).__name__}: {e}')
        try:
            aggiorna_bilancio(self.cartella, time.time())
        except Exception as e:
            log(f'Bilancio della cisterna: {type(e).__name__}: {e}')

    def run(self):
        nomi, prossima_copia = None, 0.0
        while True:
            self.riassunti()
            if time.time() >= prossima_copia and FINESTRA_PRONTA.is_set():
                try:
                    if nomi is None:
                        _, _, nomi, _ = leggi_live(self.dl2.live())
                    copiati = copia_storico_vecchio(self.dl2, self.cartella, nomi, time.time(), dopo=self.riassunti)
                    if copiati:
                        log(f'Storico vecchio: copiati {copiati} giorni dal DL2.')
                    prossima_copia = time.time() + RICOPIA_OGNI_S
                except Exception as e:
                    log(f'Storico vecchio: {type(e).__name__}: {e}. Riprovo fra {ATTESA_ERRORE_COPIA_S // 60} minuti.')
                    prossima_copia = time.time() + ATTESA_ERRORE_COPIA_S
            time.sleep(60)


def attesa_giro(adesso):
    """Secondi fino al prossimo SECONDO_DEL_GIRO di un minuto."""
    prossimo = ((adesso - SECONDO_DEL_GIRO) // 60 + 1) * 60 + SECONDO_DEL_GIRO
    return max(1.0, prossimo - adesso)


# --- Home Assistant via MQTT ----------------------------------------------------

def stato_mqtt(dati, bilancio=None):
    """Il JSON al minuto per Home Assistant: una chiave per sensore, e il
    bilancio della cisterna (calore utile e temperatura media dalle sonde di
    adesso; uscito e autonomia dalla media degli ultimi 7 giorni)."""
    piatto = {'misura': dati.get('misura')}
    for s in dati.get('sensori', []):
        piatto[s['chiave']] = s.get('valore')
    calore = dati.get('calore') or {}
    piatto['calore_oggi'] = calore.get('oggi_kwh')
    piatto['calore_totale'] = calore.get('totale_kwh')
    adesso = cisterna.adesso(bilancio, cisterna.valori_live(dati)) or {}
    piatto['cisterna_utile'] = adesso.get('utile')
    piatto['cisterna_media'] = adesso.get('t_media')
    piatto['cisterna_autonomia'] = adesso.get('giorni_senza_sole')
    piatto['cisterna_uscito'] = ((bilancio or {}).get('ultimi_7') or {}).get('uscito')
    return piatto


def discovery(dati):
    """MQTT Discovery: il dispositivo "Riscaldamento solare" con le sonde
    collegate (gli ingressi non usati no), pompe e valvola in %, e il calore
    dai pannelli: oggi e totale, in kWh, total_increasing come l'energia."""
    def sensore(chiave, nome, **altro):
        voce = {'p': 'sensor', 'name': nome, 'unique_id': f'{NODO}_{chiave}',
                'value_template': f"{{{{ value_json.get('{chiave}') }}}}",
                'expire_after': SCADENZA_S, 'state_class': 'measurement'}
        voce.update(altro)
        return voce

    componenti = {}
    for s in dati.get('sensori', []):
        if s.get('stato') == 'assente':
            continue
        nome = f"{s['nome']} ({s['sigla']})"
        if s['tipo'] == 'temperatura':
            voce = sensore(s['chiave'], nome, device_class='temperature', unit_of_measurement='°C',
                           suggested_display_precision=1)
        elif s['tipo'] == 'pressione':
            voce = sensore(s['chiave'], nome, device_class='pressure', unit_of_measurement='bar',
                           suggested_display_precision=2)
        elif s['tipo'] == 'portata':
            voce = sensore(s['chiave'], nome, device_class='volume_flow_rate', unit_of_measurement='L/h',
                           suggested_display_precision=0)
        else:
            voce = sensore(s['chiave'], nome, unit_of_measurement='%', suggested_display_precision=0,
                           icon='mdi:valve' if s['nome'].startswith('Valvola') else 'mdi:pump')
        componenti[s['chiave']] = voce
    for chiave, nome in (('calore_oggi', 'Calore dai pannelli oggi'), ('calore_totale', 'Calore dai pannelli in totale')):
        componenti[chiave] = sensore(chiave, nome, device_class='energy', unit_of_measurement='kWh',
                                     state_class='total_increasing', suggested_display_precision=1)
    # il bilancio della cisterna (cisterna.py)
    componenti['cisterna_utile'] = sensore('cisterna_utile', 'Calore utile nella cisterna',
                                           device_class='energy_storage', unit_of_measurement='kWh',
                                           suggested_display_precision=0)
    componenti['cisterna_media'] = sensore('cisterna_media', 'Cisterna, temperatura media',
                                           device_class='temperature', unit_of_measurement='°C',
                                           suggested_display_precision=1)
    componenti['cisterna_uscito'] = sensore('cisterna_uscito', 'Calore uscito dalla cisterna (media 7 giorni)',
                                            unit_of_measurement='kWh/giorno', suggested_display_precision=0,
                                            icon='mdi:home-thermometer-outline')
    componenti['cisterna_autonomia'] = sensore('cisterna_autonomia', 'Autonomia della cisterna senza sole',
                                               device_class='duration', unit_of_measurement='d',
                                               suggested_display_precision=0)
    return {
        'dev': {'ids': [NODO], 'name': 'Riscaldamento solare', 'mf': 'RESOL',
                'mdl': 'DeltaSol MX con datalogger DL2 (cisterna in garage)'},
        'o': {'name': 'regolatore-potenza-carica'},
        'state_topic': T_STATO,
        'availability_topic': T_ONLINE,
        'qos': 1,
        'cmps': componenti,
    }


class Pubblicatore:
    """La connessione MQTT di questo servizio, separata da quella del
    regolatore e di emporia: client_id e argomento di disponibilita' suoi."""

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
            log('paho-mqtt non installato: niente dati verso Home Assistant.')
            return
        self.host = host
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f'riscaldamento-{socket.gethostname()}')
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
            if configurazione != self._discovery:      # al primo giro o se cambia una sonda
                self._discovery = configurazione
                self.client.publish(T_DISCOVERY, json.dumps(configurazione), qos=1, retain=True)
            self.client.publish(T_STATO, json.dumps(stato_mqtt(dati, BILANCIO), separators=(',', ':')), qos=1, retain=True)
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

def aggiorna_storia(storia, dl2, dati, nomi, da_recuperare):
    """Aggiunge il minuto e recupera dal DL2 al massimo un giorno: le
    letture in diretta intanto aspettano, ma solo un minuto o due per volta.
    da_recuperare: i giorni ancora da riempire, dal piu' recente; un giorno
    fallito non si riprova fino alla prossima interruzione (i minuti che il
    DL2 non ha, perche' era spento anche lui, mancherebbero per sempre).
    Lo storico non deve mai fermare il resto: un errore si scrive e basta."""
    try:
        storia.scorri(time.time())
        if dati.get('misura') and not dati.get('avviso'):
            storia.aggiungi({int(dati['misura'] // 60 * 60): per_storia(dati)})
        if da_recuperare:
            recupera_giorno(dl2, storia, nomi, da_recuperare.pop(0))
        if not da_recuperare:
            FINESTRA_PRONTA.set()       # ora puo' partire la copia dello storico vecchio
    except Exception as e:
        log(f'Storico: {type(e).__name__}: {e}')


def giro(dl2, mqtt):
    ultimo = {}
    attesa = INTERVALLO_S
    try:
        storia = Storia()
    except OSError as e:            # i grafici non ci saranno, il resto si'
        log(f'Storico non disponibile: {e}')
        storia = None
    else:
        StoricoVecchio(dl2).start()
    da_recuperare = None            # si calcola all'avvio e dopo ogni interruzione
    while True:
        try:
            valori, tempi, nomi, istante = leggi_live(dl2.live())
            if not valori:
                raise RuntimeError('il DL2 non ha mandato misure')
            ultimo = componi(valori, tempi, istante)
            scrivi_json(FILE_USCITA, ultimo)
            mqtt.pubblica(ultimo)
            if attesa != INTERVALLO_S:
                log('Il DL2 risponde di nuovo.')
            attesa = INTERVALLO_S
            if storia is not None:
                if da_recuperare is None:
                    da_recuperare = storia.giorni_con_buchi(time.time())
                aggiorna_storia(storia, dl2, ultimo, nomi, da_recuperare)
        except Exception as e:      # rete, DL2 spento, credenziali: si riprova, piu' piano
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
            da_recuperare = None
            time.sleep(attesa)
            attesa = min(ATTESA_MAX_S, attesa * 2)
            continue
        time.sleep(attesa_giro(time.time()))


def main():
    env = leggi_env(FILE_ENV)
    url = env.get('RESOL_URL')
    if not url:
        log('RESOL_URL manca nel .env: niente da fare.')
        return 1
    # systemctl stop: si esce dal giro e si dice "offline" a Home Assistant
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    mqtt = Pubblicatore(env)
    log(f'Leggo la centralina RESOL dal DL2 ogni {INTERVALLO_S} s.')
    try:
        giro(Datalogger(url, env.get('RESOL_UTENTE'), env.get('RESOL_PASSWORD')), mqtt)
    finally:
        mqtt.chiudi()
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
