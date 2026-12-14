"""Il bilancio della cisterna in garage: quanto calore c'e' dentro, quanto ne
entra dal sole, quanto ne esce, e per quanti giorni basta.

La cisterna e' l'unica fonte di calore della casa. E' da circa 60 m3 (detto
dal proprietario, dicembre 2026): un grado in piu' o in meno di tutta
l'acqua sono 60 x 1,163 = ~70 kWh. Dallo storico (calore entrato nelle
giornate di sole contro quanto si e' alzata la temperatura) si ricavano
50-60 m3: i dati non bastano a correggere il numero detto, che resta quello.

  Calore nella cisterna  dalle sette sonde, dall'alto in basso (T6, T2, T10,
                         T9, T8, T7, T4), come se ognuna valesse per un
                         settimo dell'acqua. T8 e' in cortocircuito da sempre:
                         vale la media delle due vicine.
  Calore utile           solo quello sopra SOGLIA_UTILE (25 C), strato per
                         strato: la mandata alla casa va a 22-25 C, l'acqua
                         piu' fredda non scalda piu'.
  Entrato                il contacalorie della centralina (i pannelli).
  Uscito                 entrato meno quanto e' cresciuto il calore nella
                         cisterna. E' la casa PIU' le dispersioni della
                         cisterna, che non si possono separare: sul circuito
                         della casa non c'e' un contacalorie, e da giugno a
                         settembre, quando la casa non chiede niente, escono
                         comunque 41-62 kWh al giorno.

Su un giorno solo l'uscito balla (l'acqua si stratifica e le sonde la vedono
a modo loro), su una settimana o un mese torna: per questo si mostrano le
medie di 7 giorni e i mesi, mai il giorno singolo. Le temperature di fine
giorno sono le medie dell'ultima ora nei riassunti di riscaldamento.py.

Modulo senza dipendenze esterne: i dati arrivano da fuori.
"""
import datetime

VOLUME_M3 = 60
KWH_PER_M3_K = 1.163        # acqua: 4,186 kJ/(kg K) x 1000 kg/m3 / 3600 s
SOGLIA_UTILE = 25.0         # C: sotto, l'acqua non scalda piu' la casa
SONDE = ('t6', 't2', 't10', 't9', 't8', 't7', 't4')    # dall'alto, come SENSORI in riscaldamento.py
VALIDA = (-20.0, 120.0)     # fuori, la sonda e' guasta (888,8, -888,8...)
GIORNI_MEDIA = 7
MESE_STAGIONE = 9           # una stagione va dal 1 settembre al 31 agosto
MESI_ESTATE = (6, 7, 8)     # per le dispersioni: la casa non si scalda


def kwh_per_grado(volume_m3=VOLUME_M3):
    return volume_m3 * KWH_PER_M3_K


def strati(valori):
    """Le temperature delle sette sonde dall'alto, da {chiave: C}. Una sonda
    guasta o assente prende la media delle vicine (in cima e in fondo quella
    accanto); None se ne mancano piu' di due, o due di fila."""
    t = []
    for k in SONDE:
        v = valori.get(k)
        ok = isinstance(v, (int, float)) and not isinstance(v, bool) and VALIDA[0] < v < VALIDA[1]
        t.append(float(v) if ok else None)
    if sum(v is None for v in t) > 2:
        return None
    for i, v in enumerate(t):
        if v is not None:
            continue
        vicine = [t[j] for j in (i - 1, i + 1) if 0 <= j < len(t) and t[j] is not None]
        if not vicine or (len(vicine) == 1 and 0 < i < len(t) - 1):
            return None
        t[i] = sum(vicine) / len(vicine)
    return t


def calore(st, soglia=None, volume_m3=VOLUME_M3):
    """kWh nella cisterna: sopra la soglia strato per strato, o senza soglia
    rispetto a 0 C (serve solo per le differenze)."""
    k = kwh_per_grado(volume_m3) / len(st)
    if soglia is None:
        return sum(st) * k
    return sum(max(0.0, t - soglia) for t in st) * k


def valori_live(dati):
    """{chiave: valore} dalle sonde di riscaldamento.json."""
    return {s.get('chiave'): s.get('valore') for s in (dati or {}).get('sensori', []) if isinstance(s, dict)}


