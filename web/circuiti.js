/* Circuiti di casa - i 16 sensori Emporia sul quadro.
   I dati li prende dal cloud Emporia un servizio a parte (emporia.py), che
   li scrive in un file; il regolatore lo serve com'e' su /api/emporia. Qui si
   disegna soltanto. Emporia aggiorna ogni minuto: chiedere piu' spesso non
   serve. Toccando una riga o un riquadro si apre il grafico di quel canale
   (/api/emporia/storia, dallo storico al minuto e dalle ore che tiene
   emporia.py), con gli stessi periodi di /riscaldamento.
   Chart.js e' un <script defer>: e' gia' eseguito quando parte questo modulo. */

const $ = id => document.getElementById(id);
const INTERVALLO_MS = 20000;
const VECCHI_S = 300;           // oltre 5 minuti senza dati nuovi lo si dice

const nf0 = new Intl.NumberFormat('it-IT', { maximumFractionDigits: 0 });
const nf1 = new Intl.NumberFormat('it-IT', { minimumFractionDigits: 1, maximumFractionDigits: 1 });
const nf2 = new Intl.NumberFormat('it-IT', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const manca = v => v === null || v === undefined || Number.isNaN(v);
function watt(w) {
    if (manca(w)) return '--';
    const a = Math.abs(w);
    return (w < 0 ? '−' : '') + (a < 1000 ? nf0.format(a) + ' W' : nf1.format(a / 1000) + ' kW');
}
const kwh = v => manca(v) ? '--' : (Math.abs(v) < 10 ? nf2 : Math.abs(v) < 1000 ? nf1 : nf0).format(v) + ' kWh';
/* sotto 1 kWh in Wh: in un'ora un circuito piccolo fa pochi Wh */
const energia = v => manca(v) ? '--' : Math.abs(v) < 1 ? nf0.format(v * 1000) + ' Wh' : kwh(v);
const ora = ts => new Date(ts * 1000).toLocaleTimeString('it-IT', { hour: '2-digit', minute: '2-digit' });
function fa(secondi) {
    const m = Math.round(secondi / 60);
    return m < 60 ? m + ' min fa' : Math.floor(m / 60) + ' h ' + String(m % 60).padStart(2, '0') + ' min fa';
}
function testo(id, valore) {
    const el = $(id);
    if (el && el.textContent !== valore) el.textContent = valore;
}
function memoria(chiave, valore) {
    try {
        if (valore === undefined) return localStorage.getItem(chiave);
        localStorage.setItem(chiave, valore);
    } catch (e) { /* navigazione privata: si vive senza */ }
    return null;
}
function elemento(tag, classe, contenuto) {
    const e = document.createElement(tag);
    if (classe) e.className = classe;
    if (contenuto !== undefined) e.textContent = contenuto;
    return e;
}

/* ---------- tema, come nel pannello ---------- */
const TEMI = ['auto', 'light', 'dark'];
const NOMI_TEMA = { auto: 'automatico', light: 'chiaro', dark: 'scuro' };
let tema = TEMI.includes(memoria('tema')) ? memoria('tema') : 'auto';
function applicaTema() {
    if (tema === 'auto') delete document.documentElement.dataset.theme;
    else document.documentElement.dataset.theme = tema;
    $('btn_tema').title = 'Tema: ' + NOMI_TEMA[tema];
    $('btn_tema').setAttribute('aria-label', 'Cambia tema (ora: ' + NOMI_TEMA[tema] + ')');
}
applicaTema();
$('btn_tema').addEventListener('click', () => {
    tema = TEMI[(TEMI.indexOf(tema) + 1) % TEMI.length];
    memoria('tema', tema);
    applicaTema();
    disegnaGrafico();
});
matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => { if (tema === 'auto') disegnaGrafico(); });

/* ---------- ordine dell'elenco ---------- */
const ORDINI = {
    adesso: 'Dal circuito che consuma di più adesso (media dell’ultimo minuto).',
    oggi: 'Dal circuito che ha consumato di più da mezzanotte.',
    quadro: 'Nell’ordine dei sensori sul quadro.',
};
let ordine = Object.hasOwn(ORDINI, memoria('ordine_circuiti')) ? memoria('ordine_circuiti') : 'adesso';
let ultimi = null;

