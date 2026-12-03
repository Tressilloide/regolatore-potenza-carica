/*
 * ============================================================================
 *  RISCALDAMENTO SOLARE - SCHEMA DELL'IMPIANTO PER HOME ASSISTANT
 * ============================================================================
 *
 *  Una card personalizzata (type: custom:riscaldamento-schema-card) con lo
 *  stesso schema della pagina /riscaldamento del regolatore: pannelli solari,
 *  cisterna in garage e circuito della casa, con le misure di adesso.
 *
 *    - il colore della cisterna segue le sue sonde (blu sotto i 30 °C, rosso
 *      sopra i 75 °C), dall'alto in basso dove sono davvero;
 *    - le pompe accese sono verdi e il tratteggio sui tubi scorre quando la
 *      pompa del circuito gira;
 *    - nella cisterna le due serpentine del solare, alta e bassa, attaccate ai
 *      tubi: il caldo dei pannelli entra in cima a ciascuna ed esce in fondo.
 *      La valvola a tre vie R2 sceglie da quale passa (chiusa: l'alta; aperta:
 *      la bassa); l'altra e' grigia coi suoi tubi, cioe' il ramo caldo dopo lo
 *      sdoppiamento e il ritorno (senza dato niente grigio);
 *    - una sonda guasta (la centralina non la legge) e' rossa e dice "guasta";
 *    - un tocco su una sonda, una pompa o la valvola apre il dettaglio
 *      dell'entita' di Home Assistant, col suo grafico.
 *
 *  I dati sono quelli del dispositivo MQTT "Riscaldamento solare", che
 *  pubblica riscaldamento.py dal server. Le entita' si trovano da sole
 *  dalla sigla: sensor.riscaldamento_solare_<nome>_t6 e' la sonda T6.
 *
 *  INSTALLAZIONE
 *    /config/www/riscaldamento/  <- questo file
 *    risorsa Lovelace: /local/riscaldamento/riscaldamento-schema-card.js, tipo "module"
 *    card:  type: custom:riscaldamento-schema-card
 *      animazione: true | false   il flusso nei tubi (true)
 *      pagina:     indirizzo della pagina del regolatore, per il collegamento
 *                  sotto lo schema (nessuno). Se comincia coi due punti
 *                  (":5000/riscaldamento") vale per il computer da cui si e'
 *                  aperto Home Assistant: in casa e via Tailscale
 *      prefisso:   inizio degli id delle entita' (sensor.riscaldamento_solare_)
 *      entita:     { t6: sensor.altro_nome, ... } per forzarne qualcuna
 *
 *  Sorgente: repo regolatore-potenza-carica, homeassistant/riscaldamento/.
 * ============================================================================
 */

const VERSIONE = '1.3.0';
const SVG_NS = 'http://www.w3.org/2000/svg';
const Base = typeof HTMLElement !== 'undefined' ? HTMLElement : class {};

// Le sonde della cisterna, dall'alto, all'altezza dello schema di VBus.net
const ALTEZZE = { t6: 125, t2: 147, t10: 190, t9: 230, t8: 268, t7: 310, t4: 352 };
const CISTERNA = { y: 110, h: 270 };
const NOMI = {
  t1: 'Pannelli solari', t19: 'Ritorno ai pannelli', f19: 'Portata del circuito solare',
  r1: 'Pompa solare', r2: 'Valvola a tre vie', t6: 'Cisterna in cima', t2: 'Cisterna alta',
  t10: 'Cisterna medio-alta', t9: 'Cisterna a metà', t8: 'Cisterna medio-bassa', t7: 'Cisterna bassa',
  t4: 'Cisterna in fondo', t5: 'Mandata dalla cisterna', t3: 'Mandata al riscaldamento',
  t17: 'Ritorno dal riscaldamento', p17: 'Pressione del circuito', r3: 'Pompa del riscaldamento',
};
// Colori dell'acqua: freddo e caldo, per tema chiaro e scuro (come la pagina del regolatore)
const ACQUA = { chiaro: ['#2a78d6', '#d03b3b'], scuro: ['#3987e5', '#e66767'] };

