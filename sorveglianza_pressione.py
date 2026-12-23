"""La pressione del circuito di riscaldamento (sonda P17) e' troppo bassa.

Il circuito sta di solito fra 0,91 e 0,97 bar. Quando perde acqua la
pressione scende: il 5/1/2025 e' andata sotto 0,9 e ci e' rimasta cinque
giorni, fino a 0,01 bar; il 22/12/2026 dalla mattina, da 0,91 a 0,57 in un
giorno. Un avviso non c'era.

La soglia (0,9 bar, SOGLIA_PRESSIONE in CONFIG) e' vicina al valore normale,
e la sonda balla di 0,01-0,02 bar. Quindi:

  - si avvisa solo se resta sotto la soglia per MINUTI_SOTTO di fila;
  - e' rientrata solo quando sta almeno RIENTRO_BAR sopra la soglia per
    MINUTI_RIENTRO di fila;
  - finche' resta bassa, un altro avviso ogni volta che scende ancora di
    PASSO_PEGGIO bar (e' questo che distingue un 0,89 da una perdita vera) e
    comunque un promemoria al giorno;
  - se la pressione non si riesce a leggere da ORE_MUTA, lo si dice: un
    allarme che non vede niente non deve sembrare un "tutto bene".

Lo stato si salva (esporta/importa): un riavvio del servizio non ripete
l'avviso gia' mandato.

Modulo senza dipendenze esterne: dati e orologio arrivano da fuori.
"""
import time

MINUTI_SOTTO = 10
MINUTI_RIENTRO = 30
RIENTRO_BAR = 0.01
PASSO_PEGGIO = 0.2
PROMEMORIA_S = 24 * 3600
ORE_MUTA = 3
BUCO_MAX_S = 1800           # senza letture da tanto i minuti di fila ricominciano; una piu' vecchia non vale

CAMPI = ('bassa_dal', 'detto_bar', 'detto_il', 'minimo', 'muta_detta')


class SorveglianzaPressione:
    def __init__(self):
        self.bassa_dal = None       # da quando e' bassa (None: a posto); vale dopo l'avviso
        self.detto_bar = None       # la pressione dell'ultimo avviso "bassa" o "scende"
        self.detto_il = None        # quando e' partito l'ultimo messaggio
        self.minimo = None          # la piu' bassa di questo episodio
        self.ultimo_t = None        # l'ultima lettura buona
        self.muta_detta = False
        self._partita = None        # il primo giro
        self._sotto_da = self._peggio_da = self._sopra_da = None

    def esporta(self):
        return {k: getattr(self, k) for k in CAMPI}

    def importa(self, dati):
        if not isinstance(dati, dict):
            return
        for k in CAMPI[:-1]:
            v = dati.get(k)
            setattr(self, k, v if isinstance(v, (int, float)) and not isinstance(v, bool) else None)
        self.muta_detta = dati.get('muta_detta') is True
        if None in (self.bassa_dal, self.detto_bar, self.detto_il, self.minimo):
            self.bassa_dal = self.detto_bar = self.detto_il = self.minimo = None

    def controlla(self, adesso, ts, bar, soglia):
        """Un giro. `ts`, `bar`: l'ultima lettura (bar None se la sonda non
        si legge). Ritorna l'elenco degli eventi, di solito vuoto:
        (tipo, dati) con tipo 'bassa', 'scende', 'ancora', 'rientrata',
        'muta', 'torna'. Soglia 0: avviso spento."""
        if not soglia:
            self.__init__()
            return []
        eventi = []
        if self._partita is None:
            self._partita = adesso
        leggibile = bar is not None and ts is not None
        if leggibile and adesso - ts < BUCO_MAX_S and (self.ultimo_t is None or ts > self.ultimo_t):
            if self.ultimo_t is not None and ts - self.ultimo_t > BUCO_MAX_S:
                self._sotto_da = self._peggio_da = self._sopra_da = None
            self.ultimo_t = ts
            if self.muta_detta:
                self.muta_detta = False
                eventi.append(('torna', {'bar': bar}))
            evento = self._lettura(ts, bar, soglia)
            if evento:
                eventi.append(evento)
        elif not self.muta_detta:
            # da quando non si legge: l'ultima lettura vista, o quella (vecchia) rimasta nel file
            dal = self.ultimo_t or (ts if leggibile else self._partita)
            if adesso - dal >= ORE_MUTA * 3600:
                self.muta_detta = True
                eventi.append(('muta', {'dal': dal}))
        return eventi

    def _lettura(self, ts, bar, soglia):
        if self.bassa_dal is None:
            if bar >= soglia:
                self._sotto_da = None
                return None
            if self._sotto_da is None:
                self._sotto_da = ts
            if ts - self._sotto_da < MINUTI_SOTTO * 60:
                return None
            self.bassa_dal, self.minimo = self._sotto_da, bar
            self._sotto_da = self._peggio_da = self._sopra_da = None
            return self._detto('bassa', ts, bar, soglia)

        self.minimo = min(self.minimo, bar)
        if bar >= round(soglia + RIENTRO_BAR, 4):
            self._peggio_da = None
            if self._sopra_da is None:
                self._sopra_da = ts
            if ts - self._sopra_da < MINUTI_RIENTRO * 60:
                return None
            dati = {'bar': bar, 'soglia': soglia, 'minimo': self.minimo, 'minuti': round((ts - self.bassa_dal) / 60)}
            self.bassa_dal = self.detto_bar = self.detto_il = self.minimo = self._sopra_da = None
            return ('rientrata', dati)
        self._sopra_da = None

        if bar <= round(self.detto_bar - PASSO_PEGGIO, 4):
            if self._peggio_da is None:
                self._peggio_da = ts
            if ts - self._peggio_da >= MINUTI_SOTTO * 60:
                self._peggio_da = None
                return self._detto('scende', ts, bar, soglia)
        else:
            self._peggio_da = None
        if ts - self.detto_il >= PROMEMORIA_S:
            return self._detto('ancora', ts, bar, soglia)
        return None

    def _detto(self, tipo, ts, bar, soglia):
        dati = {'bar': bar, 'soglia': soglia, 'prima': self.detto_bar, 'dal': self.bassa_dal, 'minimo': self.minimo}
        # il promemoria non sposta il gradino: una perdita lenta si vede lo stesso
        if tipo != 'ancora':
            self.detto_bar = bar
        self.detto_il = ts
        return (tipo, dati)


