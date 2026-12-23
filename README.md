# Regolatore di potenza della ricarica

Carica l'auto elettrica con il sole di casa. Un servizio sul server di casa
legge ogni pochi secondi quanto produce l'impianto fotovoltaico e quanto
consuma la casa, e regola di conseguenza la potenza della colonnina EVR. Si può concedere all'auto
una quota di rete (per esempio per caricare di notte), senza mai far saltare il
contatore. Si controlla da una pagina web e da Telegram, e i dati finiscono in
Home Assistant e in un archivio al minuto sul server di casa.

Stato al 2 dicembre 2026: dalle 12:43 del 2 dicembre tutto gira **sul server
di casa** (192.168.1.36), in Docker, come app **Casa solare** di CasaOS
(sezione 6); prima girava su un Raspberry Pi (192.168.1.23), che resta acceso,
fermo, per tornare indietro ([MIGRAZIONE.md](MIGRAZIONE.md)). Gira il branch
`main`, con l'algoritmo **classico** attivo e la modalità di carica **Sole +
rete**. Dal 28 novembre
2026 la pagina mostra in alto la ricarica in corso, ha una vista sintetica e
una pagina con i 16 circuiti di casa misurati dai sensori Emporia (4.16), con
il grafico di ogni circuito (dal 12 dicembre 2026 da un'ora a tutto lo
storico, dal settembre 2022, come quelli del riscaldamento). Dal 2 dicembre 2026 c'è anche la pagina del
riscaldamento solare, la cisterna in garage con la sua centralina RESOL
(4.17). Dal 14 dicembre 2026 quella pagina ha anche il bilancio della
cisterna (quanto calore c'è, quanto ne entra e ne esce, per quanti giorni
basta), e se il fotovoltaico non produce nelle ore centrali arriva un avviso
su Telegram (4.11).

---

## 1. L'impianto in breve

```mermaid
flowchart LR
    OWL["Sensore OWL Intuition-PV<br/>192.168.1.158"]

    EVR["Colonnina EVR<br/>192.168.1.22"]
    DL2["Datalogger RESOL DL2<br/>192.168.1.30"]

    subgraph SRV["Server di casa 192.168.1.36"]
        subgraph APP["App CasaOS «Casa solare» (Docker)"]
            REG["Regolatore<br/>classico o PID"]
            PROT["Protezione<br/>del contatore"]
            WEB["Pagina web :5000"]
            BOT["Bot Telegram"]
            PONTE["ponte_mqtt"]
            EMP["emporia"]
            RISC["riscaldamento"]
        end
        OWLD["owl-fotovoltaico"]
        MOSQ["Mosquitto (MQTT)"]
        HA["Home Assistant"]
        ARCH["solare-archivio"]
        FILES[("/DATA/Documents/solare")]
    end

    OWL -- "multicast 224.192.32.19:22600" --> REG
    OWL -- "multicast" --> OWLD
    OWL -- "multicast" --> EVR
    REG -- "comandi HTTP btn=..." --> EVR
    EVR -- "index.json ogni 5 s" --> REG
    PROT --> EVR
    PONTE -- "MQTT solare/pi/*" --> MOSQ
    OWLD -- "MQTT" --> MOSQ
    OWLD --> FILES
    MOSQ --> HA
    MOSQ --> ARCH
    ARCH --> FILES
    BOT <--> TG[("Telegram")]
    EMP -- "HTTPS" --> CLOUD[("Cloud Emporia")]
    RISC -- "HTTP" --> DL2
    EMP -- "MQTT" --> MOSQ
    RISC -- "MQTT" --> MOSQ
```

| Componente | Indirizzo | Cosa fa |
|---|---|---|
| Sensore OWL Intuition-PV | 192.168.1.158 | Misura con pinze amperometriche consumo e produzione, fase per fase, e li trasmette in multicast sulla rete di casa |
| Colonnina EVR 3 W | 192.168.1.22 | Carica l'auto alla potenza che le diciamo. Si comanda via HTTP (`index.json`) |
| Server di casa ("serverbello") | 192.168.1.36 | L'app di CasaOS **Casa solare**, tre container (sezione 6): il regolatore (protezione del contatore, pagina web su :5000, bot Telegram, invio dati via MQTT), emporia e riscaldamento. E poi Mosquitto e Home Assistant in Docker, il demone `owl-fotovoltaico`, il servizio `solare-archivio` e l'archivio dei dati |
| Raspberry Pi | 192.168.1.23 | Fino al 2/12/2026 faceva girare il regolatore. Ora i suoi servizi sono fermi e disabilitati; codice e ambienti restano lì per tornare indietro ([MIGRAZIONE.md](MIGRAZIONE.md)) |
| Telegram | | Comandi e notifiche (bot privato, risponde solo alla chat configurata) |
| Datalogger RESOL DL2 | 192.168.1.30 | Legge la centralina del riscaldamento solare (la cisterna in garage). Lo interroga il servizio riscaldamento, a parte, solo per mostrarne i dati (4.17) |

Due catene separate, sullo stesso server:

- **Regolazione** (regolatore e colonnina): non dipende da Mosquitto né da
  Home Assistant. Se si fermano loro, l'auto carica lo stesso.
- **Dati in Home Assistant:** produzione, consumi e rete li ascolta
  `owl-fotovoltaico` direttamente dal sensore OWL. Se il regolatore è fermo,
  la dashboard Energia funziona lo stesso; mancano solo i dati della ricarica.

Ma il computer ora è uno solo: se il **server** si ferma (un riavvio, un
guasto), la colonnina resta all'ultima potenza impostata, **senza protezione
del contatore**, finché il regolatore non riparte. Docker lo fa ripartire da
solo all'avvio del server. Un Raspberry "sentinella" che in quel caso porti
la colonnina al minimo è una proposta aperta (MIGRAZIONE.md).

---

## 2. Le misure: il sensore OWL

Il sensore manda due tipi di pacchetti XML in multicast (`224.192.32.19:22600`):

| Pacchetto | Ogni quanto | Contenuto |
|---|---|---|
| `solar` | 6 s di giorno, circa 1 al minuto di notte | Produzione istantanea (`generating`), `exporting`, contatori del giorno (prodotto, esportato) |
| `electricity` | 60 s, 1 s dopo un `solar` | Sei canali, ciascuno istantaneo e contatore del giorno: 0-2 consumo L1-L3, 3-5 produzione L1-L3 |

Conseguenze per la regolazione:

- **Lo scambio netto con la rete si conosce davvero solo ogni 60 s**, dal
  pacchetto `electricity`. Un carico che si accende in casa si vede al
  massimo un minuto dopo.
- `exporting` non è lo scambio netto. È la somma delle sole fasi che
  esportano, media dei 6 s precedenti. Il contatore di casa invece fa la
  somma algebrica delle tre fasi. Il PID lo usa solo per correggere la sua
  stima.
- Il consumo misurato comprende l'auto. La "casa" il regolatore la ricava
  togliendo la potenza della colonnina.
- Il sensore azzera i contatori del giorno a mezzanotte **UTC**, cioè alle
  01:00 italiane. Ogni tanto si riavvia: manda produzione 0 e un timestamp
  strano, e il pacchetto viene scartato.
- Anche la colonnina ascolta il sensore: se il sensore sparisce, va in
  modalità `Alone`.

---

## 3. La colonnina EVR

Si legge e si comanda con richieste HTTP a `http://192.168.1.22/index.json`.
Il dettaglio completo è in [API_CENTRALINA.md](API_CENTRALINA.md).

| Comando | Effetto |
|---|---|
| `?btn=P<watt>` | Imposta la potenza (setpoint). Ha effetto solo in modalità `Man` (`alg=2`) |
| `?btn=i` / `?btn=o` | Accende / spegne la ricarica |
| `?btn=L<kWh>` | Limite di energia da caricare. `L0` lo disattiva |

Campi letti ogni 5 s: `pcar` (potenza dell'auto, in pratica l'eco del
setpoint), `status`/`desc` (auto collegata, in carica, ferma), `tfase`
(monofase o trifase), `pwmin`/`pwmax`, `limit`, `energy` (Wh della sessione:
il segno dice solo se è misurata o stimata), `tplug` (temperatura della
presa), `alg`.

Comportamenti scoperti sul campo:

- **Limiti di potenza:** monofase 1380-7360 W, con la wallbox su L1; trifase
  4140-22000 W.
- **Assorbimento:** l'auto assorbe circa il 90% del setpoint. Quella di casa
  arriva al massimo a ~11 kW anche con 22 kW concessi (limite del suo
  caricatore di bordo).
- **Riaccensione:** quando torna alimentata, la colonnina **riparte da sola**
  alla potenza minima. Il regolatore se ne accorge e "adotta" la carica.
- **Pause e cambi di fase da sola:** può mettere in pausa l'auto ("Potenza
  disponibile insufficiente") e può passare da sola da trifase a monofase.
- **Limite kWh:** non è ancora verificato se conta dall'inizio della sessione
  della colonnina (`energy`, che può comprendere cariche precedenti) o dal
  momento in cui lo si imposta.

---

## 4. Il regolatore

File principali:

| File | Cosa contiene |
|---|---|
| `solar_webinterface.py` | Il servizio: lettura del sensore, colonnina, API della pagina web, bot Telegram, storico, sessioni |
| `web/` | Le pagine web: il pannello (`index.html`, `app.css`, `app.js`, la scena 3D `scena3d.js`), le statistiche (`statistiche.html`, `.css`, `.js`), i circuiti (`circuiti.html`, `.css`, `.js`) e le librerie in `web/vendor/` (4.10, 4.14, 4.16) |
| `previsione.py` | Previsione del sole dalle statistiche e dal meteo di Home Assistant (4.15). Senza dipendenze esterne |
| `sorveglianza_pressione.py` | La pressione del riscaldamento sotto la soglia (4.11). Senza dipendenze esterne |
| `sorveglianza_fv.py` | Il fotovoltaico non produce quando dovrebbe: inverter fermo o neve (4.11). Senza dipendenze esterne |
| `cisterna.py` | Il bilancio della cisterna: calore dentro, entrato, uscito, per quanti giorni basta (4.17). Lo usano `riscaldamento.py` e il regolatore. Senza dipendenze esterne |
| `homeassistant/riscaldamento/riscaldamento-schema-card.js` | Card di Home Assistant con lo schema del riscaldamento solare, come nella pagina (4.17) |
| `homeassistant/previsione_meteo.yaml` | Pacchetto per Home Assistant che manda al regolatore le nuvole previste (4.15) |
| `statistiche.py` | Statistiche di lungo periodo: dai campioni al minuto ai numeri della pagina Statistiche (4.14). Senza dipendenze esterne |
| `regolatore_classico.py` | L'algoritmo classico. Senza dipendenze esterne, lo usa anche il simulatore |
| `regolatore_pid.py` | L'algoritmo PID e lo stimatore dello scambio ogni 6 s. Senza dipendenze esterne, lo usa anche il simulatore |
| `protezione_contatore.py` | Prelievo concesso e protezione del contatore. Senza dipendenze esterne |
| `pianificatore.py` | Modalità di carica e obiettivo kWh: decide la quota di rete per l'auto (4.4). Senza dipendenze esterne |
| `test_regolatore.py` | Test automatici (sezione 6) |
| `ponte_mqtt.py` | Invio dei dati al server (Home Assistant e archivio) |
| `emporia.py` | Consumi dei circuiti di casa dal cloud Emporia: un servizio a parte, col suo ambiente Python (4.16) |
| `riscaldamento.py` | La cisterna solare dalla centralina RESOL: un servizio a parte, col suo ambiente Python (4.17) |
| `server/` | Come gira sul server: `Dockerfile` (Python 3.13 e le librerie, `requirements*.txt`) e `docker-compose.yml` (i tre container, l'app di CasaOS). Sezione 6 |
| `solar_web.service`, `emporia.service`, `riscaldamento.service` | Le unit di systemd del Raspberry, tenute per tornare indietro |
| `MIGRAZIONE.md` | Lo spostamento dal Raspberry al server (2/12/2026) e come tornare indietro |
| `simulatore_regolatore.py` | Prova gli algoritmi sul PC con i dati veri (sezione 7) |
| `API_CENTRALINA.md` | Come funziona la colonnina, ricavato dal suo firmware |
| `comandi.txt` | Comandi utili (scritti per il Pi) |
| `solaar_eric.py` | La prima versione dello script, tenuta come riferimento |

### 4.1 Come è organizzato il servizio

Un solo processo Python (`solar_webinterface.py` nel container
`solare-regolatore`, che Docker fa ripartire se si ferma) con più thread:

- **Ciclo principale:** riceve i pacchetti del sensore e a ogni pacchetto
  chiama `run_logic`, che decide la potenza.
- **Thread periodico**, ogni 5 s:
  - legge la colonnina: potenza, fase, limite kWh, inizio e fine delle
    sessioni, temperatura della presa;
  - adotta una carica partita senza di noi;
  - ogni 60 s salva storico e contatori su disco;
  - ogni 60 s controlla che il sensore sia vivo (allarme dopo 5 minuti senza
    pacchetti);
  - alle 23 manda il riepilogo della giornata su Telegram.
- **Pagina web** (Flask, porta 5000).
- **Bot Telegram** (polling), più un thread che spedisce le notifiche in coda
  ed evita i doppioni.
- **Ponte MQTT** (thread di paho-mqtt).

Fermato (SIGTERM, con `docker compose stop` o `restart`), il servizio salva
tutto e **non spegne la ricarica**. All'avvio, se l'auto sta già caricando, adotta la carica invece di
interromperla.

### 4.2 Un passo di regolazione (`run_logic`)

A ogni pacchetto, in quest'ordine:

1. Il PID osserva sempre, anche quando comanda il classico. Così, se si cambia
   algoritmo, è già pronto.
2. **Protezione del contatore** (4.7). Se interviene, il pacchetto finisce qui.
3. Se è attivo l'override manuale (`/spegni` da Telegram), non si fa nulla.
4. L'algoritmo scelto decide: il **classico** a ogni pacchetto, il **PID**
   solo sui pacchetti `solar`. Entrambi chiedono al pianificatore (4.4)
   quanta rete può prendere l'auto.

### 4.3 Quanto può prendere l'auto: prelevabile e limite del contatore

- La **quota dell'auto** è quanto l'auto può prendere dalla rete, **in
  aggiunta** a quello che preleva già la casa. La decide il pianificatore
  (4.4): nella modalità Sole + rete è `POTENZA_PRELEVABILE`.
- Il prelievo totale (casa + auto - sole) non supera mai
  `LIMITE_CONTATORE - MARGINE_CONTATORE` (6600 - 300 = 6300 W).

```
prelievo totale concesso = min( quota auto + max(0, casa - sole),  6600 - 300 )
```

Esempio di notte, con prelevabile 3000 W:

| Casa | Auto | Prelievo dalla rete |
|---|---|---|
| 0,5 kW | 3 kW | 3,5 kW |
| 3 kW | 3 kW | 6 kW |
| 4,5 kW | 1,8 kW | 6,3 kW (l'auto cede) |
| 5,5 kW | spenta (1,38 kW di minimo non ci stanno) | 5,5 kW |

Con prelevabile 0 l'auto carica solo con il sole in più rispetto alla casa.
In trifase il minimo della colonnina è 4140 W: di notte con un prelevabile
più basso l'auto non parte.

Fino al 3/11/2026 il prelevabile era il totale, casa compresa. Il campo
`prelevabile_w` nell'archivio cambia significato da quella data.

### 4.4 Modalità di carica e obiettivo

`pianificatore.py` decide la **quota dell'auto** (4.3). Il limite del
contatore e la sua protezione (4.7) valgono in ogni caso.

| Modalità | Quota di rete per l'auto |
|---|---|
| **Solo sole** (`sole`) | 0: solo il sole in più rispetto alla casa |
| **Sole + rete** (`misto`) | `POTENZA_PRELEVABILE` (il comportamento di prima) |
| **Preset** (`preset`) | Il prelevabile del preset scelto, e il suo limite di energia sulla colonnina |

- **Preset:** coppie "tanti kW dalla rete, fermati a tanti kWh" (0 kWh =
  senza limite), fino a 8, con un nome. Di serie: *Veloce* (6,6 kW, senza
  limite), *Notte* (4 kW, 20 kWh), *Rabbocco* (3 kW, 10 kWh). Si scelgono e
  si modificano dalla pagina (terzo pulsante della scheda Carica), si
  scelgono anche da Telegram (`/preset`) e da Home Assistant. Scegliendone
  uno il limite va subito alla colonnina; se è spenta resta in attesa e
  parte appena torna. Il prelevabile della modalità Sole + rete non viene
  toccato. Dall'11/11/2026 i preset hanno preso il posto della modalità
  Veloce: `veloce` è ancora accettato come comando e sceglie il preset con
  quel nome.

- **Obiettivo:** "N kWh in auto entro le HH:MM". Si carica col sole
  finché basta. Quando la potenza media necessaria per finire in tempo
  (kWh mancanti / ore rimaste / 0,9) arriva al minimo della colonnina, si
  integra con la rete quanto serve. Da lì l'integrazione resta agganciata,
  con 400 W sopra il minimo, fino all'obiettivo: senza, caricando al minimo
  la potenza necessaria scenderebbe sotto il minimo e l'auto si
  spegnerebbe a ogni giro.
  - L'energia contata è quella del contatore della centralina, la stessa
    del limite kWh e delle sessioni.
  - Raggiunto l'obiettivo, o passata la scadenza, arriva un messaggio su
    Telegram e si torna alla modalità scelta.
  - Si annulla da solo se l'auto viene scollegata.
  - Esempio, trifase (minimo 4140 W), 10 kWh entro le 7:00 impostati alle
    23: fino alle 4:20 circa si aspetta, poi si carica a ~4,5 kW.

- **Sole previsto:** con una previsione (4.15) dai kWh mancanti si toglie
  prima il sole atteso entro la scadenza, contato al 70%: se domani c'è
  sole, stanotte non si compra dalla rete. Si smette di aspettare quando la
  potenza media che servirebbe senza sole supera il 60% di quanto la rete
  può dare all'auto (contatore meno 1 kW di casa): la rete da sola deve
  poter sempre finire in tempo.
- **Programma settimanale:** regole "nei giorni tali, N kWh entro le
  HH:MM" (fino a 10, dalla pagina; `/programma` su Telegram le mostra).
  Senza un obiettivo attivo, la prossima scadenza diventa l'obiettivo da 24
  ore prima. "Salta questa volta" annulla solo quel giorno. Se l'auto viene
  staccata l'obiettivo del programma riparte da zero (anche se era già
  raggiunto: i kWh se ne sono andati con l'auto), mentre uno messo a mano
  si annulla come prima. Se alla scadenza l'auto non ha mai caricato non
  arriva nessun avviso.

Si comanda dalla pagina web (scheda Carica), da Telegram (`/modalita`,
`/preset`, `/obiettivo`) e da Home Assistant (5.1). Obiettivo e programma
sono salvati in `pianificazione.json`, i preset in `config_utente.json`. Il
boost (Veloce a tempo), aggiunto la mattina del 10/11/2026, è stato tolto
lo stesso giorno.

### 4.5 Algoritmo classico

`regolatore_classico.py` (la logica storica di `run_logic`):

- **Bilancio:** potenza disponibile = sole + prelievo concesso; consumo = il
  consumo totale dell'ultimo pacchetto `electricity`.
- **Accensione:** se l'auto è spenta, la accende al minimo quando
  l'eccedenza supera il minimo della colonnina.
- **Discesa:** se si consuma più del disponibile, scende di quanto serve.
- **Salita:** se avanza potenza, sale lasciando 100 W di margine. Non sale se
  l'auto sta già assorbendo almeno 1,5 kW meno del setpoint (è al suo
  massimo).
- **Spegnimento:** se non basta nemmeno il minimo, la tiene al minimo per
  60 s (`TIMER_SPEGNIMENTO`), poi la spegne se si importano ancora più di
  200 W. Dopo uno spegnimento aspetta 60 s prima di riaccendere.
- **Filtri sui comandi:** non invia variazioni sotto `POTENZA_PROTEZIONE`
  (300 W), al massimo un comando ogni 5 s, e smorza le variazioni.
- **Regolazione calma** (`REGOLAZIONE_CALMA`, accesa di serie dal 15/11/2026; dalle
  impostazioni della pagina, `/calma` su Telegram o l'interruttore in Home
  Assistant): limita i cambi di potenza. Con il sole che va e viene il
  classico corregge a ogni pacchetto (l'11/11/2026: sette cambi in 100 s,
  su e giù di 400 W), perché la potenza misurata dell'auto segue il comando
  con qualche secondo di ritardo. In calma un cambio parte solo se vale
  almeno `CALMA_SOGLIA_W` (500 W) e se dall'ultimo sono passati
  `CALMA_INTERVALLO_S` (30 s); i cali grossi (due volte la soglia) passano
  subito, e la protezione del contatore non ne è toccata. Sul simulatore, 9
  giorni: comandi da 9788 a 4567, sole in auto da 448,9 a 444,6 kWh (-1%),
  prelievo in più invariato. Dal vero, il 14/11/2026 senza calma: 836 cambi
  di potenza in una giornata di sole, 404 dei quali erano un'inversione
  entro 30 s dal cambio precedente. Ritardare anche l'accensione (15 o 30 s
  di eccedenza prima di accendere) dimezza le accensioni ma costa un altro
  1,6-1,9% di sole: provato e scartato.

Limite noto: fra un pacchetto `electricity` e l'altro il classico lavora su un
consumo vecchio fino a 60 s. Durante i 60 s al minimo resta al minimo anche se
il sole torna.

### 4.6 Algoritmo PID (sperimentale)

`regolatore_pid.py`. Decide a ogni pacchetto `solar` (6 s):

- **Stima dello scambio:** stima lo scambio con la rete fase per fase, con la
  casa dell'ultimo `electricity`, il sole fresco e la correzione da
  `exporting`.
- **Taratura:** `PID_KP` 0,1, `PID_KI` 0,15, `PID_MARGINE` 300 W di riserva.
- **Salita e discesa:** sale al massimo di 1 kW ogni 6 s, ma scende subito.
  Non concede più di 1 kW sopra quanto l'auto assorbe davvero.
- **Spegnimento:** decide sulla media della finestra di 60 s.

Nel simulatore sfrutta un po' meglio il sole variabile e accende la colonnina
quasi la metà delle volte. Sul campo, a sole stabile, i due algoritmi sono
risultati pari. Si cambia da Telegram con `/algoritmo pid` o
`/algoritmo classico`, senza riavviare.

### 4.7 Protezione del contatore

`protezione_contatore.py`. Il contatore ha 6 kW di contratto e
`LIMITE_CONTATORE` = 6600 W (+10%). A ogni pacchetto si stima il prelievo:

- al pacchetto `electricity` è quello misurato;
- in mezzo si usano la casa misurata, il sole fresco e i comandi inviati nel
  frattempo.

Se supera 6600 W:

- l'auto viene ridotta **subito**, senza filtri né timer, fino a 6300 W di
  prelievo totale;
- se anche al minimo si supererebbe 6600 W, viene **spenta**;
- fino al pacchetto `electricity` successivo nessun algoritmo può rialzarla;
- arriva una notifica ⚡ su Telegram.

**Riserva per i carichi che attaccano e staccano** (dal 15/11/2026). Sotto
il tetto di 6300 W resta libero lo spazio fra la casa di adesso e il suo
picco degli ultimi dieci minuti: un forno o una piastra che staccano per un
minuto tornano. Da spenta, l'auto si riaccende solo se al minimo starebbe
sotto i 6600 W anche con la casa a quel picco. Dieci minuti dopo l'ultimo
picco la riserva finisce e l'auto risale.

Senza, il regolatore alzava l'auto a ogni campione con il carico staccato e
la protezione la riabbassava al minuto dopo, quando il prelievo era già
oltre. Il 15/11/2026, fra le 19:05 e le 20:10, con un carico da 2,6 kW
acceso un minuto sì e uno no: 45 interventi in un'ora, prelievo a 8-9 kW a
minuti alterni (fino a 9,3). Il 12/11 l'auto era stata spenta e riaccesa tre
volte in dieci minuti. Il prezzo: dopo un picco di casa l'auto carica più
piano per dieci minuti, ma solo quando si è vicini al limite del contatore.

Il limite che resta è il sensore: un carico acceso in casa si vede fino a
60 s dopo. Secondo i manuali dei contatori elettronici non è un problema. Il
contatore stacca in circa 2 minuti solo oltre il 27% in più (circa 8,4 kW);
fra 6,6 e 8,4 kW regge circa 3 ore. Nelle prove sulle sere vere l'auto non
aggiunge distacchi a quelli che la casa farebbe da sola.

### 4.8 Limite di energia (kWh)