const nf1 = new Intl.NumberFormat('it-IT', { minimumFractionDigits: 1, maximumFractionDigits: 1 });
const nf2 = new Intl.NumberFormat('it-IT', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const nf0 = new Intl.NumberFormat('it-IT', { maximumFractionDigits: 0 });

/* ---------- il collegamento alla pagina del regolatore ---------- */
// ":5000/riscaldamento" -> stesso computer di Home Assistant (la pagina e' solo http)
export function indirizzoPagina(pagina, posizione) {
  if (!pagina) return '';
  if (pagina.startsWith(':')) return 'http://' + posizione.hostname + pagina;
  return pagina;
}

/* ---------- colori: mescolati in OKLab, come color-mix() della pagina ---------- */
function daHex(hex) {
  const n = parseInt(hex.slice(1), 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255].map(c => {
    c /= 255;
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
}
function inOklab([r, g, b]) {
  const l = Math.cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b);
  const m = Math.cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b);
  const s = Math.cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b);
  return [0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s,
          1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s,
          0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s];
}
function daOklab([L, a, b]) {
  const l = (L + 0.3963377774 * a + 0.2158037573 * b) ** 3;
  const m = (L - 0.1055613458 * a - 0.0638541728 * b) ** 3;
  const s = (L - 0.0894841775 * a - 1.2914855480 * b) ** 3;
  const rgb = [4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
               -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
               -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s];
  return '#' + rgb.map(c => {
    c = Math.max(0, Math.min(1, c));
    c = c <= 0.0031308 ? 12.92 * c : 1.055 * c ** (1 / 2.4) - 0.055;
    return Math.round(c * 255).toString(16).padStart(2, '0');
  }).join('');
}
export function coloreAcqua(t, scuro) {
  const [freddo, caldo] = (scuro ? ACQUA.scuro : ACQUA.chiaro).map(h => inOklab(daHex(h)));
  const f = Math.max(0, Math.min(1, (t - 30) / 45));
  return daOklab(freddo.map((x, i) => x + (caldo[i] - x) * f));
}

