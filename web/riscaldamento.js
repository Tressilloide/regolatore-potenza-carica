/* Riscaldamento solare - la cisterna in garage e la centralina RESOL.
   I dati li legge dalla centralina un servizio a parte (riscaldamento.py), che
   li scrive in un file; il regolatore lo serve com'e' su /api/riscaldamento. Qui
   si disegna soltanto. La centralina si legge una volta al minuto. Toccando una
   sonda (nello schema, nell'elenco o in un riquadro) si apre il suo grafico,
   da /api/riscaldamento/storia. Chart.js e' un <script defer>: e' gia'
   eseguito quando parte questo modulo. */

const $ = id => document.getElementById(id);
const SVG = 'http://www.w3.org/2000/svg';
const INTERVALLO_MS = 30000;
const VECCHI_S = 300;           // oltre 5 minuti senza dati nuovi lo si dice

const nf0 = new Intl.NumberFormat('it-IT', { maximumFractionDigits: 0 });
const nf1 = new Intl.NumberFormat('it-IT', { minimumFractionDigits: 1, maximumFractionDigits: 1 });
const nf2 = new Intl.NumberFormat('it-IT', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const manca = v => v === null || v === undefined || Number.isNaN(v);
const ora = ts => new Date(ts * 1000).toLocaleTimeString('it-IT', { hour: '2-digit', minute: '2-digit' });
const giorno = ts => new Date(ts * 1000).toLocaleDateString('it-IT', { weekday: 'short', day: 'numeric' });
function fa(secondi) {
    const m = Math.round(secondi / 60);
    return m < 60 ? m + ' min fa' : Math.floor(m / 60) + ' h ' + String(m % 60).padStart(2, '0') + ' min fa';
}
function durata(secondi) {
    const m = Math.round(secondi / 60);
    if (m < 60) return m + ' min';
    if (m >= 72 * 60) return nf0.format(Math.round(m / 60)) + ' h';     // nei periodi lunghi
    return Math.floor(m / 60) + ' h' + (m % 60 ? ' ' + String(m % 60).padStart(2, '0') + ' min' : '');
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
function svg(tag, attributi, contenuto) {
    const e = document.createElementNS(SVG, tag);
    Object.entries(attributi || {}).forEach(([k, v]) => e.setAttribute(k, v));
    if (contenuto !== undefined) e.textContent = contenuto;
    return e;
}

/* valore di una sonda col suo formato: le pompe e la valvola in % */
function misura(tipo, v, breve) {
    if (manca(v)) return '--';
    if (tipo === 'temperatura') return nf1.format(v) + (breve ? '°' : ' °C');
    if (tipo === 'portata') return nf0.format(v) + ' l/h';
    if (tipo === 'pressione') return nf2.format(v) + ' bar';
    if (tipo === 'energia') return (Math.abs(v) < 10 ? nf2 : nf1).format(v) + ' kWh';
    if (tipo === 'rele') return v > 0 ? nf0.format(v) + ' %' : 'spenta';
    return nf1.format(v);
}
const STATI = { interrotta: 'sonda interrotta', cortocircuito: 'in cortocircuito', assente: 'non collegata' };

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
    ridisegna();
});
matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => { if (tema === 'auto') ridisegna(); });
function ridisegna() {
    if (ultimi) mostra(ultimi);
    disegnaGrafico();
    if (bilancio) mostraBilancio(bilancio);
}

function colori() {
    const c = getComputedStyle(document.documentElement);
    const v = n => c.getPropertyValue(n).trim();
    return {
        casa: v('--casa'), sole: v('--sole'), auto: v('--auto'), rete: v('--rete'), caldo: v('--caldo'),
        freddo: v('--freddo'), testo3: v('--testo-3'), griglia: v('--griglia'), asse: v('--asse'),
        cisterna: v('--c-cisterna').split(',').map(x => x.trim()),
    };
}
const alfa = (hex, a) => hex + Math.round(a * 255).toString(16).padStart(2, '0');

/* colore dell'acqua nella cisterna: dal blu (30 °C e meno) al rosso (75 °C e piu') */
function coloreAcqua(t, col) {
    const f = Math.max(0, Math.min(1, (t - 30) / 45));
    return `color-mix(in oklab, ${col.caldo} ${Math.round(f * 100)}%, ${col.freddo})`;
}