def fine_giorno(ore):
    """Gli strati a fine giorno dalle medie orarie di un giorno dei riassunti:
    l'ultima ora, o la penultima se nell'ultima manca qualcosa."""
    n = max((len(v) for v in ore.values() if isinstance(v, list)), default=0)
    for h in (n - 1, n - 2):
        if h < 0:
            break
        st = strati({k: (ore.get(k) or [])[h] if h < len(ore.get(k) or []) else None for k in SONDE})
        if st:
            return st
    return None


def giorni_da_riassunti(mesi):
    """{giorno: (entrato kWh o None, strati a fine giorno o None)} dai
    riassunti di riscaldamento.py: mesi = {'AAAA-MM': {'giorni':..., 'ore':...}}."""
    out = {}
    for m in mesi.values():
        giorni, ore = (m or {}).get('giorni') or {}, (m or {}).get('ore') or {}
        for g in set(giorni) | set(ore):
            s = (giorni.get(g) or {}).get('s') or {}
            entrato = (s.get('calore') or {}).get('hi')
            entrato = float(entrato) if isinstance(entrato, (int, float)) and entrato >= 0 else None
            out[g] = (entrato, fine_giorno(ore[g]) if isinstance(ore.get(g), dict) else None)
    return out


def _giorno(g):
    return datetime.date.fromisoformat(g)


def _iso(d):
    return d.isoformat()


def intervallo(giorni, da, a, volume_m3=VOLUME_M3):
    """Il bilancio dalla fine del giorno `da` alla fine del giorno `a`:
    {'giorni', 'entrato', 'uscito'} in kWh, o None se manca la fine di uno
    dei due giorni o il calore entrato di un giorno in mezzo."""
    if da >= a or not (giorni.get(da) or (None, None))[1] or not (giorni.get(a) or (None, None))[1]:
        return None
    entrato, d = 0.0, _giorno(da)
    while d < _giorno(a):
        d += datetime.timedelta(days=1)
        e = (giorni.get(_iso(d)) or (None, None))[0]
        if e is None:
            return None
        entrato += e
    n = (_giorno(a) - _giorno(da)).days
    variazione = calore(giorni[a][1], volume_m3=volume_m3) - calore(giorni[da][1], volume_m3=volume_m3)
    return {'giorni': n, 'entrato': entrato, 'uscito': entrato - variazione}


def stagione_di(g):
    """'2025-26' per un giorno fra il 1/9/2025 e il 31/8/2026."""
    d = _giorno(g)
    inizio = d.year if d.month >= MESE_STAGIONE else d.year - 1
    return f'{inizio}-{(inizio + 1) % 100:02d}'


def inizio_stagione(stagione):
    return datetime.date(int(stagione[:4]), MESE_STAGIONE, 1)