/* ---------- il disegno: lo stesso della pagina /riscaldamento ---------- */
const SCHEMA = `
<svg class="schema" viewBox="0 0 560 410" role="group" aria-label="Schema del riscaldamento solare con le misure di adesso">
  <defs>
    <linearGradient id="g_acqua" x1="0" y1="0" x2="0" y2="1"></linearGradient>
    <linearGradient id="g_serp_alta" gradientUnits="userSpaceOnUse" x1="0" y1="147" x2="0" y2="201"><stop offset="0" class="serp-caldo"/><stop offset="1" class="serp-freddo"/></linearGradient>
    <linearGradient id="g_serp_bassa" gradientUnits="userSpaceOnUse" x1="0" y1="310" x2="0" y2="364"><stop offset="0" class="serp-caldo"/><stop offset="1" class="serp-freddo"/></linearGradient>
  </defs>
  <g class="circuito" id="c_solare">
    <path class="tubo caldo ramo-alto" d="M176 147H200"/>
    <path class="tubo caldo ramo-basso" d="M176 147V310H200"/>
    <path class="tubo caldo" d="M125 92H176V147"/>
    <path class="flusso ramo-alto" d="M176 147H200"/>
    <path class="flusso ramo-basso" d="M176 147V310H200"/>
    <path class="flusso" d="M125 92H176V147"/>
    <path class="ponte" d="M183 201H169"/>
    <path class="tubo freddo ramo-alto" d="M200 201H150V300"/>
    <path class="tubo freddo ramo-basso" d="M200 364H150V300"/>
    <path class="tubo freddo" d="M150 300H31V176"/>
    <path class="flusso ramo-alto" d="M200 201H150V300"/>
    <path class="flusso ramo-basso" d="M200 364H150V300"/>
    <path class="flusso" d="M150 300H31V176"/>
  </g>
  <g class="circuito" id="c_casa">
    <path class="tubo caldo" d="M245 110V60H460"/>
    <path class="tubo freddo tratteggio" d="M460 112H372V392H245V380M372 68V112"/>
    <path class="flusso" d="M245 110V60H460"/>
    <path class="flusso" d="M460 112H372V392H245V380"/>
  </g>
  <polygon class="pannello" points="24,170 118,86 132,98 38,182"/>
  <path class="pannello-righe" d="M47 149l14 12M70 128l14 12M94 107l14 12"/>
  <rect x="200" y="110" width="90" height="270" rx="16" ry="16" fill="url(#g_acqua)" class="acqua"/>
  <g class="circuito" id="c_serpentine">
    <path class="serp-alone" d="M200 147H262a9 9 0 0 1 0 18H218a9 9 0 0 0 0 18H262a9 9 0 0 1 0 18H200"/>
    <path class="serp-alone" d="M200 310H262a9 9 0 0 1 0 18H218a9 9 0 0 0 0 18H262a9 9 0 0 1 0 18H200"/>
    <path class="tubo serp ramo-alto" stroke="url(#g_serp_alta)" d="M200 147H262a9 9 0 0 1 0 18H218a9 9 0 0 0 0 18H262a9 9 0 0 1 0 18H200"/>
    <path class="tubo serp ramo-basso" stroke="url(#g_serp_bassa)" d="M200 310H262a9 9 0 0 1 0 18H218a9 9 0 0 0 0 18H262a9 9 0 0 1 0 18H200"/>
    <path class="flusso ramo-alto" d="M200 147H262a9 9 0 0 1 0 18H218a9 9 0 0 0 0 18H262a9 9 0 0 1 0 18H200"/>
    <path class="flusso ramo-basso" d="M200 310H262a9 9 0 0 1 0 18H218a9 9 0 0 0 0 18H262a9 9 0 0 1 0 18H200"/>
  </g>
  <rect class="cisterna" x="200" y="110" width="90" height="270" rx="16" ry="16"/>
  <text class="scritta forte alone" x="245" y="248" text-anchor="middle" id="s_media">--</text>
  <text class="scritta piccola alone" x="245" y="266" text-anchor="middle">media</text>
  <rect class="casa" x="460" y="30" width="90" height="90" rx="10" ry="10"/>
  <path class="serpentina" d="M472 104V46h12v58h12V46h12v58h12V46h12v58h6"/>
  <text class="scritta piccola" x="505" y="138" text-anchor="middle">Casa</text>

  <g class="valvola" data-sensore="r2" id="s_r2" tabindex="0" role="button" aria-label="Valvola a tre vie R2">
    <path d="M142 288h16l-8 12zM142 312h16l-8-12zM138 292v16l12-8z"/>
    <rect class="tocco" x="104" y="262" width="60" height="54" rx="8" ry="8"/>
    <text class="scritta piccola" x="136" y="274" text-anchor="end">R2</text>
    <text class="scritta" x="136" y="290" text-anchor="end" id="v_r2">--</text>
  </g>
  <g class="valvola fissa" aria-hidden="true">
    <path d="M360 52v16l12-8zM384 52v16l-12-8zM364 72h16l-8-12z"/>
  </g>
  <g class="pompa" data-sensore="r1" id="s_r1" tabindex="0" role="button" aria-label="Pompa solare R1">
    <circle cx="50" cy="300" r="10"/>
    <path d="M44 300l9-6v12z" class="freccia"/>
    <rect class="tocco" x="22" y="288" width="58" height="56" rx="8" ry="8"/>
    <text class="scritta piccola" x="50" y="326" text-anchor="middle">R1 pompa</text>
    <text class="scritta" x="50" y="341" text-anchor="middle" id="v_r1">--</text>
  </g>
  <g class="pompa" data-sensore="r3" id="s_r3" tabindex="0" role="button" aria-label="Pompa del riscaldamento R3">
    <circle cx="436" cy="60" r="10"/>
    <path d="M442 60l-9-6v12z" class="freccia"/>
    <rect class="tocco" x="418" y="44" width="36" height="52" rx="8" ry="8"/>
    <text class="scritta piccola" x="436" y="86" text-anchor="middle">R3</text>
    <text class="scritta" x="436" y="100" text-anchor="middle" id="v_r3">--</text>
  </g>

  <g class="sonda" data-sensore="t1" tabindex="0" role="button">
    <circle cx="125" cy="92" r="4.5"/>
    <rect class="tocco" x="20" y="46" width="120" height="52" rx="8" ry="8"/>
    <text class="scritta piccola" x="24" y="60">T1 pannelli</text>
    <text class="scritta forte" x="24" y="78" id="v_t1">--</text>
  </g>
  <g class="sonda" data-sensore="t19" tabindex="0" role="button">
    <circle cx="76" cy="300" r="4.5"/>
    <rect class="tocco" x="54" y="262" width="44" height="44" rx="8" ry="8"/>
    <text class="scritta piccola" x="76" y="274" text-anchor="middle">T19</text>
    <text class="scritta" x="76" y="290" text-anchor="middle" id="v_t19">--</text>
  </g>
  <g class="sonda" data-sensore="f19" tabindex="0" role="button">
    <rect class="tocco" x="20" y="350" width="100" height="44" rx="8" ry="8"/>
    <text class="scritta piccola" x="24" y="366">F19 portata</text>
    <text class="scritta" x="24" y="382" id="v_f19">--</text>
  </g>
  <g class="sonda" data-sensore="t5" tabindex="0" role="button">
    <circle cx="318" cy="60" r="4.5"/>
    <rect class="tocco" x="292" y="20" width="56" height="48" rx="8" ry="8"/>
    <text class="scritta piccola" x="318" y="32" text-anchor="middle">T5</text>
    <text class="scritta" x="318" y="48" text-anchor="middle" id="v_t5">--</text>
  </g>
  <g class="sonda" data-sensore="t3" tabindex="0" role="button">
    <circle cx="404" cy="60" r="4.5"/>
    <rect class="tocco" x="382" y="20" width="44" height="48" rx="8" ry="8"/>
    <text class="scritta piccola" x="404" y="32" text-anchor="middle">T3</text>
    <text class="scritta" x="404" y="48" text-anchor="middle" id="v_t3">--</text>
  </g>
  <g class="sonda" data-sensore="t17" tabindex="0" role="button">
    <circle cx="372" cy="150" r="4.5"/>
    <rect class="tocco" x="362" y="128" width="96" height="46" rx="8" ry="8"/>
    <text class="scritta piccola" x="382" y="142">T17 ritorno</text>
    <text class="scritta" x="382" y="158" id="v_t17">--</text>
  </g>
  <g class="sonda" data-sensore="p17" tabindex="0" role="button">
    <rect class="tocco" x="362" y="176" width="96" height="40" rx="8" ry="8"/>
    <text class="scritta piccola" x="382" y="190">P17 pressione</text>
    <text class="scritta" x="382" y="206" id="v_p17">--</text>
  </g>
  <g id="s_cisterna"></g>
</svg>`;

