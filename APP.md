# Un'app per il telefono: prime idee

Nota del 2 dicembre 2026. È solo un'idea: non è stato costruito niente.

L'obiettivo: un'app per Android (poi iPhone) da cui vedere tutto il
monitoraggio di casa e, **solo per il servizio solare**, entrare anche da
fuori **senza Tailscale**.

## Da dove si parte

- La pagina del regolatore (`http://192.168.1.36:5000`) è già quasi un'app:
  ha `manifest.webmanifest` e l'icona, e "Aggiungi alla schermata Home" la
  apre a tutto schermo. Ha già tutto: ricarica, sole e casa, circuiti
  Emporia, riscaldamento solare, statistiche e comandi.
- Le API ci sono già, in JSON: `/api/data`, `/api/emporia`,
  `/api/riscaldamento`, `/api/statistiche`, `/api/sessioni`... e i comandi in
  POST (`/api/comando`, `/api/settings`, `/api/preset`, `/api/init_wallbox`).
- Per il resto della casa (serra, server) c'è già l'app di Home Assistant.

## Il punto vero: entrare da fuori senza Tailscale

Le API dei comandi **non chiedono nessuna password**: in casa e su Tailscale
va bene, su internet no. Chiunque trovasse l'indirizzo potrebbe cambiare la
ricarica. Quindi:

- **mai** aprire sul router una porta verso la 5000;
- davanti al servizio ci vogliono HTTPS e un login;
- in più, un token anche nel regolatore per i comandi, così una sola difesa
  sbagliata non basta.

Tre strade, dalla più consigliata:

| | Come funziona | Pro | Contro |
|---|---|---|---|
| **Cloudflare Tunnel + Access** | Un container sul server apre un tunnel in uscita verso Cloudflare; Access chiede il login (codice via email o account Google) prima di far passare qualunque richiesta | Nessuna porta sul router, HTTPS da solo, gratis per pochi utenti, si espone solo il solare | Serve un dominio (~10 €/anno); il traffico passa da Cloudflare |
| **Tailscale Funnel** | Tailscale pubblica il servizio su internet con HTTPS | Niente da comprare, già installato | Nessun login davanti: tutta la sicurezza starebbe nel token del regolatore |
| **Reverse proxy (Caddy) + porta 443** | Proxy sul server con certificato e login, porta aperta sul router | Tutto in casa | Più manutenzione, il server esposto su internet, IP o DNS dinamico |

## L'app

1. **Prima una PWA**, consigliata per partire. È la stessa pagina, con in più
   un service worker (si apre subito anche con la rete scarsa, mostrando gli
   ultimi dati) e le notifiche push. Un solo codice per Android e iPhone,
   niente store.
   - Su iPhone le notifiche delle PWA funzionano da iOS 16.4, solo dopo
     averla aggiunta alla schermata Home.
2. **Un'app vera solo se serve qualcosa che la PWA non fa**, come i widget
   sulla schermata Home o notifiche più affidabili su iPhone.
   - Con **Capacitor** la stessa pagina web diventa un'app.
   - Flutter o React Native vorrebbero dire riscriverla.
   - Pubblicarla costa 25 $ una volta su Android (oppure si installa l'APK a
     mano) e 99 $ all'anno su iPhone, anche solo per uso di famiglia
     (TestFlight).
3. **Struttura:** l'app parla solo con le API del regolatore.
   - Prima di costruirci sopra, vanno fissate: un prefisso con la versione
     (`/api/v1/...`), il token, e un documento che le descriva.
   - Le notifiche oggi passano da Telegram. In app si potrebbero mandare con
     Web Push, senza servizi esterni, oppure con ntfy sul server.

## Prossimi passi, se si decide di farla

1. Token sulle API di comando del regolatore (in casa resta tutto com'è).
2. Un dominio e Cloudflare Tunnel + Access su un sottodominio, solo per il
   solare.
3. Service worker e notifiche push nella pagina.
4. Prova su un telefono Android e su un iPhone. Poi si decide se serve
   un'app vera.
