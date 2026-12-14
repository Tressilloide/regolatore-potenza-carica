"""Il fotovoltaico non produce quando dovrebbe: inverter fermo, o neve.

Il 22 e il 23 agosto 2026 l'inverter e' rimasto fermo in giornate di sole e
nessuno se n'e' accorto: circa 200 kWh persi. Il sensore OWL misura la
produzione con le sue pinze, a valle dell'inverter, quindi se l'inverter si
ferma lo vede: produzione zero.

Brutto tempo e guasto si distinguono bene: un tetto da 20 kW anche col cielo
tutto coperto, nelle ore centrali, da' qualche centinaio di watt (a novembre
2026 il 9-15% del sereno); fermo, da' zero. Quindi:

  - si guardano solo le ore "buone", le centrali: quelle in cui una giornata
    serena da' almeno meta' dell'ora migliore (QUOTA_PICCO), e comunque
    almeno SERENO_MIN_WH (2 kWh). Al mattino presto la nebbia puo' tenere il
    tetto a zero per un'ora (il 12/11/2026 fino alle 9:05, poi e' salito
    piano): non e' un guasto. I fermi veri di agosto 2026 (21/8 fino alle
    10:25, 24/8 fino alle 13:05, 26/8 fino alle 14, 22 e 23/8 tutto il
    giorno) cadono tutti nelle ore centrali;
  - se in quelle ore la produzione resta sotto SOGLIA_W (50 W) per
    MINUTI_FERMO (60) minuti di fila, il fotovoltaico e' fermo;
  - un avviso quando si ferma, uno al giorno finche' resta fermo, uno quando
    riparte.

La giornata serena di ogni ora e' la seconda ora migliore degli ultimi
GIORNI_SERENO giorni IN CUI IL TETTO HA PRODOTTO: i giorni a zero non
contano, se no dopo due settimane di inverter fermo le ore buone sparirebbero
e con loro gli avvisi.

I campioni arrivano col pacchetto 'electricity' del sensore, uno al minuto.
Se il sensore tace per piu' di BUCO_MAX_S si ricomincia a contare: per il
sensore muto c'e' gia' il suo avviso.

Modulo senza dipendenze esterne: dati e orologio arrivano da fuori.
"""
import time

SOLE = 0                    # colonna del sole nelle ore dei record di statistiche.py (Wh)

SOGLIA_W = 50               # sotto, il tetto e' fermo (di notte il sensore segna qualche watt)
MINUTI_FERMO = 60           # tanti minuti di fila nelle ore buone
SERENO_MIN_WH = 2000        # un'ora e' "buona" se col sereno da' almeno tanto...
QUOTA_PICCO = 0.5           # ...e almeno meta' dell'ora migliore della giornata serena
GIORNI_SERENO = 14          # finestra della giornata serena
GIORNO_PRODUTTIVO_WH = 1000  # un giorno conta per il sereno se ha prodotto almeno tanto
BUCO_MAX_S = 300            # sensore muto da tanto: si ricomincia a contare


