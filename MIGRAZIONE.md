# Dal Raspberry al server

Fatto il **2 dicembre 2026**: regolatore, Emporia e riscaldamento girano sul
server di casa (192.168.1.36), come app di CasaOS **Casa solare**. Il
Raspberry (192.168.1.23) resta acceso con i servizi fermi, pronto per tornare
indietro. Qui ci sono le scelte fatte, anche dove sono diverse dal piano di
prima, come è andato il passaggio e come si torna indietro.

## 1. Prima e dopo

| | Sul Raspberry (fino al 2/12/2026) | Sul server (dal 2/12/2026) |
|---|---|---|
| Regolatore, pagine, Telegram, MQTT | `solar_web.service`, `venv/` | container `solare-regolatore` |
| Circuiti di casa (Emporia) | `emporia.service`, `venv-emporia/` | container `solare-emporia` |
| Riscaldamento solare (RESOL) | `riscaldamento.service`, `venv-riscaldamento/` | container `solare-riscaldamento` |
| Cartella del progetto | `/home/tressilloide/solar/regolatore-potenza-carica` | lo stesso percorso |
| Pagine | `http://192.168.1.23:5000` | `http://192.168.1.36:5000`, via Tailscale `http://100.113.88.90:5000`, icona "Casa solare" sulla home di CasaOS |
| Python | 3.13.5 (Debian 13, aarch64) | 3.13 nell'immagine `solare-python:3.13` (il server ha 3.12) |

Come funziona sul server e come si fa un deploy: README, sezione 6.

## 2. Le scelte

**Docker con CasaOS, non systemd con i venv.** Il piano di prima consigliava
systemd; poi sono cambiate due cose:

- l'**icona sulla home di CasaOS**: CasaOS mostra da solo anche i progetti
  compose avviati fuori dal pannello, e con le informazioni di `x-casaos` nel
  compose li mostra come un'app vera, con icona, stato, riavvio e
  collegamento alla porta 5000;
- **niente sudo**: sul server manca `python3.12-venv` e le unit di systemd
  vanno installate da root, mentre Docker non lo chiede. Anche la porta 5000
  non andava aperta: ufw è spento.

In più l'immagine ha Python 3.13 come il Pi e le librerie alle sue versioni
esatte, in tre ambienti separati come i tre venv.

- **Codice e stato fuori dall'immagine.** La cartella del progetto è montata
  nei container allo stesso percorso che aveva sul Pi, con utente
  `tressilloide` (1000). Rete dell'host, per il multicast del sensore e la
  porta 5000; `TZ=Europe/Rome`, perché il server è in UTC.
- **Segreti solo nel `.env`**, che i programmi leggono da soli. Mai in
  `environment` o `env_file` del compose: `docker inspect` li mostrerebbe, e
  `backup-sistema` salva proprio `docker inspect` di ogni container.
- **Cambi al codice, minimi:**
  - `OWL_INTERFACCIA` nel `.env`: l'indirizzo su cui ascoltare il multicast.
    Senza, resta quello del Pi.
  - `client_id` MQTT del regolatore e di Emporia col nome del computer, come
    già il riscaldamento.
  - I testi delle pagine e di Telegram non parlano più del Raspberry.
  - Gli argomenti `solare/pi/*`, l'utente MQTT `solare_pi` e gli id dei
    dispositivi di Home Assistant restano gli stessi: i sensori in HA e il
    loro storico non cambiano.

**Niente giorno di prova in parallelo.** Il piano prevedeva un regolatore "in
sola lettura" sul server accanto a quello del Pi. Ma due regolatori sulla
stessa colonnina non si possono confrontare davvero: ciascuno vede l'auto
rispondere ai comandi dell'altro. E un regolatore normale, appena parte,
manda comandi alla colonnina, quindi sul server non è partito niente finché
il Pi non era fermo. Al posto della prova:

- i 70 test nell'immagine, senza rete;
- sonde dal container, sulla rete dell'host, in sola lettura e senza
  scrivere nulla, tutte riuscite il 2/12 alle 12:27:
  - la colonnina letta via HTTP;
  - una connessione a Mosquitto senza pubblicare niente;
  - Telegram `getMe` (mai `getUpdates`, che avrebbe disturbato il bot del
    Pi);
  - il datalogger RESOL;
  - il multicast del sensore OWL su 192.168.1.36 (pacchetti `solar` ed
    `electricity`);
- la porta 5000 raggiunta dal Pi, sia in rete di casa sia via Tailscale.

**Rimandato:** salvare la sessione di ricarica in corso, così che un riavvio
non la spezzi (6). Non è entrato nel passaggio: con due cambi insieme, un
problema dopo il passaggio non si saprebbe a chi attribuirlo.

## 3. Il passaggio

Il 2/12/2026 alle **12:43**, con il via libera del boss, anche se l'auto stava
caricando (a 10,7 kW, al 99%):

1. **12:43:05**, sul Pi: `sudo systemctl disable --now solar_web emporia
   riscaldamento`. Fermati con SIGTERM, cioè con i file di stato salvati;
   tutti e tre `inactive` e `disabled`, così un riavvio del Pi non fa
   ripartire un secondo regolatore.