const STILE = `
  :host { display: block; }
  ha-card { overflow: hidden; }
  .corpo { padding: 12px 12px 10px; }
  .schema { display: block; width: 100%; height: auto; max-height: 560px; margin: 0 auto;
            font-family: var(--ha-font-family-body, var(--paper-font-body1_-_font-family, sans-serif)); }
  .tubo { fill: none; stroke-width: 4; stroke-linecap: round; stroke-linejoin: round; stroke-opacity: .72; }
  .tubo.caldo { stroke: var(--red-color, #db4437); }
  .tubo.freddo { stroke: var(--blue-color, #2196f3); }
  .tubo.tratteggio { stroke-dasharray: 8 5; stroke-linecap: butt; }
  .flusso { fill: none; stroke: var(--card-background-color, var(--ha-card-background, #fff)); stroke-width: 1.6;
            stroke-dasharray: 3 11; stroke-linecap: round; opacity: 0; }
  .circuito.attivo .flusso { opacity: .9; }
  .animato .circuito.attivo .flusso { animation: scorri 1.1s linear infinite; }
  @keyframes scorri { to { stroke-dashoffset: -14; } }
  @media (prefers-reduced-motion: reduce) { .animato .circuito.attivo .flusso { animation: none; } }
  /* le serpentine nella cisterna: dal rosso dove entra il caldo al blu dove esce,
     staccate dall'acqua da un bordo del colore della card; estremi a filo della parete */
  .tubo.serp { stroke-linecap: butt; }
  .serp-alone { fill: none; stroke: var(--card-background-color, var(--ha-card-background, #fff)); stroke-width: 8;
                stroke-linejoin: round; }
  .serp-caldo { stop-color: var(--red-color, #db4437); }
  .serp-freddo { stop-color: var(--blue-color, #2196f3); }
  /* il ritorno della serpentina alta incrocia il tubo caldo: uno stacco nel tubo sotto */
  .ponte { fill: none; stroke: var(--card-background-color, var(--ha-card-background, #fff)); stroke-width: 10; }
  /* la serpentina che la valvola R2 esclude, coi suoi tubi: grigia e senza flusso */
  .radice [data-r2="chiusa"] .tubo.ramo-basso,
  .radice [data-r2="aperta"] .tubo.ramo-alto { stroke: var(--disabled-text-color, #bdbdbd); }
  .radice .circuito[data-r2="chiusa"] .flusso.ramo-basso,
  .radice .circuito[data-r2="aperta"] .flusso.ramo-alto { opacity: 0; animation: none; }
  .pannello { fill: rgba(33, 150, 243, .16); stroke: var(--secondary-text-color, #727272); stroke-width: 1.5; stroke-linejoin: round; }
  .pannello-righe { stroke: var(--secondary-text-color, #727272); stroke-opacity: .6; stroke-width: 1; }
  .cisterna { fill: none; stroke: var(--secondary-text-color, #727272); stroke-width: 2; }
  .acqua { opacity: .9; }
  .casa { fill: rgba(127, 127, 127, .1); stroke: var(--secondary-text-color, #727272); stroke-width: 1.5; }
  .serpentina { fill: none; stroke: var(--red-color, #db4437); stroke-opacity: .6; stroke-width: 2.2; stroke-linejoin: round; }
  .scritta { font-size: 13px; font-weight: 600; fill: var(--primary-text-color, #212121); font-variant-numeric: tabular-nums; }
  .scritta.forte { font-size: 15px; font-weight: 700; }
  .scritta.piccola { font-size: 11px; font-weight: 500; fill: var(--secondary-text-color, #727272); }
  .guasto { fill: var(--error-color, #db4437); font-weight: 600; }
  .alone { paint-order: stroke; stroke: var(--card-background-color, var(--ha-card-background, #fff));
           stroke-width: 4px; stroke-linejoin: round; }
  .stretta .scritta { font-size: 15.5px; }
  .stretta .scritta.forte { font-size: 17px; }
  .stretta .scritta.piccola { font-size: 12.5px; }
  .sonda circle { fill: var(--card-background-color, var(--ha-card-background, #fff)); stroke: var(--primary-text-color, #212121); stroke-width: 2; }
  .sonda.guasta circle { fill: var(--error-color, #db4437); stroke: var(--error-color, #db4437); }
  .pompa circle { fill: var(--card-background-color, var(--ha-card-background, #fff)); stroke: var(--secondary-text-color, #727272); stroke-width: 2; }
  .pompa .freccia { fill: var(--secondary-text-color, #727272); }
  .pompa.accesa circle { fill: var(--green-color, #43a047); stroke: var(--green-color, #43a047); }
  .pompa.accesa .freccia { fill: #fff; }
  .valvola path { fill: var(--card-background-color, var(--ha-card-background, #fff)); stroke: var(--secondary-text-color, #727272);
                  stroke-width: 1.5; stroke-linejoin: round; }
  .valvola.accesa path { fill: var(--green-color, #43a047); stroke: var(--green-color, #43a047); }
  .tocco { fill: transparent; }
  [role="button"] { cursor: pointer; outline: none; }
  [role="button"]:hover .tocco { fill: rgba(127, 127, 127, .12); }
  [role="button"]:focus-visible .tocco { stroke: var(--primary-color, #03a9f4); stroke-width: 2; }
  .piede { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 4px 12px; margin-top: 6px;
           font-size: 12px; color: var(--secondary-text-color, #727272); }
  .piede a { color: var(--primary-color, #03a9f4); text-decoration: none; }
  .avviso { color: var(--error-color, #db4437); }
`;