function mostraOrdine() {
    document.querySelectorAll('#filtri_ordine button').forEach(b => {
        b.classList.toggle('attivo', b.dataset.o === ordine);
        b.setAttribute('aria-pressed', b.dataset.o === ordine);
    });
    testo('nota_ordine', ORDINI[ordine]);
}
document.querySelectorAll('#filtri_ordine button').forEach(b => b.addEventListener('click', () => {
    ordine = b.dataset.o;
    memoria('ordine_circuiti', ordine);
    mostraOrdine();
    if (ultimi) mostraCircuiti(ultimi);
}));

/* ---------- avvisi ---------- */
function mostraAvvisi(d) {
    const av = [];
    if (!d) av.push(['errore', 'Il server non risponde.', 'I numeri sono gli ultimi ricevuti.']);
    else if (!d.attivo) av.push(['avviso', 'Nessun dato da Emporia.',
        'Il servizio emporia non ha ancora scritto niente: sul server, docker logs solare-emporia.']);
    else {
        if (d.errore) av.push(['errore', 'Emporia non risponde.',
            d.errore + (d.errore_dal ? ' (dalle ' + ora(d.errore_dal) + ')' : '')]);
        else if (d.aggiornato && d.adesso - d.aggiornato > VECCHI_S)
            av.push(['avviso', 'Dati vecchi.', 'Ultimo aggiornamento ' + fa(d.adesso - d.aggiornato) + '.']);
    }
    const box = $('avvisi');
    const firma = JSON.stringify(av);
    if (box.dataset.firma === firma) return;
    box.dataset.firma = firma;
    box.textContent = '';
    av.forEach(([gravita, titolo, dettaglio]) => {
        const el = elemento('div', 'avviso');
        el.dataset.g = gravita;
        el.append(elemento('b', '', titolo), ' ' + dettaglio);
        box.appendChild(el);
    });
}

/* ---------- numeri e elenco ---------- */
function mostraCircuiti(d) {
    const circuiti = d.circuiti || [];
    const generale = d.generale || {}, altro = d.non_misurato || {};
    const somma = circuiti.reduce((a, c) => a + (c.w || 0), 0);
    testo('v_generale', watt(generale.w));
    testo('v_circuiti', circuiti.length ? watt(somma) : '--');
    testo('v_altro', watt(altro.w));
    testo('v_oggi', manca(generale.kwh_oggi) ? '--' : nf1.format(generale.kwh_oggi));
    testo('eta', d.misura ? 'misura delle ' + ora(d.misura) : '');

    const righe = circuiti.map(c => ({ ...c, altro: false }));
    if (!manca(altro.w) || !manca(altro.kwh_oggi))
        righe.push({ nome: 'Non misurati', w: altro.w, kwh_oggi: altro.kwh_oggi, canale: '99', altro: true });
    const perOggi = ordine === 'oggi';
    const valore = r => (perOggi ? r.kwh_oggi : r.w) || 0;
    if (ordine === 'quadro') righe.sort((a, b) => Number(a.canale) - Number(b.canale));
    else righe.sort((a, b) => valore(b) - valore(a));
    const scala = Math.max(perOggi ? 0.1 : 50, ...righe.map(r => Math.abs(valore(r))));
    const totale = perOggi ? generale.kwh_oggi : generale.w;

    const elenco = $('circuiti');
    elenco.textContent = '';
    if (!righe.length) {
        elenco.appendChild(elemento('li', 'vuoto', 'Ancora nessun circuito.'));
        return;
    }
    righe.forEach(r => {
        const li = elemento('li', (r.altro ? 'altro' : '') + (!perOggi && Math.abs(r.w || 0) < 5 ? ' fermo' : ''));
        const riga = elemento('button', 'riga');
        riga.type = 'button';
        riga.dataset.canale = r.altro ? 'altro' : r.canale;
        riga.setAttribute('aria-label', r.nome + ': ' + watt(r.w) + ' adesso, ' + kwh(r.kwh_oggi) + ' oggi. Apri il grafico');
        const nome = elemento('span', 'nome', r.nome);
        if (totale > 0 && !manca(valore(r))) {
            const quota = Math.max(0, valore(r)) / totale * 100;
            nome.appendChild(elemento('small', '', (quota > 0 && quota < 1 ? '<1' : nf0.format(quota)) + '% del generale'));
        }
        const barra = elemento('span', 'barra');
        const pieno = elemento('i');
        pieno.style.width = Math.min(100, Math.abs(valore(r)) / scala * 100) + '%';
        barra.appendChild(pieno);
        const v = elemento('span', 'valore', perOggi ? kwh(r.kwh_oggi) : watt(r.w));
        v.appendChild(elemento('small', '', perOggi ? watt(r.w) + ' adesso' : kwh(r.kwh_oggi) + ' oggi'));
        riga.append(nome, barra, v);
        li.appendChild(riga);
        elenco.appendChild(li);
    });
    segnaScelto();
}

