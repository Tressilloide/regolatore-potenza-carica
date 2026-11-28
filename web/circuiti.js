/* Circuiti di casa - i 16 sensori Emporia sul quadro.
   I dati li prende dal cloud Emporia un servizio a parte (emporia.py), che
   li scrive in un file; il Raspberry lo serve com'e' su /api/emporia. Qui si
   disegna soltanto. Emporia aggiorna ogni minuto: chiedere piu' spesso non
   serve. */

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
});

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
    if (!d) av.push(['errore', 'Il Raspberry non risponde.', 'I numeri sono gli ultimi ricevuti.']);
    else if (!d.attivo) av.push(['avviso', 'Nessun dato da Emporia.',
        'Il servizio emporia non ha ancora scritto niente: sul Pi, systemctl status emporia.']);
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
        li.append(nome, barra, v);
        elenco.appendChild(li);
    });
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

/* ---------- avvio e ritmo: a pagina nascosta non si chiede niente ---------- */
mostraOrdine();
aggiorna();
let timer = null;
function avvia() { clearInterval(timer); timer = setInterval(aggiorna, INTERVALLO_MS); }
document.addEventListener('visibilitychange', () => {
    if (document.hidden) { clearInterval(timer); return; }
    aggiorna();
    avvia();
});
if (!document.hidden) avvia();
