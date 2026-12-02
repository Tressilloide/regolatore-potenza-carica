/* Circuiti di casa - i 16 sensori Emporia sul quadro.
   I dati li prende dal cloud Emporia un servizio a parte (emporia.py), che
   li scrive in un file; il regolatore lo serve com'e' su /api/emporia. Qui si
   disegna soltanto. Emporia aggiorna ogni minuto: chiedere piu' spesso non
   serve. Toccando una riga o un riquadro si apre il grafico di quel canale
   (/api/emporia/storia, dallo storico al minuto che tiene emporia.py).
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
const kwh = v => manca(v) ? '--' : (Math.abs(v) < 10 ? nf2 : nf1).format(v) + ' kWh';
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
   una riga salterebbe di posto. Il tasto Indietro del telefono lo chiude. */
const PERIODI = {
    '1h': { quando: 'nell’ultima ora', passo: 'media di ogni minuto', tacca: 600 },
    '6h': { quando: 'nelle ultime 6 ore', passo: 'media di ogni minuto', tacca: 3600 },
    oggi: { quando: 'oggi', passo: 'media ogni 5 minuti', tacca: 3 * 3600 },
};
const DESCRIZIONI = {
    generale: 'Il sensore sul generale',
    circuiti: 'La somma dei 16 circuiti',
    altro: 'Il generale meno i 16 circuiti',
};
const GRAFICO_OGNI_MS = 60000;
let periodo = Object.hasOwn(PERIODI, memoria('periodo_grafico')) ? memoria('periodo_grafico') : '1h';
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

const sottotitolo = () => testo('g_sotto', (DESCRIZIONI[scelto] || 'Circuito ' + scelto) + ' · ' + PERIODI[periodo].passo);

function apriGrafico(canale) {
    scelto = canale;
    storia = null;
    segnaScelto();
    mostraPeriodo();
    testo('g_nome', nomeCanale(canale));
    sottotitolo();
    ['g_adesso', 'g_media', 'g_picco', 'g_kwh'].forEach(id => testo(id, '--'));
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
    timerGrafico = setInterval(caricaStoria, GRAFICO_OGNI_MS);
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
    memoria('periodo_grafico', periodo);
    mostraPeriodo();
    sottotitolo();
    caricaStoria();         // il grafico di prima resta, piu' chiaro, finche' arriva il nuovo
}));
/* ricaricando la pagina col grafico aperto resta lo stato nella cronologia */
if (history.state?.grafico) history.replaceState(null, '');

async function caricaStoria() {
    if (!scelto) return;
    const n = ++richiesta;
    $('g_area').classList.add('carica');        // si tiene il disegno di prima, piu' chiaro
    let d = null;
    try {
        const r = await fetch(`/api/emporia/storia?canale=${encodeURIComponent(scelto)}&periodo=${periodo}`, { cache: 'no-store' });
        if (r.ok) d = await r.json();
    } catch (e) { /* sotto si dice */ }
    if (n !== richiesta) return;                // nel frattempo e' cambiato canale o periodo
    $('g_area').classList.remove('carica');
    if (!d || !d.success) {
        testo('g_nota', 'Il server non risponde: riprovo fra un minuto.');
        return;
    }
    storia = d;
    mostraStoria();
}

function mostraStoria() {
    const d = storia, s = d.statistiche || {};
    testo('g_nome', d.nome);
    testo('g_adesso', watt(s.adesso_w));
    testo('g_media', watt(s.media_w));
    testo('g_picco', watt(s.picco_w));
    testo('g_picco_quando', manca(s.picco_t) || !(s.picco_w > 0) ? 'picco' : 'picco alle ' + ora(s.picco_t));
    testo('g_kwh', energia(s.kwh));
    testo('g_kwh_quando', PERIODI[d.periodo].quando);
    const vuoto = !d.punti.some(p => !manca(p[1]));
    $('g_vuoto').hidden = !vuoto;
    const mancano = (s.minuti_attesi || 0) - (s.minuti || 0);
    let nota = '';
    if (!vuoto && mancano > 0)
        nota = 'Mancano ' + (mancano === 1 ? 'un minuto' : mancano + ' minuti') + ' di dati: nel grafico sono buchi.';
    testo('g_nota', nota);
    disegnaGrafico();
    tabellaStoria();
}