- **Come si imposta:** dalla pagina web (cursore e pulsante "Attiva/Disattiva
  limite", oppure "Salva impostazioni") o con `/limite <kWh>`. Il regolatore manda
  `L<kWh>` e rilegge per verificare.
- **Lo stato mostrato:** è sempre quello **letto dalla colonnina**. Se la
  colonnina non risponde, il limite risulta "sconosciuto".
- **Se cambia senza il regolatore** (dal pannello della colonnina, o perché
  è stata spenta e riaccesa): il regolatore lo scrive nel log e lo adotta. Se un limite
  attivo sparisce, arriva un avviso su Telegram.
- **Riavvii:** un riavvio del servizio (anche un deploy) lascia il limite
  com'è. Lo disattivano solo "Re-inizializza wallbox" e `/reset`. Fino al
  10/11/2026 lo disattivava anche il riavvio.

### 4.9 Sessioni, contatori ed energia

- **Sessione di ricarica:** inizia quando la colonnina segnala potenza (`pcar`
  > 0) e finisce quando torna a 0, anche se è l'auto a fermarsi da sola.
  Se la colonnina smette di rispondere mentre carica (spenta dal quadro),
  dopo 10 minuti (`SESSIONE_OFFLINE_S`) la sessione si chiude all'ultima
  volta che la si è vista caricare.
- **kWh della sessione:** la somma degli incrementi del contatore `energy`
  della centralina, che regge sia le pause (il contatore non si azzera) sia
  il cavo staccato (si azzera). La quota dal sole la sessione la accumula per
  conto suo: fino al 10/11/2026 veniva dai contatori del giorno, e le
  sessioni a cavallo della mezzanotte uscivano con la quota vuota o
  negativa.
- **Dopo un riavvio** (dal 2/12/2026): la sessione aperta sta anche in
  `sessione_aperta.json`, salvata ogni minuto, quando si apre o si chiude e
  all'arresto del servizio. All'avvio si riprende se il servizio è stato
  fermo al massimo 10 minuti (`SESSIONE_OFFLINE_S`). Il contatore della
  centralina va avanti anche a servizio fermo: con la sua ultima lettura
  salvata, l'energia caricata nel frattempo entra nella sessione alla prima
  lettura dopo.
  - Fermo da più di 10 minuti: la sessione si chiude e si registra dov'era
    arrivata, invece di perdersi.
  - Auto staccata a servizio fermo (il contatore è ripartito): la sessione
    ripresa si chiude alla prima lettura, e se l'auto carica ne parte una
    nuova.
  - Si riprendono anche i pezzi già chiusi della ricarica, così "Ricarica
    finita" e la pagina contano tutta la ricarica. Una sessione già
    registrata non si registra due volte.
- **Contatori del giorno:** integrano le potenze di ogni minuto: sole,
  prelievo, immissione, auto, auto dal sole, minuti di carica. Si salvano in
  `stato_energia.json` e ripartono dopo un riavvio.
- **kWh in auto:** sono una **stima** basata sul setpoint, perché la colonnina
  non misura. L'auto assorbe circa il 10% in meno, quindi la stima è un po'
  abbondante.
- **Risparmio:** `PREZZO_ACQUISTO` meno `PREZZO_VENDITA` per i kWh caricati
  dal sole.

### 4.10 Pagina web

`http://192.168.1.36:5000` (via Tailscale `http://100.113.88.90:5000`; dalla
home di CasaOS, l'icona "Casa solare"). Dal 10/11/2026 la pagina sta nella cartella
`web/` (prima era una stringa dentro `solar_webinterface.py`) e non carica
nulla da internet: three.js r160 e Chart.js 4.4.1 sono in `web/vendor/`.

- **Ricarica**, in alto, sopra tutto (dal 28/11/2026):
  - Una ricarica è l'insieme dei pezzi di sessione separati da meno di
    mezz'ora (nuvole, protezione del contatore), con la stessa regola della
    notifica "Ricarica finita" su Telegram. Si vede "in corso", "in pausa"
    (auto collegata, ferma da meno di mezz'ora) oppure l'ultima finita, con
    giorno e orari.
  - I numeri: kWh in auto, potenza adesso (a ricarica finita la potenza
    media), durata e tempo effettivo di carica, quota dal sole con i kWh,
    costo dell'energia presa dalla rete (`PREZZO_ACQUISTO`). Sotto, una
    barra sole/rete.
  - Se c'è un obiettivo o un limite di energia sulla colonnina, una
    seconda barra dice quanto manca.
  - Accanto al titolo lo stato dell'auto adesso: in carica, collegata,
    colonnina spenta, nessuna auto.
- **Vista sintetica** (pulsante "Sintetica" in alto a destra): una colonna
  sola con la ricarica, i flussi in quattro riquadri (la scena 3D si ferma),
  le modalità di carica e i numeri di oggi. La scelta resta nel browser;
  ripremendo il pulsante si torna alla pagina completa.
- **Scena 3D**: la casa con i pannelli, la colonnina, l'auto e il
  palo della rete.
  - Le palline lungo i cavi sono i flussi veri: quante e quanto veloci
    dipende dai watt; sulla linea della rete il verso dice se si preleva o
    si immette.
  - Sole, luna, luci di casa e nuvole seguono l'ora e la produzione
    (nuvole più fitte quando si produce meno del previsto per quell'ora).
  - L'auto compare solo se è collegata; in carica la presa lampeggia.
  - Si ruota trascinando, doppio clic per tornare alla vista iniziale.
  - Sotto, una frase dice a parole cosa sta succedendo ("L'auto carica a
    5,2 kW, tutta dal sole. Stai immettendo 2,2 kW in rete.").
  - Il pulsante "Vista semplice" la sostituisce con quattro riquadri; lo
    stesso succede da solo se il browser non ha WebGL. I numeri sono
    etichette HTML sopra la scena, quindi ci sono sempre.
- **Carica:** modalità, prelevabile per l'auto (cursore da 0 al limite del
  contatore, con accanto il valore in watt da scrivere a mano), obiettivo
  con barra di avanzamento, limite di energia. Questi comandi valgono
  subito.
- **Oggi:** energia del giorno, quota della ricarica coperta dal sole,
  autoconsumo (quanto del sole è stato usato in casa) e autosufficienza
  (quanta parte dei consumi ha coperto il sole).
- **Andamento:** produzione contro consumi (casa + auto impilati), su 1 ora,
  6 ore, 24 ore o 7 giorni. **Ultimi 14 giorni:** kWh in auto dal sole e
  dalla rete, e kWh prodotti. Ogni grafico ha anche i dati in tabella.
- **Fasi:** consumo e produzione di L1, L2 e L3, sempre visibili sopra gli
  ultimi 14 giorni, con l'età della misura (arriva ogni 60 s).
- **Colonnina**, **sessioni**, **impostazioni** (soglia di protezione e
  prezzi: valgono solo dopo "Salva impostazioni") e il **registro del
  servizio**.
- Tema chiaro, scuro o automatico (pulsante in alto a destra). Si può
  aggiungere alla schermata Home del telefono.
- A pagina nascosta il browser smette di interrogare il regolatore.

| Indirizzo | Cosa fa |
|---|---|
| `GET /` e `GET /static/...` | La pagina e i suoi file (`web/`) |
| `GET /api/data` | Stato attuale e configurazione, ogni 2 s. Con `storia=0` senza l'ultima ora di storico, con `log_da=N` solo le righe di registro dopo la numero N. `ricarica`: la ricarica in corso, in pausa o finita da meno di mezz'ora, altrimenti `null`. `wb_pcar` vale 0 quando la colonnina non risponde da più di 2 minuti |
| `GET /api/storico?range=1h\|6h\|24h\|7g` | Storico per i grafici |
| `GET /api/giorni`, `GET /api/sessioni` | Storico giornaliero e sessioni. `/api/sessioni` ha anche `ultima_ricarica`, l'ultima ricarica intera ricavata dalle sessioni registrate |
| `GET /circuiti`, `GET /api/emporia` | La pagina dei circuiti di casa e i suoi dati, letti dal file di `emporia.py` (4.16) |
| `GET /api/emporia/storia?canale=&periodo=&fine=` | Il grafico di un canale (`generale`, `altro`, `circuiti` o `1`...`16`) per `1h`, `6h`, `oggi`, `7g`, `30g`, `mese`, `anno` (12 mesi), `anno_solare` o `tutto`, come `/riscaldamento`; `fine=AAAA-MM-GG` per sfogliare il passato (per mese e anno solare basta un giorno dentro). Punti `[inizio, W]` (anno, anno solare e tutto `[giorno, kWh]`) e statistiche, dallo storico e dalle ore di `emporia.py` (4.16) |
| `GET /riscaldamento`, `GET /api/riscaldamento` | La pagina della cisterna solare e i suoi dati, letti dal file di `riscaldamento.py` (4.17) |
| `GET /api/riscaldamento/bilancio` | Il bilancio della cisterna (`riscaldamento_storia/bilancio.json`, 4.17) più `adesso`: calore utile e giorni di autonomia dalle sonde di adesso |
| `GET /api/riscaldamento/storia?sensore=&periodo=&fine=` | Il grafico di una sonda (`t1`, `r1`, `f19`...), di tutta la `cisterna` o del `calore`, per `1h`, `6h`, `oggi`, `7g`, `30g`, `mese`, `anno` (12 mesi), `anno_solare` o `tutto`; `fine=AAAA-MM-GG` per sfogliare il passato: per ogni serie i punti `[t, valore]` e le statistiche, dallo storico di `riscaldamento.py` (4.17) |
| `POST /api/preset` | Salva l'elenco dei preset: `{"preset": [{"nome", "prelevabile", "limite_kwh"}, ...]}` |
| `POST /api/programma` | Salva il programma settimanale: `{"programma": [{"giorni": [0..6], "ora": "HH:MM", "kwh", "attivo"}, ...]}` (0 = lunedì) |
| `GET /api/previsione` | Sole previsto ora per ora, oggi e domani (4.15) |
| `GET /statistiche` | La pagina Statistiche (4.14) |
| `GET /api/statistiche?periodo=...` | Tutti i numeri della pagina Statistiche per un periodo: `7g`, `30g`, `90g`, `365g`, `mese` (dal primo del mese), `anno` (da gennaio), `tutto`, un mese `AAAA-MM`, un anno `AAAA`, oppure `da=AAAA-MM-GG&a=AAAA-MM-GG` |
| `GET /api/statistiche.csv?periodo=...` | La tabella dei giorni del periodo, per il foglio di calcolo |
| `POST /api/settings` | Salva le impostazioni (tutto o niente) |
| `POST /api/comando` | `{"nome": "modalita"\|"prelevabile"\|"obiettivo"\|"preset"\|"calma", "valore": ...}`, come i comandi Telegram |
| `POST /api/limite_toggle` | Attiva/disattiva il limite kWh |
| `POST /api/init_wallbox` | Re-inizializza la colonnina |
| `GET /api/wallbox_raw` | JSON grezzo della colonnina, per diagnosi |

Per cambiare la pagina basta modificare i file in `web/` e fare il deploy:
non serve riavviare il servizio (gli indirizzi dei file portano la data di
modifica, quindi il browser prende subito quelli nuovi).

### 4.11 Telegram

| Comando | Cosa fa |
|---|---|
| `/info` | Stato del sistema, della colonnina e del limite |
| `/energia`, `/storico [giorni]`, `/sessioni` | Energia di oggi, ultimi giorni, ultime sessioni |
| `/riscaldamento` (anche `/cisterna`) | La cisterna solare (4.17): temperatura media, pannelli e pompa solare, calore dal sole di oggi, mandata e ritorno della casa, e la tabella delle sonde della cisterna dall'alto in basso |
| `/pressione [bar]` | La pressione del riscaldamento (P17) adesso, e la soglia dell'avviso: con un numero la cambia, 0 lo spegne |
| `/emporia [oggi\|quadro]` (anche `/circuiti`) | I 16 circuiti di casa dai sensori Emporia (4.16): generale, somma dei circuiti, non misurati e la tabella con potenza adesso e kWh di oggi. Ordinati per potenza adesso, per kWh di oggi o nell'ordine del quadro |
| `/grafici [15m\|1h\|6h\|24h\|7g]` | Grafico dell'andamento |
| `/fase` | Rilegge subito monofase/trifase |
| `/accendi`, `/spegni` | Forza accensione/spegnimento. Dopo `/spegni` il regolatore non riaccende finché non arriva `/accendi` |
| `/reset` | Re-inizializza la colonnina |
| `/modalita [sole\|misto\|preset]` | Modalità di carica (4.4) |
| `/preset [nome\|numero]` | Elenco dei preset, o ne sceglie uno |
| `/programma` | Il programma settimanale degli obiettivi |
| `/previsione` | Sole previsto per il resto di oggi e per domani (4.15) |
| `/settimana` | La settimana da lunedì a oggi, contro i giorni prima |
| `/calma [on\|off]` | Regolazione calma: limita i cambi di potenza (4.5) |
| `/obiettivo <kWh> <HH:MM>`, `/obiettivo off` | Obiettivo di carica, per esempio `/obiettivo 15 7:30` |
| `/prelevabile <W>`, `/protezione <W>` | Prelevabile per l'auto (modalità Sole + rete), soglia di protezione |
| `/limite <kWh>` | Limite di energia |
| `/algoritmo [classico\|pid]`, `/pid ...` | Scelta e taratura dell'algoritmo |

**Pulsanti** (dal 2/12/2026), per non dover scrivere i comandi:

- Quando si attacca l'auto arriva "Auto collegata, come la carico?" con i
  pulsanti Solo sole, Sole + rete, uno per preset e Obiettivo: kWh e ora in
  due passi, più "Togli obiettivo" se ce n'è uno. Prende il posto della
  notifica "Wallbox: collegata"; non arriva per un'auto già collegata quando
  il servizio parte.
- Sotto `/info`: Accendi, Spegni, Aggiorna (riscrive lo stato) e Come
  caricare. Anche `/modalita`, `/preset` e `/obiettivo` scritti senza niente
  mostrano i pulsanti.
- La scelta attiva ha la spunta, e il messaggio si aggiorna dopo ogni tocco.
  I pulsanti passano da `esegui_comando`, come la pagina e Home Assistant, e
  valgono anche su un messaggio vecchio, per lo stato di adesso. Un preset si
  riconosce dal nome anche se intanto l'elenco è cambiato; se non c'è più,
  non si sceglie niente.
- Le scelte dell'obiettivo (kWh e orari) sono `OBIETTIVO_KWH` e
  `OBIETTIVO_ORE` in `solar_webinterface.py`.

Notifiche automatiche (dal 16/11/2026 poche: prima in una sera ne arrivavano
decine):

- **Ricarica finita:** una sola per ricarica, quando l'auto è ferma da
  mezz'ora, con kWh, durata e quota dal sole (le sessioni spezzate da nuvole
  o protezione si sommano; sotto 1 kWh niente).
- **Protezione del contatore:** solo se il prelievo supera il limite di oltre
  il 27% (lì il contatore stacca in un paio di minuti), al massimo una
  l'ora. Gli altri interventi si contano nel riepilogo delle 23.

- **Avvio e riepilogo:** avvio del sistema, riepilogo alle 23; la domenica
  alla stessa ora anche il rapporto della settimana (si spegne dalle
  impostazioni della pagina).
- **Auto e colonnina:** auto collegata (con i pulsanti per scegliere come
  caricarla) o scollegata, cambio fase, colonnina non raggiungibile o non in
  modalità `Man`.
- **Potenza:** potenza massima raggiunta, carica spenta per poco sole,
  intervento del limite del contatore ⚡.
- **Pianificazione:** obiettivo raggiunto 🎯 o non raggiunto
  entro la scadenza, obiettivo annullato perché l'auto è stata scollegata.
- **Allarmi:** sensore muto da 5 minuti, presa a 60 °C (attenzione) o 70 °C
  (allarme), limite kWh sparito dalla colonnina.
- **Fotovoltaico fermo** (dal 14/12/2026, `sorveglianza_fv.py`): nelle ore
  centrali il sensore segna meno di 50 W per un'ora di fila. Le ore centrali
  sono quelle in cui una giornata serena (la seconda ora migliore degli
  ultimi 14 giorni in cui il tetto ha prodotto) dà almeno metà dell'ora
  migliore e almeno 2 kWh: d'inverno più o meno dalle 9 alle 15. Un tetto da
  20 kW col cielo coperto dà comunque qualche centinaio di watt; zero vuol
  dire inverter fermo, in errore, o neve. Un avviso quando si ferma, uno al
  giorno finché resta fermo, uno quando riparte. Il campione è quello del
  pacchetto `electricity` (somma delle tre fasi di produzione); se il sensore
  tace per più di 5 minuti il conto ricomincia (per quello c'è "sensore
  muto"). Perché: il 22 e 23/8/2026 l'inverter è rimasto fermo tutto il
  giorno, e il 21, 24 e 26/8 non è partito fino alle 10:25, 13:05 e 14:00
  (tensione dei pannelli presente, niente corrente): circa 200 kWh persi
  senza che nessuno se ne accorgesse. Rigiocato sull'archivio dell'OWL
  (28/10-14/12/2026) sarebbe suonato una volta sola: il 12/11, zero dalle 8
  alle 9:05 (nebbia o la stessa partenza in ritardo).

- **Pressione del riscaldamento bassa** (dal 23/12/2026,
  `sorveglianza_pressione.py`): la sonda P17 sta sotto 0,9 bar per 10 minuti
  di fila. Poi un altro avviso 🚨 ogni volta che scende di altri 0,2 bar, un
  promemoria al giorno finché resta bassa, e uno quando rientra (0,01 bar
  sopra la soglia per mezz'ora). Se la pressione non si legge da 3 ore lo
  dice. Lo stato è in `pressione_avvisi.json`: un riavvio non ripete
  l'avviso. La soglia è `SOGLIA_PRESSIONE`, si cambia con `/pressione 0,85`
  (0 = spento). È vicina al valore normale (0,91-0,97 bar), quindi qualche
  avviso è per 0,88-0,89 bar: rigiocato sullo storico, da ottobre al
  23/12/2026 gli episodi sono una decina. La perdita vera si riconosce dal 🚨.
  Gli avvisi passano tutti da `avvisa_riscaldamento()` in
  `solar_webinterface.py`, e `/pressione prova` ne manda uno finto.
- **Lo stesso avviso su WhatsApp**, a un numero solo, con
  [CallMeBot](https://www.callmebot.com/blog/free-api-whatsapp-messages/)
  (gratis, uso personale, servizio di terzi: vede il numero e il testo). Il
  telefono che deve ricevere manda al bot "I allow callmebot to send me
  messages" e riceve una chiave; nel `.env` vanno `WHATSAPP_NUMERO=+39…` e
  `WHATSAPP_APIKEY=…`, poi si riavvia il regolatore. Senza, resta solo
  Telegram. Se CallMeBot non accetta l'avviso dopo tre tentativi lo si dice su
  Telegram. Al 23/12/2026 il bot era pieno, senza posti per nuovi numeri.

### 4.12 Configurazione

In cima a `solar_webinterface.py` c'è il dizionario `CONFIG`. Le voci
modificabili dall'utente vengono salvate in `config_utente.json` e ricaricate
all'avvio:

- `POTENZA_PRELEVABILE`, `POTENZA_PROTEZIONE`, `LIMITE_KWH`, `MODALITA`;
- `PRESET` (l'elenco), `PRESET_ATTIVO`;
- `REGOLAZIONE_CALMA`, `CALMA_SOGLIA_W`, `CALMA_INTERVALLO_S`,
  `RAPPORTO_SETTIMANALE`;
- `PREZZO_ACQUISTO`, `PREZZO_VENDITA`;
- `ALGORITMO`, `PID_KP`, `PID_KI`, `PID_KD`, `PID_MARGINE`.

Le altre restano nel codice. Le più importanti:

| Voce | Valore | Significato |
|---|---|---|
| `LIMITE_CONTATORE` / `MARGINE_CONTATORE` | 6600 / 300 W | Limite del contatore e margine di regolazione (0 = protezione spenta) |
| `TIMER_SPEGNIMENTO` | 60 s | Quanto si resta al minimo prima di spegnere |
| `COOLDOWN_ACCENSIONE` | 60 s | Attesa minima fra spegnimento e riaccensione |
| `INTERVALLO_SYNC_FASE` | 5 s | Ogni quanto si legge la colonnina |
| `SESSIONE_OFFLINE_S` | 600 s | Colonnina muta da tanto mentre caricava: la sessione si chiude |
| `TEMP_PRESA_ATTENZIONE` / `ALLARME` | 60 / 70 °C | Soglie della temperatura della presa |
| `ADOTTA_CARICA_IN_CORSO` | True | All'avvio non interrompe una carica in corso |
| `ORA_RIEPILOGO` | 23 | Ora del riepilogo su Telegram |

Il file `.env` (non versionato, permessi 600) contiene:

- `API_KEY` e `CHAT_ID` del bot Telegram;
- `MQTT_HOST`, `MQTT_PORT`, `MQTT_USER`, `MQTT_PASSWORD` per Mosquitto (sul
  server `MQTT_HOST=127.0.0.1`);
- `OWL_INTERFACCIA`: l'indirizzo del computer su cui ascoltare il multicast del
  sensore (sul server 192.168.1.36; senza, vale quello del Pi);
- le credenziali di Emporia (4.16) e del DL2 (4.17);
- facoltativi, `WHATSAPP_NUMERO` e `WHATSAPP_APIKEY` (4.11).

### 4.13 File sul server

Cartella `/home/tressilloide/solar/regolatore-potenza-carica` (lo stesso
percorso che aveva sul Pi), montata nei container:

| File | Contenuto |
|---|---|
| `config_utente.json` | Impostazioni salvate dall'utente |
| `storico.jsonl` | Un campione al minuto `[ts, consumo, produzione, auto, L1..L6]`, ultimi 7 giorni (le sei fasi dal 10/11/2026) |
| `statistiche_giorni.jsonl` | L'archivio delle statistiche: una riga per ogni giorno chiuso, per sempre (4.14) |
| `previsioni.jsonl` | La previsione fatta ogni sera per il giorno dopo (4.15) |
| `storico_giornaliero.json` | I vecchi totali di ogni giorno. Dall'11/11/2026 non lo legge più nessuno: "Ultimi 14 giorni" e `/storico` usano l'archivio delle statistiche |
| `sessioni.json` | Ultime 200 sessioni di ricarica |
| `sessione_aperta.json` | La sessione di ricarica aperta, l'ultima lettura del contatore della centralina e i pezzi della ricarica in corso, per riprenderli dopo un riavvio (4.9) |
| `pianificazione.json` | Obiettivo in corso |
| `stato_energia.json` | Contatori di oggi, per ripartire dopo un riavvio |
| `.env` | Credenziali e indirizzi (4.12), permessi 600 |
| `emporia.json` | Gli ultimi consumi dei circuiti, scritti da `emporia.py` ogni minuto (4.16) |
| `emporia_token.json` | I token di accesso a Emporia (permessi 600) |
| `emporia_giorno.json` | Il massimo dei kWh di oggi di ogni canale, perché non scendano mai (4.16) |
| `emporia_storia/` | Lo storico al minuto di ogni canale, un file al giorno, per sempre (dal 28/11/2026, completo dal 6/12); in `riassunti/` le ore di ogni canale dal cloud, un file al mese, dal 14/9/2022 (4.16) |
| `riscaldamento.json` | Le ultime misure della cisterna solare, scritte da `riscaldamento.py` ogni minuto (4.17) |
| `riscaldamento_storia/` | Lo storico delle sonde, un file al giorno, per sempre: al minuto dal 2/12/2026, ogni 5 minuti prima (copiato dal DL2, dal 10/7/2024); i riassunti dei giorni in `riassunti/`, e il bilancio della cisterna in `bilancio.json`, rifatto ogni 10 minuti (4.17) |

Gli ambienti Python non stanno nella cartella ma nell'immagine Docker
`solare-python:3.13`: `/opt/venv` (regolatore), `/opt/venv-emporia`,
`/opt/venv-riscaldamento`. Sul Pi restano `venv/`, `venv-emporia/` e
`venv-riscaldamento/`.

### 4.15 Previsione del sole

`previsione.py` stima quanto produrrà il tetto nelle prossime ore e quanto
ne resterà per l'auto (prima la casa). Serve all'obiettivo (4.4), e la
pagina la mostra nella scheda Oggi ("Sole previsto").

| Fonte | Come si calcola |
|---|---|
| **meteo** | La produzione di una giornata serena (la seconda ora migliore degli ultimi 14 giorni, dalle statistiche) per 0,9 (una giornata limpida vera fa circa il 90% delle ore migliori messe insieme) e per un fattore che scende con le nuvole: `1 - perdita × nuvole^2`. Fino al 22/12/2026 era `nuvole^3,4` senza lo 0,9, e in 41 giorni la previsione è stata in media di 6,8 kWh sopra il vero; sugli stessi giorni la formula nuova sbaglia in media di 6,7 kWh invece di 9,5. I due valori sono scelti proprio su quei giorni, di autunno e inverno: in primavera vanno ricontrollati. La perdita a cielo coperto parte da 0,85 (nei giorni coperti di novembre 2026 il tetto ha reso il 9-15% del sereno) e poi si impara: dai giorni già passati con almeno il 70% di nuvole previste si ricava quanta produzione hanno tolto davvero (mediana, fra 0,6 e 0,95, da due giorni in su) |
| **storico** | Senza meteo, o con meteo più vecchio di 9 ore: la media degli ultimi 5 giorni a quell'ora. Sui 47 giorni provati sbaglia in media del 31% sul totale del giorno ("uguale a ieri" sbaglia del 38%) |

In tutti e due i casi le ore che restano di oggi si correggono con quello
che il tetto ha reso finora rispetto al previsto (fra 0,35 e 1,6).

Il meteo arriva da Home Assistant, che ha già le previsioni orarie di
met.no (`weather.forecast_home`): il pacchetto
`homeassistant/previsione_meteo.yaml` le pubblica ogni ora su
`solare/previsione/meteo` (retained). Va copiato in `config/packages/` di
Home Assistant (installato l'11/11/2026 come `solare_previsione.yaml`); se
manca, la previsione resta quella dallo storico. Il regolatore non interroga nessun
servizio su internet.

La pagina mostra il sole previsto ora per ora nella scheda Oggi. Ogni sera
alle 20 la previsione per il giorno dopo viene messa da parte in
`previsioni.jsonl` (con le nuvole previste e la resa di una giornata serena,
che servono a imparare la perdita), e la pagina Statistiche (scheda "Il sole") la confronta
con quello che il tetto ha prodotto davvero: è il modo per sapere quanto
fidarsene.

### 4.14 Statistiche

`http://192.168.1.36:5000/statistiche` (dal pannello: l'icona con le tre
barre in alto, o "Tutte le statistiche" nella scheda degli ultimi 14 giorni).
Una pagina sola per tutto lo storico, con un filtro di periodo che vale per
ogni scheda: 7, 30, 90 giorni, il mese (dal primo), l'anno (da gennaio),
tutto, un mese preciso dal menu, oppure un giorno solo toccandolo nel
calendario. Con un mese, un anno o un giorno scelto, le frecce ‹ › vanno al
mese, all'anno o al giorno prima e dopo (solo quelli con dati).

Cosa mostra: i totali con il confronto sul periodo precedente; il diagramma
dei flussi (sole e rete verso casa, auto e immissione); l'energia nel tempo
per giorno, settimana o mese; la mappa ora per ora; la giornata e la
settimana tipo; il calendario; il sole (curva per mese, ore equivalenti,
CO₂); la casa (carico di fondo, fasi); la rete (tempo a ogni potenza di
prelievo, picchi oltre il contatore); le ricariche (quante, quanto, a che
ora, a che potenza, elenco); i conti in euro; i primati e le strisce.

**Da dove arrivano i numeri.** Tutto è ricavato dai campioni al minuto
(`statistiche.py`), non dai contatori del giorno:

- `aggrega()` trasforma i campioni di un giorno in un record: energia ora
  per ora (prodotta, consumata, in auto, prelevata, immessa, in auto dal
  sole), picchi, minuti passati a ogni potenza, energia per fase, tratti di
  carica. Circa 1 kB al giorno.
- Due minuti dopo mezzanotte (e all'avvio, se manca qualcosa) il servizio
  chiude il giorno prima in `statistiche_giorni.jsonl`. Il giorno in corso
  è ricalcolato dai campioni in memoria, al massimo una volta al minuto.
- `calcola()` fa tutti i conti del periodo richiesto; la pagina disegna
  soltanto. Chilometri, benzina e CO₂ dipendono da quattro ipotesi che si
  cambiano in fondo alla pagina e restano nel browser.

**L'energia in auto.** La potenza dichiarata dalla colonnina non basta
(`auto_reale()`): spenta dal quadro mentre carica resta ferma all'ultimo
valore per ore, e in trifase dichiara i 22 kW concessi quando l'auto ne
prende 11. Il totale misurato dal sensore fa da tetto: dove il dichiarato lo
supera, all'auto va il totale meno la casa; se quel che resta è sotto il
minimo della colonnina l'auto è ferma finché il valore non cambia. Sul
periodo 29/10–9/11 il risultato coincide col contatore della colonnina
(337 kWh contro 346, e la differenza è il contatore che conta 22 kW).
Dal 10/11/2026 anche i contatori del giorno non contano più l'auto quando
la colonnina non risponde da oltre due minuti.

**Ricostruire l'archivio.** I giorni dal 14/9/2026 sono stati ricostruiti
dall'archivio sul server (5.3). Per rifarlo, sul server:

```sh
A=/DATA/Documents/solare
TZ=Europe/Rome python3 statistiche.py importa /tmp/statistiche_giorni.jsonl \
  $A/pi/*.jsonl $A/pregresso-dal-pi-20261028/storico.jsonl
scp /tmp/statistiche_giorni.jsonl pi:solar/regolatore-potenza-carica/
```

`TZ` serve perché il server è in UTC e i giorni sono quelli di casa. Se due
file coprono lo stesso minuto vale il primo elencato. Il servizio rilegge
il file da solo, non serve riavviarlo.

### 4.16 Circuiti di casa (Emporia)

In casa c'è un **Emporia Vue 2** (dispositivo "Cristelli", 192.168.1.181)
con 16 sensori sulle linee del quadro (P2-Luci, PT-Prese, Frigo,
Lavastoviglie, PompaFV...) più quello sul generale. Si vede dall'app
Emporia Energy, e dal 28/11/2026 anche:

- nella pagina `/circuiti` (pulsante con la spina in alto nel
  pannello);
- su Telegram con `/emporia` (4.11);
- in Home Assistant, dispositivo **Emporia**, e nella dashboard Energia,
  dove i 16 circuiti sono "dispositivi" accanto all'auto (5.4).

- **Niente dati in rete locale.** A differenza del sensore OWL il Vue non
  trasmette nulla in casa: niente multicast, nessuna porta aperta, niente
  mDNS. Emporia stessa dice che nessun suo prodotto ha un accesso locale
  (marzo 2026). L'unica strada senza toccare il dispositivo è il cloud, con
  le credenziali dell'app; l'altra sarebbe riprogrammarlo con ESPHome, ma
  si perderebbe l'app.
- **Un servizio a parte.** `emporia.py` gira nel container `solare-emporia`,
  col suo ambiente Python (PyEmVue e paho-mqtt), priorità bassa e un tetto
  di 200 MB. Usa circa 65 MB.
  - Ogni minuto chiede al cloud la potenza media dell'ultimo minuto di ogni
    circuito, ogni 2 minuti i kWh di oggi.
  - Scrive tutto in `emporia.json` (scrittura atomica) e lo pubblica su
    MQTT.
  - Se il cloud non risponde riprova a 1, 2, 4... fino a 15 minuti, e scrive
    l'errore nel file lasciando gli ultimi numeri.
- **Lo storico al minuto.** `emporia.py` tiene anche i valori di ogni
  minuto in `emporia_storia/AAAA-MM-GG.jsonl`, **per sempre** (fino al
  12/12/2026 solo oggi e ieri: i file prima del 28/11 non ci sono più).
  - Una riga breve al minuto (circa 300 byte, ~70 MB l'anno) aggiunta in
    coda: non si riscrive mai un file intero.
  - Il dato "ultimo minuto" del cloud è quello finito due minuti prima (provato:
    alle 18:28 era quello delle 18:26). Per questo il giro è al secondo 15 di
    ogni minuto, lontano dal cambio di minuto.
  - Il cloud tiene i minuti **circa 7 giorni** (provato il 12/12/2026: 7
    giorni prima c'erano, 8 no), le ore per sempre.
  - **Recupero:** all'avvio, dopo ogni errore e ogni ora (un giro saltato)
    cerca i minuti che mancano dalla mezzanotte di 6 giorni prima, e li
    chiede al grafico del cloud a pezzi di 12 ore, dal più recente: 17
    richieste a pezzo (~8 s), perché il cloud dà al massimo 13 h 20 min di
    minuti per volta. Un minuto che il cloud non ha non si richiede più, se
    era già vecchio di un'ora. A ogni giro, dopo la lettura, il lavoro sullo
    storico ha al massimo 35 s: le letture non slittano. La prima volta, 7
    giorni in circa 2 minuti.
  - Nel recupero "non misurati" è il generale meno i circuiti che hanno il
    dato. Emporia lascia vuoti i circuiti fermi a 0 W per ore, che quindi
    contano zero. Nel grafico al minuto di quel circuito restano buchi, e la
    pagina dice quanti minuti mancano.
- **Le ore dal cloud**, per i grafici da 30 giorni in su (anche mese e anno), in
  `emporia_storia/riassunti/AAAA-MM.json`, uno al mese: per ogni giorno e
  canale i W medi di ogni ora (23 o 25 col cambio d'ora), e il riassunto del
  giorno (kWh, ore col dato, l'ora di più consumo). Sono le ore del cloud,
  complete e uguali all'app: la somma di un giorno è il totale del giorno
  di Emporia. "Circuiti" e "non misurati" si calcolano ora per ora come nei
  minuti.
  - Ogni ora, 10 minuti dopo che è finita, si richiedono le ore da due
    mezzanotti prima (17 richieste).
  - Poi la **copia**, un mese per volta (17 richieste, ~8 s) dal più recente
    all'indietro, nel tempo del giro: la prima volta ~52 mesi in circa un
    quarto d'ora. Un mese passato in cui il generale non ha niente è vuoto;
    dopo due mesi vuoti di fila la copia è finita (il Vue c'è dal
    **14/9/2022**). In `riassunti/copia.json` i mesi vuoti e il primo
    giorno. Riparte da dove era dopo un riavvio; dopo più di due giorni
    fermo ricopia il mese.
  - Il servizio fa un solo accesso a Emporia: niente thread, il lavoro è
    nel giro. Un errore si scrive nel log e si riprova dopo 15 minuti, senza
    toccare le letture.
- **Il regolatore non lo usa.** `solar_webinterface.py` legge soltanto i
  file: `emporia.json` per la pagina (`/api/emporia`) e per `/emporia` su
  Telegram, lo storico e le ore per i grafici (`/api/emporia/storia`). Se Emporia o il
  suo servizio si fermano, la ricarica non se ne accorge.
- **Verso Home Assistant** `emporia.py` pubblica con una connessione MQTT
  sua (client `emporia-pi`, stesso utente `solare_pi` del `.env`), separata
  da quella del regolatore: se Emporia si ferma, la Colonnina in HA resta
  disponibile.
  - `solare/emporia/online`: `online` / `offline` (Last Will, retained).
  - `solare/emporia/stato`: un JSON al minuto, `<canale>_w` e
    `<canale>_kwh`, con canale `generale`, `altro` (non misurati) e
    `c1`...`c16` (retained).
  - `homeassistant/device/emporia_vue/config`: MQTT Discovery del
    dispositivo "Emporia", 36 sensori. Gli `unique_id` usano il numero del
    canale: se si rinomina un circuito nell'app, in HA cambia solo il nome.
  - Senza dati nuovi per 5 minuti i sensori diventano "non disponibili".
- **I kWh di oggi non scendono mai** durante il giorno. È una precauzione:
  se il cloud rimandasse per un momento un valore più basso, Home Assistant
  leggerebbe il calo come l'azzeramento di mezzanotte e conterebbe poi la
  giornata due volte, per sempre nelle statistiche.
  Per ogni canale si tiene quindi il massimo del giorno (in
  `emporia_giorno.json`, che resta dopo un riavvio), e si riparte da zero
  solo quando cambia la data. Appena dopo mezzanotte si scartano i valori
  impossibili per le ore passate (oltre 30 kW di media): sarebbero quelli di
  ieri arrivati in ritardo. Gli ultimi due minuti di ogni giorno si perdono.
- **La pagina** mostra generale, somma dei circuiti, "non misurati" (il
  generale meno i 16 circuiti: le linee senza sensore)
  e i kWh di oggi; poi i circuiti, ordinati per consumo adesso, per
  consumo di oggi o nell'ordine del quadro. Si aggiorna ogni 20 s.
- **Grafico di un circuito.** Toccando un circuito, o i riquadri generale,
  circuiti e non misurati, si apre il grafico, con gli stessi periodi di
  `/riscaldamento`:
  - **1 ora** e **6 ore**: la potenza media di ogni minuto.
  - **Giorno**: da mezzanotte a mezzanotte, medie di 5 minuti. **7 giorni**:
    medie di mezz'ora. Un giorno in cui i minuti coprono meno di metà delle
    ore del cloud (prima dello storico al minuto, o dopo un'interruzione di
    più di 7 giorni) viene dalle ore, un punto all'ora, e la pagina lo dice.
  - **30 giorni** e **Mese** (del calendario, dal primo all'ultimo): la
    media di ogni ora. **12 mesi**, **Anno** (da gennaio a dicembre) e
    **Tutto** (dal 14/9/2022): i kWh di ogni giorno, a colonne. Nel mese e
    nell'anno in corso l'asse arriva in fondo e i dati si fermano a oggi.
  - Sopra il grafico: adesso, media, picco (sempre sui minuti) ed energia
    del periodo; sfogliando il passato, al posto di adesso il minimo. Per
    giorno e 7 giorni i kWh sono quelli di Emporia (le ore del cloud; oggi
    gli stessi dell'elenco). Nei periodi da 30 giorni in su: kWh del periodo,
    media al giorno, il giorno di più consumo e la potenza media.
  - Un circuito senza dato in un'ora in cui il generale ce l'ha conta zero
    nei grafici lunghi (era fermo). Altrimenti i buchi restano buchi, e la
    pagina dice quanti minuti o giorni mancano. Sotto c'è la tabella dei
    numeri.
  - **Sfogliare il passato:** in giorno, 7 giorni, 30 giorni e 12 mesi le
    frecce ‹ › portano indietro e avanti di un periodo, nel mese di mese in
    mese, nell'anno di anno in anno, fino al 14/9/2022; "Torna a oggi"
    riporta al presente. Le API:
    `/api/emporia/storia?canale=5&periodo=anno_solare&fine=2025-01-01`.
  - Il grafico si aggiorna ogni minuto (il passato no) e si chiude anche col
    tasto Indietro del telefono. Il periodo scelto viene ricordato.
- **Credenziali:** `EMPORIA_EMAIL` e `EMPORIA_PASSWORD` nel `.env` (4.12).

```sh
# sul server
docker logs --tail 20 solare-emporia                          # cosa fa
cd /home/tressilloide/solar/regolatore-potenza-carica
cat emporia.json                                              # gli ultimi dati
tail -n 2 emporia_storia/$(TZ=Europe/Rome date +%F).jsonl     # gli ultimi minuti dello storico
cat emporia_storia/riassunti/copia.json                       # la copia delle ore: mesi vuoti, primo giorno
docker logs solare-emporia 2>&1 | grep -E 'Storico|Ore dal cloud' | tail   # recupero e copia
```

### 4.17 Riscaldamento solare (la cisterna in garage)

In garage c'è una grande cisterna d'acqua scaldata dai pannelli solari
termici sul tetto: il calore accumulato d'estate e nelle giornate di sole
scalda la casa d'inverno. L'impianto lo comanda una centralina **RESOL
DeltaSol MX**, collegata a un datalogger **RESOL DL2** (192.168.1.30) in rete
di casa. Lo schema dell'impianto, con le sonde al loro posto, è su VBus.net
("Schema impianto"). Dal 2/12/2026 i dati si vedono:

- nella pagina `/riscaldamento` (icona del termometro in alto nel pannello);
- su Telegram con `/riscaldamento` (4.11);
- in Home Assistant, dispositivo **Riscaldamento solare**.

**Da dove arrivano i dati.** Il DL2 ha un'API HTTP, con utente e password
della sua pagina web nei parametri dell'indirizzo:

- `/dlx/download/live`: le misure in diretta, in JSON. Il DL2 è lento: una
  lettura costa ~4,5 s.
- `/dlx/download/download?source=log&outputType=text-csv-lf&...`: lo
  storico che il DL2 registra da sé ogni 5 minuti, un giorno per richiesta
  (40-80 s). In JSON si tronca a 64 KB, in CSV no.

**Le sonde.** La sigla è il numero sulla centralina (T6 = "Temperature
sensor 6", R1 = "Pump speed relay 1", F19 = "Flow rate sensor 19"). Il posto
nell'impianto è quello dello schema di VBus.net:

| Gruppo | Sonde |
|---|---|
| Pannelli solari | T1 sui pannelli; T19 e F19 (temperatura e portata) sul ritorno ai pannelli; R1 pompa solare, a velocità variabile (la portata la segue); R2 valvola a tre vie sul ritorno, accesa o spenta |
| Cisterna, dall'alto | T6, T2, T10, T9, T8, T7, T4 |
| Casa | T5 acqua calda presa in cima alla cisterna; T3 dopo la valvola miscelatrice, verso la casa; R3 pompa del riscaldamento; T17 e P17 (temperatura e pressione) sul ritorno dalla casa |
| Altro | R8, acceso insieme alla pompa solare ma non disegnato nello schema |
| Contacalorie | il calore portato dai pannelli nella cisterna: oggi, settimana, totale |

Da sapere:

- Sulla foto dello schema con le sigle scritte a mano, T6/T10, T8/T9 e la
  pompa solare (scritta PSR 2) sono al contrario rispetto a VBus.net. La
  pagina segue VBus.net, che è anche coerente coi dati: R1 cambia velocità
  insieme alla portata, R2 resta a 100 %, e T6 è sempre un po' più calda di
  T10. Le sigle si cambiano in un punto solo, `SENSORI` in `riscaldamento.py`.
- **Valori speciali** della centralina, mostrati come guasti e mai come
  numeri: 888,8 sonda o cavo interrotti, −888,8 cortocircuito, 999,9 ingresso
  non usato, 99,99 bar sensore di pressione assente. **T8 è in cortocircuito**
  (almeno dal 1/12/2026); l'irraggiamento (S16) dà sempre 1350 W/m², quindi
  non c'è.
- **L'orologio della centralina è avanti di ~16 minuti.** Le ore nella pagina
  e nello storico sono quelle del DL2, giuste. Il "calore di oggi" della
  centralina riparte alle 23:44, ma di notte i pannelli non danno niente,
  quindi il totale del giorno è giusto.

**Un servizio a parte.** Come Emporia, la cisterna non c'entra con la
ricarica:

- `riscaldamento.py` gira nel container `solare-riscaldamento`, col suo
  ambiente Python (solo paho-mqtt), priorità bassa e un tetto di 150 MB. Usa
  ~30 MB.
- Legge il DL2 ogni minuto, al secondo 40, e scrive `riscaldamento.json`
  (scrittura atomica). Se il DL2 non risponde, riprova dopo 1, 2, 4... fino a
  15 minuti e lo scrive nel file.
- **Storico:** una riga al minuto in `riscaldamento_storia/AAAA-MM-GG.jsonl`
  (~300 byte al minuto, ~100 MB l'anno), **per sempre** dal 2/12/2026. All'avvio
  e dopo un'interruzione riempie i buchi degli ultimi 8 giorni con lo storico
  del DL2, **un giorno per giro**: le letture in diretta non si fermano più
  di un paio di minuti.
- **Storico vecchio del DL2.** Il DL2 registra da sé un punto ogni 5 minuti e
  lo tiene dal **10/7/2024** (quando è stato montato). Un thread a parte lo
  copia nei file dello storico, dal giorno più recente all'indietro, uno per
  volta (~85 s) con 20 s di pausa: la prima volta, dal 2/12/2026 sera, ~875
  giorni in poco più di un giorno. Le letture in diretta intanto continuano
  (il DL2 risponde a tutte e due). Riparte da dove era dopo un riavvio; in
  `riscaldamento_storia/storico_vecchio.json` i giorni che il DL2 non ha e,
  finita la copia, il primo giorno che ha. Poi ricontrolla ogni 6 ore (dopo
  un'interruzione di più di 8 giorni ricopia quelli che mancano).
- **Cambio d'ora.** Per il DL2 un giorno sono 24 ore dalla mezzanotte: il
  29/3 arriva con la prima ora del 30 (che va nel file del 30), e il giorno
  del ritorno all'ora solare ripete le 2:00-2:59 (la seconda volta è ora
  solare) e non ha le 23:00-23:59, che nello storico copiato mancano.
- **Riassunti dei giorni** in `riscaldamento_storia/riassunti/AAAA-MM.json`,
  uno al mese: per ogni sonda le medie di ogni ora, media, minimo e massimo
  del giorno (con l'ora), per pompe e valvola la parte del giorno in cui
  erano accese, del calore il totale del giorno. Ogni 10 minuti si rifanno i
  giorni il cui file è cambiato (oggi compreso). Servono ai grafici lunghi: il
  regolatore legge questi, mai anni di storico al minuto.
- Il regolatore legge solo i file: `riscaldamento.json` per la pagina e per
  Telegram, lo storico per i grafici. Se la centralina o il servizio si
  fermano, la ricarica non se ne accorge.
- Percorsi relativi alla sua cartella e impostazioni nel `.env`: è il primo
  candidato da spostare sul server (MIGRAZIONE.md).

**La pagina `/riscaldamento`:**

- In alto quattro riquadri: cisterna (media), pannelli con la pompa solare,
  kWh dal sole oggi, mandata alla casa.
- Lo schema dell'impianto con le misure di adesso: il colore della cisterna
  segue le sue sonde (blu sotto i 30 °C, rosso sopra i 75 °C), le pompe
  accese sono verdi e il tratteggio sui tubi scorre quando la pompa del
  circuito gira.
- Sotto, l'elenco di sonde, pompe e valvole a gruppi.
- Toccando una sonda, una pompa o un riquadro si apre il grafico: 1 ora, 6
  ore, un giorno (medie di 5 minuti), 7 giorni (medie di mezz'ora), 30 giorni
  o il mese del calendario (medie di un'ora), 12 mesi, l'anno da gennaio a
  dicembre o tutto lo storico (la media di ogni giorno; per
  una temperatura o la pressione con una fascia dal minimo al massimo del
  giorno), con adesso, media, minimo e massimo. Per le pompe: quanto tempo
  sono state accese (nell'anno: che parte di ogni giorno). Il calore dai
  pannelli dai 30 giorni in su è a colonne, il totale di ogni giorno,
  col giorno migliore. Il riquadro della cisterna apre tutte le sue sonde
  insieme, dall'alto (colore scuro) al fondo (chiaro).
- **Sfogliare il passato:** in giorno, 7 giorni, 30 giorni e 12 mesi le
  frecce ‹ › portano indietro e avanti di un periodo, nel mese di mese in
  mese, nell'anno di anno in anno, fino al 10/7/2024; "Torna a oggi" riporta
  al presente. Le API: `/api/riscaldamento/storia?sensore=t6&periodo=mese&fine=2025-01-01`
  (`periodo` 1h, 6h, oggi, 7g, 30g, mese, anno, anno_solare, tutto; `fine`
  l'ultimo giorno, o un giorno qualsiasi del mese o dell'anno). I giorni
  prima del 10/7/2024 non contano come mancanti.
- Nello schema, nella cisterna ci sono le due serpentine del solare, alta e
  bassa, attaccate ai tubi: il caldo dei pannelli si sdoppia, entra in cima a
  ciascuna ed esce in fondo verso la valvola a tre vie R2. R2 sceglie la
  serpentina: **con R2 chiusa passa da quella alta e la bassa è grigia, con
  R2 aperta il contrario**. Grigi, e senza flusso, anche i tubi di quella
  esclusa: il ramo rosso dopo lo sdoppiamento e il ritorno blu. Senza dato
  niente è grigio. Le serpentine vanno dal rosso, dove entra il caldo, al
  blu, dove esce.

**Verso Home Assistant** con una connessione MQTT sua (client
`riscaldamento-<nome del computer>`, stesso utente del `.env`):

- `solare/riscaldamento/online`: `online` / `offline` (Last Will, retained).
- `solare/riscaldamento/stato`: un JSON al minuto, una chiave per sonda
  (`t1`, `r1`, `f19`...), più `calore_oggi` e `calore_totale` in kWh, e dal
  14/12/2026 il bilancio della cisterna: `cisterna_utile` (kWh),
  `cisterna_media` (°C), `cisterna_uscito` (kWh al giorno, media di 7
  giorni) e `cisterna_autonomia` (giorni senza sole).
- `homeassistant/device/riscaldamento_solare/config`: MQTT Discovery del
  dispositivo "Riscaldamento solare", 24 sensori
  (`sensor.riscaldamento_solare_*`): temperature in °C, portata in L/h,
  pressione in bar, pompe e valvola in %, calore dai pannelli di oggi e
  totale (`total_increasing`), e i quattro del bilancio ("Calore utile nella
  cisterna", "Cisterna, temperatura media", "Calore uscito dalla cisterna
  (media 7 giorni)", "Autonomia della cisterna senza sole"). Gli ingressi
  non usati non ci sono; una sonda guasta c'è, "sconosciuta". Senza dati per
  5 minuti diventano "non disponibili".

**In Home Assistant c'è la scheda "Riscaldamento"** nella Panoramica (dal
2/12/2026), come quella della Serra:

- in alto lo schema dell'impianto, lo stesso della pagina, con la card
  `custom:riscaldamento-schema-card` (sorgente in
  `homeassistant/riscaldamento/`, installata in `/config/www/riscaldamento/`,
  risorsa `/local/riscaldamento/riscaldamento-schema-card.js?v=1.3.0`). Trova
  da sola le entità dalla sigla; un tocco su una sonda apre il suo dettaglio
  di HA, col grafico. Sotto c'è il collegamento alla pagina: con
  `pagina: ":5000/riscaldamento"` la card lo costruisce sull'indirizzo da cui
  si è aperto Home Assistant, quindi funziona in casa e via Tailscale;
- i riquadri di adesso, la cisterna in 7 giorni, pannelli e casa in 48 ore e
  il calore dal sole giorno per giorno (30 giorni);
- in Casa, il titolo della sezione "Riscaldamento solare" apre questa scheda.

Per aggiornare la card: copiare il file in `/config/www/riscaldamento/` e
alzare il `?v=` della risorsa (Impostazioni → Dashboard → Risorse), se no il
browser tiene la versione vecchia.

**Il bilancio della cisterna** (dal 14/12/2026, `cisterna.py`). La cisterna
è l'unica fonte di calore della casa, da circa **60 m³** (detto dal
proprietario): un grado in più o in meno di tutta l'acqua sono ~70 kWh.
`riscaldamento.py`, dopo i riassunti (ogni 10 minuti), lo rifà da tutti i
mesi in `riscaldamento_storia/bilancio.json` (~0,1 s); il regolatore lo
serve su `/api/riscaldamento/bilancio` e su Telegram, e lo stesso servizio lo
manda in Home Assistant.

- **Calore nella cisterna:** dalle sette sonde, dall'alto in basso, come se
  ognuna valesse un settimo dell'acqua; T8 (in cortocircuito da sempre) è la
  media delle vicine. **Utile** è solo quello sopra i 25 °C, strato per
  strato (`SOGLIA_UTILE`): è un'ipotesi, perché la mandata alla casa va a
  22-25 °C. Tutta a 90 °C sarebbero ~4.500 kWh utili.
- **Entrato:** il contacalorie della centralina. **Uscito:** entrato meno
  quanto è cresciuto il calore nella cisterna, cioè la casa **più** le
  dispersioni della cisterna. Non si separano: sul circuito della casa non
  c'è un contacalorie, e T3−T17 d'estate è negativo con la pompa R3 sempre
  accesa. Da giugno a settembre, quando la casa non scalda, escono comunque
  41-62 kWh al giorno, di più quando la cisterna è più calda (settembre 2025
  a ~79 °C: 41 al giorno; settembre 2026 a ~88 °C: 62). Da novembre a
  gennaio 52-72.
- Su un giorno solo l'uscito non è affidabile (l'acqua si stratifica e otto
  ore di notte non bastano: provato), su una settimana e un mese sì. Per
  questo ci sono solo la media degli ultimi 7 giorni interi e i mesi; le
  temperature di fine giorno sono le medie dell'ultima ora nei riassunti.
- **Autonomia:** calore utile di adesso diviso l'uscito medio degli ultimi 7
  giorni (senza sole), e diviso uscito meno entrato (col sole di questi
  giorni). Le dispersioni calano quando la cisterna si raffredda: è una stima
  prudente.
- **Volume:** dallo storico (calore entrato nelle giornate di sole contro
  quanto si è alzata la temperatura, 583 giorni) vengono 50-60 m³, troppo
  sparsi per correggere il numero detto. Si cambia in un punto solo,
  `VOLUME_M3`.
- **Gli inverni passati:** il punto più basso è stato 615 kWh utili il
  14/2/2025 (33 °C in media) e 520 il 12/2/2026 (31,5 °C).

Nella pagina, dopo lo schema, la scheda "Il calore nella cisterna": calore
utile adesso, giorni di autonomia, uscito ed entrato degli ultimi 7 giorni,
lo stesso giorno di un anno prima; il grafico del calore utile a fine di ogni
giorno con una linea per stagione (da settembre ad agosto, fino a quattro
stagioni); sotto, mese per mese. Su Telegram, `/riscaldamento` aggiunge le
stesse righe.

**Credenziali:** `RESOL_URL`, `RESOL_UTENTE` e `RESOL_PASSWORD` nel `.env`
(4.12).

```sh
# sul server
docker logs --tail 20 solare-riscaldamento                        # cosa fa
cd /home/tressilloide/solar/regolatore-potenza-carica
cat riscaldamento.json                                            # le ultime misure
tail -n 2 riscaldamento_storia/$(TZ=Europe/Rome date +%F).jsonl   # gli ultimi minuti dello storico
python3 -c "import json; b=json.load(open('riscaldamento_storia/bilancio.json')); print(b['ultimi_7'])"   # il bilancio
```

---

## 5. Dati verso Home Assistant e archivio sul server

### 5.1 Dal regolatore: `ponte_mqtt.py`

Il regolatore pubblica su Mosquitto (dal server stesso, 127.0.0.1:1883, utente
`solare_pi`), con QoS 1. Il "pi" nei nomi viene da quando girava sul
Raspberry: argomenti, utente e dispositivo restano questi, perché Home
Assistant e l'archivio li conoscono così.

| Topic | Contenuto |
|---|---|
| `solare/pi/online` | `online` / `offline` (retained, ultimo messaggio automatico se il regolatore sparisce) |
| `solare/pi/stato` | Un JSON al minuto, subito dopo ogni `electricity` (retained) |
| `solare/pi/sessione` | L'ultima sessione di ricarica chiusa (retained) |
| `solare/pi/controlli` | Modalità, prelevabile e obiettivo (retained), a ogni cambio e ogni minuto |
| `solare/pi/cmd/<comando>` | **Comandi** verso il regolatore, non retained: `modalita` (`sole`/`misto`/`preset`), `preset` (nome), `calma` (`on`/`off`), `prelevabile` (W), `obiettivo` (`15 7:30` o `off`) |
| `homeassistant/device/colonnina_pi/config` | Annuncio automatico per Home Assistant (MQTT Discovery) |

Il JSON al minuto contiene:

- **auto e colonnina:** `auto_w`, `setpoint_w`, `pcar_w`, stato della
  colonnina, fase, algoritmo, `prelevabile_w`, kWh della sessione;
- **pianificazione:** `modalita`,
  `quota_rete_auto_w`, e con un obiettivo `obiettivo_kwh` e
  `obiettivo_fatti_kwh`;
- **sole e rete come li vede il regolatore:** `produzione_w`, `consumo_w`,
  `prelievo_w`, le sei fasi, e media/minimo/massimo della produzione nel
  minuto;
- **contatori di oggi** del regolatore e del sensore OWL.

Se Mosquitto non risponde, i messaggi restano in coda nel regolatore (fino a
una settimana) e partono alla riconnessione.

In Home Assistant compare il dispositivo **Colonnina**:

| Entità | Cosa |
|---|---|
| `sensor.colonnina_potenza` | Potenza dell'auto (W) |
| `sensor.colonnina_stato` | Stato della colonnina |
| `sensor.colonnina_algoritmo` | Algoritmo attivo (diagnostica) |
| `sensor.colonnina_in_auto_oggi` | kWh in auto oggi |
| `sensor.colonnina_in_auto_dal_sole_oggi` | kWh in auto dal sole oggi |
| `sensor.colonnina_minuti_di_carica_oggi` | Minuti di carica oggi |
| `sensor.colonnina_ultima_sessione` | kWh dell'ultima sessione, con i dettagli negli attributi |
| `select.colonnina_modalita` | **Comando:** modalità di carica (`sole`, `misto`, `preset`) |
| `select.colonnina_preset` | **Comando:** il preset (i nomi seguono quelli della pagina) |
| `switch.colonnina_regolazione_calma` | **Comando:** regolazione calma |
| `sensor.colonnina_autosufficienza_oggi`, `..._autoconsumo_oggi` | Percentuali della giornata in corso |
| `sensor.colonnina_potenza_libera` | Quanto si può accendere adesso senza prelevare (produzione meno consumi, mai sotto zero): per le automazioni di boiler, lavatrice e simili |
| `sensor.colonnina_carico_di_fondo` | Quel che resta sempre acceso in casa (ultimi 7 giorni) |
| `sensor.colonnina_sole_previsto_oggi_resto`, `..._sole_previsto_domani` | kWh previsti (4.15) |
| `number.colonnina_prelevabile_per_l_auto` | **Comando:** prelevabile per l'auto, 0-6600 W |
| `sensor.colonnina_modalita_attiva` | Modalità in vigore, con l'obiettivo negli attributi |
| `sensor.colonnina_obiettivo_caricato` | kWh caricati per l'obiettivo in corso |

Senza aggiornamenti per 5 minuti i sensori diventano "non disponibili".

Con i comandi Home Assistant può anche automatizzare: per esempio
"preset Veloce quando serve l'auto carica in fretta", o un obiettivo pubblicando su
`solare/pi/cmd/obiettivo`. Il regolatore valida ogni comando come quelli di
Telegram, scrive nel log chi l'ha dato (`[HOME ASSISTANT]`) e ignora i
messaggi retained. Mosquitto non ha ACL: qualunque utente del broker può
mandare comandi.

### 5.2 Sul server: `owl-fotovoltaico`

Demone Python (`/usr/local/bin/owl-fotovoltaico`, servizio systemd
`owl-fotovoltaico.service`, utente `tressilloide`). Ascolta **direttamente**
il multicast del sensore OWL, senza passare dal regolatore.

- A ogni `electricity` usa i contatori del giorno del sensore per calcolare
  l'energia del minuto. Prelievo e immissione sono il **netto delle tre
  fasi**, come li conta il contatore di casa.
- Tiene i totali per sempre e quelli di oggi (mezzanotte italiana) in
  `/DATA/Documents/solare/owl/contatori.json`. Se il demone si ferma,
  l'incremento dei contatori del sensore copre il buco.
- Pubblica in Home Assistant il dispositivo **Fotovoltaico**, 19 sensori:

| Gruppo | Entità |
|---|---|
| Potenze (W) | `sensor.fotovoltaico_produzione`, `_consumo`, `_prelievo_dalla_rete` (negativo = immissione), `_consumo_l1..l3`, `_produzione_l1..l3` |
| Energia per sempre (kWh) | `sensor.fotovoltaico_energia_prodotta`, `_energia_consumata`, `_energia_prelevata`, `_energia_immessa` |
| Energia di oggi (kWh) | `sensor.fotovoltaico_prodotta_oggi`, `_consumata_oggi`, `_prelevata_oggi`, `_immessa_oggi` |
| Diagnostica | `sensor.fotovoltaico_segnale_sensore`, `_batteria_sensore` |

### 5.3 Sul server: `solare-archivio`

Servizio (`/usr/local/bin/solare-archivio`) che con `mosquitto_sub` (sessione
persistente, QoS 1) scrive su disco tutto ciò che pubblica il regolatore. Se il
servizio è fermo, Mosquitto conserva fino a 1000 messaggi (circa 16 ore).

Archivio in `/DATA/Documents/solare` (circa 1 MB al mese):

| Percorso | Scritto da | Contenuto |
|---|---|---|
| `owl/AAAA-MM.jsonl` | owl-fotovoltaico | Un JSON al minuto: potenze per fase, energia del minuto, contatori del sensore, totali, segnale e batteria |
| `owl/contatori.json` | owl-fotovoltaico | Totali del demone. Non cancellarlo: si ripartirebbe da zero |
| `pi/AAAA-MM.jsonl` | solare-archivio | Il JSON al minuto del regolatore (5.1; la cartella si chiama ancora `pi`) |
| `sessioni.jsonl` | solare-archivio | Una riga per sessione di ricarica |
| `pregresso-dal-pi-20261028/` | copia una tantum | Storico del Pi prima del 28/10/2026. Fino a quel giorno i suoi contatori sottostimavano di circa il 14% |

In Python: `pandas.read_json('owl/2026-11.jsonl', lines=True)`.

### 5.4 Home Assistant

Home Assistant 2026.11 in Docker, configurazione in
`/DATA/AppData/homeassistant/config`.

- **Dashboard Energia:**
  - rete = `sensor.fotovoltaico_energia_prelevata` e `_energia_immessa`;
  - solare = `sensor.fotovoltaico_energia_prodotta`;
  - dispositivo "Auto elettrica" = `sensor.colonnina_in_auto_oggi`;
  - dal 28/11/2026 i 16 circuiti Emporia, uno per dispositivo, coi nomi
    dell'app: `sensor.emporia_<circuito>_oggi` (per esempio
    `sensor.emporia_frigo_oggi`). Non ci sono né il generale Emporia né i
    "non misurati": il totale della casa resta quello del sensore OWL, e
    quello che non passa dai circuiti né dall'auto HA lo mostra come
    consumo non tracciato;
  - prezzi: acquisto 0,25 €/kWh, vendita 0,40 €/kWh;
  - i dati partono dal 28/10/2026; i primi valori arrivano con fino a 2 ore
    di ritardo.
- **Dispositivo Emporia** (da `emporia.py`, 4.16): per generale, non
  misurati e ogni circuito la potenza (`sensor.emporia_frigo`, W) e i kWh di
  oggi (`sensor.emporia_frigo_oggi`).
- **Dispositivo Riscaldamento solare** (da `riscaldamento.py`, 4.17): le
  sonde della cisterna, dei pannelli e della casa, pompe e valvola, calore
  dai pannelli (`sensor.riscaldamento_solare_*`).
- **Panoramica**, vista Casa: in fondo c'è la sezione Fotovoltaico, con kWh
  prodotti oggi, kWh in auto e quota presa dal sole. Toccando il titolo si
  apre la dashboard Energia.
- **Quanto conserva:** gli stati grezzi 10 giorni; le statistiche a lungo
  termine (medie orarie delle potenze, somme delle energie) per sempre.

### 5.5 Credenziali (dove stanno, mai qui)

Tutte nel `.env` della cartella del progetto sul server
(`/home/tressilloide/solar/regolatore-potenza-carica/.env`, permessi 600; il
Pi ne tiene la copia di prima, per tornare indietro):

- bot Telegram e utente MQTT del regolatore (`solare_pi`);
- account dell'app Emporia Energy (`EMPORIA_EMAIL`, `EMPORIA_PASSWORD`); i
  token che ne ricava `emporia.py` in `emporia_token.json`, accanto (600);
- datalogger RESOL della cisterna (`RESOL_URL`, `RESOL_UTENTE`,
  `RESOL_PASSWORD`).

Mai in `server/docker-compose.yml`: le variabili d'ambiente dei container si
leggono con `docker inspect`, e quindi finirebbero nei backup del server.

Gli altri:
- Utente MQTT dei servizi del server (`solare_archivio`): in
  `/etc/solare/mosquitto_sub` e `/etc/solare/mosquitto_pub` (permessi 600).
- Utenti di Mosquitto: `password.txt` del container Mosquitto.

La descrizione completa del server è in `/mnt/nas-hdd/backups/SERVER.md`
(capitolo 17). Le istruzioni per i servizi del fotovoltaico, compreso come
toglierli, sono in `~/homelab-staging/solare/LEGGIMI.md` sul server.

---

## 6. Deploy e manutenzione

Dal 2/12/2026 il progetto gira **sul server di casa** (192.168.1.36), come
app di CasaOS **Casa solare**: tre container Docker, in `server/docker-compose.yml`.

| Container | Programma | Ambiente Python |
|---|---|---|
| `solare-regolatore` | `solar_webinterface.py` | `/opt/venv` |
| `solare-emporia` | `emporia.py` (4.16) | `/opt/venv-emporia` |
| `solare-riscaldamento` | `riscaldamento.py` (4.17) | `/opt/venv-riscaldamento` |

- **L'immagine** `solare-python:3.13` (`server/Dockerfile`) contiene solo
  Python 3.13 e le librerie, alle stesse versioni che c'erano sul Pi
  (`server/requirements*.txt`, dal suo `pip freeze`).
- **Codice e file di stato** sono la cartella
  `/home/tressilloide/solar/regolatore-potenza-carica`, un clone git montato
  nei container allo stesso percorso: per un deploy si aggiorna la cartella e
  si riavvia, senza ricostruire l'immagine.
- **Rete dell'host** (il multicast del sensore e la porta 5000), utente
  `tressilloide` (1000), ora italiana (`TZ=Europe/Rome`: il server è in UTC).
- **Segreti** solo nel `.env` della cartella (5.5), mai nel compose.
- **CasaOS** mostra l'app da solo, con l'icona (`web/icona.svg`) e il
  collegamento alla porta 5000 sull'indirizzo con cui si è aperto il
  pannello (`x-casaos` nel compose). Da CasaOS la si può fermare e
  riavviare, ma non va modificata né disinstallata dal pannello: si gestisce
  dal compose.
- **Ripartono da soli** se si fermano e all'avvio del server
  (`restart: unless-stopped`). Il monitoraggio del server avvisa su Telegram
  se un container è fermo e anche quando si riavvia: dopo un deploy quel
  messaggio è normale.
- **Log:** `docker compose logs`, oppure `journalctl -t solare-regolatore`.

**Due cartelle.** Si lavora nel clone di sviluppo,
`/DATA/Documents/claude/regolatore-potenza-carica` (per Claude Code: `cd` lì,
poi `claude`). Quello che gira è l'altro clone, in
`/home/tressilloide/solar/regolatore-potenza-carica`: il suo `origin` è il
clone di sviluppo, che a sua volta lo chiama `server`.

```sh
# 1. nel clone di sviluppo: i test nell'immagine (senza rete), poi il commit
cd /DATA/Documents/claude/regolatore-potenza-carica
docker run --rm --network none -u 1000:1000 -v "$PWD":/prova -w /prova \
  solare-python:3.13 /opt/venv/bin/python -m unittest test_regolatore
git commit -am "..."

# 2. prima di riavviare il regolatore: l'auto sta caricando?
curl -s http://127.0.0.1:5000/api/data \
  | python3 -c 'import sys,json; print(json.load(sys.stdin)["status"]["in_carica"])'

# 3. il clone che gira prende i commit, poi si riavvia solo cio' che e' cambiato
cd /home/tressilloide/solar/regolatore-potenza-carica
git pull --ff-only
cd server
docker compose restart regolatore      # oppure emporia, riscaldamento
docker compose logs --tail 30 regolatore

# 4. GitHub, dal clone di sviluppo
git push origin main
```

- Se cambiano `server/Dockerfile` o `server/requirements*.txt`:
  `docker compose build && docker compose up -d`.
- Se cambia solo `server/docker-compose.yml`: `docker compose up -d` (ricrea
  i container cambiati).
- Il pulsante "Re-inizializza wallbox" e `/reset` restano come prima.

Dopo un riavvio (del container o del server):

- la carica in corso continua;
- il limite kWh resta com'è sulla colonnina;
- modalità e obiettivo ripartono da dove erano;
- la **sessione** in corso riprende, se il servizio è stato fermo al massimo
  10 minuti; altrimenti si chiude e si registra dov'era arrivata (4.9). Fino
  al 2/12/2026 viveva solo in memoria: quel giorno il riavvio delle 11:40, con
  l'auto a 10,8 kW, ha lasciato i ~17 kWh dalle 10:29 senza una sessione loro.
- Meglio non riavviare alle 20 e alle 23: previsione del giorno dopo e
  riepilogo su Telegram verrebbero rifatti.

Comandi utili sul server:

```sh
cd /home/tressilloide/solar/regolatore-potenza-carica/server
docker compose ps                                   # i tre container
docker compose logs -f regolatore                   # log in diretta
curl -s http://192.168.1.22/index.json              # stato grezzo della colonnina
systemctl status owl-fotovoltaico solare-archivio
tail -1 /DATA/Documents/solare/owl/$(date +%Y-%m).jsonl
```

Librerie: python-telegram-bot 22.7, Flask 3.1.3, requests, matplotlib,
python-dotenv, paho-mqtt 2.1 (regolatore); PyEmVue 0.18.9 (emporia);
paho-mqtt 2.1 (riscaldamento). Il server è un x86-64 con Ubuntu 24.04.

### Il Raspberry (192.168.1.23)

Fino al 2/12/2026 il progetto girava lì, con tre unit di systemd
(`solar_web.service`, `emporia.service`, `riscaldamento.service`, nel repo).
Ora sono **ferme e disabilitate**, ma il Pi resta acceso con il codice
dell'ultima versione che ci girava (tag `pi-2026-12-02`), i suoi venv e la
copia dei file di stato: per tornare indietro, MIGRAZIONE.md.

Dal server si entra nel Pi con `ssh pi`, senza password:

| Dove | Cosa |
|---|---|
| Server, `~/.ssh/solarpi` | Chiave privata dedicata (ed25519, senza passphrase) |
| Server, `~/.ssh/config` | Alias `pi` (anche `solarpi`, `raspberry`): 192.168.1.23, utente `tressilloide`, chiave `~/.ssh/solarpi` |
| Server, `~/.ssh/known_hosts` | Chiave host del Pi, impronta `SHA256:HnqQm701gsT5UHn+DeXDaLlQvMNa8QbXwkV7VYOl514` |
| Pi, `~/.ssh/authorized_keys` | Chiave pubblica del server, riga con il commento `serverbello-claude` |

Sul Pi `sudo` non chiede password. Per revocare l'accesso del server basta
togliere dal Pi la riga `serverbello-claude` in `~/.ssh/authorized_keys`. Nel
clone di sviluppo resta anche il remote git `pi`.

Sul Pi gira anche un Immich 2.7.2 in Docker, che non c'entra con questo
progetto.

**Commit e GitHub:** nome ed email di git sono configurati nel clone di
sviluppo e il push su GitHub (`origin`, via SSH) funziona. La descrizione
completa del server è in `/mnt/nas-hdd/backups/SERVER.md`, capitoli 13 e 17.

---

## 7. Simulatore

`simulatore_regolatore.py` prova gli algoritmi sul PC, senza toccare niente.
Usa produzione e consumi veri (`storico.jsonl` del regolatore, o l'archivio del
server) e riproduce:

- i pacchetti del sensore (`solar` ogni 6 s, `electricity` ogni 60 s, fase
  per fase);
- la colonnina, con i suoi filtri;
- un'auto che segue il setpoint con un piccolo ritardo, fino al suo massimo;
- carichi brevi casuali in casa.

```sh
python simulatore_regolatore.py storico.jsonl            # classico e PID, giorno per giorno
python simulatore_regolatore.py storico.jsonl --taratura # griglia di parametri del PID
```

Classico, PID e protezione del contatore vengono importati dagli stessi
file del regolatore. Resta una copia solo dei filtri di `WallboxController._set_power`
(`FintaWallbox`): se si cambiano quelli, va aggiornata anche lì.

Per avere più giorni si può costruire un file nello stesso formato dagli
archivi del server (`pregresso-dal-pi-20261028/storico.jsonl` e
`pi/AAAA-MM.jsonl`), togliendo l'auto dal consumo: a novembre 2026 così si
arrivava a 137 giorni.

---

## 8. Limiti noti

- **Consumi ogni 60 s:** il consumo per fase arriva una volta al minuto, e
  nessun algoritmo può reagire prima a un carico che si accende.
- **Energia in auto stimata:** i kWh in auto vengono dalla potenza dichiarata
  dalla colonnina, corretta col totale del sensore (4.14): è una stima.
- **Statistiche prima del 28/10/2026:** i riepiloghi giornalieri di allora
  (`storico_giornaliero.json`) sottostimano la produzione fino alla metà per
  un difetto poi corretto; la pagina Statistiche usa i campioni al minuto e
  non ne risente. Mancano le letture per fase.
- **Classico al minimo:** durante i 60 s al minimo non risale anche se torna
  il sole.
- **Colonnina spenta la sera:** di notte risulta "non raggiungibile". Quando
  torna alimentata riparte da sola al minimo e il regolatore adotta la carica.
