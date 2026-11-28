#!/usr/bin/env python3
"""Consumi dei circuiti di casa dai sensori Emporia Vue: un servizio a parte.

Il Vue 2 di casa (16 sensori sulle linee del quadro) non manda niente in rete
locale: i dati vanno solo al cloud di Emporia, quello dell'app Emporia Energy.
Questo programma li riprende da li' con la libreria PyEmVue e scrive gli
ultimi in emporia.json, che la pagina web mostra in /circuiti.

E' separato dal regolatore apposta: gira come emporia.service, nel suo
ambiente Python (venv-emporia/), e il regolatore legge soltanto il file. Se il
cloud non risponde o questo servizio si ferma, la ricarica non ne sa niente.

Credenziali dell'app Emporia nel .env (mai nel repo):
    EMPORIA_EMAIL=...
    EMPORIA_PASSWORD=...
"""

import json
import os
import socket
import sys
import time

# pyemvue si importa dove serve: i test provano il resto senza averla.

DIR_BASE = os.path.dirname(os.path.abspath(__file__))
FILE_ENV = os.path.join(DIR_BASE, '.env')
FILE_USCITA = os.path.join(DIR_BASE, 'emporia.json')
FILE_TOKEN = os.path.join(DIR_BASE, 'emporia_token.json')   # token di accesso, rinnovati da PyEmVue

INTERVALLO_S = 60          # potenza dei circuiti: media dell'ultimo minuto
GIORNO_OGNI_S = 300        # kWh di oggi per circuito
ATTESA_MAX_S = 900         # dopo un errore si riprova a 1, 2, 4... fino a 15 minuti
CANALE_GENERALE = '1,2,3'  # il sensore sul generale
CANALE_NON_MISURATO = 'Balance'   # generale meno la somma dei circuiti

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


def watt(kwh_al_minuto):
    return None if kwh_al_minuto is None else round(kwh_al_minuto * 60_000)


def kwh(valore):
    return None if valore is None else round(valore, 3)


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


def ordine_canale(numero):
    return (0, int(numero)) if numero.isdigit() else (1, numero)


def main():
    env = leggi_env(FILE_ENV)
    email, password = env.get('EMPORIA_EMAIL'), env.get('EMPORIA_PASSWORD')
    if not email or not password:
        log('EMPORIA_EMAIL o EMPORIA_PASSWORD mancano nel .env: niente da fare.')
        return 1

    from pyemvue.enums import Scale
    vue = None
    ultimo = {}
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
                oggi, _ = leggi_uso(vue, gids, Scale.DAY.value)
                oggi_t = time.time()
            minuto, istante = leggi_uso(vue, gids, Scale.MINUTE.value)
            if not minuto:
                raise RuntimeError('Emporia non ha mandato misure')
            ultimo = componi(nomi, dispositivo, minuto, istante, oggi, oggi_t)
            scrivi_json(FILE_USCITA, ultimo)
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