async function aggiorna() {
    let d;
    try {
        const r = await fetch('/api/emporia', { cache: 'no-store' });
        if (!r.ok) throw new Error(r.status);
        d = await r.json();
    } catch (e) {
        mostraAvvisi(null);
        return;
    }
    mostraAvvisi(d);
    if (d.attivo && d.circuiti) { ultimi = d; mostraCircuiti(d); }
    testo('piede_ora', 'controllato alle ' + new Date().toLocaleTimeString('it-IT'));
}

/* ---------- grafico di un canale ----------
   Un <dialog>: l'elenco sotto si riordina ogni 20 secondi e un grafico dentro
   una riga salterebbe di posto. Il tasto Indietro del telefono lo chiude.
   I periodi sono quelli di /riscaldamento: 1 e 6 ore, giorno e 7 giorni dallo
   storico al minuto; 30 giorni e mese (medie di ogni ora), 12 mesi, anno e
   tutto (i kWh di ogni giorno, a colonne) dalle ore che emporia.py copia dal
   cloud. Mese e anno sono quelli del calendario. Giorno, 7 e 30 giorni e 12
   mesi si sfogliano all'indietro di tanti giorni, il mese di mese in mese,
   l'anno di anno in anno (fineGiorno e' un giorno dentro l'ultimo del
   grafico; null: fino ad adesso). */
const PERIODI = {
    '1h': { quando: 'nell’ultima ora', passo: 'media di ogni minuto', tacca: 600 },
    '6h': { quando: 'nelle ultime 6 ore', passo: 'media di ogni minuto', tacca: 3600 },
    oggi: { quando: 'oggi', prima: 'quel giorno', passo: 'media ogni 5 minuti', tacca: 3 * 3600, giorni: 1 },
    '7g': { quando: 'negli ultimi 7 giorni', prima: 'in quei 7 giorni', passo: 'media di ogni mezz’ora', tacca: 86400, giorni: 7 },
    '30g': { quando: 'negli ultimi 30 giorni', prima: 'in quei 30 giorni', passo: 'media di ogni ora', giorni: 30 },
    mese: { quando: 'questo mese', prima: 'in quel mese', passo: 'media di ogni ora', calendario: 'mese' },
    anno: { quando: 'negli ultimi 12 mesi', prima: 'in quei 12 mesi', passo: 'i kWh di ogni giorno', giorni: 365 },
    anno_solare: { quando: 'quest’anno', prima: 'in quell’anno', passo: 'i kWh di ogni giorno', calendario: 'anno' },
    tutto: { quando: 'in tutto lo storico', passo: 'i kWh di ogni giorno' },
};
const LUNGO = p => ['30g', 'mese', 'anno', 'anno_solare', 'tutto'].includes(p);
const GIORNALIERO = p => ['anno', 'anno_solare', 'tutto'].includes(p);
/* si sfogliano: tanti giorni per volta, oppure di mese in mese e di anno in anno */
const SFOGLIABILE = p => !!(PERIODI[p].giorni || PERIODI[p].calendario);
const DESCRIZIONI = {
    generale: 'Il sensore sul generale',
    circuiti: 'La somma dei 16 circuiti',
    altro: 'Il generale meno i 16 circuiti',
};
const GRAFICO_OGNI_MS = 60000;
let periodo = Object.hasOwn(PERIODI, memoria('periodo_grafico')) ? memoria('periodo_grafico') : '1h';
let fineGiorno = null;      // 'AAAA-MM-GG' sfogliando il passato
let scelto = null;          // canale del grafico aperto
let storia = null;          // ultima risposta di /api/emporia/storia
let grafico = null;
let timerGrafico = null;
let richiesta = 0;
const dialogo = $('dialogo');

function colori() {
    const c = getComputedStyle(document.documentElement);
    const v = n => c.getPropertyValue(n).trim();
    return { casa: v('--casa'), neutro: v('--neutro'), testo3: v('--testo-3'), griglia: v('--griglia'), asse: v('--asse') };
}
const alfa = (hex, a) => hex + Math.round(a * 255).toString(16).padStart(2, '0');