2. **12:43:08**, dal server: `rsync` dei soli file di stato (l'elenco è al
   punto 4), 23 file, 1,7 MB. Il `.env` era già sul server, con
   `MQTT_HOST=127.0.0.1` e `OWL_INTERFACCIA=192.168.1.36`.
3. **12:43:09**: `docker compose up -d`. Alle 12:43:10 il regolatore ascoltava
   su 192.168.1.36:22600 e aveva **adottato la carica in corso** senza
   interromperla (setpoint 10692 W). La colonnina è rimasta senza
   regolazione per 5 secondi.

Verifiche, tutte riuscite:

- pagine `/`, `/riscaldamento`, `/circuiti`, `/statistiche` e le API: 200
  da 192.168.1.36;
- sensore e colonnina online, lettura ogni 5 s;
- MQTT: `solare/pi`, `solare/emporia` e `solare/riscaldamento` tutti
  `online`; l'archivio del server (`pi/2026-12.jsonl`) riceve dal server
  dalle 12:43:22;
- Emporia collegato al cloud; il riscaldamento legge il DL2;
- nessun conflitto Telegram (il bot del Pi era fermo);
- CasaOS legge il compose senza errori;
- Home Assistant, dopo il riavvio delle 12:44 per la card e i collegamenti:
  Colonnina, Emporia e Riscaldamento solare con valori freschi;
- stessi numeri del Pi negli ultimi minuti prima del passaggio (produzione
  ~9,5 kW, auto a 10692 W, la stessa "casa" negativa).

L'unico effetto della carica in corso: la sessione si è spezzata alle 12:43,
come a ogni riavvio (6).

## 4. Tornare indietro

Il Pi ha ancora tutto: il codice della versione che ci girava (tag git
`pi-2026-12-02`), i venv, il suo `.env` (con `MQTT_HOST` verso il server e
senza `OWL_INTERFACCIA`, quindi ascolta su 192.168.1.23) e la copia dei file
di stato fino al passaggio.

```sh
# 1. sul server: fermare i tre container
cd /home/tressilloide/solar/regolatore-potenza-carica/server
docker compose stop

# 2. dal server: i file di stato aggiornati tornano sul Pi (non il .env)
cd /home/tressilloide/solar/regolatore-potenza-carica
rsync -a -r --files-from=- ./ pi:/home/tressilloide/solar/regolatore-potenza-carica/ <<'FILE'
config_utente.json
sessioni.json
storico.jsonl
storico_giornaliero.json
stato_energia.json
pianificazione.json
statistiche_giorni.jsonl
previsioni.jsonl
emporia.json
emporia_token.json
emporia_giorno.json
emporia_storia
riscaldamento.json
riscaldamento_storia
backup_dati
FILE

# 3. sul Pi: riaccendere i servizi
ssh pi 'sudo systemctl enable --now solar_web emporia riscaldamento'
```

Poi in Home Assistant, vista Riscaldamento, rimettere `192.168.1.23` nel
collegamento del titolo dello schema. La card no: con `:5000/riscaldamento`
punta sempre al computer di Home Assistant, quindi il suo collegamento
resterebbe sbagliato finché la pagina non torna sul server. Nel clone di
sviluppo, `git push pi` e il remote `pi` funzionano come prima.

## 5. Il server come unico computer

Prima le catene erano due: se il server era spento, il Pi regolava lo
stesso. Ora regolazione e dati stanno sullo stesso server. Se si ferma (un
riavvio per gli aggiornamenti, un blocco, la corrente con l'UPS non
collegato via USB), la colonnina resta all'ultima potenza impostata, **senza
protezione del contatore**, finché il regolatore non riparte. Docker lo fa
ripartire da solo all'avvio del server.

**Proposta ancora aperta: il Pi come sentinella.** Un programmino di poche
righe sul Pi:

- ogni minuto guarda se il regolatore sul server risponde;
- se tace da 5 minuti e l'auto sta caricando, porta la colonnina al minimo
  e avvisa su Telegram (solo invio).

Prima va provato cosa fa la colonnina da sola senza comandi, con l'auto
collegata.

## 6. Ancora da fare

- ~~**Sessione persistente**~~: fatta il 2/12/2026 (commit 5ed396a). La
  sessione aperta sta in `sessione_aperta.json` e si riprende all'avvio
  (README, 4.9).
- **Sentinella** (5): non sul Pi, che il 2/12/2026 il boss ha deciso di
  staccare del tutto.
- **Monitoraggio:** i tre container sono già controllati come gli altri
  (avviso se fermi o riavviati). Per avere anche l'avviso "il container non
  esiste" vanno aggiunti a `EXPECTED_CONTAINERS` in
  `/etc/homelab/homelab.env`, che è di root.
- **Il Pi:** verrà staccato del tutto (deciso il 2/12/2026). Prima va
  controllato che l'Immich 2.7.2 che ci gira, e che non c'entra con questo
  progetto, non abbia niente che non sta anche altrove. Una volta staccato,
  il ritorno indietro (4) non è più possibile: allora vanno aggiornati questo
  file, il README (6) e SERVER.md.
- **Segnalibri e icona sul telefono:** dal vecchio `192.168.1.23:5000` al
  nuovo indirizzo.