class RiscaldamentoSchemaCard extends Base {
  setConfig(config) {
    this._config = { animazione: true, pagina: '', prefisso: 'sensor.riscaldamento_solare_', entita: {}, ...config };
    this._ids = {};
    if (this._radice) this._radice.classList.toggle('animato', this._config.animazione !== false);
  }

  static getStubConfig() { return {}; }

  getCardSize() { return 8; }

  getGridOptions() { return { columns: 'full', rows: 'auto', min_columns: 6 }; }

  set hass(hass) {
    this._hass = hass;
    if (!this._radice) return;
    // Home Assistant chiama questo setter a ogni cambio di QUALUNQUE entita':
    // si ridisegna solo se e' cambiata una delle nostre (o il tema).
    const firma = this._firma(hass);
    if (firma === this._ultimaFirma) return;
    this._ultimaFirma = firma;
    this._aggiorna();
  }

  connectedCallback() {
    if (!this._radice) this._crea();
    if (this._hass) { this._ultimaFirma = null; this.hass = this._hass; }
    if (typeof ResizeObserver !== 'undefined') {
      this._misura = this._misura || new ResizeObserver(voci => {
        const larga = voci[0].contentRect.width;
        if (larga > 0) this._radice.classList.toggle('stretta', larga < 520);
      });
      this._misura.observe(this._radice);
    }
  }