def bilancio(giorni, oggi, volume_m3=VOLUME_M3, soglia=SOGLIA_UTILE):
    """Tutto quello che serve a pagina, Telegram e Home Assistant, dai giorni
    di giorni_da_riassunti. `oggi` (ISO) e' escluso: e' ancora a meta'."""
    chiusi = sorted(g for g in giorni if g < oggi)
    con_fine = [g for g in chiusi if giorni[g][1]]
    ieri = _iso(_giorno(oggi) - datetime.timedelta(days=1))
    out = {'volume_m3': volume_m3, 'kwh_per_grado': round(kwh_per_grado(volume_m3), 1),
           'soglia_utile': soglia, 'ultimo_giorno': con_fine[-1] if con_fine else None}

    def r(x, c=0):
        return None if x is None else round(x, c) if c else round(x)

    # gli ultimi 7 giorni interi (fino a ieri), al giorno
    settimana = intervallo(giorni, _iso(_giorno(ieri) - datetime.timedelta(days=GIORNI_MEDIA)), ieri, volume_m3)
    out['ultimi_7'] = None if not settimana else {
        'da': _iso(_giorno(ieri) - datetime.timedelta(days=GIORNI_MEDIA - 1)), 'a': ieri,
        'entrato': r(settimana['entrato'] / settimana['giorni'], 1),
        'uscito': r(settimana['uscito'] / settimana['giorni'], 1)}

    # le stagioni: il calore utile a fine di ogni giorno, dal 1 settembre
    stagioni = {}
    for g in con_fine:
        s = stagione_di(g)
        stagioni.setdefault(s, []).append([(_giorno(g) - inizio_stagione(s)).days,
                                           r(calore(giorni[g][1], soglia, volume_m3))])
    out['stagioni'] = stagioni

    # lo stesso giorno degli anni prima (o il piu' vicino entro 3 giorni)
    stesso = []
    d = _giorno(oggi)
    for anni in (1, 2, 3):
        try:
            prima = d.replace(year=d.year - anni)
        except ValueError:          # 29 febbraio
            prima = d.replace(year=d.year - anni, day=28)
        for scarto in (0, -1, 1, -2, 2, -3, 3):
            g = _iso(prima + datetime.timedelta(days=scarto))
            if (giorni.get(g) or (None, None))[1]:
                st = giorni[g][1]
                stesso.append({'giorno': g, 'anni': anni, 'utile': r(calore(st, soglia, volume_m3)),
                               't_media': r(sum(st) / len(st), 1)})
                break
    out['stesso_giorno'] = stesso

    # il punto piu' basso di ogni stagione (le stagioni passate e quella in corso)
    minimi = []
    for s, punti in sorted(stagioni.items()):
        i, kwh = min(punti, key=lambda p: p[1])
        g = _iso(inizio_stagione(s) + datetime.timedelta(days=i))
        st = giorni[g][1]
        minimi.append({'stagione': s, 'giorno': g, 'utile': kwh, 't_media': r(sum(st) / len(st), 1),
                       'completa': _giorno(g) < _giorno(oggi) and len(punti) >= 330})
    out['minimi'] = minimi

    # i mesi: dalla fine del mese prima alla fine del mese (o a ieri)
    mesi = []
    for mese in sorted({g[:7] for g in chiusi}):
        primo = _giorno(mese + '-01')
        prima = _iso(primo - datetime.timedelta(days=1))
        prossimo = (primo.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
        fine = min(_iso(prossimo - datetime.timedelta(days=1)), ieri)
        b = intervallo(giorni, prima, fine, volume_m3)
        st = (giorni.get(fine) or (None, None))[1]
        mesi.append({'mese': mese, 'giorni': b['giorni'] if b else None,
                     'entrato': r(b['entrato']) if b else None, 'uscito': r(b['uscito']) if b else None,
                     'uscito_giorno': r(b['uscito'] / b['giorni'], 1) if b else None,
                     't_media_fine': r(sum(st) / len(st), 1) if st else None,
                     'utile_fine': r(calore(st, soglia, volume_m3)) if st else None})
    out['mesi'] = mesi

    estate = sorted(m['uscito_giorno'] for m in mesi
                    if m['uscito_giorno'] is not None and int(m['mese'][5:]) in MESI_ESTATE and m['giorni'] >= 25)
    out['estate_uscito_giorno'] = estate[len(estate) // 2] if estate else None
    return out


def adesso(bil, valori, volume_m3=VOLUME_M3, soglia=SOGLIA_UTILE):
    """I numeri di adesso: calore nella cisterna dalle sonde in diretta e, con
    il bilancio, per quanti giorni basta. `valori`: {chiave: C}."""
    st = strati(valori)
    if not st:
        return None
    utile = calore(st, soglia, volume_m3)
    out = {'utile': round(utile), 't_media': round(sum(st) / len(st), 1),
           'pieno': round(calore([90.0] * len(st), soglia, volume_m3))}
    sett = (bil or {}).get('ultimi_7')
    if sett and sett.get('uscito') and sett['uscito'] > 0:
        out['giorni_senza_sole'] = round(utile / sett['uscito'], 1)
        netto = sett['uscito'] - (sett.get('entrato') or 0)
        out['si_carica'] = netto <= 0
        out['giorni_col_sole'] = round(utile / netto, 1) if netto > 0 else None
    return out


def leggi_mesi(cartella, leggi_json):
    """I riassunti di tutti i mesi in una cartella: {'AAAA-MM': {...}}.
    `leggi_json(percorso)` legge un file (o ritorna None)."""
    import os
    mesi = {}
    try:
        nomi = sorted(os.listdir(cartella))
    except OSError:
        return mesi
    for nome in nomi:
        if len(nome) == 12 and nome.endswith('.json') and nome[4] == '-':
            dati = leggi_json(os.path.join(cartella, nome))
            if isinstance(dati, dict):
                mesi[nome[:7]] = dati
    return mesi