def in_bar(x):
    return f"{x:.2f}".replace('.', ',')


def testo_evento(tipo, dati):
    """Il messaggio (Markdown di Telegram) per un evento."""
    if tipo == 'muta':
        dal = time.strftime('%d/%m alle %H:%M', time.localtime(dati['dal']))
        return (f"⚠️ *Non riesco a leggere la pressione del riscaldamento* (sonda P17) dal {dal}: "
                f"finché non torna, l'avviso di pressione bassa non può scattare.")
    if tipo == 'torna':
        return f"✅ La pressione del riscaldamento si legge di nuovo: {in_bar(dati['bar'])} bar."
    if tipo == 'rientrata':
        ore, minuti = divmod(dati['minuti'], 60)
        durata = f"{ore} h {minuti} min" if ore else f"{minuti} min"
        return (f"✅ *Pressione del riscaldamento rientrata*: {in_bar(dati['bar'])} bar. "
                f"È stata bassa per {durata}, minimo {in_bar(dati['minimo'])} bar.")
    if tipo == 'scende':
        return (f"🚨 *La pressione del riscaldamento scende ancora: {in_bar(dati['bar'])} bar* "
                f"(sonda P17). All'avviso di prima era {in_bar(dati['prima'])}. Può essere una perdita: "
                f"controlla l'impianto.")
    if tipo == 'ancora':
        dal = time.strftime('%d/%m alle %H:%M', time.localtime(dati['dal']))
        return (f"⚠️ La pressione del riscaldamento è *ancora bassa: {in_bar(dati['bar'])} bar* "
                f"(dal {dal}, minimo {in_bar(dati['minimo'])}).")
    return (f"⚠️ *Pressione del riscaldamento bassa: {in_bar(dati['bar'])} bar* (sonda P17), "
            f"sotto {in_bar(dati['soglia'])} bar da almeno {MINUTI_SOTTO} minuti.\n"
            f"Controlla il circuito. Se scende ancora te lo ridico.")
