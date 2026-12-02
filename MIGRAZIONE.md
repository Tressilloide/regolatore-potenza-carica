# Dal Raspberry al server: piano di migrazione

Proposta del 2 dicembre 2026: **non è ancora stato spostato niente**. Qui c'è
cosa gira sul Pi, cosa è già stato verificato sul server, la decisione da
prendere prima, e i passi in ordine, compreso come tornare indietro.

## 1. Cosa gira oggi sul Raspberry

| Servizio | Cosa fa | Con chi parla |
|---|---|---|
| `solar_web.service` | regolatore della ricarica, protezione del contatore, pagine web su :5000, bot Telegram, ponte MQTT | sensore OWL (multicast 224.192.32.19:22600), colonnina EVR (HTTP 192.168.1.22), Telegram, Mosquitto sul server |
| `emporia.service` | circuiti di casa dal cloud Emporia (4.16) | cloud Emporia, Mosquitto |
| `riscaldamento.service` | la cisterna solare dalla centralina RESOL (4.17) | datalogger DL2 (HTTP 192.168.1.30), Mosquitto |

**Sul Pi non c'è niente di collegato** (niente GPIO, USB, seriale): tutto
passa dalla rete di casa. Quindi lo spostamento è solo software, e il Pi può
restare acceso finché si vuole per tornare indietro.

## 2. Già verificato sul server (2/12/2026)

- **Multicast del sensore OWL:** arriva già al server, lo ascolta
  `owl-fotovoltaico` su 192.168.1.36. Sia lui sia il regolatore aprono la
  porta con `SO_REUSEADDR`, quindi possono ascoltare insieme e ognuno riceve
  tutti i pacchetti.
- **Porta 5000:** libera.
- **Datalogger RESOL:** risponde dal server come dal Pi (~4,5 s a lettura);
  `riscaldamento.py` è stato provato dal server, con lo storico.
- **Sistema:** Ubuntu 24.04, Python 3.12 (sul Pi 3.13), fuso **UTC**: le unit
  hanno già `TZ=Europe/Rome`. Stesso utente `tressilloide`, quindi con la
  cartella in `/home/tressilloide/solar/regolatore-potenza-carica` le unit
  systemd del repo valgono così come sono.
- **Manca `python3-venv`:** serve una volta `sudo apt install python3.12-venv`
  (sudo sul server chiede la password: lo deve lanciare il boss).
- **Test:** la suite (70 test) passa con Python 3.12 e le stesse librerie del
  Pi (provata in un container `python:3.12-slim`).
- **Dati da portare:** ~9 MB.
- **Backup:** la home del server finisce già ogni notte nello storico
  sull'HDD (capitolo 11 di SERVER.md). Sul Pi oggi non c'è backup, solo
  `backup_dati/` sulla stessa scheda SD.

## 3. La decisione da prendere prima: un solo computer per tutto

Oggi le catene sono due e indipendenti (README, sezione 1): se il server è
spento l'auto carica lo stesso, regolata dal Pi. Dopo la migrazione il server
diventa l'unico punto: se si ferma (riavvio per gli aggiornamenti, che oggi ne
chiede già uno; un blocco; la corrente, con l'UPS non collegato via USB) la
colonnina resta all'ultima potenza impostata, **senza protezione del
contatore**, finché il server non riparte.

Proposta, almeno per i primi mesi: **il Pi resta come sentinella.** Un
programmino di poche righe, al posto del regolatore, che ogni minuto guarda se
il server risponde (la sua pagina o il ponte MQTT). Se tace da 5 minuti e
l'auto sta caricando, porta la colonnina al minimo (`btn=P<minimo>`) o la
ferma, e avvisa su Telegram (solo invio, niente polling). Prima va provato
cosa fa la colonnina da sola senza comandi (resta all'ultimo setpoint? va in
`Alone`?), con l'auto collegata e il Pi fermo per qualche minuto.

## 4. Come farli girare: systemd e venv (consigliato)

- **systemd + venv**, come sul Pi: stesse unit, stessi comandi, log con
  `journalctl`, e il deploy resta un `git push` verso una cartella locale.
  Serve solo `python3.12-venv`. **Consigliato.**
- **Docker** (l'immagine `python:3.12-slim` c'è già): serve `network_mode:
  host` per il multicast. Più isolato, ma un livello in più per log, riavvii e
  aggiornamenti, senza un vero vantaggio qui.

## 5. Da cambiare nel codice prima (fase 0)

Piccole modifiche, da fare e provare con calma mentre tutto gira ancora sul Pi:

1. **Interfaccia del multicast:** oggi `IFACE` è scritta nel codice
   (`192.168.1.23`, il Pi). Leggerla dal `.env` (es. `OWL_INTERFACCIA`, come fa
   già `owl-fotovoltaico`), con 192.168.1.36 sul server.
2. **client_id MQTT:** `solare-pi` ed `emporia-pi` sono fissi. Con il nome del
   computer (come già `riscaldamento.py`) Pi e server non si buttano fuori a
   vicenda dal broker durante le prove.
3. **Modalità di prova in sola lettura** (`SOLO_LETTURA=1` nel `.env`): il
   regolatore legge sensore e colonnina e calcola, ma non manda comandi alla
   colonnina e non fa polling su Telegram. Serve per farlo girare un giorno sul
   server accanto a quello del Pi e confrontare le decisioni. Due regolatori
   veri insieme si contenderebbero la colonnina.