/* ---------- avvisi ---------- */
function mostraAvvisi(d) {
    const av = [];
    if (!d) av.push(['errore', 'Il server non risponde.', 'I numeri sono gli ultimi ricevuti.']);
    else if (!d.attivo) av.push(['avviso', 'Nessun dato dalla centralina.',
        'Il servizio riscaldamento non ha ancora scritto niente: sul server, docker logs solare-riscaldamento.']);
    else {
        if (d.errore) av.push(['errore', 'Il datalogger RESOL non risponde.',
            d.errore + (d.errore_dal ? ' (dalle ' + ora(d.errore_dal) + ')' : '')]);
        else if (d.aggiornato && d.adesso - d.aggiornato > VECCHI_S)
            av.push(['avviso', 'Dati vecchi.', 'Ultimo aggiornamento ' + fa(d.adesso - d.aggiornato) + '.']);
        if (d.avviso) av.push(['avviso', 'La centralina tace.', d.avviso]);
        if (d.errori_centralina) av.push(['errore', 'La centralina segnala un errore.',
            'Codice ' + d.errori_centralina + ': guarda il display della centralina in garage.']);
        (d.sensori || []).filter(s => s.stato === 'interrotta' || s.stato === 'cortocircuito').forEach(s =>
            av.push(['avviso', `Sonda ${s.sigla} ${STATI[s.stato]}.`,
                `${s.nome}: la centralina non la legge. Se è così da tempo, va controllata la sonda o il suo cavo.`]));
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

/* ---------- numeri, schema ed elenco ---------- */
/* altezze delle sonde della cisterna nello schema, dall'alto: come su VBus.net */
const ALTEZZE = { t6: 125, t2: 147, t10: 190, t9: 230, t8: 268, t7: 310, t4: 352 };
const CISTERNA = { y: 110, h: 270 };
const GRUPPI = [
    ['solare', 'Pannelli solari'],
    ['cisterna', 'Cisterna, dall’alto in basso'],
    ['casa', 'Riscaldamento della casa'],
    ['altro', 'Altro'],
];
const SOTTO = {
    t1: 'la sonda sui pannelli', t19: 'acqua che torna ai pannelli', f19: 'acqua nel circuito solare',
    r1: 'velocità della pompa', r2: 'devia il ritorno ai pannelli', t5: 'acqua calda presa in cima',
    t3: 'dopo la valvola miscelatrice', t17: 'acqua che torna in cisterna', p17: 'nel tubo di ritorno',
    r3: 'manda l’acqua alla casa', r8: 'acceso col solare, non è nello schema',
};
let ultimi = null;
let sonde = {};

function mostra(d) {
    sonde = Object.fromEntries((d.sensori || []).map(s => [s.chiave, s]));
    const v = k => sonde[k]?.valore;
    const col = colori();
    const acqua = (d.sensori || []).filter(s => s.gruppo === 'cisterna' && !manca(s.valore));
    const media = acqua.length ? acqua.reduce((a, s) => a + s.valore, 0) / acqua.length : null;
    const calore = d.calore || {};

    testo('v_cisterna', misura('temperatura', media));
    testo('v_cisterna_sotto', acqua.length > 1
        ? `cisterna: ${misura('temperatura', acqua[0].valore, true)} in cima, ${misura('temperatura', acqua.at(-1).valore, true)} in fondo`
        : 'cisterna, in media');
    testo('v_pannelli', misura('temperatura', v('t1')));
    testo('v_pannelli_sotto', v('r1') > 0
        ? `pannelli · pompa al ${nf0.format(v('r1'))} %` + (manca(v('f19')) ? '' : `, ${nf0.format(v('f19'))} l/h`)
        : 'pannelli · pompa spenta');
    testo('v_calore', manca(calore.oggi_kwh) ? '--' : nf1.format(calore.oggi_kwh));
    testo('v_casa', misura('temperatura', v('t3')));
    testo('v_casa_sotto', 'mandata alla casa · pompa ' + (v('r3') > 0 ? 'accesa' : 'spenta'));
    testo('eta', d.misura ? 'misura delle ' + ora(d.misura) : '');

    /* schema */
    ['t1', 't5', 't3', 't17'].forEach(k => testo('s_' + k, misura('temperatura', v(k))));
    testo('s_t19', misura('temperatura', v('t19'), true));      // stretta fra la pompa e la valvola
    testo('s_f19', misura('portata', v('f19')));
    testo('s_p17', misura('pressione', v('p17')));
    ['r1', 'r2', 'r3'].forEach(k => {
        testo('s_' + k + '_v', manca(v(k)) ? '--' : v(k) > 0 ? nf0.format(v(k)) + '%' : (k === 'r2' ? 'chiusa' : 'spenta'));
        $('s_' + k).classList.toggle('accesa', v(k) > 0);
    });
    /* la pompa R1 fa scorrere il tratteggio, anche nelle serpentine; la
       serpentina che la valvola R2 esclude, coi suoi tubi, diventa grigia
       (riscaldamento.css) */
    const r2 = manca(v('r2')) ? '' : v('r2') > 0 ? 'aperta' : 'chiusa';
    ['c_solare', 'c_serpentine'].forEach(id => {
        $(id).classList.toggle('attivo', v('r1') > 0);
        $(id).dataset.r2 = r2;
    });
    $('c_casa').classList.toggle('attivo', v('r3') > 0);
    document.querySelectorAll('.schema .sonda[data-sensore]').forEach(g =>
        g.classList.toggle('guasta', !!sonde[g.dataset.sensore] && manca(sonde[g.dataset.sensore].valore)));
    testo('s_cisterna_media', misura('temperatura', media));
    mostraCisterna(d, col);
    mostraGruppi(d, calore);

    const note = [];
    if (Math.abs(d.scarto_orologio_s || 0) >= 120) {
        const m = Math.round(Math.abs(d.scarto_orologio_s) / 60);
        note.push(`L’orologio della centralina è ${d.scarto_orologio_s > 0 ? 'avanti' : 'indietro'} di ${m} minuti: qui le ore sono quelle giuste, del datalogger. Per questo il suo “calore di oggi” riparte a mezzanotte meno ${m} minuti (di notte i pannelli non danno niente, quindi non cambia nulla).`);
    }
    if (!manca(calore.settimana_kwh)) note.push(`Calore dai pannelli: ${nf0.format(calore.settimana_kwh)} kWh questa settimana, ${nf0.format((calore.totale_kwh || 0) / 1000)} MWh in tutto da quando c’è il contacalorie.`);
    testo('nota_centralina', note.join(' '));
}

/* la cisterna nello schema: colore dell'acqua e una riga per sonda */
function mostraCisterna(d, col) {
    const gradiente = $('g_acqua');
    gradiente.textContent = '';
    const presenti = (d.sensori || []).filter(s => s.gruppo === 'cisterna' && ALTEZZE[s.chiave] && !manca(s.valore));
    presenti.forEach(s => gradiente.appendChild(svg('stop', {
        offset: ((ALTEZZE[s.chiave] - CISTERNA.y) / CISTERNA.h).toFixed(3),
        'stop-color': coloreAcqua(s.valore, col),
    })));
    if (!presenti.length) gradiente.appendChild(svg('stop', { offset: 0, 'stop-color': 'transparent' }));
    const gruppo = $('s_cisterna_sonde');
    (d.sensori || []).filter(s => s.gruppo === 'cisterna' && ALTEZZE[s.chiave]).forEach(s => {
        let g = gruppo.querySelector(`[data-sensore="${s.chiave}"]`);
        const y = ALTEZZE[s.chiave];
        if (!g) {
            g = svg('g', { class: 'sonda', 'data-sensore': s.chiave, role: 'button', tabindex: 0 });
            g.append(svg('rect', { class: 'tocco', x: 282, y: y - 11, width: 80, height: 22 }),
                svg('circle', { cx: 290, cy: y, r: 4.5 }),
                svg('text', { class: 'scritta', x: 300, y: y + 4.5 }));
            gruppo.appendChild(g);
        }
        const t = g.querySelector('text');
        t.textContent = '';
        t.append(svg('tspan', { class: 'scritta piccola' }, s.sigla + ' '),
            svg('tspan', manca(s.valore) ? { class: 'guasto' } : {}, manca(s.valore) ? 'guasta' : misura('temperatura', s.valore, true)));
        g.classList.toggle('guasta', manca(s.valore));
        g.setAttribute('aria-label', `${s.nome} (${s.sigla}): ${manca(s.valore) ? STATI[s.stato] : misura('temperatura', s.valore)}. Apri il grafico`);
    });
    segnaScelto();
}

/* l'elenco: una riga per sonda, a gruppi */
function scalaBarra(s) {
    if (manca(s.valore)) return 0;
    if (s.tipo === 'temperatura') return Math.max(0, Math.min(1, s.valore / 90));
    if (s.tipo === 'rele') return s.valore / 100;
    if (s.tipo === 'portata') return Math.min(1, s.valore / 1000);
    if (s.tipo === 'pressione') return Math.min(1, s.valore / 3);
    return 0;
}
function riga(r) {
    const li = elemento('li', manca(r.valore) && r.stato !== 'ok' ? 'guasta' : r.tipo === 'rele' && !(r.valore > 0) ? 'spento' : '');
    const b = elemento('button', 'riga');
    b.type = 'button';
    b.dataset.sensore = r.chiave;
    const valore = manca(r.valore) && r.stato && r.stato !== 'ok' ? STATI[r.stato] || '--' : misura(r.tipo, r.valore);
    b.setAttribute('aria-label', `${r.nome} (${r.sigla}): ${valore}. Apri il grafico`);
    const nome = elemento('span', 'nome', r.nome);
    nome.appendChild(elemento('span', 'sigla', r.sigla));
    nome.appendChild(elemento('small', '', r.sotto || SOTTO[r.chiave] || ''));
    const barra = elemento('span', 'barra');
    const pieno = elemento('i', r.tipo === 'temperatura' ? 'b-caldo' : r.tipo === 'rele' ? 'b-sole' : '');
    pieno.style.width = (scalaBarra(r) * 100) + '%';
    barra.appendChild(pieno);
    const v = elemento('span', 'valore', valore);
    if (r.dopo) v.appendChild(elemento('small', '', r.dopo));
    b.append(nome, barra, v);
    li.appendChild(b);
    return li;
}
function mostraGruppi(d, calore) {
    const box = $('gruppi');
    box.textContent = '';
    GRUPPI.forEach(([chiave, titolo]) => {
        const righe = (d.sensori || []).filter(s => s.gruppo === chiave && s.stato !== 'assente');
        if (chiave === 'solare' && !manca(calore.oggi_kwh))
            righe.push({ chiave: 'calore', nome: 'Calore dai pannelli', sigla: 'WMZ', tipo: 'energia',
                         valore: calore.oggi_kwh, sotto: 'portato nella cisterna oggi',
                         dopo: manca(calore.settimana_kwh) ? '' : nf0.format(calore.settimana_kwh) + ' kWh in settimana' });
        if (!righe.length) return;
        const sezione = elemento('div', 'gruppo');
        sezione.appendChild(elemento('h3', '', titolo));
        const ul = elemento('ul', 'circuiti');
        righe.forEach(r => ul.appendChild(riga(r)));
        sezione.appendChild(ul);
        box.appendChild(sezione);
    });
    segnaScelto();
}

async function aggiorna() {
    let d;
    try {
        const r = await fetch('/api/riscaldamento', { cache: 'no-store' });
        if (!r.ok) throw new Error(r.status);
        d = await r.json();
    } catch (e) {
        mostraAvvisi(null);
        return;
    }
    mostraAvvisi(d);
    if (d.attivo && d.sensori) { ultimi = d; mostra(d); }
    testo('piede_ora', 'controllato alle ' + new Date().toLocaleTimeString('it-IT'));
}

/* ---------- grafico di una sonda ----------
   Un <dialog>, come in /circuiti: il tasto Indietro del telefono lo chiude.
   Giorno, 7 e 30 giorni e 12 mesi si sfogliano all'indietro di tanti giorni,
   il mese (del calendario) di mese in mese, l'anno (da gennaio) di anno in
   anno: fineGiorno e' un giorno dentro l'ultimo del grafico; null: fino ad
   adesso. 30 giorni, mese, 12 mesi, anno e tutto vengono dai riassunti dei
   giorni: medie di ogni ora o un punto al giorno. */
const PERIODI = {
    '1h': { quando: 'nell’ultima ora', passo: 'un punto al minuto', tacca: 600 },
    '6h': { quando: 'nelle ultime 6 ore', passo: 'un punto al minuto', tacca: 3600 },
    oggi: { quando: 'oggi', prima: 'quel giorno', passo: 'medie di 5 minuti', tacca: 3 * 3600, giorni: 1 },
    '7g': { quando: 'negli ultimi 7 giorni', prima: 'in quei 7 giorni', passo: 'medie di mezz’ora', tacca: 86400, giorni: 7 },
    '30g': { quando: 'negli ultimi 30 giorni', prima: 'in quei 30 giorni', passo: 'medie di un’ora', giorni: 30 },
    mese: { quando: 'questo mese', prima: 'in quel mese', passo: 'medie di un’ora', calendario: 'mese' },
    anno: { quando: 'negli ultimi 12 mesi', prima: 'in quei 12 mesi', passo: 'un punto al giorno', giorni: 365 },
    anno_solare: { quando: 'quest’anno', prima: 'in quell’anno', passo: 'un punto al giorno', calendario: 'anno' },
    tutto: { quando: 'in tutto lo storico', passo: 'un punto al giorno' },
};
const LUNGO = p => ['30g', 'mese', 'anno', 'anno_solare', 'tutto'].includes(p);
const GIORNALIERO = p => ['anno', 'anno_solare', 'tutto'].includes(p);
/* si sfogliano: tanti giorni per volta, oppure di mese in mese e di anno in anno */
const SFOGLIABILE = p => !!(PERIODI[p].giorni || PERIODI[p].calendario);
const GRAFICO_OGNI_MS = 60000;
let periodo = Object.hasOwn(PERIODI, memoria('periodo_riscaldamento')) ? memoria('periodo_riscaldamento') : '6h';
let fineGiorno = null;      // 'AAAA-MM-GG' sfogliando il passato
let scelto = null;          // sonda del grafico aperto
let storia = null;          // ultima risposta di /api/riscaldamento/storia
let grafico = null;
let timerGrafico = null;
let richiesta = 0;
const dialogo = $('dialogo');

const due = n => String(n).padStart(2, '0');
const isoGiorno = x => `${x.getFullYear()}-${due(x.getMonth() + 1)}-${due(x.getDate())}`;
const dataBreve = ts => new Date(ts * 1000).toLocaleDateString('it-IT', { day: 'numeric', month: 'short' });
const dataAnno = ts => new Date(ts * 1000).toLocaleDateString('it-IT', { day: 'numeric', month: 'short', year: 'numeric' });
function quandoPeriodo(d) {
    const p = PERIODI[d.periodo];
    return d.passato && p.prima ? p.prima : p.quando;
}
/* quando e' successo un minimo o un massimo */
function quandoT(d, t) {
    if (manca(t)) return '';
    if (GIORNALIERO(d.periodo)) return ' (' + dataAnno(t) + ')';
    if (d.periodo === '30g' || d.periodo === 'mese') return ' (' + dataBreve(t) + ' ' + ora(t) + ')';
    if (d.periodo === '7g') return ' (' + giorno(t) + ' ' + ora(t) + ')';
    return ' alle ' + ora(t);
}
/* il valore di adesso; sfogliando il passato, l'ultimo del periodo */
function ultimoPunto(s) {
    const punti = s?.punti || [];
    for (let i = punti.length - 1; i >= 0; i--) if (!manca(punti[i][1])) return punti[i][1];
    return null;
}
const allaFine = (d, s) => !manca(s?.statistiche?.adesso) ? s.statistiche.adesso : d.passato ? ultimoPunto(s) : null;

function nomeSonda(k) {
    if (k === 'cisterna') return 'La cisterna';
    if (k === 'calore') return 'Calore dai pannelli oggi';
    return sonde[k] ? `${sonde[k].nome} (${sonde[k].sigla})` : k.toUpperCase();
}
function segnaScelto() {
    document.querySelectorAll('[data-sensore]').forEach(b => b.classList.toggle('scelto', b.dataset.sensore === scelto));
}
function mostraPeriodo() {
    document.querySelectorAll('#g_periodi button').forEach(b => {
        b.classList.toggle('attivo', b.dataset.p === periodo);
        b.setAttribute('aria-pressed', b.dataset.p === periodo);
    });
}
function passoTesto() {
    const tipo = scelto === 'calore' ? 'energia' : scelto === 'cisterna' ? 'temperatura' : sonde[scelto]?.tipo;
    if (LUNGO(periodo) && tipo === 'energia') return 'il totale di ogni giorno';
    if (GIORNALIERO(periodo) && tipo === 'rele') return 'quanta parte di ogni giorno era accesa';
    if (GIORNALIERO(periodo) && scelto !== 'cisterna' && (tipo === 'temperatura' || tipo === 'pressione'))
        return 'la media di ogni giorno, con minimo e massimo';
    if (GIORNALIERO(periodo)) return 'la media di ogni giorno';
    return PERIODI[periodo].passo;
}
function sottotitolo() {
    const s = sonde[scelto];
    const cosa = scelto === 'cisterna' ? 'Le sonde dall’alto in basso' : scelto === 'calore'
        ? 'Dal contacalorie della centralina' : (SOTTO[scelto] ? SOTTO[scelto][0].toUpperCase() + SOTTO[scelto].slice(1) : s?.nome || '');
    testo('g_sotto', cosa + ' · ' + passoTesto());
}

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
    /* indietro fino al primo giorno dello storico */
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

function apriGrafico(k) {
    scelto = k;
    storia = null;
    fineGiorno = null;
    segnaScelto();
    mostraPeriodo();
    mostraSfoglia();
    testo('g_nome', nomeSonda(k));
    sottotitolo();
    ['g_n1', 'g_n2', 'g_n3', 'g_n4'].forEach(id => testo(id, '--'));
    testo('g_nota', '');
    $('g_tabella').textContent = '';
    $('g_legenda').hidden = true;
    $('g_vuoto').hidden = true;
    grafico?.destroy();
    grafico = null;
    if (!dialogo.open) {
        dialogo.showModal();
        history.pushState({ grafico: k }, '');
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
    /* l'elenco puo' essere stato ridisegnato: il fuoco torna sull'elemento nuovo */
    document.querySelector(`#gruppi [data-sensore="${chiuso}"], .riquadri [data-sensore="${chiuso}"], #schema [data-sensore="${chiuso}"]`)?.focus({ preventScroll: true });
    if (history.state?.grafico) history.back();
});
addEventListener('popstate', () => { if (dialogo.open) dialogo.close(); });
$('g_chiudi').addEventListener('click', () => dialogo.close());
dialogo.addEventListener('click', e => { if (e.target === dialogo) dialogo.close(); });   // fuori dal riquadro
document.addEventListener('click', e => {
    const b = e.target.closest('[data-sensore]');
    if (b && !dialogo.contains(b)) apriGrafico(b.dataset.sensore);
});
/* le sonde dello schema sono <g role="button">: Invio e spazio come un bottone */
$('schema').addEventListener('keydown', e => {
    const g = e.target.closest?.('[data-sensore]');
    if (g && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); apriGrafico(g.dataset.sensore); }
});
document.querySelectorAll('#g_periodi button').forEach(b => b.addEventListener('click', () => {
    if (b.dataset.p === periodo) return;
    periodo = b.dataset.p;
    if (!SFOGLIABILE(periodo)) fineGiorno = null;       // 1 ora, 6 ore e tutto arrivano ad adesso
    memoria('periodo_riscaldamento', periodo);
    mostraPeriodo();
    sottotitolo();
    mostraSfoglia();
    caricaStoria();         // il grafico di prima resta, piu' chiaro, finche' arriva il nuovo
}));
if (history.state?.grafico) history.replaceState(null, '');

async function caricaStoria() {
    if (!scelto) return;
    const n = ++richiesta;
    $('g_area').classList.add('carica');
    const fine = fineGiorno && SFOGLIABILE(periodo) ? '&fine=' + fineGiorno : '';
    let d = null;
    try {
        const r = await fetch(`/api/riscaldamento/storia?sensore=${encodeURIComponent(scelto)}&periodo=${periodo}${fine}`, { cache: 'no-store' });
        if (r.ok) d = await r.json();
    } catch (e) { /* sotto si dice */ }
    if (n !== richiesta) return;                // nel frattempo e' cambiata sonda, periodo o giorno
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

function numeri(pairs) {
    pairs.forEach(([v, cosa], i) => { testo('g_n' + (i + 1), v); testo('g_n' + (i + 1) + '_cosa', cosa); });
}
/* il calore di ogni giorno: il contatore di oggi della centralina, il suo massimo */
function totaliPerGiorno(punti) {
    const per = new Map();
    punti.forEach(([t, v]) => {
        if (manca(v)) return;
        const g = isoGiorno(new Date(t * 1000));
        per.set(g, Math.max(per.get(g) ?? 0, v));
    });
    return [...per.values()];
}
function mostraStoria() {
    const d = storia;
    testo('g_nome', d.sensore === 'cisterna' ? 'La cisterna' : nomeSonda(d.sensore));
    const serie = d.serie || [];
    const s0 = serie[0]?.statistiche || {};
    const fine = d.passato ? (d.periodo === 'oggi' ? 'a fine giornata' : 'alla fine') : 'adesso';
    const c = ultimi?.calore || {};
    const inTutto = [manca(c.totale_kwh) ? '--' : nf1.format(c.totale_kwh / 1000) + ' MWh', 'in tutto, dal contacalorie'];
    if (d.sensore === 'cisterna') {
        const adesso = serie.map(s => allaFine(d, s)).filter(v => !manca(v));
        numeri([
            [misura('temperatura', adesso[0]), 'in cima ' + fine],
            [misura('temperatura', adesso.at(-1)), 'in fondo ' + fine],
            [misura('temperatura', adesso.length ? adesso.reduce((a, b) => a + b, 0) / adesso.length : null), 'media ' + fine],
            [adesso.length > 1 ? nf1.format(adesso[0] - adesso.at(-1)) + ' °C' : '--', 'fra cima e fondo'],
        ]);
    } else if (d.tipo === 'rele') {
        /* nei periodi lunghi il tempo da accesa lo stima il server, sui giorni interi */
        const coperto = Math.max(0, Math.min(d.ultimo, d.adesso) - d.inizio + 60 - (d.mancano_min || 0) * 60);
        const acceso = !manca(s0.acceso_s) ? s0.acceso_s : manca(s0.acceso) ? null : s0.acceso * coperto;
        numeri([
            [misura('rele', allaFine(d, serie[0])), fine],
            [manca(acceso) ? '--' : durata(acceso), 'accesa ' + quandoPeriodo(d)],
            [manca(s0.acceso) ? '--' : nf0.format(s0.acceso * 100) + ' %', 'del tempo'],
            [s0.acceso > 0 ? nf0.format(s0.media / s0.acceso) + ' %' : '--', 'velocità da accesa'],
        ]);
    } else if (d.tipo === 'energia' && LUNGO(d.periodo)) {
        numeri([
            [misura('energia', s0.totale), quandoPeriodo(d)],
            [misura('energia', s0.media), 'in media al giorno'],
            [misura('energia', s0.massimo), 'giorno migliore' + (manca(s0.massimo_t) ? '' : ', ' + dataAnno(s0.massimo_t))],
            inTutto,
        ]);
    } else if (d.tipo === 'energia' && d.passato && d.periodo === 'oggi') {
        const punti = (serie[0]?.punti || []).filter(p => !manca(p[1]));
        const primo = punti.find(p => p[1] > 0.05), cima = punti.find(p => p[1] === s0.massimo);
        numeri([
            [misura('energia', s0.massimo), 'in quel giorno'],
            [primo ? ora(primo[0]) : '--', 'il calore comincia'],
            [primo && cima ? ora(cima[0]) : '--', 'e finisce'],
            inTutto,
        ]);
    } else if (d.tipo === 'energia' && d.passato) {
        const totali = totaliPerGiorno(serie[0]?.punti || []);
        const somma = totali.reduce((a, b) => a + b, 0);
        numeri([
            [misura('energia', totali.length ? somma : null), quandoPeriodo(d)],
            [misura('energia', totali.length ? somma / totali.length : null), 'in media al giorno'],
            [misura('energia', s0.massimo), 'giorno migliore' + (manca(s0.massimo_t) ? '' : ', ' + giorno(s0.massimo_t))],
            inTutto,
        ]);
    } else if (d.tipo === 'energia') {
        numeri([
            [misura('energia', s0.adesso), 'oggi finora'],
            [misura('energia', s0.massimo), d.periodo === '7g' && !manca(s0.massimo_t) ? 'giorno migliore, ' + giorno(s0.massimo_t) : 'massimo'],
            [manca(c.settimana_kwh) ? '--' : nf0.format(c.settimana_kwh) + ' kWh', 'questa settimana'],
            inTutto,
        ]);
    } else {
        numeri([
            [misura(d.tipo, allaFine(d, serie[0])), fine],
            [misura(d.tipo, s0.media), 'media'],
            [misura(d.tipo, s0.minimo), 'minimo' + quandoT(d, s0.minimo_t)],
            [misura(d.tipo, s0.massimo), 'massimo' + quandoT(d, s0.massimo_t)],
        ]);
    }
    const vuoto = !serie.some(s => s.punti.some(p => !manca(p[1])));
    $('g_vuoto').hidden = !vuoto;
    let nota = '';
    if (!vuoto && d.mancano_giorni > 0) {
        nota = (d.mancano_giorni === 1 ? 'Manca un giorno' : 'Mancano ' + d.mancano_giorni + ' giorni') + ' di dati: nel grafico sono buchi.';
    } else if (!vuoto && d.mancano_min > 0) {
        const m = d.mancano_min;
        nota = (m === 1 ? 'Manca un minuto' : 'Mancano ' + (m < 120 ? m + ' minuti' : durata(m * 60))) + ' di dati: nel grafico sono buchi.';
    }
    if (d.copia_in_corso && (vuoto || d.mancano_giorni > 0 || (d.passato && d.mancano_min > 0)))
        nota += (nota ? ' ' : '') + 'Lo storico vecchio del datalogger si sta ancora copiando, dal giorno più recente indietro fino al 10/7/2024: i giorni che mancano arrivano da soli.';
    testo('g_nota', nota);
    disegnaGrafico();
    tabellaStoria();
}

const etichettaOra = (t, passo) => {
    if (passo >= 86400) return new Date(t * 1000).toLocaleDateString('it-IT', { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' });
    if (passo >= 3600) return dataBreve(t) + ' ' + ora(t) + '–' + ora(t + passo);
    const base = storia?.periodo === '7g' ? giorno(t) + ' ' + ora(t) : ora(t);
    return passo > 60 ? base + '–' + ora(t + passo) : base;
};

/* le colonne della tabella: una per serie, piu' minimo e massimo dove c'e' la banda */
function colonneTabella() {
    const serie = storia.serie || [];
    const colonne = [];
    serie.forEach(s => {
        const titolo = serie.length > 1 ? s.sigla : storia.tipo === 'energia' && LUNGO(storia.periodo) ? 'Nel giorno'
            : storia.tipo === 'rele' && GIORNALIERO(storia.periodo) ? 'Accesa' : storia.passo > 60 ? 'Media' : 'Valore';
        colonne.push({ titolo, punti: s.punti });
        if (s.banda) colonne.push({ titolo: 'Minimo', punti: s.banda.map(b => [b[0], b[1]]) },
                                  { titolo: 'Massimo', punti: s.banda.map(b => [b[0], b[2]]) });
    });
    return colonne;
}
function tabellaStoria() {
    const t = $('g_tabella');
    t.textContent = '';
    const colonne = colonneTabella();
    const multi = (storia.serie || []).length > 1;
    const testa = t.createTHead().insertRow();
    testa.appendChild(elemento('th', '', storia.passo >= 86400 ? 'Giorno' : 'Ora'));
    colonne.forEach(c => testa.appendChild(elemento('th', '', c.titolo)));
    const righe = new Map();
    colonne.forEach((c, i) => c.punti.forEach(([ts, v]) => {
        if (manca(v)) return;
        if (!righe.has(ts)) righe.set(ts, new Array(colonne.length).fill(null));
        righe.get(ts)[i] = v;
    }));
    const corpo = t.createTBody();
    [...righe.keys()].sort((a, b) => b - a).forEach(ts => {
        const r = corpo.insertRow();
        r.insertCell().textContent = etichettaOra(ts, storia.passo);
        righe.get(ts).forEach(v => { r.insertCell().textContent = misura(storia.tipo, v, multi); });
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

/* il valore di un dataset all'istante x (o al punto piu' vicino entro un passo) */
function valoreVicino(dati, x, passo) {
    let migliore = null, distanza = Infinity;
    for (const q of dati) {
        const dd = Math.abs(q.x - x);
        if (!manca(q.y) && dd < distanza) { distanza = dd; migliore = q.y; }
    }
    return distanza <= Math.max(passo, 300) ? migliore : null;
}
function nomeVoce(ds, s) {
    if (ds.banda) return ds.banda;
    if (storia.serie.length > 1) return s.nome.replace('Cisterna ', '');
    if (storia.tipo === 'energia' && LUNGO(storia.periodo)) return 'nel giorno';
    if (storia.tipo === 'rele' && GIORNALIERO(storia.periodo)) return 'accesa';
    return storia.passo > 60 ? 'media' : s.sigla;
}

function suggerimento({ chart, tooltip }) {
    const box = $('suggerimento');
    const p = tooltip?.dataPoints?.[0];
    if (!tooltip || tooltip.opacity === 0 || !p || manca(p.parsed.y)) { box.hidden = true; return; }
    box.textContent = '';
    box.appendChild(elemento('div', 'titolo', etichettaOra(p.parsed.x, storia.passo)));
    chart.data.datasets.forEach(ds => {
        const s = storia.serie[ds.serie];
        const v = s && valoreVicino(ds.data, p.parsed.x, storia.passo);
        if (manca(v)) return;
        const voce = elemento('div', 'voce');
        const tinta = elemento('i', 'tinta linea');
        tinta.style.background = ds.tinta;
        voce.append(tinta, nomeVoce(ds, s), elemento('b', '', misura(storia.tipo, v)));
        box.appendChild(voce);
    });
    box.hidden = false;
    const r = chart.canvas.getBoundingClientRect();
    const x = r.left + tooltip.caretX, y = r.top + tooltip.caretY;
    const w = box.offsetWidth, h = box.offsetHeight;
    box.style.left = Math.max(8, Math.min(innerWidth - w - 8, x + (x + w + 24 > innerWidth ? -w - 14 : 14))) + 'px';
    box.style.top = Math.max(8, Math.min(innerHeight - h - 8, y - h / 2)) + 'px';
}

const COLORE_TIPO = { temperatura: 'casa', portata: 'auto', pressione: 'rete', rele: 'sole', energia: 'sole' };
const ORDINE_CISTERNA = ['t6', 't2', 't10', 't9', 't8', 't7', 't4'];

function disegnaGrafico() {
    if (!storia || !dialogo.open || !window.Chart) return;
    const d = storia, col = colori();
    const multi = d.serie.length > 1;
    const colonne = d.tipo === 'energia' && LUNGO(d.periodo);      // il calore di ogni giorno, a colonne
    const riempi = !multi && !colonne && ['rele', 'portata', 'energia'].includes(d.tipo);
    const sposta = d.passo >= 86400 ? 43200 : 0;     // un punto al giorno: a mezzogiorno, in mezzo al suo giorno
    const datasets = [];
    d.serie.forEach((s, i) => {
        const tinta = multi ? col.cisterna[ORDINE_CISTERNA.indexOf(s.chiave)] || col.testo3 : col[COLORE_TIPO[d.tipo]] || col.casa;
        datasets.push({
            type: colonne ? 'bar' : 'line', label: s.nome, serie: i, tinta, order: 0,
            data: s.punti.map(([x, y]) => ({ x: x + sposta, y })),
            borderColor: tinta, backgroundColor: colonne ? tinta : alfa(tinta, .2), fill: riempi ? 'origin' : false,
            borderWidth: colonne ? 0 : 2, borderRadius: colonne ? 3 : 0, barPercentage: .8, categoryPercentage: 1,
            pointRadius: 0, pointHoverRadius: multi ? 3 : 4, pointHoverBorderWidth: 2,
            pointHoverBackgroundColor: tinta, tension: 0, spanGaps: false,
            stepped: d.tipo === 'rele' && !LUNGO(d.periodo) ? 'before' : false,
        });
        /* minimo e massimo di ogni giorno: una fascia chiara dietro la media */
        if (s.banda) ['massimo', 'minimo'].forEach((banda, j) => datasets.push({
            type: 'line', label: banda, serie: i, banda, tinta: alfa(tinta, .45), order: 1,
            data: s.banda.map(([x, lo, hi]) => ({ x: x + sposta, y: banda === 'minimo' ? lo : hi })),
            borderColor: 'transparent', backgroundColor: alfa(tinta, .16), borderWidth: 0, fill: j === 0 ? '+1' : false,
            pointRadius: 0, pointHoverRadius: 0, tension: 0, spanGaps: false,
        }));
    });
    /* temperature: l'asse segue i dati, ma almeno 2 °C (una sonda ferma non sembra impazzita) */
    const valori = d.serie.flatMap(s => [...s.punti.map(p => p[1]), ...(s.banda || []).flatMap(b => [b[1], b[2]])]).filter(v => !manca(v));
    let y = { beginAtZero: true };
    if (d.tipo === 'rele') y = { min: 0, max: 100 };
    else if (d.tipo === 'temperatura' || d.tipo === 'pressione') {
        const lo = Math.min(...valori), hi = Math.max(...valori), minimo = d.tipo === 'pressione' ? 0.2 : 2;
        const mezzo = (lo + hi) / 2, ampio = Math.max(minimo, hi - lo) * 1.1;
        /* "suggeriti": Chart.js allarga fino a tacche tonde */
        y = valori.length ? { suggestedMin: mezzo - ampio / 2, suggestedMax: mezzo + ampio / 2 } : {};
    }
    const cifre = d.tipo === 'pressione' ? nf2 : d.tipo === 'temperatura' || d.tipo === 'energia' ? nf1 : nf0;
    grafico?.destroy();
    grafico = new Chart($('g_canvas'), {
        type: 'line',
        data: { datasets },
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
                y: { ...y,
                     title: { display: true, text: d.unita, color: col.testo3, font: { size: 11 } },
                     ticks: { color: col.testo3, font: { size: 11 }, maxTicksLimit: 5,
                              callback: v => cifre.format(v) },
                     grid: { color: col.griglia, drawTicks: false }, border: { display: false } },
            },
        },
        plugins: [mirino],
    });
    /* legenda della cisterna, coi valori di adesso: i colori da soli non bastano */
    const legenda = $('g_legenda');
    legenda.textContent = '';
    legenda.hidden = !multi;
    if (multi) d.serie.forEach((s, i) => {
        const li = elemento('li');
        const tinta = elemento('i');
        tinta.style.background = datasets.find(ds => ds.serie === i && !ds.banda).borderColor;
        li.append(tinta, s.nome.replace('Cisterna ', '') + ' ' + s.sigla + ' ', elemento('b', '', misura('temperatura', allaFine(d, s), true)));
        legenda.appendChild(li);
    });
    $('g_canvas').setAttribute('aria-label', `${d.nome} ${quandoPeriodo(d)}: i numeri sono nella tabella sotto`);
}
addEventListener('scroll', () => { $('suggerimento').hidden = true; }, { passive: true });
dialogo.addEventListener('scroll', () => { $('suggerimento').hidden = true; }, { passive: true });

/* ---------- il bilancio della cisterna ----------
   Da /api/riscaldamento/bilancio: riscaldamento.py lo rifa' ogni 10 minuti dai
   riassunti dei giorni (cisterna.py), il regolatore aggiunge i numeri di
   adesso. Il grafico: il calore utile a fine di ogni giorno, una linea per
   stagione (da settembre ad agosto), per vedere dove si e' rispetto agli
   inverni passati. */
const BILANCIO_OGNI_MS = 10 * 60000;
const MESI_STAGIONE = ['set', 'ott', 'nov', 'dic', 'gen', 'feb', 'mar', 'apr', 'mag', 'giu', 'lug', 'ago'];
/* il giorno della stagione in cui comincia ogni mese (anno non bisestile) */
const INIZIO_MESE = [0, 30, 61, 91, 122, 153, 181, 212, 242, 273, 303, 334];
const ANNI_FA = { 1: 'un anno fa', 2: 'due anni fa', 3: 'tre anni fa' };
let bilancio = null, graficoBilancio = null;

function dataDellaStagione(stagione, i) {
    const d = new Date(Number(stagione.slice(0, 4)), 8, 1);
    d.setDate(d.getDate() + i);
    return d;
}
const dataIso = g => dataAnno(new Date(g + 'T12:00:00').getTime() / 1000);

async function aggiornaBilancio() {
    try {
        const r = await fetch('/api/riscaldamento/bilancio', { cache: 'no-store' });
        if (!r.ok) throw new Error(r.status);
        const d = await r.json();
        if (!d.attivo) return;
        bilancio = d;
        mostraBilancio(d);
    } catch (e) { /* resta l'ultimo: lo dice l'eta' */ }
}

function mostraBilancio(d) {
    $('s_bilancio').hidden = false;
    const a = d.adesso || {}, sett = d.ultimi_7, prima = (d.stesso_giorno || [])[0];
    testo('b_utile', manca(a.utile) ? '--' : nf0.format(a.utile));
    testo('b_utile_sotto', `kWh utili, sopra i ${nf0.format(d.soglia_utile)} °C` +
        (manca(a.utile) ? '' : ` · ${nf0.format(100 * a.utile / a.pieno)}% del pieno`));
    testo('b_giorni', manca(a.giorni_senza_sole) ? '--' : nf0.format(a.giorni_senza_sole));
    testo('b_giorni_sotto', manca(a.giorni_senza_sole) ? 'giorni senza sole' :
        'giorni senza sole · ' + (a.si_carica ? 'col sole di questi giorni si carica'
            : `col sole di questi giorni ${nf0.format(a.giorni_col_sole)}`));
    testo('b_uscito', sett ? nf0.format(sett.uscito) : '--');
    testo('b_uscito_sotto', sett ? `kWh usciti al giorno, in 7 giorni · entrati ${nf0.format(sett.entrato)}` : 'kWh usciti al giorno');
    testo('b_anno', prima ? nf0.format(prima.utile) : '--');
    testo('b_anno_sotto', prima ? `kWh ${ANNI_FA[prima.anni] || prima.giorno.slice(0, 4)}, lo stesso giorno` : 'un anno fa');
    testo('b_eta', d.aggiornato ? 'calcolato alle ' + ora(d.aggiornato) : '');

    const minimi = (d.minimi || []).filter(m => m.completa);
    $('b_nota').textContent =
        `Utile: l'acqua sopra i ${nf0.format(d.soglia_utile)} °C, strato per strato, con la cisterna da ${nf0.format(d.volume_m3)} m³ ` +
        `(un grado di tutta l'acqua sono ${nf0.format(d.kwh_per_grado)} kWh). Uscito: la casa più le dispersioni della cisterna, ` +
        `che non si possono separare perché sul circuito della casa non c'è un contacalorie` +
        (manca(d.estate_uscito_giorno) ? '. ' : `; d'estate, quando la casa non scalda, escono comunque circa ${nf0.format(d.estate_uscito_giorno)} kWh al giorno. `) +
        'Su un giorno solo l’uscito non è affidabile (l’acqua si stratifica), su una settimana sì. ' +
        (minimi.length ? 'Il punto più basso degli inverni passati: ' +
            minimi.map(m => `${nf0.format(m.utile)} kWh il ${dataIso(m.giorno)} (${nf1.format(m.t_media)} °C in media)`).join(', ') + '.' : '');
    tabellaBilancio(d);
    disegnaBilancio(d);
}

function tabellaBilancio(d) {
    const t = $('b_tabella');
    t.textContent = '';
    const testa = t.createTHead().insertRow();
    ['Mese', 'Entrato', 'Uscito', 'Al giorno', 'Media a fine mese', 'Utile a fine mese'].forEach(x => testa.appendChild(elemento('th', '', x)));
    const corpo = t.createTBody();
    [...(d.mesi || [])].reverse().forEach(m => {
        const r = corpo.insertRow();
        const nome = new Date(m.mese + '-15T12:00:00').toLocaleDateString('it-IT', { month: 'long', year: 'numeric' });
        [nome + (m.giorni && m.mese === (d.oggi || '').slice(0, 7) ? ` (${m.giorni} giorni)` : ''),
         manca(m.entrato) ? '--' : nf0.format(m.entrato) + ' kWh',
         manca(m.uscito) ? '--' : nf0.format(m.uscito) + ' kWh',
         manca(m.uscito_giorno) ? '--' : nf0.format(m.uscito_giorno) + ' kWh',
         manca(m.t_media_fine) ? '--' : nf1.format(m.t_media_fine) + ' °C',
         manca(m.utile_fine) ? '--' : nf0.format(m.utile_fine) + ' kWh'].forEach(x => r.insertCell().textContent = x);
    });
}

function disegnaBilancio(d) {
    if (!window.Chart) return;
    const col = colori();
    /* dalla stagione in corso all'indietro: rossa, poi le altre sempre piu' chiare */
    const stagioni = Object.keys(d.stagioni || {}).sort().reverse()
        .filter((s, i) => i === 0 || d.stagioni[s].length >= 60).slice(0, 4);
    const tinte = [col.caldo, col.casa, col.freddo, col.testo3];
    const datasets = stagioni.map((s, i) => ({
        label: s.replace('-', '/'), stagione: s,
        data: d.stagioni[s].map(([x, y]) => ({ x, y })),
        borderColor: tinte[i], backgroundColor: tinte[i], borderWidth: i === 0 ? 2.5 : 1.6,
        pointRadius: 0, pointHoverRadius: 3, tension: 0, spanGaps: false, order: i,
    }));
    graficoBilancio?.destroy();
    graficoBilancio = new Chart($('b_canvas'), {
        type: 'line',
        data: { datasets },
        options: {
            responsive: true, maintainAspectRatio: false, animation: false,
            interaction: { mode: 'x', intersect: false },
            plugins: {
                legend: { display: false },
                tooltip: {
                    callbacks: {
                        title: v => v.length ? dataDellaStagione(stagioni[0], v[0].parsed.x).toLocaleDateString('it-IT', { day: 'numeric', month: 'long' }) : '',
                        label: v => ` ${v.dataset.label}: ${nf0.format(v.parsed.y)} kWh`,
                    },
                },
            },
            scales: {
                x: { type: 'linear', min: 0, max: 365,
                     afterBuildTicks: asse => { asse.ticks = INIZIO_MESE.map(value => ({ value })); },
                     ticks: { color: col.testo3, font: { size: 11 }, maxRotation: 0, autoSkip: true,
                              callback: v => MESI_STAGIONE[INIZIO_MESE.indexOf(v)] ?? '' },
                     grid: { color: col.griglia, drawTicks: false }, border: { color: col.asse } },
                y: { beginAtZero: true,
                     title: { display: true, text: 'kWh utili', color: col.testo3, font: { size: 11 } },
                     ticks: { color: col.testo3, font: { size: 11 }, maxTicksLimit: 5, callback: v => nf0.format(v) },
                     grid: { color: col.griglia, drawTicks: false }, border: { display: false } },
            },
        },
    });
    const legenda = $('b_legenda');
    legenda.textContent = '';
    datasets.forEach((ds, i) => {
        const li = elemento('li');
        const tinta = elemento('i');
        tinta.style.background = ds.borderColor;
        li.append(tinta, `${ds.label}${i === 0 ? ' (questa)' : ''}`);
        legenda.appendChild(li);
    });
    $('b_canvas').setAttribute('aria-label', 'Calore utile nella cisterna giorno per giorno, una linea per stagione da settembre ad agosto: ' +
        datasets.map(ds => ds.label).join(', ') + '. I numeri mese per mese sono nella tabella sotto.');
}

/* ---------- avvio e ritmo: a pagina nascosta non si chiede niente ---------- */
mostraPeriodo();
aggiorna();
aggiornaBilancio();
let timer = null, timerBilancio = null;
function avvia() {
    clearInterval(timer); timer = setInterval(aggiorna, INTERVALLO_MS);
    clearInterval(timerBilancio); timerBilancio = setInterval(aggiornaBilancio, BILANCIO_OGNI_MS);
}
document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
        clearInterval(timer);
        clearInterval(timerBilancio);
        clearInterval(timerGrafico);
        return;
    }
    aggiorna();
    aggiornaBilancio();
    avvia();
    if (scelto) {
        aggiornaGrafico();
        clearInterval(timerGrafico);
        timerGrafico = setInterval(aggiornaGrafico, GRAFICO_OGNI_MS);
    }
});
if (!document.hidden) avvia();