const intervallo = (t, passo) => passo > 60 ? ora(t) + '–' + ora(t + passo) : ora(t);

function tabellaStoria() {
    const t = $('g_tabella');
    t.textContent = '';
    const testa = t.createTHead().insertRow();
    ['Ora', storia.passo > 60 ? 'Media' : 'Potenza'].forEach(x => testa.appendChild(elemento('th', '', x)));
    const corpo = t.createTBody();
    [...storia.punti].reverse().forEach(([ts, w]) => {
        const r = corpo.insertRow();
        r.insertCell().textContent = intervallo(ts, storia.passo);
        r.insertCell().textContent = watt(w);
    });
}

/* tacche "tonde" dell'asse: ogni 10 minuti, ogni ora, ogni 3 ore da mezzanotte.
   Per oggi si contano le ore dell'orologio: col cambio dell'ora il giorno
   dura 23 o 25 ore e le tacche restano sulle ore giuste. */
function tacche(d) {
    let passo = PERIODI[d.periodo].tacca;
    const out = [];
    if (d.periodo === 'oggi') {
        if (innerWidth < 480) passo = 6 * 3600;
        for (let h = 0; h <= 24; h += passo / 3600) {
            const t = new Date(d.inizio * 1000);
            t.setHours(h, 0, 0, 0);
            out.push({ value: t.getTime() / 1000 });
        }
        return out;
    }
    for (let t = Math.ceil(d.inizio / passo) * passo; t <= d.fine; t += passo) out.push({ value: t });
    return out;
}
const etichettaTacca = (d, t) => d.periodo === 'oggi' && t >= d.fine ? '24:00' : ora(t);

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
    box.appendChild(elemento('div', 'titolo', intervallo(p.parsed.x, storia.passo)));
    const voce = elemento('div', 'voce');
    const tinta = elemento('i', 'tinta linea');
    tinta.style.background = p.dataset.borderColor;
    voce.append(tinta, storia.passo > 60 ? 'media' : storia.nome, elemento('b', '', watt(p.parsed.y)));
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
    const valori = d.punti.map(p => p[1]).filter(v => !manca(v));
    const inKw = Math.max(0, ...valori.map(Math.abs)) >= 2000;
    grafico?.destroy();
    grafico = new Chart($('g_canvas'), {
        type: 'line',
        data: { datasets: [{
            label: d.nome, data: d.punti.map(([x, y]) => ({ x, y })),
            borderColor: tinta, backgroundColor: alfa(tinta, .22), fill: 'origin',
            borderWidth: 2, pointRadius: 0, pointHoverRadius: 4, pointHoverBorderWidth: 2,
            pointHoverBackgroundColor: tinta, tension: 0, spanGaps: false,
        }] },
        options: {
            responsive: true, maintainAspectRatio: false, animation: false,
            interaction: { mode: 'nearest', axis: 'x', intersect: false },
            plugins: { legend: { display: false }, tooltip: { enabled: false, external: suggerimento } },
            scales: {
                x: { type: 'linear', min: d.inizio, max: d.fine,
                     afterBuildTicks: asse => { asse.ticks = tacche(d); },
                     ticks: { color: col.testo3, font: { size: 11 }, maxRotation: 0, autoSkip: false,
                              callback: v => etichettaTacca(d, v) },
                     grid: { display: false }, border: { color: col.asse } },
                /* un circuito fermo a pochi W: asse almeno fino a 10 W, tacche intere */
                y: { beginAtZero: true, suggestedMax: inKw ? undefined : 10,
                     title: { display: true, text: inKw ? 'kW' : 'W', color: col.testo3, font: { size: 11 } },
                     ticks: { color: col.testo3, font: { size: 11 }, maxTicksLimit: 5, precision: 0,
                              callback: v => inKw ? nf1.format(v / 1000) : nf0.format(v) },
                     grid: { color: col.griglia, drawTicks: false }, border: { display: false } },
            },
        },
        plugins: [mirino],
    });
    $('g_canvas').setAttribute('aria-label', `Potenza di ${d.nome} ${PERIODI[d.periodo].quando}: i numeri sono nella tabella sotto`);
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
        caricaStoria();
        clearInterval(timerGrafico);
        timerGrafico = setInterval(caricaStoria, GRAFICO_OGNI_MS);
    }
});
if (!document.hidden) avvia();