const due = n => String(n).padStart(2, '0');
const isoGiorno = x => `${x.getFullYear()}-${due(x.getMonth() + 1)}-${due(x.getDate())}`;
const giorno = ts => new Date(ts * 1000).toLocaleDateString('it-IT', { weekday: 'short', day: 'numeric' });
const dataBreve = ts => new Date(ts * 1000).toLocaleDateString('it-IT', { day: 'numeric', month: 'short' });
const dataAnno = ts => new Date(ts * 1000).toLocaleDateString('it-IT', { day: 'numeric', month: 'short', year: 'numeric' });
function durata(secondi) {
    const m = Math.round(secondi / 60);
    if (m < 60) return m + ' min';
    if (m >= 72 * 60) return nf0.format(Math.round(m / 60)) + ' h';
    return Math.floor(m / 60) + ' h' + (m % 60 ? ' ' + String(m % 60).padStart(2, '0') + ' min' : '');
}
function quandoPeriodo(d) {
    const p = PERIODI[d.periodo];
    return d.passato && p.prima ? p.prima : p.quando;
}
/* quando e' successo un minimo o un picco */
function quandoT(d, t) {
    if (manca(t)) return '';
    if (GIORNALIERO(d.periodo)) return ' (' + dataAnno(t) + ')';
    if (d.periodo === '30g' || d.periodo === 'mese') return ' (' + dataBreve(t) + ' ' + ora(t) + ')';
    if (d.periodo === '7g') return ' (' + giorno(t) + ' ' + ora(t) + ')';
    return ' alle ' + ora(t);
}

function nomeCanale(canale) {
    if (canale === 'generale') return 'Generale';
    if (canale === 'altro') return 'Non misurati';
    if (canale === 'circuiti') return 'I 16 circuiti';
    const c = (ultimi?.circuiti || []).find(x => x.canale === canale);
    return c ? c.nome : 'Circuito ' + canale;
}
function segnaScelto() {
    document.querySelectorAll('[data-canale]').forEach(b => b.classList.toggle('scelto', b.dataset.canale === scelto));
}
function mostraPeriodo() {
    document.querySelectorAll('#g_periodi button').forEach(b => {
        b.classList.toggle('attivo', b.dataset.p === periodo);
        b.setAttribute('aria-pressed', b.dataset.p === periodo);
    });
}
/* un giorno o 7 giorni di prima dello storico al minuto vengono dalle ore */
function passoTesto() {
    const d = storia?.periodo === periodo ? storia : null;
    if (d && !LUNGO(periodo) && d.passo >= 3600) return 'media di ogni ora';
    return PERIODI[periodo].passo;
}
const sottotitolo = () => testo('g_sotto', (DESCRIZIONI[scelto] || 'Circuito ' + scelto) + ' · ' + passoTesto());