  disconnectedCallback() {
    this._misura?.disconnect();
  }

  _crea() {
    const ombra = this.attachShadow({ mode: 'open' });
    ombra.innerHTML = `<style>${STILE}</style>
      <ha-card>
        <div class="corpo">
          <div class="radice">${SCHEMA}</div>
          <div class="piede"><span class="quando"></span><span class="altro"></span></div>
        </div>
      </ha-card>`;
    this._radice = ombra.querySelector('.radice');
    this._radice.classList.toggle('animato', this._config?.animazione !== false);
    this._radice.addEventListener('click', e => {
      const g = e.target.closest('[data-sensore]');
      if (g) this._dettaglio(g.dataset.sensore);
    });
    this._radice.addEventListener('keydown', e => {
      const g = e.target.closest?.('[data-sensore]');
      if (g && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); this._dettaglio(g.dataset.sensore); }
    });
    // le sonde della cisterna: una riga per sonda, all'altezza giusta
    const gruppo = ombra.getElementById('s_cisterna');
    Object.entries(ALTEZZE).forEach(([k, y]) => {
      const g = document.createElementNS(SVG_NS, 'g');
      g.setAttribute('class', 'sonda');
      g.setAttribute('data-sensore', k);
      g.setAttribute('tabindex', '0');
      g.setAttribute('role', 'button');
      g.innerHTML = `<rect class="tocco" x="282" y="${y - 11}" width="80" height="22" rx="8" ry="8"/>
        <circle cx="290" cy="${y}" r="4.5"/>
        <text class="scritta" x="300" y="${y + 4.5}"><tspan class="scritta piccola">${k.toUpperCase()} </tspan><tspan class="valore">--</tspan></text>`;
      gruppo.appendChild(g);
    });
    this._ombra = ombra;
  }

  /* l'entita' di una sonda: dalla configurazione, o cercata per sigla */
  _id(k) {
    if (this._config.entita?.[k]) return this._config.entita[k];
    if (this._ids[k] && this._hass?.states[this._ids[k]]) return this._ids[k];
    const coda = k === 'calore' ? '_oggi' : '_' + k;
    const p = this._config.prefisso;
    this._ids[k] = Object.keys(this._hass?.states || {}).find(id => id.startsWith(p) && id.endsWith(coda)
      && (k !== 'calore' || id.includes('calore'))) || null;
    return this._ids[k];
  }

  _firma(hass) {
    const p = this._config.prefisso;
    let firma = hass.themes?.darkMode ? 'scuro' : 'chiaro';
    for (const id in hass.states) {
      if (id.startsWith(p)) firma += '|' + hass.states[id].state;
    }
    return firma;
  }

  /* {v: numero o null, stato: 'ok' | 'unknown' | 'unavailable' | 'manca', id} */
  _leggi(k) {
    const id = this._id(k);
    const s = id && this._hass.states[id];
    if (!s) return { v: null, stato: 'manca', id };
    const v = parseFloat(s.state);
    if (Number.isNaN(v)) return { v: null, stato: s.state === 'unknown' ? 'unknown' : 'unavailable', id, s };
    return { v, stato: 'ok', id, s };
  }

  _testo(id, valore) {
    const el = this._ombra.getElementById(id);
    if (el && el.textContent !== valore) el.textContent = valore;
  }

  _aggiorna() {
    if (!this._hass || !this._ombra) return;
    const scuro = !!this._hass.themes?.darkMode;
    const gradi = (v, breve) => v === null ? '--' : nf1.format(v) + (breve ? '°' : ' °C');
    const letti = {};
    ['t1', 't19', 'f19', 'r1', 'r2', 't5', 't3', 't17', 'p17', 'r3', ...Object.keys(ALTEZZE)]
      .forEach(k => { letti[k] = this._leggi(k); });
    const v = k => letti[k].v;

    ['t1', 't5', 't3', 't17'].forEach(k => this._testo('v_' + k, gradi(v(k))));
    this._testo('v_t19', gradi(v('t19'), true));
    this._testo('v_f19', v('f19') === null ? '--' : nf0.format(v('f19')) + ' l/h');
    this._testo('v_p17', v('p17') === null ? '--' : nf2.format(v('p17')) + ' bar');
    ['r1', 'r2', 'r3'].forEach(k => {
      const x = v(k);
      this._testo('v_' + k, x === null ? '--' : x > 0 ? nf0.format(x) + '%' : (k === 'r2' ? 'chiusa' : 'spenta'));
      this._ombra.getElementById('s_' + k).classList.toggle('accesa', x > 0);
    });
    // la pompa R1 fa scorrere il tratteggio, anche nelle serpentine; la serpentina
    // che la valvola R2 esclude, coi suoi tubi, diventa grigia (STILE)
    const r2 = v('r2') === null ? '' : v('r2') > 0 ? 'aperta' : 'chiusa';
    ['c_solare', 'c_serpentine'].forEach(id => {
      const g = this._ombra.getElementById(id);
      g.classList.toggle('attivo', v('r1') > 0);
      g.dataset.r2 = r2;
    });
    this._ombra.getElementById('c_casa').classList.toggle('attivo', v('r3') > 0);
    this._ombra.querySelectorAll('.sonda[data-sensore]').forEach(g => {
      const l = letti[g.dataset.sensore];
      g.classList.toggle('guasta', !!l && l.stato === 'unknown');
    });

    // la cisterna: colore dell'acqua, sonde e media
    const gradiente = this._ombra.getElementById('g_acqua');
    gradiente.textContent = '';
    const acqua = Object.keys(ALTEZZE).filter(k => v(k) !== null);
    acqua.forEach(k => {
      const stop = document.createElementNS(SVG_NS, 'stop');
      stop.setAttribute('offset', ((ALTEZZE[k] - CISTERNA.y) / CISTERNA.h).toFixed(3));
      stop.setAttribute('stop-color', coloreAcqua(v(k), scuro));
      gradiente.appendChild(stop);
    });
    if (!acqua.length) {
      const stop = document.createElementNS(SVG_NS, 'stop');
      stop.setAttribute('stop-color', 'transparent');
      gradiente.appendChild(stop);
    }
    this._testo('s_media', acqua.length ? gradi(acqua.reduce((a, k) => a + v(k), 0) / acqua.length) : '--');
    this._ombra.querySelectorAll('#s_cisterna .sonda').forEach(g => {
      const k = g.dataset.sensore, l = letti[k];
      const valore = g.querySelector('.valore');
      const testo = l.stato === 'unknown' ? 'guasta' : gradi(l.v, true);
      if (valore.textContent !== testo) valore.textContent = testo;
      valore.setAttribute('class', l.stato === 'unknown' ? 'valore guasto' : 'valore');
      g.style.display = l.stato === 'manca' ? 'none' : '';
    });
    this._ombra.querySelectorAll('[data-sensore]').forEach(g => {
      const k = g.dataset.sensore, l = letti[k];
      if (!l) return;
      const valore = l.stato === 'unknown' ? 'guasta' : l.stato === 'ok' ? l.s.state + ' ' + (l.s.attributes.unit_of_measurement || '') : 'non disponibile';
      g.setAttribute('aria-label', `${NOMI[k] || k} (${k.toUpperCase()}): ${valore}. Apri il dettaglio`);
    });

    // sotto lo schema: quando e' arrivata l'ultima misura, e il collegamento alla pagina
    // last_reported cambia a ogni messaggio, anche col valore uguale (HA 2024.3+)
    const ultimo = Object.values(letti).map(l => l.s && Date.parse(l.s.last_reported || l.s.last_updated)).filter(Boolean);
    const disponibili = Object.values(letti).some(l => l.stato === 'ok');
    const quando = this._ombra.querySelector('.quando');
    if (!disponibili) {
      quando.className = 'quando avviso';
      quando.textContent = 'Centralina del riscaldamento non raggiungibile: niente dati dal server.';
    } else {
      quando.className = 'quando';
      const t = new Date(Math.max(...ultimo));
      quando.textContent = 'Aggiornato alle ' + t.toLocaleTimeString('it-IT', { hour: '2-digit', minute: '2-digit' })
        + ' · tocca una sonda per il grafico';
    }
    const altro = this._ombra.querySelector('.altro');
    const pagina = indirizzoPagina(this._config.pagina, window.location);
    if (pagina && !altro.firstChild) {
      const a = document.createElement('a');
      a.href = pagina;
      a.target = '_blank';
      a.rel = 'noopener';
      a.textContent = 'Pagina completa ↗';
      altro.appendChild(a);
    }
  }

  _dettaglio(k) {
    const id = this._id(k);
    if (id) this.dispatchEvent(new CustomEvent('hass-more-info', { detail: { entityId: id }, bubbles: true, composed: true }));
  }
}

if (typeof customElements !== 'undefined' && !customElements.get('riscaldamento-schema-card')) {
  customElements.define('riscaldamento-schema-card', RiscaldamentoSchemaCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: 'riscaldamento-schema-card',
    name: 'Riscaldamento solare',
    description: 'Schema della cisterna solare con le misure di adesso (dispositivo MQTT "Riscaldamento solare").',
    preview: false,
  });
  console.info(`%c RISCALDAMENTO-SCHEMA-CARD %c ${VERSIONE} `, 'background:#c0392b;color:#fff', 'background:#eee;color:#c0392b');
}