class SorveglianzaFV:
    def __init__(self, soglia_w=SOGLIA_W, minuti_fermo=MINUTI_FERMO, sereno_min_wh=SERENO_MIN_WH):
        self.soglia_w = soglia_w
        self.minuti_fermo = minuti_fermo
        self.sereno_min_wh = sereno_min_wh
        self.sereno = [0.0] * 24        # Wh di una giornata serena, ora per ora
        self.buio_da = None             # da quando, nelle ore buone, non produce
        self.ultimo_t = None            # ultimo campione
        self.fermo_dal = None           # il primo istante del fermo segnalato (None: produce)
        self.avvisato_il = None         # giorno dell'ultimo avviso (uno al giorno)

    def aggiorna_sereno(self, giorni, oggi):
        """`giorni`: {giorno ISO: record di statistiche.py}; oggi escluso."""
        buoni = [giorni[g] for g in sorted(giorni)
                 if g < oggi and sum(o[SOLE] for o in giorni[g].get('ore', [])) >= GIORNO_PRODUTTIVO_WH]
        recenti = buoni[-GIORNI_SERENO:]
        for h in range(24):
            valori = sorted((r['ore'][h][SOLE] for r in recenti if len(r.get('ore', [])) > h), reverse=True)
            # la seconda migliore, come in previsione.py: la prima puo' essere un riflesso
            self.sereno[h] = float(valori[1] if len(valori) > 1 else valori[0] if valori else 0)

    def ora_buona(self, ts):
        soglia = max(self.sereno_min_wh, QUOTA_PICCO * max(self.sereno))
        return self.sereno[time.localtime(ts).tm_hour] >= soglia

    def campione(self, ts, solare_w):
        """Un campione di produzione (W). Ritorna None, oppure un evento:
        ('fermo', {...}) la prima volta, ('ancora', {...}) una volta al giorno
        dopo, ('ripartito', {...}) quando torna a produrre."""
        buco = self.ultimo_t is not None and ts - self.ultimo_t > BUCO_MAX_S
        self.ultimo_t = ts

        if solare_w >= self.soglia_w:
            self.buio_da = None
            if self.fermo_dal is not None:
                evento = ('ripartito', {'fermo_dal': self.fermo_dal, 'minuti': round((ts - self.fermo_dal) / 60)})
                self.fermo_dal = None
                self.avvisato_il = None
                return evento
            return None

        if not self.ora_buona(ts) or buco:
            # fuori dalle ore buone non si conta; dopo un buco si ricomincia
            self.buio_da = ts if (buco and self.ora_buona(ts)) else None
            return None
        if self.buio_da is None:
            self.buio_da = ts
            return None
        if ts - self.buio_da < self.minuti_fermo * 60:
            return None

        giorno = time.strftime('%Y-%m-%d', time.localtime(ts))
        if self.avvisato_il == giorno:
            return None
        self.avvisato_il = giorno
        atteso_w = round(self.sereno[time.localtime(ts).tm_hour])
        if self.fermo_dal is None:
            self.fermo_dal = self.buio_da
            return ('fermo', {'fermo_dal': self.fermo_dal, 'minuti': round((ts - self.buio_da) / 60),
                              'sereno_w': atteso_w, 'solare_w': solare_w})
        return ('ancora', {'fermo_dal': self.fermo_dal, 'minuti': round((ts - self.fermo_dal) / 60),
                           'sereno_w': atteso_w, 'solare_w': solare_w})

    def stato(self):
        """Per la pagina e per /info: None se produce, se no da quando e' fermo."""
        return {'fermo_dal': self.fermo_dal} if self.fermo_dal is not None else None


def testo_evento(tipo, dati):
    """Il messaggio di Telegram per un evento di SorveglianzaFV."""
    dal = time.strftime('%H:%M', time.localtime(dati['fermo_dal']))
    if tipo == 'ripartito':
        ore, minuti = divmod(dati['minuti'], 60)
        durata = f"{ore} h {minuti} min" if ore else f"{minuti} min"
        return f"☀️ Il fotovoltaico è ripartito (era fermo da {durata})."
    sereno = f"{dati['sereno_w'] / 1000:.1f}".replace('.', ',')
    if tipo == 'fermo':
        return (f"⚠️ *Il fotovoltaico non produce* dalle {dal}: il sensore segna "
                f"{dati['solare_w']:.0f} W, mentre a quest'ora col sereno fa circa {sereno} kW "
                f"e anche col cielo coperto qualche centinaio di watt.\n"
                f"Inverter fermo o in errore? Neve sui pannelli? Controlla il display del Fronius.")
    giorni = max(1, round(dati['minuti'] / 1440))
    quando = time.strftime('%d/%m alle %H:%M', time.localtime(dati['fermo_dal']))
    return (f"⚠️ Il fotovoltaico è *ancora fermo* (non produce dal {quando}, "
            f"{'un giorno' if giorni == 1 else f'{giorni} giorni'}).")
