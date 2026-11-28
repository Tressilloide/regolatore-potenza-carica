#!/usr/bin/env python3
"""Consumi dei circuiti di casa dai sensori Emporia Vue: un servizio a parte.

Il Vue 2 di casa (16 sensori sulle linee del quadro) non manda niente in rete
locale: i dati vanno solo al cloud di Emporia, quello dell'app Emporia Energy.
Questo programma li riprende da li' con la libreria PyEmVue e:
  - scrive gli ultimi in emporia.json, che la pagina web mostra in /circuiti
    e il bot Telegram manda con /emporia;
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

INTERVALLO_S = 60          # potenza dei circuiti: media dell'ultimo minuto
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
    nomi, dispositivo = {}, ''
    for d in vue.get_devices():
        dispositivo = dispositivo or d.device_name or ''
        for c in d.channels:
            nomi[(d.device_gid, c.channel_num)] = c.name
    return vue, nomi, dispositivo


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

    Il cloud a volte rimanda per un momento un valore piu' basso: Home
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
                'mdl': 'Vue 2, 16 circuiti (dal cloud, via il Raspberry)'},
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
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id='emporia-pi')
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


def giro(email, password, mqtt, Scale):
    vue = None
    ultimo = {}
    giorno = leggi_json(FILE_GIORNO, {})
    oggi, oggi_t = {}, None
    attesa = INTERVALLO_S
    while True:
        inizio = time.time()
        try:
            if vue is None:
                vue, nomi, dispositivo = accedi(email, password)
                gids = sorted({gid for gid, _ in nomi})
                log(f"Collegato a Emporia: {dispositivo or 'Vue'}, {len(nomi)} canali.")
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
        time.sleep(max(5.0, INTERVALLO_S - (time.time() - inizio)))


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