/* ---------- sfogliare il passato ---------- */
function etichettaFinestra(d) {
    const a = new Date(d.inizio * 1000), b = new Date((d.fine - 1) * 1000);
    if (d.periodo === 'oggi') {
        const t = a.toLocaleDateString('it-IT', { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' });
        return d.passato ? t : 'oggi, ' + t;
    }
    /* dal giorno del server, non dall'orologio del browser: va bene in ogni fuso */
    if (d.periodo === 'mese') return new Date(d.giorno_fine + 'T12:00:00').toLocaleDateString('it-IT', { month: 'long', year: 'numeric' });
    if (d.periodo === 'anno_solare') return d.giorno_fine.slice(0, 4);
    const conAnno = { day: 'numeric', month: 'short', year: 'numeric' };
    return a.toLocaleDateString('it-IT', a.getFullYear() === b.getFullYear() ? { day: 'numeric', month: 'short' } : conAnno)
        + ' – ' + b.toLocaleDateString('it-IT', conAnno);
}
function mostraSfoglia() {
    const si = SFOGLIABILE(periodo);
    $('g_sfoglia').hidden = !si;
    if (!si) return;
    const d = storia?.periodo === periodo ? storia : null;
    testo('g_quando', d ? etichettaFinestra(d) : '…');
    /* indietro fino al primo giorno coi dati */
    $('g_prima').disabled = !d || !d.primo_giorno || isoGiorno(new Date(d.inizio * 1000)) <= d.primo_giorno;
    $('g_dopo').disabled = !fineGiorno;
    $('g_oggi').hidden = !fineGiorno;
}
function sfoglia(verso) {
    const { giorni, calendario } = PERIODI[periodo];
    if (!giorni && !calendario) return;
    const da = fineGiorno || storia?.giorno_fine || isoGiorno(new Date()), oggi = isoGiorno(new Date());
    if (calendario) {
        /* il mese o l'anno prima o dopo: basta un giorno dentro, il server
           arriva fino all'ultimo. Si conta a mano: setMonth salta dal 31. */
        let a = +da.slice(0, 4), m = +da.slice(5, 7) + verso;
        if (calendario === 'anno') { a += verso; m = 1; }
        if (m < 1) { m = 12; a--; } else if (m > 12) { m = 1; a++; }
        const nuovo = `${a}-${due(m)}-01`, n = calendario === 'anno' ? 4 : 7;
        fineGiorno = nuovo.slice(0, n) >= oggi.slice(0, n) ? null : nuovo;
    } else {
        /* a mezzogiorno: col cambio dell'ora il giorno resta quello */
        const x = new Date(da + 'T12:00:00');
        x.setDate(x.getDate() + verso * giorni);
        const nuovo = isoGiorno(x);
        fineGiorno = nuovo >= oggi ? null : nuovo;
    }
    mostraSfoglia();
    caricaStoria();
}
$('g_prima').addEventListener('click', () => sfoglia(-1));
$('g_dopo').addEventListener('click', () => sfoglia(1));
$('g_oggi').addEventListener('click', () => { fineGiorno = null; mostraSfoglia(); caricaStoria(); });

function apriGrafico(canale) {
    scelto = canale;
    storia = null;
    fineGiorno = null;
    segnaScelto();
    mostraPeriodo();
    mostraSfoglia();
    testo('g_nome', nomeCanale(canale));
    sottotitolo();
    ['g_n1', 'g_n2', 'g_n3', 'g_n4'].forEach(id => testo(id, '--'));
    testo('g_nota', '');
    $('g_tabella').textContent = '';
    $('g_vuoto').hidden = true;
    grafico?.destroy();
    grafico = null;
    if (!dialogo.open) {
        dialogo.showModal();
        history.pushState({ grafico: canale }, '');
    }
    caricaStoria();
    clearInterval(timerGrafico);
    timerGrafico = setInterval(aggiornaGrafico, GRAFICO_OGNI_MS);
}
/* ogni minuto, ma il passato non cambia */
function aggiornaGrafico() {
    if (!fineGiorno) caricaStoria();
}

dialogo.addEventListener('close', () => {
    const chiuso = scelto;
    clearInterval(timerGrafico);
    richiesta++;                    // una risposta in arrivo non serve piu'
    $('suggerimento').hidden = true;
    grafico?.destroy();
    grafico = null;
    scelto = null;
    segnaScelto();
    /* l'elenco puo' essere stato ridisegnato: il fuoco torna sulla riga nuova */
    document.querySelector(`#circuiti [data-canale="${chiuso}"], .riquadri [data-canale="${chiuso}"]`)?.focus({ preventScroll: true });
    if (history.state?.grafico) history.back();
});
addEventListener('popstate', () => { if (dialogo.open) dialogo.close(); });
$('g_chiudi').addEventListener('click', () => dialogo.close());
dialogo.addEventListener('click', e => { if (e.target === dialogo) dialogo.close(); });   // fuori dal riquadro
document.addEventListener('click', e => {
    const b = e.target.closest('button[data-canale]');
    if (b && !dialogo.contains(b)) apriGrafico(b.dataset.canale);
});
document.querySelectorAll('#g_periodi button').forEach(b => b.addEventListener('click', () => {
    if (b.dataset.p === periodo) return;
    periodo = b.dataset.p;
    if (!SFOGLIABILE(periodo)) fineGiorno = null;       // 1 ora, 6 ore e tutto arrivano ad adesso
    memoria('periodo_grafico', periodo);
    mostraPeriodo();
    sottotitolo();
    mostraSfoglia();
    caricaStoria();         // il grafico di prima resta, piu' chiaro, finche' arriva il nuovo
}));
/* ricaricando la pagina col grafico aperto resta lo stato nella cronologia */
if (history.state?.grafico) history.replaceState(null, '');

async function caricaStoria() {
    if (!scelto) return;
    const n = ++richiesta;
    $('g_area').classList.add('carica');        // si tiene il disegno di prima, piu' chiaro
    const fine = fineGiorno && SFOGLIABILE(periodo) ? '&fine=' + fineGiorno : '';
    let d = null;
    try {
        const r = await fetch(`/api/emporia/storia?canale=${encodeURIComponent(scelto)}&periodo=${periodo}${fine}`, { cache: 'no-store' });
        if (r.ok) d = await r.json();
    } catch (e) { /* sotto si dice */ }
    if (n !== richiesta) return;                // nel frattempo e' cambiato canale, periodo o giorno
    $('g_area').classList.remove('carica');
    if (!d || !d.success) {
        testo('g_nota', 'Il server non risponde: riprovo fra un minuto.');
        return;
    }
    storia = d;
    if (!d.passato) fineGiorno = null;          // arriva a oggi: si aggiorna ogni minuto
    mostraStoria();
    mostraSfoglia();
}

function numeri(coppie) {
    coppie.forEach(([v, cosa], i) => { testo('g_n' + (i + 1), v); testo('g_n' + (i + 1) + '_cosa', cosa); });
}

function mostraStoria() {
    const d = storia, s = d.statistiche || {};
    testo('g_nome', d.nome);
    sottotitolo();
    const punta = d.passo >= 3600 ? 'ora di punta' : 'picco';
    if (LUNGO(d.periodo)) {
        numeri([
            [energia(s.kwh), quandoPeriodo(d)],
            [energia(s.kwh_giorno), 'in media al giorno'],
            [energia(s.giorno_max_kwh), 'giorno di più consumo' + (manca(s.giorno_max_t) ? '' : ', ' + dataAnno(s.giorno_max_t))],
            [watt(s.media_w), 'potenza media'],
        ]);
    } else if (d.passato) {
        numeri([
            [energia(s.kwh), quandoPeriodo(d)],
            [watt(s.media_w), 'media'],
            [watt(s.minimo_w), 'minimo' + quandoT(d, s.minimo_t)],
            [watt(s.picco_w), punta + (s.picco_w > 0 ? quandoT(d, s.picco_t) : '')],
        ]);
    } else {
        numeri([
            [watt(s.adesso_w), 'adesso'],
            [watt(s.media_w), 'media'],
            [watt(s.picco_w), punta + (s.picco_w > 0 ? quandoT(d, s.picco_t) : '')],
            [energia(s.kwh), quandoPeriodo(d)],
        ]);
    }
    const vuoto = !d.punti.some(p => !manca(p[1]));
    $('g_vuoto').hidden = !vuoto;
    const mancano = (s.minuti_attesi || 0) - (s.minuti || 0);
    let nota = '';
    if (!vuoto && d.mancano_giorni > 0)
        nota = (d.mancano_giorni === 1 ? 'Manca un giorno' : 'Mancano ' + d.mancano_giorni + ' giorni') + ' di dati: nel grafico sono buchi.';
    else if (!vuoto && mancano > 0)
        nota = (mancano === 1 ? 'Manca un minuto' : 'Mancano ' + (mancano < 120 ? mancano + ' minuti' : durata(mancano * 60))) + ' di dati: nel grafico sono buchi.';
    const dalleOre = (d.giorni_ore || []).length;
    if (!LUNGO(d.periodo) && dalleOre)
        nota += (nota ? ' ' : '') + 'Il cloud tiene i minuti solo per 7 giorni: ' + (d.passo >= 3600 ? 'per questo periodo'
            : 'per ' + (dalleOre === 1 ? 'un giorno' : dalleOre + ' giorni')) + ' ci sono le medie di ogni ora.';
    if (d.copia_in_corso && (vuoto || LUNGO(d.periodo) || d.passato))
        nota += (nota ? ' ' : '') + 'Lo storico delle ore si sta ancora copiando dal cloud Emporia, dal mese più recente indietro fino a settembre 2022: i giorni che mancano arrivano da soli.';
    testo('g_nota', nota);
    disegnaGrafico();
    tabellaStoria();
}

/* il valore di un punto: i kWh di un giorno, altrimenti la potenza */
const valore = v => storia.passo >= 86400 ? energia(v) : watt(v);
const etichettaOra = (t, passo) => {
    if (passo >= 86400) return new Date(t * 1000).toLocaleDateString('it-IT', { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' });
    if (passo >= 3600 && storia?.periodo !== 'oggi') return dataBreve(t) + ' ' + ora(t) + '–' + ora(t + passo);
    const base = storia?.periodo === '7g' ? giorno(t) + ' ' + ora(t) : ora(t);
    return passo > 60 ? base + '–' + ora(t + passo) : base;
};
const nomeValore = () => storia.passo >= 86400 ? 'Consumo' : storia.passo > 60 ? 'Media' : 'Potenza';
/* il passo di un punto: nei giorni che vengono dalle ore (senza minuti), un'ora */
const passoDi = t => (storia.giorni_ore || []).includes(isoGiorno(new Date(t * 1000))) ? 3600 : storia.passo;

function tabellaStoria() {
    const t = $('g_tabella');
    t.textContent = '';
    const testa = t.createTHead().insertRow();
    [storia.passo >= 86400 ? 'Giorno' : 'Ora', nomeValore()].forEach(x => testa.appendChild(elemento('th', '', x)));
    const corpo = t.createTBody();
    /* nei periodi lunghi solo i punti coi dati (i buchi sono segni per il grafico) */
    const punti = LUNGO(storia.periodo) ? storia.punti.filter(p => !manca(p[1])) : storia.punti;
    [...punti].reverse().forEach(([ts, v]) => {
        const r = corpo.insertRow();
        r.insertCell().textContent = etichettaOra(ts, passoDi(ts));
        r.insertCell().textContent = valore(v);
    });
}

/* tacche "tonde" dell'asse: ogni 10 minuti, ogni ora, ogni 3 ore da
   mezzanotte, ogni giorno, ogni 5 giorni, ogni mese (o 3). Si contano ore,
   giorni e mesi dell'orologio: col cambio dell'ora restano al posto giusto. */
function tacche(d) {
    let passo = PERIODI[d.periodo].tacca;
    const out = [];
    const da = () => new Date(d.inizio * 1000);
    if (d.periodo === 'oggi') {
        if (innerWidth < 480) passo = 6 * 3600;
        for (let h = 0; h <= 24; h += passo / 3600) {
            const t = da();
            t.setHours(h, 0, 0, 0);
            out.push({ value: t.getTime() / 1000 });
        }
        return out;
    }
    if (d.periodo === '7g' || d.periodo === '30g' || d.periodo === 'mese') {
        const ogni = d.periodo === '7g' ? 1 : innerWidth < 480 ? 10 : 5;
        for (let g = 0; ; g += ogni) {
            const t = da();
            t.setDate(t.getDate() + g);
            if (t.getTime() / 1000 > d.fine) break;
            out.push({ value: t.getTime() / 1000 });
        }
        return out;
    }
    if (GIORNALIERO(d.periodo)) {
        const ogni = d.fine - d.inizio > 450 * 86400 || innerWidth < 480 ? 3 : 1;
        const t = da();
        t.setDate(1);
        if (t.getTime() / 1000 < d.inizio) t.setMonth(t.getMonth() + 1);
        for (; t.getTime() / 1000 <= d.fine; t.setMonth(t.getMonth() + 1))
            if (t.getMonth() % ogni === 0) out.push({ value: t.getTime() / 1000 });
        return out;
    }
    for (let t = Math.ceil(d.inizio / passo) * passo; t <= d.fine; t += passo) out.push({ value: t });
    return out;
}
function etichettaTacca(d, t) {
    if (d.periodo === '7g') return t >= d.fine ? '' : giorno(t);
    if (d.periodo === '30g' || d.periodo === 'mese') return t >= d.fine ? '' : dataBreve(t);
    if (GIORNALIERO(d.periodo)) {
        const x = new Date(t * 1000);
        const mese = x.toLocaleDateString('it-IT', { month: 'short' });
        return x.getMonth() === 0 ? mese + ' ' + x.getFullYear() : mese;
    }
    return d.periodo === 'oggi' && t >= d.fine ? '24:00' : ora(t);
}

const mirino = {
    id: 'mirino',
    afterDatasetsDraw(chart) {
        const attivi = chart.tooltip?.getActiveElements?.() || [];
        if (!attivi.length) return;
        const { ctx, chartArea } = chart;
        ctx.save();
        ctx.strokeStyle = colori().asse;
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(attivi[0].element.x, chartArea.top);
        ctx.lineTo(attivi[0].element.x, chartArea.bottom);
        ctx.stroke();
        ctx.restore();
    }
};

function suggerimento({ chart, tooltip }) {
    const box = $('suggerimento');
    const p = tooltip?.dataPoints?.[0];
    if (!tooltip || tooltip.opacity === 0 || !p || manca(p.parsed.y)) { box.hidden = true; return; }
    box.textContent = '';
    box.appendChild(elemento('div', 'titolo', etichettaOra(p.raw.t, passoDi(p.raw.t))));
    const voce = elemento('div', 'voce');
    const tinta = elemento('i', 'tinta linea');
    tinta.style.background = p.dataset.borderColor === 'transparent' ? p.dataset.backgroundColor : p.dataset.borderColor;
    voce.append(tinta, storia.passo >= 86400 ? 'nel giorno' : storia.passo > 60 ? 'media' : storia.nome, elemento('b', '', valore(p.parsed.y)));
    box.appendChild(voce);
    box.hidden = false;
    const r = chart.canvas.getBoundingClientRect();
    const x = r.left + tooltip.caretX, y = r.top + tooltip.caretY;
    const w = box.offsetWidth, h = box.offsetHeight;
    box.style.left = Math.max(8, Math.min(innerWidth - w - 8, x + (x + w + 24 > innerWidth ? -w - 14 : 14))) + 'px';
    box.style.top = Math.max(8, Math.min(innerHeight - h - 8, y - h / 2)) + 'px';
}

function disegnaGrafico() {
    if (!storia || !dialogo.open || !window.Chart) return;
    const d = storia, col = colori();
    const tinta = d.canale === 'altro' ? col.neutro : col.casa;
    const colonne = d.passo >= 86400;               // i kWh di ogni giorno
    const sposta = colonne ? 43200 : 0;             // una colonna a mezzogiorno, in mezzo al suo giorno
    const valori = d.punti.map(p => p[1]).filter(v => !manca(v));
    const inKw = !colonne && Math.max(0, ...valori.map(Math.abs)) >= 2000;
    grafico?.destroy();
    grafico = new Chart($('g_canvas'), {
        type: 'line',
        data: { datasets: [{
            type: colonne ? 'bar' : 'line', label: d.nome,
            data: d.punti.map(([x, y]) => ({ x: x + sposta, y, t: x })),
            borderColor: colonne ? 'transparent' : tinta, backgroundColor: colonne ? tinta : alfa(tinta, .22),
            fill: colonne ? false : 'origin', borderWidth: colonne ? 0 : LUNGO(d.periodo) ? 1.5 : 2,
            borderRadius: colonne ? 2 : 0, barPercentage: .8, categoryPercentage: 1,
            pointRadius: 0, pointHoverRadius: colonne ? 0 : 4, pointHoverBorderWidth: 2,
            pointHoverBackgroundColor: tinta, tension: 0, spanGaps: false,
        }] },
        options: {
            responsive: true, maintainAspectRatio: false, animation: false,
            interaction: { mode: 'nearest', axis: 'x', intersect: false },
            plugins: { legend: { display: false }, tooltip: { enabled: false, external: suggerimento } },
            scales: {
                x: { type: 'linear', min: d.inizio, max: d.fine, offset: false,
                     afterBuildTicks: asse => { asse.ticks = tacche(d); },
                     ticks: { color: col.testo3, font: { size: 11 }, maxRotation: 0, autoSkip: false,
                              callback: v => etichettaTacca(d, v) },
                     grid: { display: d.periodo === '7g' || LUNGO(d.periodo), color: col.griglia, drawTicks: false },
                     border: { color: col.asse } },
                /* un circuito fermo a pochi W: asse almeno fino a 10 W, tacche intere */
                y: { beginAtZero: true, suggestedMax: colonne || inKw ? undefined : 10,
                     title: { display: true, text: colonne ? 'kWh' : inKw ? 'kW' : 'W', color: col.testo3, font: { size: 11 } },
                     ticks: { color: col.testo3, font: { size: 11 }, maxTicksLimit: 5, precision: colonne ? undefined : 0,
                              callback: v => colonne ? (Math.abs(v) < 10 ? nf1 : nf0).format(v) : inKw ? nf1.format(v / 1000) : nf0.format(v) },
                     grid: { color: col.griglia, drawTicks: false }, border: { display: false } },
            },
        },
        plugins: [mirino],
    });
    const cosa = colonne ? 'Consumo di ogni giorno' : 'Potenza';
    $('g_canvas').setAttribute('aria-label', `${cosa} di ${d.nome} ${quandoPeriodo(d)}: i numeri sono nella tabella sotto`);
}
addEventListener('scroll', () => { $('suggerimento').hidden = true; }, { passive: true });
dialogo.addEventListener('scroll', () => { $('suggerimento').hidden = true; }, { passive: true });

/* ---------- avvio e ritmo: a pagina nascosta non si chiede niente ---------- */
mostraOrdine();
mostraPeriodo();
aggiorna();
let timer = null;
function avvia() { clearInterval(timer); timer = setInterval(aggiorna, INTERVALLO_MS); }
document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
        clearInterval(timer);
        clearInterval(timerGrafico);
        return;
    }
    aggiorna();
    avvia();
    if (scelto) {
        aggiornaGrafico();
        clearInterval(timerGrafico);
        timerGrafico = setInterval(aggiornaGrafico, GRAFICO_OGNI_MS);
    }
});
if (!document.hidden) avvia();