4. **Telegram:** un solo processo per volta può fare polling (il secondo
   prende `409 Conflict`). La modalità di prova sopra lo evita; al passaggio
   vero si ferma prima il Pi.
5. **MQTT_HOST** sul server: `127.0.0.1` (Mosquitto è in Docker sulla 1883).
6. **La sessione in corso** vive solo in memoria: un riavvio durante una
   carica la spezza (2/12/2026: la carica è continuata, ma i ~17 kWh del
   mattino sono rimasti solo nei contatori del giorno). Salvarla in
   `stato_energia.json` e riprenderla all'avvio rende innocui anche i riavvii
   del server, che saranno più frequenti di quelli del Pi.

Gli `unique_id` dei sensori di Home Assistant non cambiano: i dispositivi
Colonnina, Emporia e Riscaldamento solare restano gli stessi, con il loro
storico.

## 6. I passi

### Fase 1: preparare il server (il Pi non si tocca)

```sh
sudo apt install python3.12-venv                      # una volta, lo lancia il boss
mkdir -p ~/solar && cd ~/solar
git clone /DATA/Documents/claude/regolatore-potenza-carica regolatore-potenza-carica
cd regolatore-potenza-carica
python3 -m venv venv && ./venv/bin/pip install Flask==3.1.3 requests matplotlib \
    python-dotenv python-telegram-bot==22.7 paho-mqtt==2.1.0
python3 -m venv venv-emporia && ./venv-emporia/bin/pip install pyemvue paho-mqtt==2.1.0
python3 -m venv venv-riscaldamento && ./venv-riscaldamento/bin/pip install paho-mqtt==2.1.0
./venv/bin/python -m unittest test_regolatore
```

Il `.env` si copia dal Pi (`scp pi:...`, poi `chmod 600`) e si cambiano
`MQTT_HOST` e `OWL_INTERFACCIA`. Nel clone di sviluppo si aggiunge il remote
`server` verso questa cartella, come oggi `pi`.

### Fase 2: un giorno di prova in parallelo

Il regolatore sul server in sola lettura (`SOLO_LETTURA=1`), da terminale o
con una unit di prova su un'altra porta. Si confrontano setpoint calcolati,
sessioni e contatori con quelli del Pi.

### Fase 3: il passaggio (una sera, auto non in carica)

1. Sul Pi:
   `sudo systemctl disable --now solar_web emporia riscaldamento`
2. Dal server, i file di stato (il codice arriva da git, i venv non si
   copiano):
   ```sh
   rsync -a --exclude 'venv*' --exclude '__pycache__' --exclude '.git' \
       pi:/home/tressilloide/solar/regolatore-potenza-carica/ \
       /home/tressilloide/solar/regolatore-potenza-carica/
   ```
   Sono: `.env`, `config_utente.json`, `sessioni.json`, `storico.jsonl`,
   `storico_giornaliero.json`, `stato_energia.json`, `pianificazione.json`,
   `statistiche_giorni.jsonl`, `previsioni.jsonl`, `backup_dati/`,
   `emporia.json`, `emporia_token.json`, `emporia_giorno.json`,
   `emporia_storia/`, `riscaldamento.json`, `riscaldamento_storia/`.
3. Sul server: copiare le tre unit in `/etc/systemd/system/`, poi
   `sudo systemctl daemon-reload && sudo systemctl enable --now solar_web emporia riscaldamento`.
4. Controlli:
   - il log dice "In ascolto su 192.168.1.36:22600" e arrivano i pacchetti;
   - la colonnina si legge ogni 5 s;
   - le pagine su `http://192.168.1.36:5000`;
   - `/info` su Telegram;
   - in Home Assistant, Colonnina, Emporia e Riscaldamento solare tornano
     disponibili.
5. Sul Pi, al posto del regolatore, la sentinella (sezione 3).

**Indirizzo nuovo delle pagine:** `http://192.168.1.36:5000` (anche via
Tailscale, `100.113.88.90:5000`). Da aggiornare i segnalibri, l'icona sul
telefono e, nella Panoramica di HA, vista Riscaldamento, il titolo dello
schema e l'opzione `pagina` della card, che puntano a
`http://192.168.1.23:5000/riscaldamento`.

### Tornare indietro

Il Pi resta com'è, con codice e venv, almeno due settimane:

1. sul server, `sudo systemctl disable --now solar_web emporia riscaldamento`;
2. `rsync` dei file di stato dal server al Pi (lo stesso comando, al
   contrario);
3. sul Pi, `sudo systemctl enable --now solar_web emporia riscaldamento`.

## 7. Dopo

- **Documentazione:** README (sezioni 1, 4.13 e 6) e SERVER.md (capitolo 17)
  da aggiornare: il servizio gira sul server, il deploy è un push locale.
- **Il Pi:** sentinella, oppure libero.
- **Priorità del regolatore:** sul server girano anche Immich (che a volte
  carica la CPU) e Home Assistant. Il regolatore consuma poco, ma conviene
  `Nice=-5` nella sua unit e `Nice=10` per emporia e riscaldamento (già
  così).
- **UPS:** collegarlo via USB al server (NUT), così con la corrente che manca
  si spegne pulito. La colonnina, senza corrente, si ferma comunque.
