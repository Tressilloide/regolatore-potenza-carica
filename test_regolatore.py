"""Test automatici. Uso:  python -m unittest -v test_regolatore

I moduli puri (pianificatore, protezione, regolatore classico) si provano
ovunque. I test del servizio (sessioni, API web) richiedono le librerie del
venv del Pi (Flask, python-telegram-bot, ...): senza, vengono saltati.
Nessun test tocca la rete, la colonnina o i file del servizio: i file di
stato vanno in una cartella temporanea.
"""
import asyncio
import datetime
import gzip
import json
import os
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

from pianificatore import (Pianificatore, interpreta_orario, prossima_scadenza, valida_preset,
                           valida_programma, preset_attivo, PRESET_BASE)
from previsione import Previsione, fattore_nuvole
from protezione_contatore import prelevabile_effettivo, ProtezioneContatore
from regolatore_classico import RegolatoreClassico
import statistiche
import emporia
import riscaldamento
import cisterna
from sorveglianza_pressione import SorveglianzaPressione, testo_evento as testo_evento_pressione
from sorveglianza_fv import SorveglianzaFV, testo_evento


class Orologio:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class ora_italiana:
    """Dentro il with si conta in ora italiana, come i servizi (giorni e cambio d'ora)."""

    def __enter__(self):
        self.tz = os.environ.get('TZ')
        os.environ['TZ'] = 'Europe/Rome'
        time.tzset()
        return self

    def __exit__(self, *_):
        if self.tz is None:
            os.environ.pop('TZ', None)
        else:
            os.environ['TZ'] = self.tz
        time.tzset()


def config_base(**altro):
    cfg = {'POTENZA_PRELEVABILE': 1000, 'LIMITE_CONTATORE': 6600, 'MARGINE_CONTATORE': 300,
           'MODALITA': 'misto', 'MONOFASE_MIN_POWER': 1380, 'MONOFASE_MAX_POWER': 7360,
           'TRIFASE_MIN_POWER': 4140, 'TRIFASE_MAX_POWER': 22000, 'POTENZA_PROTEZIONE': 300,
           'TIMER_SPEGNIMENTO': 60, 'COOLDOWN_ACCENSIONE': 60, 'UPDATE_INTERVAL_S': 5,
           'SMOOTHING_ALPHA': 0.9, 'MAX_DELTA_PER_SEC': 1500, 'PID_FASE_MONOFASE': 0}
    cfg.update(altro)
    return cfg


def nuovo_pianificatore(cfg, minimo=1380, orologio=None):
    avvisi = []
    p = Pianificatore(cfg, minimo_colonnina=lambda: minimo, log=lambda m: None,
                      avvisa=avvisi.append, orologio=orologio or Orologio())
    return p, avvisi


class TestPianificatore(unittest.TestCase):
    def test_quota_per_modalita(self):
        cfg = config_base()
        p, _ = nuovo_pianificatore(cfg)
        self.assertEqual(p.quota_auto(0), 1000)
        cfg['MODALITA'] = 'sole'
        self.assertEqual(p.quota_auto(0), 0)
        cfg['MODALITA'] = 'preset'                 # senza elenco valgono quelli di serie
        self.assertEqual(p.quota_auto(0), 6600)
        cfg.update(PRESET=[{'nome': 'Notte', 'prelevabile': 4000, 'limite_kwh': 20},
                           {'nome': 'Rabbocco', 'prelevabile': 3000, 'limite_kwh': 10}], PRESET_ATTIVO=1)
        self.assertEqual(p.quota_auto(0), 3000)
        self.assertEqual(p.stato()['nome_modalita'], 'Preset Rabbocco')
        cfg['PRESET_ATTIVO'] = 7                    # indice rimasto da un elenco piu' lungo
        self.assertEqual(preset_attivo(cfg)['nome'], 'Notte')
        self.assertEqual(p.quota_auto(0), 4000)

    def test_preset_validi_e_no(self):
        ok, puliti = valida_preset([{'nome': '  Notte   piena ', 'prelevabile': '4000', 'limite_kwh': 20.4}])
        self.assertTrue(ok)
        self.assertEqual(puliti, [{'nome': 'Notte piena', 'prelevabile': 4000, 'limite_kwh': 20}])
        self.assertTrue(valida_preset(PRESET_BASE)[0])
        for sbagliato in ([], 'x', [{'nome': '', 'prelevabile': 1000}], [{'nome': 'A', 'prelevabile': 'tanto'}],
                          [{'nome': 'A', 'prelevabile': 30000}], [{'nome': 'A', 'prelevabile': 1000, 'limite_kwh': 200}],
                          [{'nome': 'A', 'prelevabile': 1}, {'nome': 'a', 'prelevabile': 2}],
                          [{'nome': str(n), 'prelevabile': 1000} for n in range(9)]):
            self.assertFalse(valida_preset(sbagliato)[0], sbagliato)

    def test_preset_veloce_resta_entro_il_contatore(self):
        cfg = config_base(MODALITA='preset')
        cfg['PIANIFICATORE'], _ = nuovo_pianificatore(cfg)
        # Casa a 2 kW senza sole: in tutto non oltre 6600 - 300
        self.assertEqual(prelevabile_effettivo(cfg, 2000), 6300)
        cfg['MODALITA'] = 'sole'
        self.assertEqual(prelevabile_effettivo(cfg, 2000), 2000)   # solo la casa
        self.assertEqual(prelevabile_effettivo(cfg, -3000), 0)     # il sole avanza

    def test_obiettivo_aspetta_il_minimo_poi_integra(self):
        orologio = Orologio()
        cfg = config_base(MODALITA='sole')
        # Trifase (minimo 4140): 10 kWh in 8 ore sono 1389 W medi, sotto il minimo
        p, _ = nuovo_pianificatore(cfg, minimo=4140, orologio=orologio)
        p.imposta_obiettivo(10, orologio.t + 8 * 3600)
        self.assertEqual(p.quota_auto(0), 0)
        self.assertFalse(p.in_recupero)
        # A 2,5 ore dalla scadenza ne servono 4444: si integra con la rete
        orologio.t += 5.5 * 3600
        quota = p.quota_auto(0)
        self.assertTrue(p.in_recupero)
        self.assertGreaterEqual(quota, 4140 + Pianificatore.MARGINE_ACCENSIONE)
        # Col sole che avanza ne serve meno dalla rete
        self.assertLess(p.quota_auto(-3000), quota)

    def test_obiettivo_resta_agganciato_fino_alla_fine(self):
        orologio = Orologio()
        cfg = config_base(MODALITA='sole')
        p, avvisi = nuovo_pianificatore(cfg, minimo=1380, orologio=orologio)
        p.imposta_obiettivo(10, orologio.t + 6 * 3600)       # 1852 W medi
        self.assertGreater(p.quota_auto(0), 1380)
        # Caricando al minimo la potenza necessaria scende sotto il minimo:
        # l'integrazione deve restare, o l'auto si spegnerebbe a ogni giro
        p.aggiungi_energia(8)
        orologio.t += 2 * 3600
        self.assertGreaterEqual(p.quota_auto(0), 1380 + Pianificatore.MARGINE_ACCENSIONE)
        p.aggiungi_energia(2.5)
        self.assertIsNone(p.obiettivo)
        self.assertEqual(p.quota_auto(0), 0)
        self.assertTrue(any('raggiunto' in a for a in avvisi))

    def test_obiettivo_scaduto(self):
        orologio = Orologio()
        p, avvisi = nuovo_pianificatore(config_base(), orologio=orologio)
        p.imposta_obiettivo(30, orologio.t + 3600)
        p.aggiungi_energia(5)
        orologio.t += 3601
        p.controlla()
        self.assertIsNone(p.obiettivo)
        self.assertTrue(any('non raggiunto' in a for a in avvisi))

    def test_obiettivo_valori_non_validi(self):
        orologio = Orologio()
        p, _ = nuovo_pianificatore(config_base(), orologio=orologio)
        self.assertFalse(p.imposta_obiettivo(0, orologio.t + 3600)[0])
        self.assertFalse(p.imposta_obiettivo(500, orologio.t + 3600)[0])
        self.assertFalse(p.imposta_obiettivo(10, orologio.t - 10)[0])
        self.assertFalse(p.imposta_obiettivo(10, orologio.t + 72 * 3600)[0])
        self.assertFalse(p.imposta_obiettivo('x', orologio.t + 3600)[0])

    def test_persistenza(self):
        orologio = Orologio()
        salvati = []
        p = Pianificatore(config_base(), log=lambda m: None, salva=salvati.append,
                          orologio=orologio)
        p.imposta_obiettivo(12, orologio.t + 5 * 3600)
        p.aggiungi_energia(2)
        q, _ = nuovo_pianificatore(config_base(), orologio=orologio)
        q.importa(salvati[-1])
        self.assertEqual(q.obiettivo['fatti'], 2)
        # Gia' scaduti al riavvio: non si riprendono
        orologio.t += 6 * 3600
        r, _ = nuovo_pianificatore(config_base(), orologio=orologio)
        r.importa(salvati[-1])
        self.assertIsNone(r.obiettivo)
        r.importa("spazzatura")
        r.importa({'obiettivo': {'kwh': 'x'}})
        self.assertIsNone(r.obiettivo)

    def test_salvataggio_che_fallisce_non_ferma_nulla(self):
        def rotto(_):
            raise OSError("disco pieno")
        p = Pianificatore(config_base(), log=lambda m: None, salva=rotto, orologio=Orologio())
        self.assertTrue(p.imposta_obiettivo(10, p.ora() + 3600)[0])

    def test_orari(self):
        self.assertEqual(interpreta_orario('7'), (7, 0))
        self.assertEqual(interpreta_orario('7:30'), (7, 30))
        self.assertEqual(interpreta_orario('07.45'), (7, 45))
        self.assertEqual(interpreta_orario('730'), (7, 30))
        self.assertEqual(interpreta_orario('1830'), (18, 30))
        for sbagliato in ('25:00', '7:61', 'domani', ''):
            self.assertIsNone(interpreta_orario(sbagliato), sbagliato)

    def test_prossima_scadenza(self):
        adesso = time.mktime((2026, 11, 10, 20, 0, 0, 0, 0, -1))
        domani = prossima_scadenza(7, 30, adesso)
        self.assertEqual(time.localtime(domani)[2:5], (11, 7, 30))
        stasera = prossima_scadenza(22, 0, adesso)
        self.assertEqual(time.localtime(stasera)[2:5], (10, 22, 0))


class TestProtezione(unittest.TestCase):
    def test_spegne_se_anche_il_minimo_supera_il_limite(self):
        cfg = config_base()
        wb = FintaWallbox(cfg, fase=1, setpoint=6000)
        p = ProtezioneContatore(cfg, log=lambda m: None)
        p.aggiorna_fasi([2000, 2000, 2000 + 1500], 6000, True)   # casa 1,5 kW + auto 6 kW
        self.assertFalse(p.controlla(wb, sole=2000))             # 5,5 kW: sotto il limite
        p.aggiorna_fasi([3000, 3000, 6000], 6000, True)           # casa 6 kW
        self.assertTrue(p.controlla(wb, sole=0))
        self.assertFalse(wb.is_on)

    def test_riduce_l_auto(self):
        cfg = config_base()
        wb = FintaWallbox(cfg, fase=1, setpoint=6000)
        p = ProtezioneContatore(cfg, log=lambda m: None)
        p.aggiorna_fasi([2200, 2200, 3600], 6000, True)           # casa 2 kW + auto 6 kW
        self.assertTrue(p.controlla(wb, sole=0))
        self.assertTrue(wb.is_on)
        self.assertEqual(wb.current_set_power, 4300)              # 6300 - 2000


class TestRiaccensione(unittest.TestCase):
    """La sera del 12/11/2026: fornelli che attaccano e staccano, casa fra
    4,5 e 6,5 kW, e l'auto riaccesa ogni due minuti per essere spenta subito."""

    def protezione(self, orologio):
        return ProtezioneContatore(config_base(), log=lambda m: None, orologio=orologio)

    def test_spazio_con_il_picco_recente_della_casa(self):
        orologio = Orologio()
        p = self.protezione(orologio)
        self.assertTrue(p.spazio_per_accendere(0, 1380))          # nessuna misura: non si blocca
        p.aggiorna_fasi([5329, 0, 0], 0, False)
        orologio.t += 120
        p.aggiorna_fasi([4748, 0, 0], 0, False)                  # la casa e' scesa un attimo
        self.assertEqual(p.casa_di_picco(), 5329)
        self.assertFalse(p.spazio_per_accendere(64, 1380))        # 5329 + 1380 - 64 > 6600
        self.assertTrue(p.spazio_per_accendere(3000, 1380))       # col sole ci starebbe
        orologio.t += 601                                         # dieci minuti di casa tranquilla
        p.aggiorna_fasi([4748, 0, 0], 0, False)
        self.assertEqual(p.casa_di_picco(), 4748)
        self.assertTrue(p.spazio_per_accendere(64, 1380))
        # senza limite del contatore non c'e' niente da proteggere
        p.config['LIMITE_CONTATORE'] = 0
        p.aggiorna_fasi([9000, 0, 0], 0, False)
        self.assertTrue(p.spazio_per_accendere(0, 1380))

    def sera_col_forno(self, minuti, con_riserva):
        """La sera del 15/11/2026: casa a 1300 W piu' un carico da 2600 W
        acceso un minuto si' e uno no, modalita' Sole + rete con 5 kW.
        Ritorna (prelievo massimo dopo i primi tre minuti, interventi)."""
        orologio = Orologio()
        cfg = config_base(MODALITA='misto', POTENZA_PRELEVABILE=5000)
        cfg['PIANIFICATORE'], _ = nuovo_pianificatore(cfg, orologio=orologio)
        p = ProtezioneContatore(cfg, log=lambda m: None, orologio=orologio)
        if con_riserva:
            cfg['PROTEZIONE'] = p
        reg = RegolatoreClassico(cfg, log=lambda m: None, orologio=orologio)
        wb = FintaWallbox(cfg, fase=0, setpoint=4700)
        massimo = 0
        for minuto in range(minuti):
            casa = 1300 + (2600 if minuto % 2 else 0)
            totale = casa + wb.current_set_power * wb.is_on
            if minuto >= 3:
                massimo = max(massimo, totale)
            p.aggiorna_fasi([totale, 0, 0], wb.current_set_power if wb.is_on else 0, False)
            if not p.controlla(wb, 0):
                reg.passo(wb, sole=0, consumo=totale, casa=casa)
            orologio.t += 60
        return massimo, p.interventi

    def test_carico_che_attacca_e_stacca(self):
        # com'era: ogni due minuti oltre il limite, e la protezione che rincorre
        massimo, interventi = self.sera_col_forno(30, con_riserva=False)
        self.assertGreater(massimo, 8000)
        self.assertGreater(interventi, 10)
        # con la riserva: dopo il primo giro l'auto resta dove ci sta anche col forno acceso
        massimo, interventi = self.sera_col_forno(30, con_riserva=True)
        self.assertLessEqual(massimo, 6600)
        self.assertLessEqual(interventi, 1)

    def test_la_riserva_finisce_dieci_minuti_dopo_il_carico(self):
        orologio = Orologio()
        cfg = config_base(MODALITA='misto', POTENZA_PRELEVABILE=5000)
        p = cfg['PROTEZIONE'] = ProtezioneContatore(cfg, log=lambda m: None, orologio=orologio)
        p.aggiorna_fasi([3900, 0, 0], 0, False)
        orologio.t += 60
        p.aggiorna_fasi([1300, 0, 0], 0, False)
        self.assertEqual(p.riserva_casa(), 2600)
        self.assertEqual(prelevabile_effettivo(cfg, 1300), 6300 - 2600)
        orologio.t += 601
        p.aggiorna_fasi([1300, 0, 0], 0, False)
        self.assertEqual(p.riserva_casa(), 0)
        self.assertEqual(prelevabile_effettivo(cfg, 1300), 6300)

    def test_il_regolatore_non_riaccende_subito(self):
        orologio = Orologio()
        cfg = config_base(MODALITA='misto', POTENZA_PRELEVABILE=4000)
        cfg['PIANIFICATORE'], _ = nuovo_pianificatore(cfg, orologio=orologio)
        p = cfg['PROTEZIONE'] = ProtezioneContatore(cfg, log=lambda m: None, orologio=orologio)
        reg = RegolatoreClassico(cfg, log=lambda m: None, orologio=orologio)
        wb = FintaWallbox(cfg, fase=0)
        p.aggiorna_fasi([5329, 0, 0], 0, False)
        orologio.t += 120
        p.aggiorna_fasi([4748, 0, 0], 0, False)
        # l'eccedenza basterebbe (6300 - 4748 = 1552 > 1380), ma due minuti fa la casa era a 5,3 kW
        reg.passo(wb, sole=64, consumo=4748, casa=4748)
        self.assertFalse(wb.is_on)
        orologio.t += 601
        p.aggiorna_fasi([4748, 0, 0], 0, False)
        reg.passo(wb, sole=64, consumo=4748, casa=4748)
        self.assertTrue(wb.is_on)


class FintaWallbox:
    """Il minimo di WallboxController che serve a regolatori e protezione."""

    def __init__(self, cfg, fase=0, setpoint=0):
        self.cfg, self.fase = cfg, fase
        self.is_on = setpoint > 0
        self.current_set_power = setpoint
        self.display_power = float(setpoint)
        self.pending_off_until = 0
        self.max_reached_start = None
        self.max_notified = False
        self.tetto_contatore = None
        self.accensioni = 0

    def limiti_potenza(self):
        if self.fase == 0:
            return self.cfg['MONOFASE_MIN_POWER'], self.cfg['MONOFASE_MAX_POWER']
        return self.cfg['TRIFASE_MIN_POWER'], self.cfg['TRIFASE_MAX_POWER']

    def potenza_reale(self):
        return self.current_set_power if self.is_on else None

    def set_power(self, watts, bypass):
        minimo, massimo = self.limiti_potenza()
        if self.tetto_contatore is not None:
            massimo = max(minimo, min(massimo, self.tetto_contatore))
        self.current_set_power = int(max(minimo, min(massimo, watts)))
        self.display_power = float(self.current_set_power)

    def turn_on(self):
        if self.is_on:
            return False
        self.set_power(self.limiti_potenza()[0], True)
        self.is_on = True
        self.accensioni += 1
        return True

    def turn_off(self, force=False, urgente=False):
        self.is_on = False


class TestClassicoConPianificatore(unittest.TestCase):
    """Di notte, casa a 500 W, colonnina monofase."""

    def passo_notte(self, modalita, **altro):
        orologio = Orologio()
        cfg = config_base(MODALITA=modalita, **altro)
        cfg['PIANIFICATORE'], _ = nuovo_pianificatore(cfg, orologio=orologio)
        wb = FintaWallbox(cfg, fase=0)
        reg = RegolatoreClassico(cfg, log=lambda m: None, orologio=orologio)
        reg.passo(wb, sole=0, consumo=500, casa=500)
        return wb, cfg

    def test_solo_sole_non_accende(self):
        wb, _ = self.passo_notte('sole')
        self.assertFalse(wb.is_on)

    def test_misto_accende_se_il_prelevabile_basta(self):
        self.assertFalse(self.passo_notte('misto', POTENZA_PRELEVABILE=1000)[0].is_on)
        self.assertTrue(self.passo_notte('misto', POTENZA_PRELEVABILE=2000)[0].is_on)

    def test_preset_accende(self):
        self.assertTrue(self.passo_notte('preset')[0].is_on)
        debole = [{'nome': 'Poco', 'prelevabile': 1000, 'limite_kwh': 0}]
        self.assertFalse(self.passo_notte('preset', PRESET=debole)[0].is_on)

    def regolatore_calmo(self, setpoint=3000, **altro):
        orologio = Orologio()
        cfg = config_base(**dict(dict(REGOLAZIONE_CALMA=True, CALMA_SOGLIA_W=500, CALMA_INTERVALLO_S=30), **altro))
        wb = FintaWallbox(cfg, fase=0, setpoint=setpoint)
        righe = []
        return RegolatoreClassico(cfg, log=righe.append, orologio=orologio), wb, orologio, righe

    def test_calma_salta_i_cambi_piccoli_e_ravvicinati(self):
        reg, wb, orologio, righe = self.regolatore_calmo()
        reg._imposta(wb, 3300, False, "Aumento")           # sotto la soglia
        self.assertEqual(wb.current_set_power, 3000)
        reg._imposta(wb, 3600, False, "Aumento")           # sopra: passa
        self.assertEqual(wb.current_set_power, 3600)
        orologio.t += 10
        reg._imposta(wb, 4300, False, "Aumento")           # troppo presto
        reg._imposta(wb, 3000, False, "Diminuisco")        # calo normale: troppo presto anche lui
        self.assertEqual(wb.current_set_power, 3600)
        reg._imposta(wb, 2500, False, "Diminuisco")        # calo grosso (due soglie): subito
        self.assertEqual(wb.current_set_power, 2500)
        orologio.t += 31
        reg._imposta(wb, 3100, False, "Diminuisco")        # passato l'intervallo
        self.assertEqual(wb.current_set_power, 3100)
        self.assertEqual(reg.cambi_evitati, 3)
        # il verbo del registro segue il verso vero del cambio
        self.assertIn("Aumento: 2500W -> 3100W", righe[-1])
        self.assertIn("Diminuisco: 3600W -> 2500W", righe[-2])

    def test_senza_calma_passa_tutto(self):
        reg, wb, _, _ = self.regolatore_calmo(REGOLAZIONE_CALMA=False)
        reg._imposta(wb, 3100, False, "Aumento")
        self.assertEqual(wb.current_set_power, 3100)
        # i comandi forzati (minimo, massimo) passano anche in calma
        reg, wb, _, _ = self.regolatore_calmo()
        reg._imposta(wb, 3100, True, "Aumento al massimo")
        self.assertEqual(wb.current_set_power, 3100)

    def test_programma_settimanale(self):
        # lunedi' 15 giugno 2026, ore 10
        orologio = Orologio(mezzanotte() + 10 * 3600)
        cfg = config_base(MODALITA='sole')
        p, avvisi = nuovo_pianificatore(cfg, orologio=orologio)
        ok, _ = p.imposta_programma([{'giorni': [0, 1, 2, 3, 4], 'ora': '7:00', 'kwh': 15, 'attivo': True},
                                     {'giorni': [5], 'ora': '09:30', 'kwh': 30, 'attivo': False}])
        self.assertTrue(ok)
        # la prossima e' martedi' alle 7: fra 21 ore, quindi e' gia' l'obiettivo
        self.assertEqual(p.obiettivo['kwh'], 15)
        self.assertTrue(p.obiettivo['ricorrente'])
        martedi = mezzanotte() + 86400 + 7 * 3600
        self.assertEqual(p.obiettivo['entro'], martedi)
        # annullarlo salta solo martedi': il prossimo e' mercoledi', che parte 24 ore prima
        p.annulla_obiettivo()
        p.controlla()
        self.assertIsNone(p.obiettivo)
        self.assertEqual(p.stato()['prossima_programma']['entro'], martedi + 86400)
        orologio.t = martedi + 60
        p.controlla()
        self.assertEqual(p.obiettivo['entro'], martedi + 86400)
        # auto mai vista: alla scadenza niente avviso, e riparte quello di giovedi'
        orologio.t = martedi + 86400 + 1
        p.controlla()
        self.assertEqual(avvisi, [])
        self.assertEqual(p.obiettivo['entro'], martedi + 2 * 86400)
        # l'auto carica 6 kWh e poi viene staccata: l'obiettivo del programma resta e riparte da zero
        p.aggiungi_energia(6)
        self.assertFalse(p.auto_scollegata())
        self.assertEqual((p.obiettivo['fatti'], p.obiettivo['ricorrente']), (0.0, True))
        # un obiettivo messo a mano ha la precedenza, e lo scollegamento lo annulla
        p.imposta_obiettivo(5, orologio.t + 3600)
        p.controlla()
        self.assertFalse(p.obiettivo['ricorrente'])
        self.assertTrue(p.auto_scollegata())
        self.assertIsNone(p.obiettivo)
        p.controlla()
        self.assertTrue(p.obiettivo['ricorrente'])     # e il programma riprende il suo posto
        # raggiunto col sole, poi l'auto esce: al rientro va ricaricata, quindi torna attivo
        p.aggiungi_energia(15)
        self.assertIsNone(p.obiettivo)
        self.assertFalse(p.auto_scollegata())
        self.assertEqual((p.obiettivo['entro'], p.obiettivo['fatti']), (martedi + 2 * 86400, 0.0))
        # persistenza
        q, _ = nuovo_pianificatore(cfg, orologio=orologio)
        q.importa(p.esporta())
        self.assertEqual(len(q.programma), 2)
        self.assertEqual(q.programma[0]['ora'], '07:00')
        # regole sbagliate
        for sbagliata in ([{'giorni': [], 'ora': '7:00', 'kwh': 10}], [{'giorni': [9], 'ora': '7:00', 'kwh': 10}],
                          [{'giorni': [1], 'ora': '25:00', 'kwh': 10}], [{'giorni': [1], 'ora': '7:00', 'kwh': 0}], 'x'):
            self.assertFalse(valida_programma(sbagliata)[0], sbagliata)
        self.assertTrue(p.imposta_programma([])[0])

    def test_obiettivo_aspetta_il_sole_previsto(self):
        orologio = Orologio()
        cfg = config_base(MODALITA='sole')
        p, _ = nuovo_pianificatore(cfg, orologio=orologio)
        p.imposta_obiettivo(20, orologio.t + 10 * 3600)
        # senza previsione: 20 kWh in 10 ore sono 2222 W medi, sopra il minimo -> rete subito
        self.assertGreater(p.quota_auto(500), 0)
        self.assertTrue(p.in_recupero)
        # con 20 kWh di sole previsti (se ne contano 14): dalla rete ne servono 6, cioe' 667 W: si aspetta
        p.imposta_obiettivo(20, orologio.t + 10 * 3600)
        p.sole_atteso = lambda da, a: 20.0
        self.assertEqual(p.quota_auto(500), 0)
        self.assertFalse(p.in_recupero)
        self.assertEqual(p.stato()['obiettivo']['sole_previsto_kwh'], 20.0)
        self.assertAlmostEqual(p.stato()['obiettivo']['potenza_necessaria'], 667, delta=1)
        # il sole non e' arrivato e manca poco: la rete da sola farebbe fatica, si smette di aspettare
        orologio.t += 5.5 * 3600
        self.assertGreater(p.quota_auto(500), 3000)
        self.assertTrue(p.in_recupero)
        # una previsione che si rompe non ferma la carica
        p.imposta_obiettivo(20, orologio.t + 10 * 3600)
        p.sole_atteso = lambda da, a: 1 / 0
        self.assertGreater(p.quota_auto(500), 0)

    def test_obiettivo_accende_di_notte(self):
        orologio = Orologio()
        cfg = config_base(MODALITA='sole')
        cfg['PIANIFICATORE'], _ = nuovo_pianificatore(cfg, orologio=orologio)
        cfg['PIANIFICATORE'].imposta_obiettivo(10, orologio.t + 5 * 3600)
        wb = FintaWallbox(cfg, fase=0)
        RegolatoreClassico(cfg, log=lambda m: None, orologio=orologio).passo(
            wb, sole=0, consumo=500, casa=500)
        self.assertTrue(wb.is_on)


# ---------------------------------------------------------------------------
# Servizio (richiede le librerie del venv del Pi)
# ---------------------------------------------------------------------------
def mezzanotte(anno=2026, mese=6, giorno=15):
    return time.mktime((anno, mese, giorno, 0, 0, 0, 0, 0, -1))


def giornata(inizio, consumo=lambda ora: 1000, sole=lambda ora: 0, auto=lambda ora: 0, minuti=1440):
    """Un campione al minuto; le funzioni ricevono l'ora del giorno (decimale)."""
    return [(inizio + m * 60, consumo(m / 60), sole(m / 60), auto(m / 60), None) for m in range(minuti)]


class TestPrevisione(unittest.TestCase):
    def storia(self, giorni=6, sole=lambda h: 4000 if 10 <= h < 16 else 0, **altro):
        campioni = []
        for n in range(giorni):
            campioni += giornata(mezzanotte() + n * 86400, sole=sole, **altro)
        return statistiche.aggrega(campioni)

    def test_senza_storia_non_si_prevede(self):
        p = Previsione(orologio=lambda: mezzanotte())
        self.assertIsNone(p.sole_per_auto(mezzanotte(), mezzanotte() + 86400))
        self.assertEqual(p.riepilogo(), {'fonte': None})

    def test_dallo_storico(self):
        adesso = mezzanotte() + 6 * 86400 + 60          # il settimo giorno, appena dopo mezzanotte
        p = Previsione(orologio=lambda: adesso)
        p.aggiorna_storia(self.storia())
        self.assertEqual(p.fonte(), 'storico')
        r = p.riepilogo()
        self.assertEqual(r['oggi_restante_kwh'], 24.0)      # sei ore a 4 kW
        self.assertEqual(r['domani_kwh'], 24.0)
        self.assertEqual(r['oggi_restante_auto_kwh'], 18.0) # la casa da 1 kW passa prima
        # solo un pezzo della giornata, anche con ore a meta'
        self.assertAlmostEqual(p.sole_per_auto(adesso + 10.5 * 3600 - 60, adesso + 12 * 3600 - 60), 4.5)

    def test_col_meteo_e_con_le_nuvole(self):
        adesso = mezzanotte() + 6 * 86400 + 60
        p = Previsione(orologio=lambda: adesso)
        p.aggiorna_storia(self.storia())
        ore = [{'t': adesso - 60 + h * 3600, 'nuvole': 100} for h in range(48)]
        self.assertEqual(p.imposta_meteo(ore + [{'t': 'boh', 'nuvole': 5}, {'nuvole': 5}]), 48)
        self.assertEqual(p.fonte(), 'meteo')
        self.assertAlmostEqual(fattore_nuvole(100), 0.15)
        self.assertAlmostEqual(fattore_nuvole(100, 0.75), 0.25)
        self.assertAlmostEqual(fattore_nuvole(0), 1.0)
        self.assertEqual(p.riepilogo()['domani_kwh'], 3.2)   # il 15% del 90% del sereno (24 kWh)
        self.assertEqual(p.nuvole_di_domani(), 100.0)
        # la perdita si impara dai giorni nuvolosi gia' passati: qui hanno reso il 10% e il 12%
        self.assertEqual(p.impara_perdita([(100, 6.48, 72)]), 0.85)             # un giorno solo non basta
        self.assertAlmostEqual(p.impara_perdita([(100, 6.48, 72), (100, 7.776, 72), (20, 70, 72), ('x', 1, 1)]), 0.89)
        self.assertEqual(p.giorni_imparati, 2)
        self.assertAlmostEqual(p.riepilogo()['domani_kwh'], 2.4, places=1)
        self.assertEqual(p.impara_perdita([(100, 60, 72), (100, 65, 72)]), 0.6)   # mai sotto 0,6
        p.impara_perdita([])
        # sereno e nuvole a meta': il 90% e poi un quarto della perdita (0,85 x 0,5^2)
        for nuvole, kwh in ((0, 21.6), (50, 17.0)):
            p.imposta_meteo([{'t': adesso - 60 + h * 3600, 'nuvole': nuvole} for h in range(48)])
            self.assertEqual(p.riepilogo()['domani_kwh'], kwh)
        # data in formato ISO, come la manda Home Assistant
        self.assertEqual(p.imposta_meteo([{'t': '2026-06-21T10:00:00+00:00', 'nuvole': 0}]), 1)
        # un meteo vecchio non si usa piu'
        p.meteo_del = adesso - 12 * 3600
        self.assertEqual(p.fonte(), 'storico')

    def test_correzione_con_la_mattina_di_oggi(self):
        # oggi fino alle 13 il tetto ha reso la meta' del solito
        giorni = self.storia()
        oggi = statistiche.aggrega(giornata(mezzanotte() + 6 * 86400, minuti=13 * 60,
                                            sole=lambda h: 2000 if 10 <= h < 16 else 0))
        giorni.update(oggi)
        adesso = mezzanotte() + 6 * 86400 + 13 * 3600
        p = Previsione(orologio=lambda: adesso)
        p.aggiorna_storia(giorni)
        self.assertAlmostEqual(p.correzione_di_oggi(), 0.5)
        r = p.riepilogo()
        self.assertEqual(r['oggi_restante_kwh'], 6.0)        # tre ore a 2 kW invece di 4
        self.assertEqual(r['domani_kwh'], 24.0)              # domani no


class TestStatistiche(unittest.TestCase):
    PREZZI = {'acquisto': 0.25, 'vendita': 0.10}

    def test_bilancio_di_un_giorno(self):
        g = statistiche.aggrega(giornata(mezzanotte(), sole=lambda h: 3000 if 10 <= h < 14 else 0))
        r = g['2026-06-15']
        self.assertEqual(r['n'], 1440)
        sole, consumo, auto, prelievo, immessa, auto_sole = statistiche._somma_ore(r)
        self.assertEqual((sole, consumo, auto, prelievo, immessa), (12000, 24000, 0, 20000, 8000))
        self.assertEqual(r['ore'][11], [3000, 1000, 0, 0, 2000, 0])
        self.assertEqual(r['ore'][3], [0, 1000, 0, 1000, 0, 0])
        self.assertEqual(r['pk']['sole'][0], 3000)
        self.assertEqual(r['pk']['prelievo'][0], 1000)
        self.assertEqual(sum(r['ip']), 1200)            # venti ore di prelievo, quattro in immissione
        self.assertEqual(r['ip'][2], 1200)              # tutte fra 1000 e 1500 W
        self.assertIsNone(r['fasi'])

    def test_il_rumore_notturno_non_e_produzione(self):
        r = statistiche.aggrega(giornata(mezzanotte(), sole=lambda h: 32))['2026-06-15']
        self.assertEqual(statistiche._somma_ore(r)[statistiche.SOLE], 0)

    def test_all_auto_va_il_sole_che_avanza_alla_casa(self):
        carica = lambda h: 2000 if 12 <= h < 14 else 0
        r = statistiche.aggrega(giornata(
            mezzanotte(), consumo=lambda h: 1000 + carica(h), sole=lambda h: 2500, auto=carica))['2026-06-15']
        tot = statistiche._somma_ore(r)
        self.assertEqual(tot[statistiche.AUTO], 4000)
        self.assertEqual(tot[statistiche.AUTO_SOLE], 3000)          # 2500 di sole - 1000 di casa, per due ore
        self.assertEqual(len(r['ric']), 1)
        self.assertEqual(r['ric'][0][2:], [4000, 3000, 2000])
        self.assertEqual(r['ia'][2], 120)

    def test_valore_fermo_a_colonnina_spenta(self):
        # l'auto carica un'ora a 3 kW, poi la colonnina viene spenta dal quadro:
        # il dichiarato resta 3000 ma il consumo torna quello della casa
        reale = lambda h: 3000 if 20 <= h < 21 else 0
        r = statistiche.aggrega(giornata(
            mezzanotte(), consumo=lambda h: 800 + reale(h), auto=lambda h: 3000 if h >= 20 else 0))['2026-06-15']
        self.assertEqual(statistiche._somma_ore(r)[statistiche.AUTO], 3000)
        # anche se dopo la casa consuma tanto, un valore fermo non riparte
        r = statistiche.aggrega(giornata(
            mezzanotte(), consumo=lambda h: 800 + reale(h) + (2500 if h >= 22 else 0),
            auto=lambda h: 3000 if h >= 20 else 0))['2026-06-15']
        self.assertEqual(statistiche._somma_ore(r)[statistiche.AUTO], 3000)

    def test_dichiarato_oltre_il_misurato(self):
        # trifase: la colonnina dichiara 22 kW, il sensore ne misura 11,5 in tutto
        r = statistiche.aggrega(giornata(
            mezzanotte(), consumo=lambda h: 11500 if 10 <= h < 12 else 500,
            auto=lambda h: 22000 if 10 <= h < 12 else 0))['2026-06-15']
        self.assertEqual(statistiche._somma_ore(r)[statistiche.AUTO], 22000)   # (11500 - 500) x 2 h
        self.assertEqual(r['pk']['auto'][0], 11000)

    def test_buchi_e_doppioni(self):
        t = mezzanotte()
        campioni = [(t, 6000, 0, 0, None), (t, 6000, 0, 0, None),        # doppione
                    (t + 60, 6000, 0, 0, None), (t + 3600, 6000, 0, 0, None)]   # buco di un'ora
        r = statistiche.aggrega(campioni)['2026-06-15']
        self.assertEqual(r['n'], 3)
        self.assertEqual(statistiche._somma_ore(r)[statistiche.CONSUMO], 300)

    def test_fasi(self):
        t = mezzanotte()
        campioni = [(t + m * 60, 1200, 600, 0, [600, 400, 200, 200, 200, 200]) for m in range(60)]
        r = statistiche.aggrega(campioni)['2026-06-15']
        self.assertEqual(r['fasi'], [600, 400, 200, 200, 200, 200])
        self.assertEqual(r['fmax'], [600, 400, 200])
        self.assertEqual(r['nf'], 60)

    def test_ricarica_a_cavallo_della_mezzanotte(self):
        t = mezzanotte()
        carica = lambda h: 2000 if h >= 23 else 0
        ieri = giornata(t - 86400, consumo=lambda h: 500 + carica(h), auto=carica)
        oggi = giornata(t, consumo=lambda h: 500 + (2000 if h < 1 else 0) + (1500 if 8 <= h < 8.05 else 0),
                        auto=lambda h: 2000 if h < 1 else (1500 if 8 <= h < 8.05 else 0))
        giorni = statistiche.aggrega(ieri + oggi)
        elenco, brevi = statistiche.ricariche(giorni.values())
        self.assertEqual(len(elenco), 1)
        self.assertEqual(brevi, 1)                      # i tre minuti delle 8
        self.assertEqual(elenco[0]['kwh'], 4.0)
        self.assertEqual(elenco[0]['minuti'], 120)
        self.assertEqual(elenco[0]['potenza_media'], 2000)

    def test_archivio(self):
        t = mezzanotte()
        campioni = giornata(t - 86400) + giornata(t, minuti=600)
        with tempfile.TemporaryDirectory() as d:
            percorso = os.path.join(d, 'stat.jsonl')
            archivio = statistiche.Archivio(percorso)
            self.assertEqual(archivio.giorni(), {})
            self.assertEqual(archivio.archivia(campioni, oggi='2026-06-15'), ['2026-06-14'])
            self.assertEqual(archivio.archivia(campioni, oggi='2026-06-15'), [])    # gia' fatto
            with open(percorso, 'a') as f:
                f.write('{"g": "2026-06-1')                                          # riga troncata
            riletto = statistiche.Archivio(percorso).giorni()
            self.assertEqual(list(riletto), ['2026-06-14'])
            self.assertEqual(riletto['2026-06-14']['n'], 1440)

    def test_intervallo(self):
        i = statistiche.intervallo
        self.assertEqual(i('7g', '2026-11-10', '2026-09-14'), ('2026-11-04', '2026-11-10'))
        self.assertEqual(i('tutto', '2026-11-10', '2026-09-14'), ('2026-09-14', '2026-11-10'))
        self.assertEqual(i('anno', '2026-11-10', '2025-09-14'), ('2026-01-01', '2026-11-10'))
        self.assertEqual(i('2026-02', '2026-11-10', '2026-01-01'), ('2026-02-01', '2026-02-28'))
        self.assertEqual(i('2025', '2026-11-10', '2025-03-01'), ('2025-01-01', '2025-12-31'))     # un anno solare
        self.assertEqual(i('mese', '2026-11-10', '2025-03-01'), ('2026-11-01', '2026-11-10'))
        self.assertEqual(i('365g', '2026-11-10', '2025-03-01'), ('2025-11-11', '2026-11-10'))
        self.assertEqual(i(None, '2026-11-10', '2026-01-01', da='2026-03-01', a='2026-03-05'),
                         ('2026-03-01', '2026-03-05'))
        for sbagliato in ('ieri', '0g', '2026-13', 'g', '0000'):
            with self.assertRaises(ValueError, msg=sbagliato):
                i(sbagliato, '2026-11-10', '2026-01-01')
        with self.assertRaises(ValueError):
            i(None, '2026-11-10', '2026-01-01', da='2026-03-09', a='2026-03-05')
        with self.assertRaises(ValueError):
            i(None, '2026-11-10', '2026-01-01', da='domani')

    def test_calcola(self):
        t = mezzanotte()
        carica = lambda h: 2000 if 12 <= h < 14 else 0
        campioni = []
        for n in range(14):
            campioni += giornata(t + n * 86400, consumo=lambda h: 1000 + carica(h),
                                 sole=lambda h: 4000 if 10 <= h < 16 else 0, auto=carica)
        giorni = statistiche.aggrega(campioni)
        s = statistiche.calcola(giorni, '2026-06-22', '2026-06-28', self.PREZZI)
        self.assertEqual(s['periodo'], {'da': '2026-06-22', 'a': '2026-06-28', 'giorni': 7})
        self.assertEqual(s['copertura']['giorni'], 14)
        tot = s['totali']
        # al giorno: 24 kWh di sole, 24 di casa, 4 d'auto; 10 autoconsumati, 14 immessi, 18 prelevati
        self.assertEqual((tot['sole'], tot['casa'], tot['auto'], tot['immessa'], tot['prelievo']),
                         (168, 168, 28, 98, 126))
        self.assertEqual(tot['auto_sole'], 28)
        self.assertEqual(tot['casa_sole'], 42)
        self.assertAlmostEqual(tot['autoconsumo_pct'], 41.7)
        self.assertAlmostEqual(tot['autosufficienza_pct'], 35.7)
        self.assertEqual(tot['euro']['spesa'], 31.5)
        self.assertEqual(tot['euro']['ricavo'], 9.8)
        self.assertEqual(tot['euro']['beneficio'], round(196 * 0.25 - (31.5 - 9.8), 2))
        self.assertEqual(s['precedente']['sole'], 168)
        self.assertEqual(len(s['giorni']), 7)
        self.assertEqual(len(s['ore']['sole']), 7)
        self.assertEqual(len(s['calendario']), 14)                   # tutto l'archivio, non solo il periodo
        self.assertEqual(s['calendario'][0], ['2026-06-15', 24.0, 28.0, 4.0, 18.0, 35.7])
        self.assertEqual(s['profilo']['tutti']['sole'][12], 4000)
        self.assertEqual(s['profilo']['tutti']['auto'][12], 2000)
        self.assertEqual(s['profilo']['feriali']['giorni'], 5)
        self.assertEqual(s['settimana'][0], {'n': 1, 'sole': 24, 'casa': 24, 'auto': 4,
                                             'prelievo': 18, 'immessa': 14})
        self.assertEqual(s['mesi'][0]['mese'], '2026-06')
        self.assertEqual(s['ricariche']['n'], 7)
        self.assertEqual(s['ricariche']['ist_ora'][12], 7)
        self.assertEqual(s['casa']['fondo_w'], 1000)
        self.assertEqual(s['serie']['giorni_con_ricarica'], 7)
        chiavi = {r['chiave'] for r in s['record']}
        self.assertTrue({'giorno_sole_max', 'picco_sole', 'picco_prelievo', 'ricarica_max'} <= chiavi)
        # senza periodo precedente coperto non si confronta
        self.assertIsNone(statistiche.calcola(giorni, '2026-06-15', '2026-06-28', self.PREZZI)['precedente'])
        # periodo senza dati, archivio vuoto
        self.assertTrue(statistiche.calcola(giorni, '2026-06-01', '2026-06-10', self.PREZZI).get('vuoto'))
        self.assertIsNone(statistiche.calcola({}, '2026-06-01', '2026-06-10', self.PREZZI)['copertura'])
        self.assertIn('2026-06-22;24', statistiche.csv_giorni(s).replace('.0;', ';'))

    def test_importa_dai_due_formati(self):
        t = mezzanotte()
        with tempfile.TemporaryDirectory() as d:
            vecchio, nuovo, uscita = (os.path.join(d, n) for n in ('a.jsonl', 'b.jsonl', 'u.jsonl'))
            with open(vecchio, 'w') as f:
                for m in range(1440):
                    f.write(json.dumps([int(t + m * 60), 1000, 0, 0]) + '\n')
            with open(nuovo, 'w') as f:
                for m in range(1380, 2880):         # si sovrappone di un'ora al primo
                    f.write(json.dumps({'ts': int(t + m * 60), 'consumo_w': 2000, 'produzione_w': 0,
                                        'auto_w': 0, 'fasi_w': [1000, 500, 500, 0, 0, 0]}) + '\n')
            fatti = statistiche.importa(uscita, [vecchio, nuovo], fino_a='2026-06-17')
            self.assertEqual([r['g'] for r in fatti], ['2026-06-15', '2026-06-16'])
            self.assertEqual(statistiche._somma_ore(fatti[0])[statistiche.CONSUMO], 24000)   # vale il primo file
            self.assertEqual(fatti[1]['fasi'][0], 24000)
            self.assertEqual(len(statistiche.Archivio(uscita).giorni()), 2)


class TestEmporia(unittest.TestCase):
    def test_componi(self):
        nomi = {(7, '1,2,3'): None, (7, '1'): 'P2-Luci', (7, '2'): 'Frigo', (7, '10'): 'Ufficio-Prese'}
        minuto = {(7, '1,2,3'): 0.05, (7, '10'): 0.001, (7, '2'): 0.0009, (7, '1'): None,
                  (7, 'Balance'): 0.02, (7, 'TotalUsage'): 0.05}
        oggi = {(7, '1,2,3'): 30.5, (7, '2'): 1.2, (7, 'Balance'): 20.0}
        d = emporia.componi(nomi, 'Casa', minuto, 1000.0, oggi, 990.0)
        self.assertEqual(d['generale'], {'w': 3000, 'kwh_oggi': 30.5})
        self.assertEqual(d['non_misurato'], {'w': 1200, 'kwh_oggi': 20.0})
        self.assertEqual([c['canale'] for c in d['circuiti']], ['1', '2', '10'])    # ordine del quadro
        self.assertEqual(d['circuiti'][0], {'canale': '1', 'nome': 'P2-Luci', 'w': None, 'kwh_oggi': None})
        self.assertEqual(d['circuiti'][1]['w'], 54)
        self.assertIsNone(d['errore'])

    def test_env(self):
        with tempfile.TemporaryDirectory() as cartella:
            percorso = os.path.join(cartella, '.env')
            with open(percorso, 'w') as f:
                f.write('# commento\nEMPORIA_EMAIL=a@b.it\nEMPORIA_PASSWORD="x=y-"\n\nALTRO\n')
            self.assertEqual(emporia.leggi_env(percorso), {'EMPORIA_EMAIL': 'a@b.it', 'EMPORIA_PASSWORD': 'x=y-'})
        self.assertEqual(emporia.leggi_env('/non/esiste'), {})

    def test_i_kwh_di_oggi_non_scendono(self):
        giorno = {}
        mezzogiorno = time.mktime((2026, 11, 28, 12, 0, 0, 0, 0, -1))
        letti = {(7, '1'): 3.0, (7, '2'): None, (7, 'Balance'): -0.4}
        self.assertEqual(emporia.tieni_massimi(giorno, letti, mezzogiorno), {(7, '1'): 3.0})
        # il cloud rimanda per un momento un valore piu' basso: si tiene il massimo
        self.assertEqual(emporia.tieni_massimi(giorno, {(7, '1'): 0.1}, mezzogiorno + 120), {(7, '1'): 3.0})
        self.assertEqual(emporia.tieni_massimi(giorno, {(7, '1'): 3.4}, mezzogiorno + 240), {(7, '1'): 3.4})
        # valore impossibile (oltre 30 kW per 12 ore): scartato
        self.assertEqual(emporia.tieni_massimi(giorno, {(7, '1'): 500.0}, mezzogiorno + 360), {(7, '1'): 3.4})
        # giorno nuovo: si riparte da zero; appena dopo mezzanotte il valore di
        # ieri arrivato in ritardo e' impossibile e non blocca il contatore
        dopo_mezzanotte = time.mktime((2026, 11, 29, 0, 2, 0, 0, 0, -1))
        self.assertEqual(emporia.tieni_massimi(giorno, {(7, '1'): 12.3}, dopo_mezzanotte), {})
        self.assertEqual(emporia.tieni_massimi(giorno, {(7, '1'): 0.05}, dopo_mezzanotte + 120), {(7, '1'): 0.05})
        self.assertEqual(giorno['giorno'], '2026-11-29')

    def test_mqtt_e_discovery(self):
        dati = {'misura': 1000.0, 'generale': {'w': 3000, 'kwh_oggi': 30.5},
                'non_misurato': {'w': 1200, 'kwh_oggi': 20.0},
                'circuiti': [{'canale': '1', 'nome': 'P2-Luci', 'w': None, 'kwh_oggi': None},
                             {'canale': '12', 'nome': 'VMC+Aspirapolvere', 'w': 54, 'kwh_oggi': 1.2}]}
        piatto = emporia.stato_mqtt(dati)
        self.assertEqual(piatto, {'misura': 1000.0, 'generale_w': 3000, 'generale_kwh': 30.5,
                                  'altro_w': 1200, 'altro_kwh': 20.0, 'c1_w': None, 'c1_kwh': None,
                                  'c12_w': 54, 'c12_kwh': 1.2})
        d = emporia.discovery(dati)
        self.assertEqual(d['dev']['ids'], ['emporia_vue'])
        self.assertEqual(d['availability_topic'], 'solare/emporia/online')   # non quello della Colonnina
        self.assertEqual(set(d['cmps']), set(piatto) - {'misura'})
        energia = d['cmps']['c12_kwh']
        self.assertEqual((energia['name'], energia['unique_id']), ('VMC+Aspirapolvere oggi', 'emporia_vue_c12_kwh'))
        self.assertEqual((energia['state_class'], energia['unit_of_measurement']), ('total_increasing', 'kWh'))
        self.assertEqual(d['cmps']['c12_w']['device_class'], 'power')
        self.assertEqual(d['cmps']['c1_w']['value_template'], "{{ value_json.get('c1_w') }}")

    def test_minuto_per_lo_storico(self):
        letti = {(7, '1,2,3'): 0.05, (7, 'Balance'): -0.001, (7, '3'): 0.001, (7, '4'): None, (7, 'TotalUsage'): 0.05}
        self.assertEqual(emporia.per_storia(letti), {'generale': 3000, 'altro': -60, '3': 60})
        minuto = time.mktime((2026, 11, 28, 18, 28, 0, 0, 0, -1))
        # la lettura delle 18:30:15 e' il minuto delle 18:28 (vedi RITARDO_MINUTO_S)
        self.assertEqual(emporia.minuto_di(minuto + 135), minuto)
        self.assertIsNone(emporia.minuto_di(minuto + 178))      # vicino al cambio di minuto: non si sa
        self.assertIsNone(emporia.minuto_di(minuto + 122))
        # il giro si mette al secondo 15 di ogni minuto
        self.assertEqual(emporia.attesa_giro(minuto + 18), 57)
        self.assertEqual(emporia.attesa_giro(minuto + 10), 5)
        self.assertEqual(emporia.attesa_giro(minuto + 15), 60)

    def test_storia_su_file(self):
        with ora_italiana(), tempfile.TemporaryDirectory() as cartella:
            file_di = lambda giorno: os.path.join(cartella, giorno + '.jsonl')
            adesso = time.mktime((2026, 11, 28, 18, 30, 15, 0, 0, -1))
            with open(file_di('2026-11-20'), 'w') as f:          # fuori dalla finestra di 7 giorni
                f.write('{"t": 1, "w": {}}\n')
            t_ieri = int(time.mktime((2026, 11, 27, 23, 0, 0, 0, 0, -1)))
            with open(file_di('2026-11-27'), 'w') as f:      # l'ultima riga lasciata a meta'
                f.write(json.dumps({'t': t_ieri, 'w': {'1': 5}}) + '\n{"t": 17')
            s = emporia.Storia(cartella, adesso=adesso)
            self.assertTrue(os.path.exists(file_di('2026-11-20')))       # i file restano per sempre
            self.assertEqual(s.minuti, {t_ieri})                         # in memoria solo la finestra
            t = emporia.minuto_di(adesso)
            self.assertEqual(s.aggiungi({t: {'generale': 3000}, t - 60: {}}), 1)   # un minuto vuoto non si scrive
            self.assertEqual(s.aggiungi({t: {'generale': 1}}), 0)                  # gia' scritto
            with open(file_di('2026-11-28')) as f:
                self.assertEqual([json.loads(r) for r in f], [{'t': t, 'w': {'generale': 3000}}])
            s.aggiungi({t_ieri + 60: {'1': 6}})                  # nel file di ieri, dopo la riga chiusa
            with open(file_di('2026-11-27')) as f:
                righe = f.read().splitlines()
            self.assertEqual(json.loads(righe[-1]), {'t': t_ieri + 60, 'w': {'1': 6}})
            # mancano i minuti dalla mezzanotte di 6 giorni fa, tranne quelli scritti
            mancano = s.mancanti(adesso)
            inizio = int(time.mktime((2026, 11, 22, 0, 0, 0, 0, 0, -1)))
            self.assertEqual((mancano[0], mancano[-1]), (inizio, t - 60))
            self.assertEqual(len(mancano), (t - inizio) // 60 + 1 - 3)
            self.assertNotIn(t_ieri, mancano)
            # alle 23:30 quella mezzanotte e' gia' oltre i minuti che il cloud ha ancora
            tardi = time.mktime((2026, 11, 28, 23, 30, 15, 0, 0, -1))
            self.assertEqual(s.mancanti(tardi)[0], int(time.mktime((2026, 11, 22, 0, 30, 0, 0, 0, -1))))
            # al cambio di giorno la finestra va avanti: i minuti vecchi escono dalla memoria, i file restano
            s.scorri(time.mktime((2026, 12, 4, 0, 5, 0, 0, 0, -1)))
            self.assertTrue(os.path.exists(file_di('2026-11-27')))
            self.assertEqual(s.minuti, {t})

    def test_recupero_a_pezzi(self):
        h = 3600
        # dal pezzo piu' recente; ognuno entro 12 ore, quanti che siano i buchi dentro
        self.assertEqual(emporia.pezzi([0, 60, 120, 5 * h, 13 * h, 13 * h + 60, 30 * h]),
                         [(30 * h, 30 * h), (5 * h, 13 * h + 60), (0, 120)])
        self.assertEqual(emporia.pezzi([]), [])
        with ora_italiana(), tempfile.TemporaryDirectory() as cartella, mock.patch.object(emporia, 'log') as log:
            adesso = time.mktime((2026, 12, 12, 20, 30, 15, 0, 0, -1))
            fine = int(adesso // 60 * 60 - 120)
            s = emporia.Storia(cartella, adesso=adesso)
            s.aggiungi({fine: {'generale': 1}})
            n = s.prepara_recupero(adesso)
            self.assertEqual(n, (fine - int(time.mktime((2026, 12, 6, 0, 0, 0, 0, 0, -1)))) // 60)
            self.assertEqual(s.coda[0], (fine - 12 * h, fine - 60))      # le ultime 12 ore per prime
            self.assertEqual(len(s.coda), 14)
            # il cloud non ha le ultime 2 ore (potrebbero ancora arrivare) ne' 10 minuti di 10 ore fa
            recenti = set(range(fine - 2 * h, fine, 60))
            vecchi = set(range(fine - 10 * h, fine - 10 * h + 600, 60))
            chieste = []

            def finto(vue, canali, inizio, fine_pezzo, adesso_):
                chieste.append((inizio, fine_pezzo))
                return {t: {'generale': 5} for t in range(inizio, fine_pezzo + 1, 60) if t not in recenti | vecchi}

            with mock.patch.object(emporia, 'recupera', finto):
                self.assertEqual(s.recupera_pezzo(None, {}, adesso), 720 - 120 - 10)
                self.assertTrue(vecchi <= s.chiesti)
                self.assertNotIn(fine - 60, s.chiesti)
                log.assert_not_called()
                while s.coda:
                    s.recupera_pezzo(None, {}, adesso)
            self.assertEqual(len(chieste), 14)
            self.assertIn('su %d mancanti' % n, log.call_args[0][0])
            self.assertIsNone(s.recupero)
            # al controllo dopo si richiedono solo i minuti recenti
            self.assertEqual(s.mancanti(adesso), [t for t in sorted(recenti) if t > adesso - emporia.CHIESTI_DA_S])

    def test_lavoro_dello_storico_a_tempo(self):
        orologio = Orologio(100.0)
        fatti = []
        s = types.SimpleNamespace(coda=[(1, 2), (3, 4), (5, 6)], recupero=[3, 1, 0])

        def pezzo(vue, canali, adesso):
            fatti.append(s.coda.pop(0))
            orologio.t += 10

        s.recupera_pezzo = pezzo
        ore = mock.Mock()
        emporia.lavora_storico(s, ore, 'vue', {}, 115.0, orologio)
        self.assertEqual(fatti, [(1, 2), (3, 4)])        # alle 120 il tempo del giro e' finito
        ore.lavora.assert_not_called()
        orologio.t = 100.0
        emporia.lavora_storico(s, ore, 'vue', {}, 125.0, orologio)
        ore.lavora.assert_called_once_with('vue', {}, 110.0, 125.0, orologio)
        # un errore nel recupero non ferma il giro: la coda si svuota, al controllo dopo si rifa'
        s.coda = [(7, 8)]
        s.recupera_pezzo = mock.Mock(side_effect=OSError('rete'))
        with mock.patch.object(emporia, 'log') as log:
            emporia.lavora_storico(s, None, 'vue', {}, 1000.0, orologio)
        self.assertEqual((s.coda, s.recupero), ([], None))
        self.assertIn('rete', log.call_args[0][0])

    def test_recupero_dal_cloud(self):
        valore = lambda v: types.SimpleNamespace(value=v)
        enums = types.SimpleNamespace(Scale=types.SimpleNamespace(MINUTE=valore('1MIN')),
                                      Unit=types.SimpleNamespace(KWH=valore('KilowattHours')))
        kwh_al_minuto = {'1,2,3': 0.05, '1': 0.01, '2': 0.005}

        class Vue:
            chiamate = []

            def get_chart_usage(self, canale, da, a, scale, unit):
                self.chiamate.append((canale, da, a, scale))
                n = int((a - da).total_seconds() // 60)
                uso = [kwh_al_minuto[canale]] * n
                if canale == '2':
                    uso[0] = None                   # senza dato nel cloud: conta zero nei "non misurati"
                return uso, da

        canali = {(7, '1,2,3'): '1,2,3', (7, '1'): '1', (7, '2'): '2', (7, 'Balance'): 'Balance'}
        adesso = 1_800_000_015.0                    # al secondo 15 di un minuto
        ultimo = int(adesso // 60 * 60 - 120)
        inizio = ultimo - 20 * 3600
        vue = Vue()
        with mock.patch.dict(sys.modules, {'pyemvue': types.ModuleType('pyemvue'), 'pyemvue.enums': enums}):
            punti = emporia.recupera(vue, canali, inizio, ultimo + 600, adesso)
        self.assertEqual(len(vue.chiamate), 6)       # 20 ore: due pezzi da 12 ore, per 3 canali (non Balance)
        self.assertEqual({c[3] for c in vue.chiamate}, {'1MIN'})
        self.assertEqual((min(punti), max(punti)), (inizio, ultimo))     # il minuto in corso no
        self.assertEqual(punti[inizio + 60], {'generale': 3000, '1': 600, '2': 300, 'altro': 2100})
        self.assertEqual(punti[inizio], {'generale': 3000, '1': 600, 'altro': 2400})
        self.assertEqual(len(punti), 20 * 60 + 1)


class CloudFinto:
    """get_chart_usage come il cloud: un valore per ogni ora da `da` ad `a`
    compresa (l'ultima e' quella che comincia ad `a`); None prima che ci
    fosse il Vue e sempre per il circuito 8 (fermo a 0 W)."""
    KWH = {'1,2,3': 1.0, '1': 0.25, '2': 0.125, '8': None}

    def __init__(self, dal):
        self.dal, self.chiamate, self.errore = dal, [], None

    def get_chart_usage(self, canale, da, a, scale, unit):
        if self.errore:
            raise self.errore
        self.chiamate.append((canale, da.timestamp(), a.timestamp(), scale))
        n = int((a - da).total_seconds() // 3600) + 1
        t0 = da.timestamp()
        return [self.KWH[canale] if t0 + 3600 * i >= self.dal else None for i in range(n)], da


def enums_finti():
    valore = lambda v: types.SimpleNamespace(value=v)
    return types.SimpleNamespace(Scale=types.SimpleNamespace(HOUR=valore('1H'), MINUTE=valore('1MIN')),
                                 Unit=types.SimpleNamespace(KWH=valore('KilowattHours')))


CANALI_FINTI = {(7, '1,2,3'): '1,2,3', (7, '1'): '1', (7, '2'): '2', (7, '8'): '8', (7, 'Balance'): 'Balance'}


class TestOreEmporia(unittest.TestCase):
    """Le ore dal cloud per i grafici lunghi di /circuiti (in ora italiana)."""

    def setUp(self):
        self.ora = ora_italiana().__enter__()
        self.cartella = tempfile.TemporaryDirectory()
        self.log = mock.patch.object(emporia, 'log')
        self.log.start()
        self.moduli = mock.patch.dict(sys.modules, {'pyemvue': types.ModuleType('pyemvue'), 'pyemvue.enums': enums_finti()})
        self.moduli.start()

    def tearDown(self):
        self.moduli.stop()
        self.log.stop()
        self.cartella.cleanup()
        self.ora.__exit__()

    @staticmethod
    def t(*data):
        return time.mktime(tuple(data) + (0,) * (6 - len(data)) + (0, 0, -1))

    def test_ore_di_un_giorno(self):
        self.assertEqual([emporia.ore_del_giorno(g) for g in ('2026-03-29', '2026-10-25', '2026-12-01')], [23, 25, 24])
        ore, giorni = emporia.riassumi_ore({'generale': [1000] * 25, '1': [250] * 25, '8': [None] * 25,
                                           '2': [None] + [125] * 24, 'altro': [7] * 25}, '2026-10-25')
        self.assertEqual((ore['circuiti'][:2], ore['altro'][:2]), ([250, 375], [750, 625]))
        self.assertEqual(len(ore['circuiti']), 25)
        self.assertNotIn('8', giorni)                    # mai un dato: niente riassunto
        self.assertEqual(giorni['generale'], {'kwh': 25.0, 'n': 25, 'hi': 1000, 'thi': int(self.t(2026, 10, 25))})
        self.assertEqual(giorni['2']['n'], 24)
        self.assertEqual(giorni['circuiti']['kwh'], 9.25)     # 25 ore del primo, 24 del secondo
        # senza circuiti, niente somma ne' "non misurati"
        self.assertEqual(set(emporia.riassumi_ore({'generale': [1] * 24}, '2026-12-01')[0]), {'generale'})

    def test_copia_dal_cloud(self):
        cartella = self.cartella.name
        cloud = CloudFinto(self.t(2026, 10, 14, 11))
        ore = emporia.Ore(cartella)
        adesso = self.t(2026, 12, 12, 20, 30)
        ore.lavora(cloud, CANALI_FINTI, adesso, float('inf'))
        # le recenti, dicembre, novembre e ottobre (4 canali, mai Balance), settembre e agosto vuoti (solo il generale)
        self.assertEqual(len(cloud.chiamate), 4 * 4 + 2)
        self.assertEqual({c[0] for c in cloud.chiamate}, {'1,2,3', '1', '2', '8'})
        self.assertEqual(cloud.chiamate[0][1:3], (self.t(2026, 12, 10), self.t(2026, 12, 12, 20)))
        self.assertEqual(cloud.chiamate[4][1:3], (self.t(2026, 12, 1), self.t(2026, 12, 12, 20)))
        self.assertEqual(cloud.chiamate[16][1:3], (self.t(2026, 9, 1), self.t(2026, 10, 1)))
        with open(os.path.join(cartella, 'copia.json')) as f:
            self.assertEqual(json.load(f), {'vuoti': ['2026-08', '2026-09'], 'primo_giorno': '2026-10-14'})
        with open(os.path.join(cartella, '2026-10.json')) as f:
            ottobre = json.load(f)
        self.assertEqual(ottobre['fino'], self.t(2026, 11, 1))
        self.assertEqual(sorted(ottobre['giorni'])[0], '2026-10-14')
        self.assertEqual(ottobre['giorni']['2026-10-14']['generale'],
                         {'kwh': 13.0, 'n': 13, 'hi': 1000, 'thi': int(self.t(2026, 10, 14, 11))})
        g25 = ottobre['giorni']['2026-10-25']        # il giorno di 25 ore
        self.assertEqual((g25['generale']['kwh'], g25['circuiti']['kwh'], g25['altro']['kwh']), (25.0, 9.375, 15.625))
        self.assertNotIn('8', g25)
        self.assertNotIn('8', ottobre['ore']['2026-10-25'])     # il cloud non ha mai niente
        with open(os.path.join(cartella, '2026-12.json')) as f:
            dicembre = json.load(f)
        self.assertEqual(dicembre['fino'], self.t(2026, 12, 12, 20))
        self.assertEqual(dicembre['ore']['2026-12-12']['generale'][19:21], [1000, None])   # l'ora in corso no
        # nella stessa ora non si chiede niente; un'ora dopo solo le recenti
        cloud.chiamate.clear()
        ore.lavora(cloud, CANALI_FINTI, adesso + 1800, float('inf'))
        self.assertEqual(cloud.chiamate, [])
        ore.lavora(cloud, CANALI_FINTI, adesso + 3000, float('inf'))
        self.assertEqual(len(cloud.chiamate), 4)
        # un servizio nuovo dopo 3 giorni fermo: le recenti e di nuovo dicembre; i mesi finiti si leggono una volta
        cloud.chiamate.clear()
        dopo = emporia.Ore(cartella)
        dopo.lavora(cloud, CANALI_FINTI, self.t(2026, 12, 15, 21, 20), float('inf'))
        self.assertEqual([c[1] for c in cloud.chiamate[::4]], [self.t(2026, 12, 13), self.t(2026, 12, 1)])
        self.assertEqual(dopo.fatti, {'2026-10', '2026-11'})
        # un errore: si scrive e si riprova fra un quarto d'ora
        cloud.errore = OSError('cloud giu')
        nuovo = emporia.Ore(cartella)
        nuovo.lavora(cloud, CANALI_FINTI, adesso, float('inf'))
        self.assertIn('cloud giu', emporia.log.call_args[0][0])
        cloud.errore, cloud.chiamate = None, []
        nuovo.lavora(cloud, CANALI_FINTI, adesso + 600, float('inf'))
        self.assertEqual(cloud.chiamate, [])

    def test_la_copia_si_ferma_col_tempo_del_giro(self):
        cloud = CloudFinto(self.t(2020, 1, 1))
        ore = emporia.Ore(self.cartella.name)
        orologio = Orologio(0.0)
        chiedi = emporia.Ore.chiedi

        def lento(vue, scelti, da, a):                  # 1 s a richiesta
            orologio.t += len(scelti)
            return chiedi(vue, scelti, da, a)

        with mock.patch.object(emporia.Ore, 'chiedi', staticmethod(lento)):
            ore.lavora(cloud, CANALI_FINTI, self.t(2026, 12, 12, 20, 30), 10.0, orologio)
        self.assertEqual(len(cloud.chiamate), 4 + 4 + 4)    # le recenti, dicembre e novembre: poi e' tardi
        self.assertNotIn('primo_giorno', ore.stato)


# ---------------------------------------------------------------------------
def live_resol(valori, ts=1796204928.0, ts_regolatore=None):
    """Un JSON in diretta del DL2 come quello vero, coi soli campi che si usano."""
    r = riscaldamento
    reg = [(c, 'Campo ' + c) for _, p, c, *_ in r.SENSORI if p == r.REGOLATORE]
    reg += [('092_4_0', 'System date'), ('096_4_0', 'Error mask')]
    wmz = [(c, 'Calore ' + c) for _, _, c in r.CALORE]
    headers = [
        {'id': r.REGOLATORE, 'destination_name': 'DFA', 'source_name': 'DeltaSol MX [Regler]',
         'fields': [{'id': c, 'name': n} for c, n in reg]},
        {'id': r.CONTACALORIE, 'destination_name': 'DFA', 'source_name': 'DeltaSol MX [WMZ #1]',
         'fields': [{'id': c, 'name': n} for c, n in wmz]},
        {'id': '00_0015_7E11_0100', 'destination_name': 'Standard-Infos', 'source_name': 'DeltaSol MX [Regler]', 'fields': []},
    ]
    def pacchetto(i, campi, t):
        return {'header_index': i, 'timestamp': t, 'field_values': [
            {'field_index': j, 'raw_value': valori[c], 'value': str(valori[c])} for j, (c, _) in enumerate(campi) if c in valori]}
    return {'headers': headers, 'headersets': [{'timestamp': ts, 'packets': [
        pacchetto(0, reg, ts_regolatore or ts), pacchetto(1, wmz, ts),
        {'header_index': 2, 'field_values': []}, {'header_index': 9, 'field_values': []}]}]}


class TestRiscaldamento(unittest.TestCase):
    TS = 1796204928.0

    def valori(self):
        import datetime
        orologio = datetime.datetime.fromtimestamp(self.TS) + datetime.timedelta(seconds=952)
        return {'000_2_0': 65.4, '014_2_0': -888.8, '010_2_0': 888.8, '012_2_0': 999.9, '068_2_0': 0.92,
                '076_1_0': 90.0, '060_4_0': 710.0, '036_2_0': 51.24,
                '092_4_0': (orologio - datetime.datetime(2001, 1, 1)).total_seconds(), '096_4_0': 0.0,
                '008_4_0': 15006.0, '012_4_0': 86189.0, '000_4_0': 200905525.0}

    def test_lettura_in_diretta(self):
        valori, tempi, nomi, istante = riscaldamento.leggi_live(live_resol(self.valori(), self.TS))
        d = riscaldamento.componi(valori, tempi, istante, adesso=self.TS + 5)
        s = {x['chiave']: x for x in d['sensori']}
        self.assertEqual([x['chiave'] for x in d['sensori']][:5], ['t1', 't19', 'f19', 'r1', 'r2'])
        self.assertEqual((s['t1']['valore'], s['t1']['stato'], s['t1']['unita']), (65.4, 'ok', '°C'))
        self.assertEqual(s['t19']['valore'], 51.2)
        self.assertEqual((s['t8']['valore'], s['t8']['stato']), (None, 'cortocircuito'))   # -888.8
        self.assertEqual((s['t6']['valore'], s['t6']['stato']), (None, 'interrotta'))      # 888.8
        self.assertEqual((s['t7']['valore'], s['t7']['stato']), (None, 'assente'))         # 999.9
        self.assertEqual((s['t2']['valore'], s['t2']['stato']), (None, 'assente'))         # campo mancante
        self.assertEqual((s['p17']['valore'], s['r1']['valore'], s['f19']['valore']), (0.92, 90, 710))
        self.assertEqual(d['calore'], {'oggi_kwh': 15.006, 'settimana_kwh': 86.189, 'totale_kwh': 200905.525})
        self.assertEqual((d['misura'], d['scarto_orologio_s'], d['errori_centralina']), (self.TS, 952, 0))
        self.assertIsNone(d['avviso'])
        self.assertEqual(nomi[(riscaldamento.REGOLATORE, '000_2_0')], ('DFA <= DeltaSol MX [Regler]', 'Campo 000_2_0'))
        # per lo storico solo i numeri, piu' il calore di oggi
        self.assertEqual(riscaldamento.per_storia(d), {'t1': 65.4, 't19': 51.2, 'f19': 710, 'r1': 90,
                                                       'p17': 0.92, 'calore': 15.006})
        # Home Assistant: niente ingressi non usati, la sonda guasta si' (sara' "sconosciuta")
        cmps = riscaldamento.discovery(d)['cmps']
        self.assertNotIn('t7', cmps)
        self.assertIn('t8', cmps)
        self.assertEqual((cmps['calore_oggi']['state_class'], cmps['t1']['device_class']), ('total_increasing', 'temperature'))
        self.assertEqual(len({c['unique_id'] for c in cmps.values()}), len(cmps))
        self.assertIsNone(riscaldamento.stato_mqtt(d)['t8'])
        # la centralina non manda niente al DL2 da 10 minuti: lo si dice
        valori, tempi, _, istante = riscaldamento.leggi_live(live_resol(self.valori(), self.TS, self.TS - 600))
        d = riscaldamento.componi(valori, tempi, istante)
        self.assertEqual(d['misura'], self.TS - 600)
        self.assertIn('non manda dati', d['avviso'])
        self.assertEqual(riscaldamento.interpreta('pressione', 99.99), (None, 'assente'))
        self.assertEqual(riscaldamento.interpreta('temperatura', None), (None, 'assente'))

    def test_storico_dal_csv_e_su_file(self):
        _, _, nomi, _ = riscaldamento.leggi_live(live_resol(self.valori()))
        csv = ('\n'.join([
            ';DFA <= DeltaSol MX [Regler];;DFA <= DeltaSol MX [WMZ #1];EM #1 <= DeltaSol MX [Regler]',
            'Date / Time;Campo 000_2_0;Campo 014_2_0;Calore 008_4_0;Campo 000_2_0',
            '2026-12-01 10:00:00;60.5;-888.8;1500;1.0',
            '2026-12-01 10:05:00;61.0;-888.8;1700;1.0',
            'riga rovinata;x',
        ]) + '\n')
        t = int(time.mktime((2026, 12, 1, 10, 0, 0, 0, 0, -1)))
        punti = riscaldamento.leggi_csv(csv, nomi)
        self.assertEqual(punti, {t: {'t1': 60.5, 'calore': 1.5}, t + 300: {'t1': 61.0, 'calore': 1.7}})
        self.assertEqual(riscaldamento.leggi_csv('', nomi), {})

        with tempfile.TemporaryDirectory() as cartella:
            file_di = lambda giorno: os.path.join(cartella, giorno + '.jsonl')
            adesso = time.mktime((2026, 12, 2, 12, 0, 10, 0, 0, -1))
            vecchio = int(time.mktime((2026, 11, 20, 12, 0, 0, 0, 0, -1)))
            recente = int(time.mktime((2026, 11, 25, 12, 0, 0, 0, 0, -1)))
            for giorno, t_giorno in (('2026-11-20', vecchio), ('2026-11-25', recente)):
                with open(file_di(giorno), 'w') as f:
                    f.write(json.dumps({'t': t_giorno, 'v': {'t1': 20.0}}) + '\n')
            # i file restano tutti; in memoria solo i minuti degli ultimi 8 giorni
            s = riscaldamento.Storia(cartella, adesso=adesso)
            self.assertTrue(os.path.exists(file_di('2026-11-20')))
            self.assertEqual(s.minuti, {recente})
            avanti = riscaldamento.Storia(cartella, adesso=adesso)
            avanti.scorri(adesso + 3 * 86400)            # il 5/12 anche il 25/11 esce dalla memoria
            self.assertEqual(avanti.minuti, set())
            self.assertTrue(os.path.exists(file_di('2026-11-25')))
            giorni = s.giorni_con_buchi(adesso)
            self.assertEqual(giorni[0], '2026-12-02')
            self.assertEqual(len(giorni), 8)
            # un punto ogni 5 minuti (come il DL2) basta; due tratti mancanti si tollerano
            mezzanotte = int(time.mktime((2026, 12, 2, 0, 0, 0, 0, 0, -1)))
            oggi = {t: {'t1': 20.0} for t in range(mezzanotte, int(adesso) - 300, 300) if t not in (mezzanotte + 600, mezzanotte + 900)}
            s.aggiungi(oggi)
            self.assertNotIn('2026-12-02', s.giorni_con_buchi(adesso))

            class FintoDL2:
                def storico(self, giorno_t):
                    self.giorno = time.strftime('%Y-%m-%d', time.localtime(giorno_t))
                    return csv
            dl2 = FintoDL2()
            self.assertEqual(riscaldamento.recupera_giorno(dl2, s, nomi, '2026-12-01'), 2)
            self.assertEqual(dl2.giorno, '2026-12-01')
            self.assertEqual(riscaldamento.recupera_giorno(dl2, s, nomi, '2026-12-01'), 0)   # gia' scritti
            with open(file_di('2026-12-01')) as f:
                self.assertEqual(json.loads(f.readline()), {'t': t, 'v': {'t1': 60.5, 'calore': 1.5}})


class TestStoricoRiscaldamento(unittest.TestCase):
    """Lo storico vecchio del DL2, i riassunti dei giorni e il cambio d'ora
    (in ora italiana, come il servizio)."""

    def setUp(self):
        self.tz = os.environ.get('TZ')
        os.environ['TZ'] = 'Europe/Rome'
        time.tzset()
        self.cartella = tempfile.TemporaryDirectory()
        self.dir = self.cartella.name
        _, _, self.nomi, _ = riscaldamento.leggi_live(live_resol({'000_2_0': 20.0}))
        self.log = mock.patch.object(riscaldamento, 'log')
        self.log.start()

    def tearDown(self):
        self.log.stop()
        self.cartella.cleanup()
        if self.tz is None:
            os.environ.pop('TZ', None)
        else:
            os.environ['TZ'] = self.tz
        time.tzset()

    @staticmethod
    def csv(righe):
        """Un CSV del DL2 con T1, R1 e il calore di oggi (Wh): righe (quando, t1, r1, wh)."""
        return (';DFA <= DeltaSol MX [Regler];;DFA <= DeltaSol MX [WMZ #1]\n'
                'Date / Time;Campo 000_2_0;Campo 076_1_0;Calore 008_4_0\n'
                + ''.join(f'{q};{t1};{r1};{wh}\n' for q, t1, r1, wh in righe))

    def test_cambio_ora_nel_csv(self):
        import datetime
        utc = lambda *a: int(datetime.datetime(*a, tzinfo=datetime.timezone.utc).timestamp())
        # 26/10/2025: le 2:00-2:59 due volte, prima ora legale (UTC+2) poi solare (UTC+1)
        ore = ['01:55', '02:00', '02:55', '02:00', '02:55', '03:00']
        punti = riscaldamento.leggi_csv(self.csv([(f'2025-10-26 {o}:00', 10.0 + i, 0, 0) for i, o in enumerate(ore)]), self.nomi)
        self.assertEqual(sorted(punti), [utc(2025, 10, 25, 23, 55), utc(2025, 10, 26, 0, 0), utc(2025, 10, 26, 0, 55),
                                         utc(2025, 10, 26, 1, 0), utc(2025, 10, 26, 1, 55), utc(2025, 10, 26, 2, 0)])
        self.assertEqual([punti[t]['t1'] for t in sorted(punti)], [10.0, 11.0, 12.0, 13.0, 14.0, 15.0])
        # 29/3/2026: dopo le 1:55 vengono le 3:00; il CSV arriva con la prima ora del 30
        testo = self.csv([('2026-03-29 01:55:00', 5.0, 0, 0), ('2026-03-29 03:00:00', 6.0, 0, 0),
                          ('2026-03-30 00:30:00', 7.0, 0, 0)])
        punti = riscaldamento.leggi_csv(testo, self.nomi)
        self.assertEqual(sorted(punti), [utc(2026, 3, 29, 0, 55), utc(2026, 3, 29, 1, 0), utc(2026, 3, 29, 22, 30)])
        self.assertEqual(riscaldamento.scrivi_giorno(self.dir, '2026-03-29', punti), 2)      # il 30 no
        self.assertEqual(riscaldamento.scrivi_giorno(self.dir, '2026-03-29', punti), 0)      # c'e' gia'
        # i riassunti: 25 ore il 26/10, 23 il 29/3
        r = riscaldamento.riassumi_giorno(os.path.join(self.dir, '2026-03-29.jsonl'), '2026-03-29')
        self.assertEqual(r['ore']['t1'][:3], [None, 5.0, 6.0])          # alle 3:00 sono passate 2 ore
        self.assertEqual(len(r['ore']['t1']), 23)
        with open(os.path.join(self.dir, '2025-10-26.jsonl'), 'w') as f:
            f.write(json.dumps({'t': utc(2025, 10, 26, 22, 30), 'v': {'t1': 9.0}}) + '\n')    # le 23:30
        r = riscaldamento.riassumi_giorno(os.path.join(self.dir, '2025-10-26.jsonl'), '2025-10-26')
        self.assertEqual((len(r['ore']['t1']), r['ore']['t1'][24]), (25, 9.0))

    def test_copia_dello_storico_vecchio(self):
        adesso = time.mktime((2026, 12, 2, 12, 0, 0, 0, 0, -1))      # la finestra del giro: dal 25/11
        csv = self.csv

        class FintoDL2:
            """Dati dal 10 al 24/11, ma non il 15; prima niente."""
            def __init__(self):
                self.chiesti = []

            def storico(self, giorno_t):
                g = time.strftime('%Y-%m-%d', time.localtime(giorno_t))
                self.chiesti.append(g)
                if g < '2026-11-10' or g == '2026-11-15':
                    return csv([])
                return csv([(f'{g} 10:00:00', 30.0, 100, 1000), (f'{g} 10:05:00', 31.0, 0, 1200)])
        with open(os.path.join(self.dir, '2026-11-20.jsonl'), 'w') as f:     # gia' copiato
            f.write('{"t": 1, "v": {"t1": 1}}\n')
        with open(os.path.join(self.dir, '2026-11-18.jsonl.tmp'), 'w') as f:  # copia interrotta
            f.write('{"t": 1')
        dl2, pause, dopo = FintoDL2(), [], []
        with mock.patch.object(riscaldamento, 'VUOTI_PER_FINIRE', 3):
            copiati = riscaldamento.copia_storico_vecchio(dl2, self.dir, self.nomi, adesso, pausa=7,
                                                          dormi=pause.append, dopo=lambda: dopo.append(1))
            self.assertEqual(copiati, 13)
            self.assertEqual(dl2.chiesti[:5], ['2026-11-24', '2026-11-23', '2026-11-22', '2026-11-21', '2026-11-19'])
            self.assertEqual(dl2.chiesti[-4:], ['2026-11-10', '2026-11-09', '2026-11-08', '2026-11-07'])
            self.assertEqual((len(pause), set(pause), len(dopo)), (len(dl2.chiesti), {7}, len(dl2.chiesti)))
            with open(os.path.join(self.dir, riscaldamento.FILE_COPIA)) as f:
                self.assertEqual(json.load(f), {'vuoti': ['2026-11-07', '2026-11-08', '2026-11-09', '2026-11-15'],
                                                'primo_giorno': '2026-11-10'})
            self.assertFalse(os.path.exists(os.path.join(self.dir, '2026-11-18.jsonl.tmp')))
            with open(os.path.join(self.dir, '2026-11-12.jsonl')) as f:
                righe = [json.loads(r) for r in f]
            self.assertEqual(righe[1], {'t': int(time.mktime((2026, 11, 12, 10, 5, 0, 0, 0, -1))),
                                        'v': {'t1': 31.0, 'r1': 0, 'calore': 1.2}})
            # la volta dopo non si chiede niente; un giorno che sparisce si ricopia, solo quello
            dl2.chiesti = []
            self.assertEqual(riscaldamento.copia_storico_vecchio(dl2, self.dir, self.nomi, adesso, dormi=pause.append), 0)
            self.assertEqual(dl2.chiesti, [])
            os.remove(os.path.join(self.dir, '2026-11-12.jsonl'))
            self.assertEqual(riscaldamento.copia_storico_vecchio(dl2, self.dir, self.nomi, adesso, dormi=pause.append), 1)
            self.assertEqual(dl2.chiesti, ['2026-11-12'])

    def test_riassunti_dei_giorni(self):
        mezzanotte = time.mktime((2026, 12, 1, 0, 0, 0, 0, 0, -1))
        percorso = os.path.join(self.dir, '2026-12-01.jsonl')
        with open(percorso, 'w') as f:       # dalle 10:00 alle 11:59: T1 sale di un grado all'ora, R1 meta' del tempo
            for i in range(120):
                v = {'t1': 20.0 + i // 60, 'r1': 100 if i % 2 else 0, 'f19': 700 + i % 2, 'calore': i / 100}
                f.write(json.dumps({'t': int(mezzanotte + 36000 + 60 * i), 'v': v}) + '\n')
            f.write('riga rovinata\n')
        r = riscaldamento.riassumi_giorno(percorso, '2026-12-01')
        self.assertEqual(r['f'], os.path.getsize(percorso))
        self.assertEqual(len(r['ore']['t1']), 24)
        self.assertEqual(r['ore']['t1'][9:12], [None, 20.0, 21.0])
        self.assertEqual((r['ore']['r1'][10], r['ore']['f19'][10]), (50.0, 700))     # la portata senza decimali
        s = r['giorno']
        self.assertEqual(s['t1'], {'n': 120, 'm': 20.5, 'lo': 20.0, 'tlo': int(mezzanotte + 36000),
                                   'hi': 21.0, 'thi': int(mezzanotte + 39600)})
        self.assertEqual((s['r1']['on'], s['calore']['hi']), (0.5, 1.19))
        self.assertNotIn('on', s['t1'])
        # un file al mese; i giorni non cambiati non si rifanno
        with open(os.path.join(self.dir, '2026-11-30.jsonl'), 'w') as f:
            f.write(json.dumps({'t': int(mezzanotte - 3600), 'v': {'t1': 15.0}}) + '\n')
        adesso = time.mktime((2026, 12, 2, 12, 0, 0, 0, 0, -1))
        self.assertEqual(riscaldamento.aggiorna_riassunti(self.dir, adesso), 2)
        with open(os.path.join(self.dir, 'riassunti', '2026-12.json')) as f:
            mese = json.load(f)
        self.assertEqual(list(mese['giorni']), ['2026-12-01'])
        self.assertEqual((mese['giorni']['2026-12-01']['s']['t1']['m'], mese['ore']['2026-12-01']['t1'][10]), (20.5, 20.0))
        self.assertTrue(os.path.exists(os.path.join(self.dir, 'riassunti', '2026-11.json')))
        self.assertEqual(riscaldamento.aggiorna_riassunti(self.dir, adesso), 0)
        with open(percorso, 'a') as f:
            f.write(json.dumps({'t': int(mezzanotte + 23 * 3600), 'v': {'t1': 30.0}}) + '\n')
        self.assertEqual(riscaldamento.aggiorna_riassunti(self.dir, adesso), 1)
        with open(os.path.join(self.dir, 'riassunti', '2026-12.json')) as f:
            self.assertEqual(json.load(f)['giorni']['2026-12-01']['s']['t1']['hi'], 30.0)
        # i giorni dopo oggi (un orologio sbagliato) no
        with open(os.path.join(self.dir, '2026-12-09.jsonl'), 'w') as f:
            f.write('{"t": 1, "v": {"t1": 1}}\n')
        self.assertEqual(riscaldamento.aggiorna_riassunti(self.dir, adesso), 0)


try:
    import solar_webinterface as sw
except ImportError as e:      # Flask, telegram... non installati
    sw = None
    MOTIVO = f"librerie del servizio non installate ({e.name})"
else:
    MOTIVO = ""
# setUp sostituisce notifica con una che non fa niente: questa e' la vera
_notifica_vera = sw.notifica if sw else None


@unittest.skipIf(sw is None, MOTIVO)
def giorno_sereno(g, picco_wh=8000, quota=1.0):
    """Un record di statistiche.py: sole dalle 8 alle 17, con il picco a mezzogiorno."""
    ore = [[0, 500, 0, 500, 0, 0] for _ in range(24)]
    for h in range(8, 18):
        ore[h][0] = round(picco_wh * quota * (1 - abs(h - 12.5) / 5.5))
    return {'g': g, 'n': 1440, 'ore': ore}


class TestSorveglianzaPressione(unittest.TestCase):
    """La pressione del riscaldamento (P17) sotto la soglia."""
    T0 = 1_797_930_000

    def giri(self, s, valori, da=None, soglia=0.9):
        """Una lettura al minuto; ritorna [(minuto, tipo)]."""
        da = self.T0 if da is None else da
        eventi = []
        for m, bar in enumerate(valori):
            t = da + m * 60
            eventi += [(m, e) for e in s.controlla(t + 5, t, bar, soglia)]
        return eventi

    def tipi(self, eventi):
        return [(m, e[0]) for m, e in eventi]

    def test_bassa_scende_e_rientra(self):
        s = SorveglianzaPressione()
        # a posto, un'oscillazione corta, poi sotto per davvero
        e = self.giri(s, [0.91] * 5 + [0.89] * 9 + [0.9] + [0.89] * 60)
        self.assertEqual(self.tipi(e), [(25, 'bassa')])
        self.assertIn('0,89 bar', testo_evento_pressione(*e[0][1]))
        self.assertIn('sotto 0,90 bar', testo_evento_pressione(*e[0][1]))
        # scende di altri 0,2: dopo dieci minuti lo ridice, una volta per gradino
        e = self.giri(s, [0.75] * 30 + [0.69] * 60 + [0.48] * 60, da=self.T0 + 75 * 60)
        self.assertEqual(self.tipi(e), [(40, 'scende'), (100, 'scende')])
        self.assertIn('era 0,69', testo_evento_pressione(*e[1][1]))
        # 0,90 non basta per dirla rientrata, e nemmeno 0,95 per poco
        e = self.giri(s, [0.9] * 120 + [0.95] * 20 + [0.9] + [0.95] * 40, da=self.T0 + 225 * 60)
        self.assertEqual(self.tipi(e), [(171, 'rientrata')])
        self.assertIn('minimo 0,48 bar', testo_evento_pressione(*e[0][1]))
        self.assertIsNone(s.bassa_dal)

    def test_promemoria_al_giorno_e_riavvio(self):
        s = SorveglianzaPressione()
        self.assertEqual(self.tipi(self.giri(s, [0.8] * 20)), [(10, 'bassa')])
        # riavvio: lo stato salvato non fa ripetere l'avviso
        dopo = SorveglianzaPressione()
        dopo.importa(json.loads(json.dumps(s.esporta())))
        e = self.giri(dopo, [0.8] * 3000, da=self.T0 + 20 * 60)
        self.assertEqual(self.tipi(e), [(1430, 'ancora'), (2870, 'ancora')])
        self.assertIn('ancora bassa', testo_evento_pressione(*e[0][1]))
        # un file rovinato vale come niente
        for rotto in (None, [], {'bassa_dal': 'x'}, {'bassa_dal': 5}):
            s = SorveglianzaPressione()
            s.importa(rotto)
            self.assertIsNone(s.bassa_dal)

    def test_non_si_legge(self):
        s = SorveglianzaPressione()
        self.assertEqual(self.giri(s, [0.93] * 5), [])
        # il file resta fermo all'ultima misura
        ultima = self.T0 + 4 * 60
        eventi = [(m, e) for m in range(5, 400) for e in s.controlla(self.T0 + m * 60, ultima, 0.93, 0.9)]
        self.assertEqual(self.tipi(eventi), [(184, 'muta')])
        self.assertIn('Non riesco a leggere', testo_evento_pressione(*eventi[0][1]))
        # un riavvio col file ancora vecchio non dice ne' "muta" ne' "torna"
        dopo = SorveglianzaPressione()
        dopo.importa(s.esporta())
        self.assertEqual(dopo.controlla(self.T0 + 401 * 60, ultima, 0.93, 0.9), [])
        e = self.giri(dopo, [0.93] * 3, da=self.T0 + 402 * 60)
        self.assertEqual(self.tipi(e), [(0, 'torna')])
        # sonda guasta: anche con il file aggiornato
        s = SorveglianzaPressione()
        self.assertEqual(self.tipi(self.giri(s, [None] * 400)), [(180, 'muta')])

    def test_soglia_zero_spegne(self):
        s = SorveglianzaPressione()
        self.assertEqual(len(self.giri(s, [0.5] * 20)), 1)
        self.assertEqual(self.giri(s, [0.1] * 60, soglia=0), [])
        self.assertIsNone(s.bassa_dal)


class TestSorveglianzaFV(unittest.TestCase):
    """Il fotovoltaico non produce col sole: inverter fermo (22-23/8/2026)."""

    def nuova(self):
        s = SorveglianzaFV()
        giorni = {f'2026-08-{d:02d}': giorno_sereno(f'2026-08-{d:02d}') for d in range(1, 21)}
        s.aggiorna_sereno(giorni, '2026-08-22')
        return s

    def minuti(self, s, da, a, watt, passo=60):
        eventi = []
        t = da
        while t < a:
            e = s.campione(t, watt(t) if callable(watt) else watt)
            if e:
                eventi.append((t, e))
            t += passo
        return eventi

    def test_inverter_fermo_tutto_il_giorno(self):
        with ora_italiana():
            s = self.nuova()
            # ore buone: quelle centrali, in cui il sereno da' almeno meta' del picco
            self.assertEqual([h for h in range(24) if s.ora_buona(time.mktime((2026, 8, 22, h, 30, 0, 0, 0, -1)))],
                             list(range(10, 16)))
            notte = time.mktime((2026, 8, 22, 0, 0, 0, 0, 0, -1))
            eventi = self.minuti(s, notte, notte + 2 * 86400, 0)
            tipi = [(time.strftime('%d %H:%M', time.localtime(t)), e[0]) for t, e in eventi]
            # un'ora dopo l'inizio delle ore buone, poi una volta al giorno
            self.assertEqual(tipi, [('22 11:00', 'fermo'), ('23 11:00', 'ancora')])
            self.assertIn('Il fotovoltaico non produce', testo_evento(*eventi[0][1]))
            self.assertIn('ancora fermo', testo_evento(*eventi[1][1]))
            self.assertEqual(s.stato(), {'fermo_dal': time.mktime((2026, 8, 22, 10, 0, 0, 0, 0, -1))})
            # riparte: un messaggio, con quanto e' stato fermo
            t = time.mktime((2026, 8, 24, 9, 10, 0, 0, 0, -1))
            e = s.campione(t, 900)
            self.assertEqual(e[0], 'ripartito')
            self.assertIn('ripartito', testo_evento(*e))
            self.assertIsNone(s.stato())

    def test_cielo_coperto_e_notte_non_sono_un_guasto(self):
        with ora_italiana():
            s = self.nuova()
            giorno = time.mktime((2026, 8, 22, 0, 0, 0, 0, 0, -1))
            # coperto: qualche centinaio di watt nelle ore centrali, zero la mattina presto
            # (nebbia), la sera e la notte
            watt = lambda t: 250 if 10 <= time.localtime(t).tm_hour < 16 else 0
            self.assertEqual(self.minuti(s, giorno, giorno + 3 * 86400, watt), [])

    def test_mattina_che_non_parte_e_buchi_del_sensore(self):
        with ora_italiana():
            s = self.nuova()
            nove = time.mktime((2026, 8, 22, 10, 0, 0, 0, 0, -1))
            # fermo dalle 10 alle 10:59: non basta
            self.assertEqual(self.minuti(s, nove, nove + 3600, 0), [])
            self.assertIsNone(s.campione(nove + 3600, 3000))
            # un buco di 10 minuti nel sensore fa ricominciare il conto
            self.assertEqual(self.minuti(s, nove + 7200, nove + 7200 + 1800, 0), [])
            self.assertEqual(self.minuti(s, nove + 7200 + 2400, nove + 7200 + 2400 + 3540, 0), [])
            self.assertIsNotNone(s.campione(nove + 7200 + 2400 + 3600, 0))

    def test_il_sereno_non_sparisce_coi_giorni_a_zero(self):
        s = SorveglianzaFV()
        giorni = {f'2026-08-{d:02d}': giorno_sereno(f'2026-08-{d:02d}') for d in range(1, 8)}
        giorni.update({f'2026-08-{d:02d}': giorno_sereno(f'2026-08-{d:02d}', quota=0) for d in range(8, 30)})
        s.aggiorna_sereno(giorni, '2026-08-30')
        self.assertGreater(s.sereno[12], 7000)      # dai giorni buoni, prima del fermo
        s.aggiorna_sereno({}, '2026-08-30')
        self.assertEqual(max(s.sereno), 0)          # senza storia niente ore buone, niente avvisi


def giorno_cisterna(g, t_fine, entrato):
    """Un giorno dei riassunti di riscaldamento.py: la cisterna a t_fine
    (tutte le sonde uguali, T8 assente) all'ultima ora, e il calore del giorno."""
    ore = {k: [t_fine + 1] * 23 + [t_fine] for k in cisterna.SONDE if k != 't8'}
    return {'s': {'calore': {'hi': entrato}}}, ore


class TestCisterna(unittest.TestCase):
    def test_strati_e_calore(self):
        st = cisterna.strati({'t6': 70, 't2': 66, 't10': 62, 't9': 60, 't8': None, 't7': 50, 't4': 40})
        self.assertEqual(st, [70.0, 66.0, 62.0, 60.0, 55.0, 50.0, 40.0])      # T8 dalle vicine
        self.assertEqual(cisterna.strati({'t6': -888.8, 't2': 66, 't10': 62, 't9': 60, 't7': 50, 't4': 40})[0], 66.0)
        self.assertIsNone(cisterna.strati({'t6': 70, 't2': 66, 't10': 62}))   # troppe sonde mancanti
        self.assertIsNone(cisterna.strati({'t6': 70, 't2': 66, 't10': 62, 't9': None, 't7': 50, 't4': 40}))  # due di fila
        k = cisterna.kwh_per_grado()
        self.assertAlmostEqual(k, 69.78)
        # utile: strato per strato sopra i 25 gradi; il fondo a 20 non conta
        st = [45.0] * 6 + [20.0]
        self.assertAlmostEqual(cisterna.calore(st, 25), 6 * 20 * k / 7)
        self.assertAlmostEqual(cisterna.calore([61.0] * 7) - cisterna.calore([60.0] * 7), k)

    def test_bilancio(self):
        k = cisterna.kwh_per_grado()
        mesi, t = {}, 90.0
        d = datetime.date(2025, 11, 20)
        while d <= datetime.date(2026, 12, 13):
            g = d.isoformat()
            entrato = 40.0
            t += (entrato - 44.0) / k            # escono 44 kWh al giorno
            giorno, ore = giorno_cisterna(g, round(t, 4), entrato)
            mesi.setdefault(g[:7], {'giorni': {}, 'ore': {}})
            mesi[g[:7]]['giorni'][g], mesi[g[:7]]['ore'][g] = giorno, ore
            d += datetime.timedelta(days=1)
        # un giorno senza calore: i periodi che lo comprendono non si contano
        mesi['2026-03']['giorni']['2026-03-10'] = {'s': {}}
        giorni = cisterna.giorni_da_riassunti(mesi)
        b = cisterna.bilancio(giorni, '2026-12-14')
        self.assertEqual(b['ultimi_7'], {'da': '2026-12-07', 'a': '2026-12-13', 'entrato': 40.0, 'uscito': 44.0})
        nov = next(m for m in b['mesi'] if m['mese'] == '2026-11')
        self.assertEqual((nov['giorni'], nov['entrato'], nov['uscito'], nov['uscito_giorno']), (30, 1200, 1320, 44.0))
        self.assertIsNone(next(m for m in b['mesi'] if m['mese'] == '2026-03')['uscito'])
        self.assertIsNone(b['mesi'][0]['uscito'])            # novembre 2025: manca la fine di ottobre
        self.assertEqual(b['mesi'][-1]['giorni'], 13)         # dicembre fino a ieri
        self.assertEqual([p['anni'] for p in b['stesso_giorno']], [1])
        self.assertEqual(sorted(b['stagioni']), ['2025-26', '2026-27'])
        self.assertEqual(b['stagioni']['2026-27'][0][0], 0)   # il 1 settembre
        # il punto piu' basso: l'ultimo giorno, la cisterna scende sempre
        self.assertEqual(b['minimi'][-1]['giorno'], '2026-12-13')
        # adesso: utile e giorni senza sole al ritmo della settimana
        a = cisterna.adesso(b, {k2: 45.0 for k2 in cisterna.SONDE})
        self.assertEqual(a['utile'], round(20 * k))
        self.assertAlmostEqual(a['giorni_senza_sole'], round(20 * k / 44, 1))
        self.assertAlmostEqual(a['giorni_col_sole'], round(20 * k / 4, 1))
        self.assertFalse(a['si_carica'])
        self.assertIsNone(cisterna.adesso(b, {}))

    def test_mqtt_della_cisterna(self):
        dati = {'misura': 1, 'calore': {'oggi_kwh': 3.0, 'totale_kwh': 100.0},
                'sensori': [{'chiave': k, 'valore': 50.0, 'nome': 'Cisterna', 'sigla': k.upper(), 'tipo': 'temperatura',
                             'stato': 'ok'} for k in cisterna.SONDE if k != 't8']}
        bil = {'ultimi_7': {'entrato': 10.0, 'uscito': 50.0}}
        piatto = riscaldamento.stato_mqtt(dati, bil)
        self.assertEqual((piatto['cisterna_media'], piatto['cisterna_uscito']), (50.0, 50.0))
        self.assertEqual(piatto['cisterna_utile'], round(25 * cisterna.kwh_per_grado()))
        self.assertAlmostEqual(piatto['cisterna_autonomia'], round(piatto['cisterna_utile'] / 50, 1))
        self.assertIsNone(riscaldamento.stato_mqtt(dati)['cisterna_uscito'])     # senza bilancio
        cmps = riscaldamento.discovery(dati)['cmps']
        self.assertEqual(cmps['cisterna_utile']['device_class'], 'energy_storage')
        self.assertEqual(cmps['cisterna_autonomia']['unit_of_measurement'], 'd')

    def test_bilancio_su_file(self):
        with ora_italiana(), tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, 'riassunti'))
            mese = {'giorni': {}, 'ore': {}}
            for i, t in enumerate((60.0, 59.5, 59.0, 58.5, 58.0, 57.5, 57.0, 56.5, 56.0)):
                g = f'2026-12-0{i + 1}'
                mese['giorni'][g], mese['ore'][g] = giorno_cisterna(g, t, 20.0)
            with open(os.path.join(d, 'riassunti', '2026-12.json'), 'w') as f:
                json.dump(mese, f)
            b = riscaldamento.aggiorna_bilancio(d, time.mktime((2026, 12, 10, 12, 0, 0, 0, 0, -1)))
            with open(os.path.join(d, 'bilancio.json')) as f:
                self.assertEqual(json.load(f), b)
            self.assertEqual(b['ultimi_7']['uscito'], round(20 + 0.5 * cisterna.kwh_per_grado(), 1))
            self.assertIs(riscaldamento.BILANCIO, b)


class TestServizio(unittest.TestCase):
    def setUp(self):
        self.cartella = tempfile.TemporaryDirectory()
        d = self.cartella.name
        self.patch = mock.patch.multiple(
            sw, FILE_CONFIG=os.path.join(d, 'config.json'),
            FILE_SESSIONI=os.path.join(d, 'sessioni.json'),
            FILE_SESSIONE_APERTA=os.path.join(d, 'sessione_aperta.json'),
            FILE_STORICO_GIORNALIERO=os.path.join(d, 'giorni.json'),
            FILE_STATO_ENERGIA=os.path.join(d, 'energia.json'),
            FILE_PIANO=os.path.join(d, 'piano.json'),
            FILE_STORICO=os.path.join(d, 'storico.jsonl'),
            FILE_PREVISIONI=os.path.join(d, 'previsioni.jsonl'),
            salva_config=lambda: True,
            archivio_statistiche=statistiche.Archivio(os.path.join(d, 'statistiche.jsonl')),
            ponte_mqtt_instance=None, wallbox_instance=None,
            notifica=lambda *a, **k: None, log_msg=lambda m: None)
        self.patch.start()
        self.config_prima = dict(sw.CONFIG)
        sw._ricarica.update(kwh=0.0, kwh_fv=0.0, inizio=0.0, fine=0.0, secondi=0.0)
        sw.contatori_instance = sw.ContatoriEnergia()
        sw.pianificatore_instance, _ = nuovo_pianificatore(sw.CONFIG, orologio=time.time)

    def tearDown(self):
        sw.CONFIG.clear()
        sw.CONFIG.update(self.config_prima)
        sw.contatori_instance = None
        sw.pianificatore_instance = None
        self.patch.stop()
        self.cartella.cleanup()

    def test_incrementi_del_contatore_della_centralina(self):
        c = sw.contatori_instance
        c.inizio_sessione()
        with mock.patch.object(sw.time, 'time', side_effect=[1000, 1060, 1120, 1180, 1240]):
            self.assertEqual(c.energia_centralina(3.0, False), 0)       # primo riferimento
            self.assertAlmostEqual(c.energia_centralina(3.1, False), 0.1)
            self.assertAlmostEqual(c.energia_centralina(0.05, False), 0.05)  # cavo staccato: riparte
            self.assertEqual(c.energia_centralina(40.0, False), 0)      # salto impossibile
            self.assertAlmostEqual(c.energia_centralina(40.1, False), 0.1)
        self.assertAlmostEqual(c.kwh_sessione(), 0.25)

    def test_sessione_a_cavallo_della_mezzanotte(self):
        c = sw.contatori_instance
        t = time.time()
        c.giorno = '2000-01-01'          # il prossimo aggiorna() fa il cambio di giorno
        c.wallbox_wh = 9000.0            # contatori di "ieri" piu' alti della sessione
        c.wallbox_da_fv_wh = 4000.0
        c.ultimo_t = t - 3600
        with mock.patch.object(sw.time, 'time', return_value=t - 3600):
            c.inizio_sessione()
        c.aggiorna(solare_w=0, rete_w=3500, wallbox_w=3000, casa_w=500, ora=t - 3540)
        for i in range(1, 60):
            c.aggiorna(solare_w=0, rete_w=3500, wallbox_w=3000, casa_w=500, ora=t - 3540 + 60 * i)
        c.fine_sessione()
        s = sw.leggi_sessioni(1)[0]
        self.assertEqual(s['quota_fv'], 0.0)        # di notte: niente sole, e mai negativa
        self.assertAlmostEqual(s['kwh'], 3.0, places=2)

    def test_sessione_chiusa_se_la_centralina_sparisce(self):
        wb = sw.WallboxController()
        c = sw.contatori_instance
        c.inizio_sessione()
        c.sessione['inizio'] -= 1800
        wb.in_carica = True
        wb.ultima_carica_vista = time.time() - 700
        wb.sync_falliti = 3
        wb.offline_dal = time.time() - 700
        wb._lettura_fallita()
        self.assertIsNone(c.sessione)
        self.assertFalse(wb.in_carica)
        s = sw.leggi_sessioni(1)[0]
        self.assertLessEqual(s['fine'], time.time() - 690)

    def test_sessione_ripresa_dopo_un_riavvio(self):
        adesso = time.time()
        orologio = lambda t: mock.patch.object(sw.time, 'time', return_value=t)
        # prima del riavvio: aperta da 40 minuti, 6 kWh contati dalla centralina
        c, wb = sw.contatori_instance, sw.WallboxController()
        with orologio(adesso - 2400):
            c.inizio_sessione()
        c.sessione.update(wh_stimati=6000.0, wh_fv=4500.0, kwh_centralina=6.0)
        c._energia_letta, c._energia_letta_t = 6.0, adesso - 60
        wb.ultima_carica_vista = adesso - 60
        with mock.patch.object(sw, 'wallbox_instance', wb), orologio(adesso - 50):
            sw.salva_tutto()                                # cosi' si ferma con SIGTERM
        # il servizio riparte: oggetti nuovi
        c2, wb2 = sw.ContatoriEnergia(), sw.WallboxController()
        sw.contatori_instance = c2
        self.assertIn('ripresa', sw.riprendi_sessione_aperta(c2, wb2, adesso=adesso))
        self.assertAlmostEqual(c2.sessione['inizio'], adesso - 2400, places=3)
        self.assertTrue(wb2.in_carica)
        # prima lettura: carica ancora, e a servizio fermo il contatore e' andato avanti
        with orologio(adesso):
            wb2._assorbi_stato({'status': '3', 'desc': 'In carica', 'pcar': '7000', 'energy': '-6100'})
        self.assertAlmostEqual(c2.sessione['inizio'], adesso - 2400, places=3)    # la stessa
        self.assertAlmostEqual(c2.kwh_sessione(), 6.1)
        # l'auto smette: una sessione sola, con tutta l'energia
        with orologio(adesso + 60):
            wb2._assorbi_stato({'status': '2', 'desc': 'Fermo', 'pcar': '0', 'energy': '-6200'})
        self.assertIsNone(c2.sessione)
        sessioni = sw.leggi_sessioni(10)
        self.assertEqual(len(sessioni), 1)
        self.assertAlmostEqual(sessioni[0]['kwh'], 6.2)
        self.assertEqual(sessioni[0]['quota_fv'], 75.0)
        self.assertEqual(sessioni[0]['minuti'], 41)
        self.assertIsNone(sw.leggi_json(sw.FILE_SESSIONE_APERTA, {})['sessione'])

    def test_sessione_vecchia_chiusa_dove_era_arrivata(self):
        adesso = time.time()
        c = sw.contatori_instance
        c.sessione = {'inizio': adesso - 7200, 'wh_stimati': 3000.0, 'wh_fv': 3000.0,
                      'kwh_centralina': 3.0, 'misurata': False}
        with mock.patch.object(sw.time, 'time', return_value=adesso - 3600):
            sw.salva_sessione_aperta()
        salvato = sw.leggi_json(sw.FILE_SESSIONE_APERTA, {})
        # servizio fermo da un'ora: niente ripresa, la sessione si chiude e si registra
        c2, wb2 = sw.ContatoriEnergia(), sw.WallboxController()
        sw.contatori_instance = c2
        self.assertIn('chiusa', sw.riprendi_sessione_aperta(c2, wb2, adesso=adesso))
        self.assertIsNone(c2.sessione)
        self.assertFalse(wb2.in_carica)
        sessioni = sw.leggi_sessioni(10)
        self.assertEqual(len(sessioni), 1)
        self.assertAlmostEqual(sessioni[0]['fine'], adesso - 3600, places=3)
        self.assertEqual(sessioni[0]['kwh'], 3.0)
        self.assertGreater(sw._ricarica['kwh'], 0)              # per "Ricarica finita"
        # arresto prima di aggiornare lo stato: la stessa sessione non si registra due volte
        sw.scrivi_json(sw.FILE_SESSIONE_APERTA, salvato)
        c3 = sw.ContatoriEnergia()
        self.assertIsNone(sw.riprendi_sessione_aperta(c3, sw.WallboxController(), adesso=adesso))
        self.assertIsNone(c3.sessione)
        self.assertEqual(len(sw.leggi_sessioni(10)), 1)
        # file rovinato o assente: si parte come prima
        sw.scrivi_json(sw.FILE_SESSIONE_APERTA, {'salvato_il': 'boh', 'sessione': 3})
        self.assertIsNone(sw.riprendi_sessione_aperta(sw.ContatoriEnergia(), sw.WallboxController()))
        os.remove(sw.FILE_SESSIONE_APERTA)
        self.assertIsNone(sw.riprendi_sessione_aperta(sw.ContatoriEnergia(), sw.WallboxController()))

    def test_sessione_ripresa_ma_auto_staccata_nel_frattempo(self):
        adesso = time.time()
        c = sw.contatori_instance
        c.sessione = {'inizio': adesso - 1800, 'wh_stimati': 2000.0, 'wh_fv': 2000.0,
                      'kwh_centralina': 2.0, 'misurata': False}
        c._energia_letta, c._energia_letta_t = 2.0, adesso - 30
        with mock.patch.object(sw.time, 'time', return_value=adesso - 30):
            sw.salva_sessione_aperta()
        c2, wb2 = sw.ContatoriEnergia(), sw.WallboxController()
        sw.contatori_instance = c2
        sw.riprendi_sessione_aperta(c2, wb2, adesso=adesso)
        # staccata e riattaccata a servizio fermo: il contatore e' ripartito
        with mock.patch.object(sw.time, 'time', return_value=adesso):
            wb2._assorbi_stato({'status': '3', 'desc': 'In carica', 'pcar': '3000', 'energy': '-300'})
        sessioni = sw.leggi_sessioni(10)
        self.assertEqual(len(sessioni), 1)                      # la vecchia, chiusa com'era
        self.assertEqual(sessioni[0]['kwh'], 2.0)
        self.assertAlmostEqual(sessioni[0]['fine'], adesso - 30, places=3)
        self.assertAlmostEqual(c2.sessione['inizio'], adesso, places=3)   # e una nuova
        self.assertTrue(wb2.in_carica)

    def test_pulsanti_telegram(self):
        sw.CONFIG['MODALITA'] = 'misto'
        sw.CONFIG['PRESET'] = [dict(p) for p in PRESET_BASE] + [
            {'nome': '🌙' * 24, 'prelevabile': 2000, 'limite_kwh': 5}]
        pulsanti = lambda righe: [b for riga in righe for b in riga]
        righe = sw.tastiera_carica()
        tutti = (pulsanti(righe) + pulsanti(sw.tastiera_obiettivo_kwh())
                 + pulsanti(sw.tastiera_obiettivo_ora(12.5)) + pulsanti(sw.tastiera_info()))
        for _, dati in tutti:
            self.assertLessEqual(len(dati.encode('utf-8')), 64, dati)      # limite di Telegram
        self.assertEqual(righe[0][1][0], '✅ ⚡ Sole + rete')
        # modalita'
        testo, righe, avviso = sw.esegui_pulsante('m:sole')
        self.assertEqual(sw.CONFIG['MODALITA'], 'sole')
        self.assertIn('Solo sole', testo)
        self.assertEqual(righe[0][0][0], '✅ ☀️ Solo sole')
        # preset: anche da un messaggio vecchio, se intanto l'elenco e' cambiato
        notte = next(d for t, d in pulsanti(righe) if 'Notte' in t)
        sw.esegui_pulsante(notte)
        self.assertEqual(sw.CONFIG['MODALITA'], 'preset')
        self.assertEqual(preset_attivo(sw.CONFIG)['nome'], 'Notte')
        self.assertIn('✅ 🎛️ Notte', [t for t, _ in pulsanti(sw.tastiera_carica())])
        sw.CONFIG['PRESET'] = sw.CONFIG['PRESET'][1:]           # tolto Veloce: Notte e' il primo
        sw.CONFIG['PRESET_ATTIVO'] = 1
        sw.esegui_pulsante(notte)
        self.assertEqual(preset_attivo(sw.CONFIG)['nome'], 'Notte')
        self.assertIn("non c'è più", sw.esegui_pulsante('p:0:zzzz')[2])
        # obiettivo in due passi, poi via
        self.assertIn('quanti kWh', sw.esegui_pulsante('o')[0])
        testo, righe, _ = sw.esegui_pulsante('o:20')
        self.assertIn('20 kWh', testo)
        alle_730 = next(d for t, d in pulsanti(righe) if t == '7:30')
        self.assertEqual(alle_730, 'o:20:0730')
        testo, righe, avviso = sw.esegui_pulsante(alle_730)
        self.assertEqual(sw.pianificatore_instance.obiettivo['kwh'], 20)
        self.assertIn('Obiettivo', testo)
        self.assertIn(('✖️ Togli obiettivo', 'o:off'), righe[-1])
        sw.esegui_pulsante('o:off')
        self.assertIsNone(sw.pianificatore_instance.obiettivo)
        # accendi e spegni
        testo, _, avviso = sw.esegui_pulsante('w:on')
        self.assertEqual(avviso, 'Colonnina non disponibile')
        self.assertIn('Stato Sistema', testo)
        colonnina = mock.Mock()
        with mock.patch.object(sw, 'wallbox_instance', colonnina):
            testo, _, avviso = sw.esegui_pulsante('w:off')
        colonnina.turn_off.assert_called_once_with(True)
        self.assertTrue(colonnina.manual_off)
        self.assertEqual(avviso, 'Spegnimento inviato')
        self.assertIn('Spegnimento Wallbox', testo)
        # pulsanti sconosciuti o rovinati
        for dati in ('boh', 'm', 'o:x:0730', 'o:20:73', 'p:9', '', None):
            self.assertIsNone(sw.esegui_pulsante(dati)[0], dati)
        # la tastiera per Telegram
        self.assertEqual(sw.markup(sw.tastiera_info()).inline_keyboard[0][0].callback_data, 'w:on')
        self.assertIsNone(sw.markup([]))

    def test_pulsante_premuto(self):
        class Query:
            def __init__(self, dati, errori=()):
                self.data, self.errori, self.modifiche, self.risposte = dati, list(errori), [], []

            async def edit_message_text(self, testo, parse_mode=None, reply_markup=None):
                self.modifiche.append((parse_mode, reply_markup is not None))
                if self.errori:
                    raise self.errori.pop(0)

            async def answer(self, testo=None):
                self.risposte.append(testo)

        def premi(query, chat_id=42):
            update = types.SimpleNamespace(callback_query=query,
                                           effective_chat=types.SimpleNamespace(id=chat_id))
            with mock.patch.object(sw, 'CHAT_ID', '42'):
                asyncio.run(sw.gestisci_pulsante(update, None))
            return query

        # Markdown rifiutato: di nuovo in testo semplice, sempre con i pulsanti
        q = premi(Query('m:sole', [sw.BadRequest("Can't parse entities: boh")]))
        self.assertEqual(q.modifiche, [('Markdown', True), (None, True)])
        self.assertEqual(q.risposte, ['Modalità: Solo sole'])
        # stesso testo di prima: per Telegram "not modified", non e' un errore
        q = premi(Query('carica', [sw.BadRequest('Message is not modified: boh')]))
        self.assertEqual(len(q.modifiche), 1)
        self.assertEqual(q.risposte, [None])
        # messaggio non piu' modificabile: la scelta vale lo stesso, lo dice l'avviso
        q = premi(Query('m:misto', [sw.BadRequest('Message to edit not found')]))
        self.assertEqual(sw.CONFIG['MODALITA'], 'misto')
        self.assertEqual(q.risposte, ['Modalità: Sole + rete'])
        # da un'altra chat: niente
        q = premi(Query('m:sole'), chat_id=999)
        self.assertEqual(sw.CONFIG['MODALITA'], 'misto')
        self.assertEqual((q.modifiche, q.risposte), ([], [None]))

    def test_auto_collegata_con_i_pulsanti(self):
        inviate = []
        with mock.patch.object(sw, 'notifica', lambda m, *a, **k: inviate.append((m, k.get('pulsanti')))):
            wb = sw.WallboxController()
            for stato, desc in (('1', 'Collegata'), ('0', 'Non collegata'), ('1', 'Collegata')):
                wb._assorbi_stato({'status': stato, 'desc': desc, 'pcar': '0', 'energy': '0'})
        # gia' collegata all'avvio del servizio: niente domanda; staccata: niente domanda
        self.assertEqual([p is None for _, p in inviate], [True, True, False])
        self.assertIn('Auto collegata', inviate[2][0])
        self.assertEqual(inviate[2][1][0][0][1], 'm:sole')
        # in coda vanno testo e pulsanti insieme
        while not sw.CODA_NOTIFICHE.empty():
            sw.CODA_NOTIFICHE.get_nowait()
        with mock.patch.multiple(sw, API_KEY='x', CHAT_ID='1'):
            _notifica_vera('prova', pulsanti=[[('A', 'a')]])
        self.assertEqual(sw.CODA_NOTIFICHE.get_nowait(), ('prova', [[('A', 'a')]]))

    def test_niente_accensione_se_la_centralina_non_risponde(self):
        wb = sw.WallboxController()
        wb.sync_falliti = 3
        with mock.patch.object(wb, 'send_command') as invio:
            self.assertFalse(wb.turn_on())
            invio.assert_not_called()
        wb.sync_falliti = 0
        with mock.patch.object(wb, 'send_command', return_value=True) as invio:
            self.assertTrue(wb.turn_on())
            self.assertEqual(invio.call_count, 2)       # potenza minima, poi accensione

    def test_api_comando_e_pagina(self):
        client = sw.app.test_client()
        r = client.post('/api/comando', json={'nome': 'modalita', 'valore': 'sole'})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(sw.CONFIG['MODALITA'], 'sole')
        r = client.post('/api/comando', json={'nome': 'modalita', 'valore': 'turbo'})
        self.assertEqual(r.status_code, 400)
        r = client.post('/api/comando', json={'nome': 'obiettivo', 'valore': '12 7:30'})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(r.get_json()['piano']['obiettivo']['kwh'], 12)
        r = client.post('/api/comando', json={'nome': 'obiettivo', 'valore': 'off'})
        self.assertIsNone(r.get_json()['piano']['obiettivo'])
        r = client.post('/api/comando', json={'nome': 'boost', 'valore': '30'})     # tolto il 10/11/2026
        self.assertEqual(r.status_code, 400)
        r = client.post('/api/comando', json={'nome': 'calma', 'valore': 'on'})
        self.assertTrue(r.get_json()['piano']['calma'])
        self.assertTrue(sw.CONFIG['REGOLAZIONE_CALMA'])
        r = client.post('/api/comando', json={'nome': 'prelevabile', 'valore': '2500'})
        self.assertEqual(r.get_json()['piano']['prelevabile_w'], 2500)
        r = client.post('/api/comando', json={'nome': 'prelevabile', 'valore': '-5'})
        self.assertEqual(r.status_code, 400)
        r = client.post('/api/comando', data='non json')
        self.assertEqual(r.status_code, 400)
        r = client.get('/api/data')
        self.assertEqual(r.status_code, 200)
        self.assertIn('piano', r.get_json())

    def test_pagina_e_file_statici(self):
        client = sw.app.test_client()
        r = client.get('/')
        self.assertEqual(r.status_code, 200)
        pagina = r.get_data(as_text=True)
        self.assertIn('seg_modalita', pagina)
        self.assertIn('form_obiettivo', pagina)
        self.assertNotIn('__V__', pagina)           # versione dei file sostituita
        self.assertEqual(r.headers.get('Cache-Control'), 'no-cache')
        # tutto quello che la pagina carica arriva dal Pi, niente CDN
        self.assertNotIn('https://', pagina)
        for percorso in ('app.js', 'app.css', 'scena3d.js', 'icona.svg', 'manifest.webmanifest',
                         'vendor/three.module.min.js', 'vendor/chart.umd.min.js'):
            with client.get('/static/' + percorso) as f:
                self.assertEqual(f.status_code, 200, percorso)

    def test_statistiche_archivio_api_e_pagina(self):
        adesso = time.time()
        oggi = statistiche.giorno_di(adesso)
        inizio_oggi = time.mktime(time.localtime(adesso)[:3] + (0, 0, 0, 0, 0, -1))
        ieri = statistiche.giorno_di(inizio_oggi - 43200)
        memoria = sw.SYSTEM_STATE['ULTIME_LETTURE_FASI']
        prima = list(memoria)
        memoria.clear()
        sw._stat_oggi.update(t=0.0, record=None)
        try:
            # ieri intero a 1 kW, oggi un'ora a 2 kW con le fasi
            for m in range(1440):
                memoria.append((1000, 0, [0] * 6, inizio_oggi - 86400 + m * 60, 0))
            for m in range(60):
                memoria.append((2000, 0, [1000, 600, 400, 0, 0, 0], inizio_oggi + m * 60, 0))
            sw.archivia_statistiche()
            self.assertEqual(list(sw.archivio_statistiche.giorni()), [ieri])

            client = sw.app.test_client()
            r = client.get('/api/statistiche?periodo=7g')
            self.assertEqual(r.status_code, 200)
            s = r.get_json()
            self.assertEqual(s['oggi'], oggi)
            self.assertEqual(s['periodo']['giorni'], 2)
            self.assertAlmostEqual(s['totali']['consumo'], 26, places=0)
            self.assertEqual(s['giorni'][-1]['g'], oggi)
            self.assertEqual(s['fasi']['giorni'], 1)
            self.assertEqual(s['prezzi']['acquisto'], sw.CONFIG['PREZZO_ACQUISTO'])

            r = client.get('/api/statistiche?periodo=tutto', headers={'Accept-Encoding': 'gzip'})
            self.assertEqual(r.headers.get('Content-Encoding'), 'gzip')
            self.assertEqual(json.loads(gzip.decompress(r.get_data()))['copertura']['giorni'], 2)
            self.assertEqual(client.get('/api/statistiche?periodo=boh').status_code, 400)
            self.assertEqual(client.get('/api/statistiche?da=2026-13-01').status_code, 400)

            r = client.get('/api/statistiche.csv?periodo=tutto')
            self.assertEqual(r.status_code, 200)
            self.assertIn('text/csv', r.headers['Content-Type'])
            self.assertEqual(len(r.get_data(as_text=True).strip().splitlines()), 3)

            r = client.get('/statistiche')
            self.assertEqual(r.status_code, 200)
            pagina = r.get_data(as_text=True)
            self.assertNotIn('__V__', pagina)
            self.assertNotIn('https://', pagina)
            for percorso in ('statistiche.js', 'statistiche.css'):
                with client.get('/static/' + percorso) as f:
                    self.assertEqual(f.status_code, 200, percorso)
            self.assertIn('/statistiche', client.get('/').get_data(as_text=True))
        finally:
            memoria.clear()
            memoria.extend(prima)
            sw._stat_oggi.update(t=0.0, record=None)

    def test_storico_su_disco_con_le_fasi(self):
        memoria = sw.SYSTEM_STATE['ULTIME_LETTURE_FASI']
        prima = list(memoria)
        memoria.clear()
        try:
            adesso = time.time()
            with open(sw.FILE_STORICO, 'w') as f:
                f.write(json.dumps([int(adesso - 300), 900, 100, 0]) + '\n')      # riga di prima, senza fasi
            sw._ultimo_campione_t = 0.0
            sw.registra_campione(1200, 300, 0, [700, 300, 200, 100, 100, 100], ts=adesso - 100)
            sw.flush_storico()
            memoria.clear()
            sw.carica_storico()
            self.assertEqual([p[2] for p in memoria], [[0] * 6, [700, 300, 200, 100, 100, 100]])
            self.assertEqual(sw.campioni_memoria()[-1][1:4], (1200, 300, 0))
        finally:
            memoria.clear()
            memoria.extend(prima)

    def test_colonnina_sparita_risulta_spenta(self):
        wb = sw.WallboxController()
        wb.is_on = True
        with mock.patch.object(sw.time, 'time', return_value=1000.0):
            wb._lettura_fallita()
        self.assertTrue(wb.is_on)                     # un errore solo non basta
        with mock.patch.object(sw.time, 'time', return_value=1000.0 + sw.CONFIG['SESSIONE_OFFLINE_S'] + 5):
            wb._lettura_fallita()
        self.assertFalse(wb.is_on)
        self.assertFalse(sw.SYSTEM_STATE['WALLBOX_STATUS'])

    def test_notifiche_poche(self):
        inviate = []
        sw._ricarica.update(kwh=0.0, kwh_fv=0.0, inizio=0.0, fine=0.0)
        sw._contatore_oggi.update(giorno='', interventi=0, massimo=0.0)
        with mock.patch.object(sw, 'notifica', lambda m, *a, **k: inviate.append(m)):
            # tre pezzi della stessa carica: nessuna notifica finche' non e' ferma da mezz'ora
            adesso = time.time()
            for inizio, minuti in ((adesso - 9000, 60), (adesso - 5000, 5), (adesso - 4000, 30)):
                c = sw.contatori_instance
                c.sessione = {'inizio': inizio, 'wh_stimati': minuti * 50.0, 'wh_fv': minuti * 25.0,
                              'kwh_centralina': minuti * 0.05, 'misurata': False}
                c.fine_sessione(fine=inizio + minuti * 60)
            self.assertEqual(inviate, [])
            sw.avvisa_ricarica()
            self.assertEqual(len(inviate), 1)
            self.assertIn('4,8 kWh', inviate[0])
            self.assertIn('50% dal sole', inviate[0])
            sw.avvisa_ricarica()
            self.assertEqual(len(inviate), 1)              # una volta sola
            # la protezione: quelli piccoli si contano e basta, quello pericoloso si notifica
            sw.avviso_contatore('⚡ 7.0 kW', 7000)
            sw.avviso_contatore('⚡ 7.6 kW', 7600)
            self.assertEqual(len(inviate), 1)
            sw.avviso_contatore('⚡ 9.1 kW', 9100)
            self.assertEqual(inviate[-1], '⚡ 9.1 kW')
            self.assertIn('3 interventi, prelievo massimo 9,1 kW', sw.riga_contatore())

    def test_colonnina_sparita_non_conta_energia(self):
        self.assertEqual(sw.potenza_auto_per_i_conteggi(3000), 3000)
        w = mock.Mock(offline_dal=None)
        with mock.patch.object(sw, 'wallbox_instance', w):
            self.assertEqual(sw.potenza_auto_per_i_conteggi(3000), 3000)
            w.offline_dal = time.time() - 30         # errore passeggero: si conta ancora
            self.assertEqual(sw.potenza_auto_per_i_conteggi(3000), 3000)
            w.offline_dal = time.time() - 600
            self.assertEqual(sw.potenza_auto_per_i_conteggi(3000), 0)

    def test_preset_dalla_pagina(self):
        client = sw.app.test_client()
        # colonnina che risponde: il limite del preset va subito sulla centralina
        w = mock.Mock(sync_falliti=0, limite_in_attesa=None)
        w.set_limite_kwh.return_value = (True, 'ok')
        w.limiti_potenza.return_value = (1380, 7360)
        with mock.patch.object(sw, 'wallbox_instance', w), \
                mock.patch.dict(sw.CONFIG, {'CMD_LIMITE_TEMPLATE': 'L{valore}'}):
            r = client.post('/api/comando', json={'nome': 'preset', 'valore': 1})
            self.assertEqual(r.status_code, 200, r.get_json())
            piano = r.get_json()['piano']
            self.assertEqual((piano['modalita'], piano['preset_attivo'], piano['preset_nome']), ('preset', 1, 'Notte'))
            w.set_limite_kwh.assert_called_with(20)
            self.assertEqual(sw.CONFIG['LIMITE_KWH'], 20)
            self.assertEqual(sw.pianificatore_instance.quota_auto(0), 4000)
            # per nome, e "veloce" come si chiamava prima
            self.assertEqual(client.post('/api/comando', json={'nome': 'preset', 'valore': 'rabbocco'})
                             .get_json()['piano']['preset_attivo'], 2)
            r = client.post('/api/comando', json={'nome': 'modalita', 'valore': 'veloce'})
            self.assertEqual(r.get_json()['piano']['preset_nome'], 'Veloce')
            w.set_limite_kwh.assert_called_with(0)
            self.assertEqual(client.post('/api/comando', json={'nome': 'preset', 'valore': 'boh'}).status_code, 400)
            # colonnina spenta: il limite resta in attesa
            w.sync_falliti = 5
            w.set_limite_kwh.reset_mock()
            r = client.post('/api/comando', json={'nome': 'preset', 'valore': 'Notte'})
            w.set_limite_kwh.assert_not_called()
            self.assertEqual(w.limite_in_attesa, 20)
            self.assertIn('appena la colonnina risponde', r.get_json()['messaggio'])
            # modifica dell'elenco: il preset attivo cambia limite, che viene riapplicato
            w.sync_falliti = 0
            nuovi = [{'nome': 'Notte', 'prelevabile': 4500, 'limite_kwh': 25}]
            r = client.post('/api/preset', json={'preset': nuovi})
            self.assertEqual(r.status_code, 200, r.get_json())
            self.assertEqual(r.get_json()['piano']['preset'], nuovi)
            self.assertEqual(r.get_json()['piano']['preset_attivo'], 0)
            w.set_limite_kwh.assert_called_with(25)
            self.assertEqual(client.post('/api/preset', json={'preset': []}).status_code, 400)
            self.assertEqual(client.post('/api/preset', data='x').status_code, 400)

    def test_programma_previsione_e_rapporto(self):
        client = sw.app.test_client()
        regole = [{'giorni': [0, 2, 4], 'ora': '07:00', 'kwh': 12, 'attivo': True}]
        r = client.post('/api/programma', json={'programma': regole})
        self.assertEqual(r.status_code, 200, r.get_json())
        piano = r.get_json()['piano']
        self.assertEqual(piano['programma'], [dict(regole[0], kwh=12.0)])
        self.assertIsNotNone(piano['prossima_programma'])
        self.assertEqual(client.post('/api/programma', json={'programma': [{'giorni': []}]}).status_code, 400)

        memoria = sw.SYSTEM_STATE['ULTIME_LETTURE_FASI']
        prima = list(memoria)
        memoria.clear()
        sw._stat_oggi.update(t=0.0, record=None)
        try:
            adesso = time.time()
            inizio_oggi = time.mktime(time.localtime(adesso)[:3] + (0, 0, 0, 0, 0, -1))
            for giorno in (2, 1):                    # due giorni interi di storia: 3 kW di sole dalle 10 alle 16
                for m in range(1440):
                    sole = 3000 if 600 <= m < 960 else 0
                    memoria.append((1000, sole, [0] * 6, inizio_oggi - giorno * 86400 + m * 60, 0))
            memoria.append((1000, 0, [0] * 6, inizio_oggi + 30, 0))
            sw.archivia_statistiche()
            p = sw.aggiorna_previsione(forza=True)
            self.assertEqual(p['fonte'], 'storico')
            self.assertEqual(p['domani_kwh'], 18.0)
            self.assertEqual(client.get('/api/previsione').get_json()['domani_kwh'], 18.0)
            self.assertEqual(client.get('/api/data').get_json()['piano']['previsione']['fonte'], 'storico')
            self.assertIn('Domani: 18,0 kWh', sw.testo_previsione())
            # gli ultimi giorni della pagina vengono dalle stesse statistiche
            ultimi = client.get('/api/giorni').get_json()['giorni']
            self.assertEqual([g['solare_kwh'] for g in ultimi[:2]], [18.0, 18.0])
            self.assertEqual(ultimi[-1]['giorno'], statistiche.giorno_di(adesso))
            self.assertIn('risparmio_eur', ultimi[0])
            # la previsione per domani si mette da parte una volta sola
            sw.salva_previsione_di_domani()
            sw.salva_previsione_di_domani()
            salvate = sw.previsioni_salvate()
            self.assertEqual([(p['kwh'], p['nuvole'], p['sereno']) for p in salvate.values()], [(18.0, None, 18.0)])
            # e si confronta con il prodotto: ieri previsti 20, prodotti 18
            ieri = statistiche.giorno_di(inizio_oggi - 43200)
            with open(sw.FILE_PREVISIONI, 'a') as f:
                f.write(json.dumps({'g': ieri, 'kwh': 20, 'fonte': 'meteo'}) + '\nriga rotta\n')
            s = client.get('/api/statistiche?periodo=7g').get_json()
            self.assertEqual(s['previsione'], {'giorni': 1, 'errore_medio_kwh': 2.0, 'errore_pct': 11,
                                               'previsti': 20, 'prodotti': 18.0, 'col_meteo': 1})
            self.assertEqual([g['previsto'] for g in s['giorni']][-2], 20)
            # il meteo di Home Assistant: tutto coperto, il 15% del 90% del sereno
            sw.meteo_ricevuto({'ore': [{'t': adesso + h * 3600, 'nuvole': 100} for h in range(-2, 50)]})
            self.assertEqual(sw.aggiorna_previsione()['fonte'], 'meteo')
            self.assertEqual(sw.aggiorna_previsione()['domani_kwh'], 2.4)
            sw.meteo_ricevuto('rotto')               # non deve sollevare eccezioni

            ha = sw.statistiche_per_ha(mock.Mock(solar_now=2500, total_grid_load=900))
            self.assertEqual(ha['potenza_libera_w'], 1600)
            self.assertEqual(ha['carico_fondo_w'], 1000)
            self.assertEqual(ha['previsione_domani_kwh'], 2.4)
            self.assertIn('autosufficienza_oggi', ha)

            testo = sw.rapporto_settimanale()
            self.assertIn('La settimana', testo)
            self.assertIn('Prodotti', testo)
        finally:
            memoria.clear()
            memoria.extend(prima)
            sw._stat_oggi.update(t=0.0, record=None)
            sw._previsione.update(t=0.0, riepilogo={'fonte': None})
            sw._fondo.update(t=0.0, w=None)
            sw.previsione_instance.meteo = {}

    def test_api_data_leggera(self):
        client = sw.app.test_client()
        sw.SYSTEM_STATE['LOGS'].clear()
        for i in range(5):
            sw.SYSTEM_STATE['LOGS'].append(f'riga {i}')
        sw.SYSTEM_STATE['LOG_SEQ'] = 105
        tutto = client.get('/api/data').get_json()
        self.assertIn('history', tutto)
        self.assertEqual(len(tutto['logs']), 5)
        self.assertTrue(tutto['logs_completi'])
        self.assertEqual(tutto['log_seq'], 105)
        for chiave in ('potenza_minima', 'potenza_massima', 'margine_contatore'):
            self.assertIn(chiave, tutto['config'])
        for chiave in ('auto_collegata', 'in_carica', 'picco_solare_w'):
            self.assertIn(chiave, tutto['status'])
        leggero = client.get('/api/data?storia=0&log_da=103').get_json()
        self.assertNotIn('history', leggero)
        self.assertEqual(leggero['logs'], ['riga 3', 'riga 4'])
        self.assertFalse(leggero['logs_completi'])
        self.assertEqual(client.get('/api/data?storia=0&log_da=105').get_json()['logs'], [])
        # pagina piu' avanti del servizio (riavviato) o troppo indietro: si rimanda tutto
        for da in (900, 3):
            d = client.get(f'/api/data?storia=0&log_da={da}').get_json()
            self.assertTrue(d['logs_completi'], da)
            self.assertEqual(len(d['logs']), 5)

    def test_ricarica_in_alto(self):
        c = sw.contatori_instance
        t = 1_800_000_000.0
        self.assertIsNone(sw.ricarica_in_corso(t))
        # un pezzo chiuso: 2 kWh in un'ora, meta' dal sole
        c.sessione = {'inizio': t - 7200, 'wh_stimati': 2000.0, 'wh_fv': 1000.0, 'kwh_centralina': 2.0, 'misurata': False}
        c.fine_sessione(fine=t - 3600)
        # dieci minuti dopo riparte (nuvola passata): la ricarica e' una sola
        c.sessione = {'inizio': t - 3000, 'wh_stimati': 3000.0, 'wh_fv': 3000.0, 'kwh_centralina': 3.0, 'misurata': False}
        r = sw.ricarica_in_corso(t)
        self.assertEqual(r['stato'], 'in_carica')
        self.assertEqual(r['inizio'], t - 7200)
        self.assertIsNone(r['fine'])
        self.assertEqual(r['kwh'], 5.0)
        self.assertEqual(r['kwh_sole'], 4.0)
        self.assertEqual(r['quota_sole'], 80.0)
        self.assertEqual(r['minuti'], 120)
        self.assertEqual(r['minuti_carica'], 110)
        self.assertEqual(r['costo_rete_eur'], round(1.0 * sw.CONFIG['PREZZO_ACQUISTO'], 2))
        c.fine_sessione(fine=t)
        # ferma da 5 minuti: in pausa se l'auto e' collegata, finita se no
        wb = mock.Mock(auto_collegata=True)
        with mock.patch.object(sw, 'wallbox_instance', wb), \
                mock.patch.dict(sw.SYSTEM_STATE, {'CENTRALINA_ONLINE': True}):
            r = sw.ricarica_in_corso(t + 300)
            self.assertEqual((r['stato'], r['minuti_pausa'], r['kwh']), ('in_pausa', 5, 5.0))
            wb.auto_collegata = False
            self.assertEqual(sw.ricarica_in_corso(t + 300)['stato'], 'finita')
            # mezz'ora dopo non e' piu' "in corso": la pagina la prende da /api/sessioni
            self.assertIsNone(sw.ricarica_in_corso(t + sw.PAUSA_FINE_RICARICA_S + 1))
        # una sessione aperta molto dopo non eredita i pezzi vecchi
        c.sessione = {'inizio': t + 4000, 'wh_stimati': 500.0, 'wh_fv': 0.0, 'kwh_centralina': 0.0, 'misurata': False}
        r = sw.ricarica_in_corso(t + 4600)
        self.assertEqual((r['inizio'], r['kwh'], r['quota_sole']), (t + 4000, 0.5, 0.0))
        c.sessione = None

        # dal file: le ultime sessioni vicine diventano una ricarica, quella vecchia no
        client = sw.app.test_client()
        d = client.get('/api/sessioni?quante=8').get_json()
        u = d['ultima_ricarica']
        self.assertEqual((u['stato'], u['inizio'], u['fine'], u['kwh']), ('finita', t - 7200, t, 5.0))
        self.assertEqual(u['potenza_media'], 2727)          # 5 kWh in 110 minuti di carica
        sw.scrivi_json(sw.FILE_SESSIONI, [{'inizio': 1, 'fine': 2}, 'rotta', {'inizio': t, 'fine': t + 600, 'kwh': 1.0}])
        u = client.get('/api/sessioni').get_json()['ultima_ricarica']
        self.assertEqual((u['kwh'], u['quota_sole']), (1.0, 0.0))
        self.assertIn('ricarica', client.get('/api/data?storia=0').get_json())

    def test_potenza_auto_a_colonnina_spenta(self):
        client = sw.app.test_client()
        with mock.patch.dict(sw.SYSTEM_STATE, {'WB_PCAR': 1380.0}):
            self.assertEqual(client.get('/api/data?storia=0').get_json()['status']['wb_pcar'], 1380.0)
            # spenta dal quadro da 10 minuti: l'ultimo valore letto non vale piu'
            spenta = sw.WallboxController()
            spenta.offline_dal = time.time() - 600
            with mock.patch.object(sw, 'wallbox_instance', spenta):
                self.assertEqual(client.get('/api/data?storia=0').get_json()['status']['wb_pcar'], 0)

    def test_telegram_emporia(self):
        adesso = 1_800_000_000.0
        dati = {'aggiornato': adesso - 30, 'misura': adesso - 31, 'errore': None,
                'generale': {'w': 2253, 'kwh_oggi': 56.67}, 'non_misurato': {'w': 506, 'kwh_oggi': 45.98},
                'circuiti': [{'canale': '6', 'nome': 'PT-Prese', 'w': 1846, 'kwh_oggi': 4.13},
                             {'canale': '12', 'nome': 'VMC+Aspirapolvere_x', 'w': 45, 'kwh_oggi': 9.5},
                             {'canale': '1', 'nome': 'P2-Luci', 'w': None, 'kwh_oggi': None}]}
        t = sw.testo_emporia(dati, adesso=adesso)
        self.assertIn('*Generale* 2,3 kW · 56,7 kWh oggi', t)
        self.assertIn('*Nei 3 circuiti* 1,9 kW · 13,6 kWh', t)
        self.assertIn('```', t)
        tabella = t.split('```')[1]
        self.assertLess(tabella.index('PT-Prese'), tabella.index('VMC+Aspirapolve…'))   # per potenza
        self.assertIn('PT-Prese          1,8 kW     4,13', tabella)
        self.assertIn('P2-Luci' + ' ' * 15 + '--' + ' ' * 7 + '--', tabella)
        t = sw.testo_emporia(dati, 'oggi', adesso=adesso)
        tabella = t.split('```')[1]
        self.assertLess(tabella.index('VMC'), tabella.index('PT-Prese'))               # per kWh
        self.assertIn('/emporia adesso', t)
        tabella = sw.testo_emporia(dati, 'quadro', adesso=adesso).split('```')[1]
        self.assertLess(tabella.index('P2-Luci'), tabella.index('PT-Prese'))
        # dati vecchi, errore, niente dati
        self.assertIn('Dati di 10 minuti fa', sw.testo_emporia(dict(dati, aggiornato=adesso - 600), adesso=adesso))
        t = sw.testo_emporia(dict(dati, errore='HTTPError: 503_x', errore_dal=adesso - 900), adesso=adesso)
        self.assertIn('Emporia non risponde dalle', t)
        self.assertIn('503\\_x', t)                       # niente Markdown rotto fuori dal blocco
        self.assertIn('Nessun dato da Emporia', sw.testo_emporia({}))
        self.assertIn('Emporia non risponde', sw.testo_emporia({'errore': 'boh', 'aggiornato': None}))

    def test_emporia_e_pagine_nuove(self):
        client = sw.app.test_client()
        file_emporia = os.path.join(self.cartella.name, 'emporia.json')
        with mock.patch.object(sw, 'FILE_EMPORIA', file_emporia):
            d = client.get('/api/emporia').get_json()
            self.assertFalse(d['attivo'])
            sw.scrivi_json(file_emporia, {'aggiornato': 1.0, 'circuiti': [{'canale': '1', 'nome': 'Frigo', 'w': 60}]})
            d = client.get('/api/emporia').get_json()
            self.assertTrue(d['attivo'])
            self.assertEqual(d['circuiti'][0]['nome'], 'Frigo')
        r = client.get('/circuiti')
        self.assertEqual(r.status_code, 200)
        pagina = r.get_data(as_text=True)
        self.assertIn('id="circuiti"', pagina)
        self.assertNotIn('__V__', pagina)
        self.assertNotIn('https://', pagina)
        for percorso in ('circuiti.js', 'circuiti.css'):
            with client.get('/static/' + percorso) as f:
                self.assertEqual(f.status_code, 200, percorso)
        pagina = client.get('/').get_data(as_text=True)
        for id_ in ('btn_vista', 'id="ricarica"', 'href="/circuiti"', 'data-sintetica'):
            self.assertIn(id_, pagina)

    def test_grafico_dei_circuiti(self):
        cartella = os.path.join(self.cartella.name, 'emporia_storia')
        os.makedirs(cartella)
        adesso = time.mktime((2026, 11, 28, 18, 30, 20, 0, 0, -1))
        ultimo = int(adesso // 60 * 60 - 120)            # 18:28, l'ultimo minuto completo
        righe = []
        for i in range(300):                             # 5 ore fino alle 18:28, con due minuti mancanti
            if i not in (10, 11):
                righe.append(json.dumps({'t': ultimo - 60 * i,
                                         'w': {'generale': 1000 + i, '1': 100, '2': 50, 'altro': 850}}))
        with open(os.path.join(cartella, '2026-11-28.jsonl'), 'w') as f:
            f.write('\n'.join(righe) + '\nnon json\n{"t": 5')
        client = sw.app.test_client()
        with mock.patch.object(sw, 'DIR_EMPORIA_STORIA', cartella):
            d = sw.storia_emporia('generale', '1h', {}, adesso)
            self.assertEqual((d['nome'], d['passo'], d['inizio'], d['fine']), ('Generale', 60, ultimo - 3540, ultimo))
            self.assertEqual(len(d['punti']), 60)
            self.assertEqual(d['punti'][-1], [ultimo, 1000])
            self.assertIsNone(d['punti'][-11][1])         # i buchi restano buchi
            s = d['statistiche']
            self.assertEqual((s['minuti'], s['minuti_attesi'], s['adesso_w']), (58, 60, 1000))
            self.assertEqual((s['picco_w'], s['picco_t']), (1059, ultimo - 3540))
            validi = [1000 + i for i in range(60) if i not in (10, 11)]
            self.assertEqual(s['media_w'], round(sum(validi) / 58))
            self.assertAlmostEqual(s['kwh'], sum(validi) / 60000, places=3)
            self.assertEqual(sw.storia_emporia('circuiti', '1h', {}, adesso)['punti'][-1], [ultimo, 150])
            # oggi: da mezzanotte, medie di 5 minuti; i kWh sono quelli di Emporia
            dati = {'circuiti': [{'canale': '1', 'nome': 'Frigo', 'w': 100, 'kwh_oggi': 1.5}]}
            d = sw.storia_emporia('1', 'oggi', dati, adesso)
            mezzanotte = time.mktime((2026, 11, 28, 0, 0, 0, 0, 0, -1))
            self.assertEqual((d['nome'], d['passo'], d['inizio']), ('Frigo', 300, mezzanotte))
            self.assertEqual(d['fine'], time.mktime((2026, 11, 29, 0, 0, 0, 0, 0, -1)))
            self.assertEqual(d['punti'][-1], [ultimo - 180, 100])          # 18:25-18:30
            self.assertEqual(len(d['punti']), 18 * 12 + 6)
            self.assertIsNone(d['punti'][0][1])
            self.assertEqual(d['statistiche']['kwh'], 1.5)
            for indirizzo in ('canale=../x&periodo=1h', 'canale=7&periodo=2h', 'periodo=1h'):
                self.assertEqual(client.get('/api/emporia/storia?' + indirizzo).status_code, 400, indirizzo)
            r = client.get('/api/emporia/storia?canale=7&periodo=6h').get_json()
            self.assertTrue(r['success'])
            self.assertEqual((r['nome'], len(r['punti'])), ('Circuito 7', 360))
        with mock.patch.object(sw, 'DIR_EMPORIA_STORIA', os.path.join(self.cartella.name, 'non_esiste')):
            d = sw.storia_emporia('altro', '6h', {}, adesso)
            self.assertEqual(d['statistiche']['minuti'], 0)
            self.assertIsNone(d['statistiche']['kwh'])
            self.assertTrue(all(w is None for _, w in d['punti']))
        pagina = client.get('/circuiti').get_data(as_text=True)
        for pezzo in ('id="dialogo"', 'data-canale="generale"', 'chart.umd.min.js'):
            self.assertIn(pezzo, pagina)

    def test_grafico_dei_circuiti_lungo_e_passato(self):
        with ora_italiana():
            cartella = os.path.join(self.cartella.name, 'emporia_storia')
            ora = lambda *d: int(time.mktime(tuple(d) + (0,) * (6 - len(d)) + (0, 0, -1)))
            adesso = ora(2026, 12, 12, 20, 30, 20)
            # le ore dal cloud dal 14/10 alle 11 alle 20 di oggi, tranne il 20/11: 1 kWh l'ora sul generale
            ore = emporia.Ore(os.path.join(cartella, 'riassunti'))
            letti = {'generale': {}, '1': {}}
            t = ora(2026, 10, 14, 11)
            while t < ora(2026, 12, 12, 20):
                if emporia.giorno_di(t) != '2026-11-20':
                    letti['generale'][t], letti['1'][t] = 1.0, 0.25
                t += 3600
            for mese in ('2026-10', '2026-11', '2026-12'):
                ore.scrivi(mese, ora(2026, 10, 1), ora(2026, 12, 12, 20), letti)
            # i minuti di oggi, fino alle 20:28
            with open(os.path.join(cartella, '2026-12-12.jsonl'), 'w') as f:
                for m in range(20 * 60 + 29):
                    f.write(json.dumps({'t': ora(2026, 12, 12) + 60 * m, 'w': {'generale': 2000, '1': 300}}) + '\n')
            dati = {'generale': {'w': 2000, 'kwh_oggi': 20.5}}
            client = sw.app.test_client()
            with mock.patch.object(sw, 'DIR_EMPORIA_STORIA', cartella):
                sw._riassunti.clear()
                sw._storie.clear()
                # 30 giorni: la media di ogni ora, in W
                d = sw.storia_emporia('generale', '30g', dati, adesso)
                self.assertEqual((d['passo'], d['unita'], d['inizio'], d['fine']),
                                 (3600, 'W', ora(2026, 11, 13), ora(2026, 12, 13)))
                self.assertEqual(d['punti'][0], [ora(2026, 11, 13), 1000])
                self.assertEqual((d['mancano_giorni'], d['primo_giorno'], d['copia_in_corso'], d['passato']),
                                 (1, '2026-10-14', True, False))
                s = d['statistiche']
                self.assertEqual((s['kwh'], s['giorni'], s['media_w'], s['picco_w']), (692.0, 29, 1000, 1000))
                self.assertEqual((s['giorno_max_kwh'], s['giorno_max_t']), (24.0, ora(2026, 11, 13)))
                self.assertEqual(s['kwh_giorno'], round(692 / 29, 3))
                # un circuito senza dati quando il generale li ha era fermo: zero, non buchi
                c8 = sw.storia_emporia('8', '30g', dati, adesso)
                self.assertEqual((c8['statistiche']['kwh'], c8['mancano_giorni'], c8['nome']), (0.0, 1, 'Circuito 8'))
                self.assertEqual({p[1] for p in c8['punti']}, {0, None})
                self.assertEqual(sw.storia_emporia('altro', '30g', dati, adesso)['punti'][0][1], 750)
                # un anno: i kWh di ogni giorno; i giorni prima del Vue non mancano
                a = sw.storia_emporia('1', 'anno', dati, adesso)
                self.assertEqual((a['passo'], a['unita'], a['inizio'], a['mancano_giorni']),
                                 (86400, 'kWh', ora(2025, 12, 13), 1))
                self.assertEqual(a['punti'][:2], [[ora(2026, 10, 14), 3.25], [ora(2026, 10, 15), 6.0]])
                # tutto: dal primo giorno, quando la copia e' finita
                with open(os.path.join(cartella, 'riassunti', 'copia.json'), 'w') as f:
                    json.dump({'primo_giorno': '2026-10-14', 'vuoti': ['2026-08', '2026-09']}, f)
                tutto = sw.storia_emporia('generale', 'tutto', dati, adesso)
                self.assertEqual((tutto['inizio'], tutto['copia_in_corso'], len(tutto['punti'])),
                                 (ora(2026, 10, 14), False, 59 + 1))   # 59 giorni e il buco del 20/11
                # il mese del calendario: dal primo, l'asse fino alla fine del mese; si sfoglia di mese in mese
                m = sw.storia_emporia('generale', 'mese', dati, adesso)
                self.assertEqual((m['passo'], m['inizio'], m['fine'], m['passato'], m['giorno_fine']),
                                 (3600, ora(2026, 12, 1), ora(2027, 1, 1), False, '2026-12-12'))
                self.assertEqual(m['statistiche']['kwh'], 11 * 24 + 20)
                self.assertEqual((m['statistiche']['kwh_giorno'], m['statistiche']['media_w']), (round(284 / 12, 3), 1000))   # sui 12 giorni passati, non 31
                m = sw.storia_emporia('generale', 'mese', dati, adesso, '2026-11-05')
                self.assertEqual((m['inizio'], m['fine'], m['passato'], m['giorno_fine'], m['mancano_giorni']),
                                 (ora(2026, 11, 1), ora(2026, 12, 1), True, '2026-11-30', 1))
                self.assertFalse(sw.storia_emporia('generale', 'mese', dati, adesso, '2026-12-03')['passato'])
                # l'anno solare: da gennaio, i kWh di ogni giorno; i giorni prima del Vue non mancano
                y = sw.storia_emporia('generale', 'anno_solare', dati, adesso)
                self.assertEqual((y['passo'], y['inizio'], y['fine'], y['mancano_giorni']),
                                 (86400, ora(2026, 1, 1), ora(2027, 1, 1), 1))
                self.assertEqual(y['punti'][0], [ora(2026, 10, 14), 13.0])
                y = sw.storia_emporia('generale', 'anno_solare', dati, adesso, '2025-03-01')
                self.assertEqual((y['passato'], y['giorno_fine'], y['punti']), (True, '2025-12-31', []))
                r = client.get('/api/emporia/storia?canale=1&periodo=mese&fine=2026-11-01').get_json()
                self.assertTrue(r['success'] and r['passato'])
                # sfogliando: un anno che finisce prima del Vue e' vuoto, senza giorni mancanti
                vecchio = sw.storia_emporia('generale', 'anno', dati, adesso, '2026-01-31')
                self.assertEqual((vecchio['punti'], vecchio['mancano_giorni'], vecchio['passato']), ([], 0, True))
                # un giorno passato senza minuti: dalle ore, i kWh dalle ore del cloud
                g = sw.storia_emporia('generale', 'oggi', dati, adesso, '2026-11-05')
                self.assertEqual((g['passo'], g['inizio'], g['fine'], g['passato'], g['giorno_fine']),
                                 (3600, ora(2026, 11, 5), ora(2026, 11, 6), True, '2026-11-05'))
                self.assertEqual((len(g['punti']), g['punti'][-1]), (24, [ora(2026, 11, 5, 23), 1000]))
                s = g['statistiche']
                self.assertEqual((s['kwh'], s['adesso_w'], s['media_w'], s['minuti'], s['minuti_attesi']),
                                 (24.0, None, 1000, 1440, 1440))
                # 7 giorni passati col 20/11 che manca: un buco, e i kWh sono la somma delle ore che ci sono
                w = sw.storia_emporia('generale', '7g', dati, adesso, '2026-11-22')
                self.assertEqual((w['passo'], w['inizio'], len(w['punti'])), (3600, ora(2026, 11, 16), 7 * 24))
                self.assertIsNone(w['punti'][4 * 24][1])
                self.assertEqual((w['statistiche']['kwh'], w['statistiche']['minuti_attesi'] - w['statistiche']['minuti']),
                                 (144.0, 24 * 60))
                # 7 giorni fino a oggi: oggi dai minuti, medie di mezz'ora; i 6 giorni prima, senza minuti,
                # dalle ore; i kWh dalle ore e da Emporia per oggi
                w = sw.storia_emporia('generale', '7g', dati, adesso)
                self.assertEqual((w['passo'], w['inizio'], w['fine'], w['passato']),
                                 (1800, ora(2026, 12, 6), ora(2026, 12, 13), False))
                self.assertEqual(w['giorni_ore'], ['2026-12-0%d' % g for g in range(6, 10)] + ['2026-12-10', '2026-12-11'])
                self.assertEqual(w['punti'][:2], [[ora(2026, 12, 6), 1000], [ora(2026, 12, 6, 1), 1000]])
                self.assertEqual(w['punti'][-1], [ora(2026, 12, 12, 20), 2000])
                self.assertEqual(len(w['punti']), 6 * 24 + 41)
                s = w['statistiche']
                self.assertEqual((s['kwh'], s['adesso_w'], s['minuti_attesi'] - s['minuti']), (6 * 24 + 20.5, 2000, 0))
                self.assertEqual(s['media_w'], round((6 * 24 * 60 * 1000 + 1229 * 2000) / (6 * 24 * 60 + 1229)))
                # un giorno passato con pochi minuti: valgono le ore
                with open(os.path.join(cartella, '2026-12-10.jsonl'), 'w') as f:
                    f.write(json.dumps({'t': ora(2026, 12, 10, 8), 'w': {'generale': 500}}) + '\n')
                g = sw.storia_emporia('generale', 'oggi', dati, adesso, '2026-12-10')
                self.assertEqual((g['passo'], g['giorni_ore'], g['statistiche']['minimo_w']), (3600, ['2026-12-10'], 1000))
                # coi minuti di tutto il giorno: niente "adesso", minimo e picco dai minuti, i kWh dalle ore
                with open(os.path.join(cartella, '2026-12-10.jsonl'), 'w') as f:
                    for m in range(1440):
                        w_min = 500 if m == 8 * 60 else 900 if m == 9 * 60 else 700
                        f.write(json.dumps({'t': ora(2026, 12, 10) + 60 * m, 'w': {'generale': w_min}}) + '\n')
                g = sw.storia_emporia('generale', 'oggi', dati, adesso, '2026-12-10')
                s = g['statistiche']
                self.assertEqual((g['passo'], g['giorni_ore'], s['adesso_w'], s['minimo_w'], s['minimo_t'], s['picco_w'], s['kwh']),
                                 (300, [], None, 500, ora(2026, 12, 10, 8), 900, 24.0))
                # 7 giorni passati coi minuti solo nell'ultimo giorno: gli altri dalle ore, nessun buco
                w = sw.storia_emporia('generale', '7g', dati, adesso, '2026-12-10')
                self.assertEqual((w['passo'], len(w['giorni_ore']), w['inizio']), (1800, 6, ora(2026, 12, 4)))
                self.assertEqual(w['statistiche']['minuti_attesi'] - w['statistiche']['minuti'], 0)
                self.assertFalse(any(p[1] is None for p in w['punti']))
                # l'API: fine=AAAA-MM-GG, e un giorno sbagliato e' un errore
                r = client.get('/api/emporia/storia?canale=1&periodo=anno&fine=2026-11-30').get_json()
                self.assertTrue(r['success'] and r['passato'])
                self.assertEqual(r['giorno_fine'], '2026-11-30')
                for indirizzo in ('canale=1&periodo=anno&fine=2026-13-01', 'canale=1&periodo=3g'):
                    self.assertEqual(client.get('/api/emporia/storia?' + indirizzo).status_code, 400, indirizzo)
            pagina = client.get('/circuiti').get_data(as_text=True)
            for pezzo in ('data-p="tutto"', 'data-p="mese"', 'data-p="anno_solare"', 'id="g_sfoglia"', 'id="g_prima"', 'id="g_oggi"'):
                self.assertIn(pezzo, pagina)

    def test_avviso_su_whatsapp(self):
        inviate, log = [], []
        with mock.patch.multiple(sw, notifica=lambda m, *a, **k: inviate.append(m), log_msg=log.append,
                                 WHATSAPP_NUMERO='', WHATSAPP_APIKEY='', WHATSAPP_ATTESE_S=(0, 0, 0)), \
                mock.patch.object(sw.requests, 'get') as get:
            sw.avvisa_riscaldamento('uno')          # senza chiave: solo Telegram
            self.assertEqual((inviate, get.call_count), (['uno'], 0))
            self.assertNotIn('WhatsApp', sw.testo_pressione())
            with mock.patch.multiple(sw, WHATSAPP_NUMERO='+390000000', WHATSAPP_APIKEY='segreta'):
                self.assertIn('Telegram e WhatsApp', sw.testo_pressione())
                get.return_value = mock.Mock(status_code=200, text='<p>Message queued.</p>')
                self.assertTrue(sw._invia_whatsapp('*due* àè 0,61 bar'))
                self.assertEqual(get.call_args.kwargs['params'],
                                 {'phone': '+390000000', 'text': '*due* àè 0,61 bar', 'apikey': 'segreta'})
                # rete giu' e poi chiave rifiutata: si dice su Telegram, senza numero ne' chiave nel log
                get.reset_mock()
                get.side_effect = [sw.requests.ConnectionError('…?phone=+390000000&apikey=segreta'),
                                   mock.Mock(status_code=203, text='APIKey is invalid'),
                                   mock.Mock(status_code=200, text='ERROR: segreta')]
                self.assertFalse(sw._invia_whatsapp('tre'))
                self.assertEqual(get.call_count, 3)
                self.assertIn('non è partito su WhatsApp', inviate[-1])
        self.assertNotIn('segreta', ' '.join(log))
        self.assertNotIn('390000000', ' '.join(log))

    def test_avviso_pressione_del_riscaldamento(self):
        inviate, d = [], self.cartella.name
        t = time.time()
        def scrivi(ts, bar, stato='ok'):
            with open(os.path.join(d, 'riscaldamento.json'), 'w') as f:
                json.dump({'misura': ts, 'aggiornato': ts + 4,
                           'sensori': [{'chiave': 't17', 'valore': 22.4, 'stato': 'ok'},
                                       {'chiave': 'p17', 'valore': bar, 'stato': stato}]}, f)
        with mock.patch.multiple(sw, FILE_RISCALDAMENTO=os.path.join(d, 'riscaldamento.json'),
                                 FILE_PRESSIONE=os.path.join(d, 'pressione.json'),
                                 sorveglianza_pressione_instance=SorveglianzaPressione(),
                                 _pressione={'caricata': False}, notifica=lambda m, *a, **k: inviate.append(m)):
            sw.controlla_pressione(t)               # il file non c'e' ancora
            for m in range(15):
                scrivi(t + m * 60, 0.63)
                sw.controlla_pressione(t + m * 60 + 4)
                sw.controlla_pressione(t + m * 60 + 30)     # la stessa misura due volte
            self.assertEqual(len(inviate), 1)
            self.assertIn('bassa: 0,63 bar', inviate[0])
            self.assertIn('0,63 bar', sw.testo_pressione())
            self.assertIn('⚠️', sw.testo_pressione())
            # riavvio: lo stato e' nel file
            with mock.patch.multiple(sw, sorveglianza_pressione_instance=SorveglianzaPressione(),
                                     _pressione={'caricata': False}):
                for m in range(15, 40):
                    scrivi(t + m * 60, 0.63)
                    sw.controlla_pressione(t + m * 60 + 4)
            self.assertEqual(len(inviate), 1)
            scrivi(t, None, 'assente')
            self.assertEqual(sw.lettura_pressione(), (t, None))
            self.assertIn('non si legge', sw.testo_pressione())
        self.assertEqual(sw.applica_impostazione('SOGLIA_PRESSIONE', '0.85', 'TEST'), (True, None))
        self.assertEqual(sw.CONFIG['SOGLIA_PRESSIONE'], 0.85)
        self.assertFalse(sw.applica_impostazione('SOGLIA_PRESSIONE', '9', 'TEST')[0])

    def test_grafico_del_riscaldamento(self):
        cartella = os.path.join(self.cartella.name, 'riscaldamento_storia')
        os.makedirs(cartella)
        adesso = time.mktime((2026, 12, 2, 12, 0, 30, 0, 0, -1))
        ultimo = int(adesso // 60 * 60)                  # le 12:00, appena scritto
        righe = []
        for i in range(121):                             # dalle 10:00 alle 12:00, senza 11:21-11:29
            t = ultimo - 60 * i
            if not ultimo - 39 * 60 <= t <= ultimo - 31 * 60:
                righe.append(json.dumps({'t': t, 'v': {'t6': 70 + i / 100, 't4': 50.0, 'r1': 100 if i % 4 == 0 else 0}}))
        with open(os.path.join(cartella, '2026-12-02.jsonl'), 'w') as f:
            f.write('\n'.join(righe) + '\nnon json\n')
        ieri = int(time.mktime((2026, 12, 1, 12, 0, 0, 0, 0, -1)))
        with open(os.path.join(cartella, '2026-12-01.jsonl'), 'w') as f:  # dal DL2: ogni 5 minuti
            f.write('\n'.join(json.dumps({'t': ieri + 300 * i, 'v': {'t6': 60.0}}) for i in range(12)) + '\n')
        sonda = lambda k, g, tipo='temperatura', stato='ok': {'chiave': k, 'nome': 'Sonda ' + k, 'sigla': k.upper(), 'gruppo': g,
                                                              'tipo': tipo, 'unita': '°C', 'stato': stato}
        dati = {'sensori': [sonda('t6', 'cisterna'), sonda('t8', 'cisterna', stato='cortocircuito'), sonda('t4', 'cisterna'),
                            sonda('t7', 'cisterna', stato='assente'), sonda('r1', 'solare', 'rele')]}
        client = sw.app.test_client()
        with mock.patch.object(sw, 'DIR_RISCALDAMENTO_STORIA', cartella):
            d = sw.storia_riscaldamento('t6', '1h', dati, adesso)
            self.assertEqual((d['nome'], d['tipo'], d['passo'], d['inizio'], d['fine']),
                             ('Sonda t6', 'temperatura', 60, ultimo - 3540, ultimo))
            punti = d['serie'][0]['punti']
            self.assertEqual(punti[-1], [ultimo, 70.0])
            vuoti = [p for p in punti if p[1] is None]
            self.assertEqual(vuoti, [[ultimo - 40 * 60 + 1, None]])     # la linea si interrompe nel buco
            self.assertEqual(len(punti), 60 - 9 + 1)
            s = d['serie'][0]['statistiche']
            self.assertEqual((s['adesso'], s['minimo'], s['minimo_t'], s['massimo']), (70.0, 70.0, ultimo, 70.59))
            self.assertEqual(d['mancano_min'], 5)
            r = sw.storia_riscaldamento('r1', '1h', dati, adesso)['serie'][0]['statistiche']
            self.assertEqual(r['acceso'], round(sum(1 for i in range(60) if i % 4 == 0 and not 31 <= i <= 39) / 51, 3))
            # la cisterna: tutte le sonde che hanno dati, dall'alto in basso
            c = sw.storia_riscaldamento('cisterna', '6h', dati, adesso)
            self.assertEqual([x['chiave'] for x in c['serie']], ['t6', 't4'])
            self.assertEqual((c['tipo'], c['unita']), ('temperatura', '°C'))
            # oggi a medie di 5 minuti, 7 giorni a medie di mezz'ora dalla mezzanotte di 6 giorni fa
            o = sw.storia_riscaldamento('t6', 'oggi', dati, adesso)
            self.assertEqual((o['passo'], o['inizio']), (300, int(time.mktime((2026, 12, 2, 0, 0, 0, 0, 0, -1)))))
            self.assertEqual(o['serie'][0]['punti'][-1], [ultimo, 70.0])
            self.assertEqual(o['serie'][0]['punti'][-2], [ultimo - 300, round(sum(70 + i / 100 for i in range(1, 6)) / 5, 1)])
            sette = sw.storia_riscaldamento('t6', '7g', dati, adesso)
            self.assertEqual((sette['passo'], sette['inizio']), (1800, int(time.mktime((2026, 11, 26, 0, 0, 0, 0, 0, -1)))))
            self.assertEqual(sette['serie'][0]['punti'][:2], [[ieri, 60.0], [ieri + 1800, 60.0]])
            self.assertIn([ieri + 1801, None], sette['serie'][0]['punti'])      # da ieri alle 13 a oggi: buco
            # una sonda che riscaldamento.py non ha ancora descritto: si va per sigla
            self.assertEqual(sw.storia_riscaldamento('p17', '1h', {}, adesso)['tipo'], 'pressione')
            for indirizzo in ('sensore=../x&periodo=1h', 'sensore=t6&periodo=2h', 'sensore=x1&periodo=1h',
                              'sensore=t1234&periodo=1h', 'periodo=1h'):
                self.assertEqual(client.get('/api/riscaldamento/storia?' + indirizzo).status_code, 400, indirizzo)
            self.assertTrue(client.get('/api/riscaldamento/storia?sensore=cisterna&periodo=7g').get_json()['success'])
        with mock.patch.object(sw, 'FILE_RISCALDAMENTO', os.path.join(self.cartella.name, 'non_esiste.json')):
            r = client.get('/api/riscaldamento').get_json()
            self.assertEqual((r['success'], r['attivo']), (True, False))
        # /riscaldamento su Telegram
        dati = riscaldamento.componi(*[x for i, x in enumerate(riscaldamento.leggi_live(live_resol({
            '000_2_0': 66.7, '010_2_0': 71.5, '014_2_0': -888.8, '006_2_0': 51.7, '076_1_0': 100.0, '060_4_0': 822.0,
            '078_1_0': 0.0, '004_2_0': 25.1, '032_2_0': 23.7, '012_2_0': 999.9, '008_4_0': 20800.0}))) if i != 2], adesso=adesso)
        testo = sw.testo_riscaldamento(dati, adesso + 30)
        for pezzo in ('*Cisterna* 61,6 °C in media', 'pompa al 100 %, 822 l/h', '*Calore dal sole oggi* 20,8 kWh',
                      'mandata 25,1 °C, ritorno 23,7 °C · pompa spenta'):
            self.assertIn(pezzo, testo)
        self.assertRegex(testo, r'in cima T6 +71,5\n')
        self.assertRegex(testo, r'medio-bassa T8 +in corto\n')
        self.assertNotIn('bassa T7', testo)                 # ingresso non usato
        bil = {'ultimi_7': {'entrato': 20.0, 'uscito': 60.0},
               'stesso_giorno': [{'giorno': '2025-11-28', 'anni': 1, 'utile': 1800, 't_media': 50.0}]}
        piena = {'misura': adesso, 'aggiornato': adesso,
                 'sensori': [{'chiave': k, 'valore': 50.0, 'gruppo': 'cisterna', 'stato': 'ok', 'nome': 'Cisterna',
                              'sigla': k.upper()} for k in cisterna.SONDE if k != 't8']}
        testo = sw.testo_riscaldamento(piena, adesso + 30, bilancio=bil)
        self.assertRegex(testo, r'\*Nella cisterna\* [\d.]+ kWh utili')
        for pezzo in ('Senza sole basta per circa', 'usciti 60 (casa e dispersioni)', 'un anno fa 1.800 kWh'):
            self.assertIn(pezzo, testo)
        with open(os.path.join(self.cartella.name, 'bilancio.json'), 'w') as f:
            json.dump(dict(bil, mesi=[], volume_m3=60), f)
        with mock.patch.object(sw, 'FILE_BILANCIO_CISTERNA', os.path.join(self.cartella.name, 'bilancio.json')), \
                mock.patch.object(sw, 'FILE_RISCALDAMENTO', os.path.join(self.cartella.name, 'non_esiste.json')):
            r = client.get('/api/riscaldamento/bilancio').get_json()
            self.assertEqual((r['success'], r['attivo'], r['adesso'], r['ultimi_7']['uscito']), (True, True, None, 60.0))
        self.assertIn('Nessun dato', sw.testo_riscaldamento({}))
        self.assertIn('non risponde', sw.testo_riscaldamento({'errore': 'URLError: timed out', 'aggiornato': None}))
        pagina = client.get('/riscaldamento').get_data(as_text=True)
        for pezzo in ('id="schema"', 'id="dialogo"', 'data-sensore="cisterna"', 'riscaldamento.js', 'id="s_bilancio"'):
            self.assertIn(pezzo, pagina)

    def test_riscaldamento_periodi_lunghi_e_passato(self):
        cartella = os.path.join(self.cartella.name, 'riscaldamento_storia')
        os.makedirs(cartella)
        adesso = time.mktime((2026, 12, 2, 12, 0, 30, 0, 0, -1))
        mezzanotte = lambda j: int(riscaldamento.mezzanotte(adesso, j - 40))     # j = 0: il 23/10, 40: oggi
        # 41 giorni come dal DL2, dalle 10 alle 12 ogni 5 minuti; il 22/11 (j = 30) manca
        for j in range(41):
            if j == 30:
                continue
            with open(os.path.join(cartella, riscaldamento.giorno_di(mezzanotte(j)) + '.jsonl'), 'w') as f:
                for i in range(24):
                    v = {'t6': 50.0 + j + i // 12, 'r1': 100 if i % 2 else 0, 'calore': (i + 1) * j / 100}
                    f.write(json.dumps({'t': mezzanotte(j) + 36000 + 300 * i, 'v': v}) + '\n')
        with mock.patch.object(riscaldamento, 'log'):
            riscaldamento.aggiorna_riassunti(cartella, adesso)
        sonda = lambda k, g, tipo, unita: {'chiave': k, 'nome': 'Sonda ' + k, 'sigla': k.upper(), 'gruppo': g,
                                           'tipo': tipo, 'unita': unita, 'stato': 'ok', 'valore': 90.5}
        dati = {'sensori': [sonda('t6', 'cisterna', 'temperatura', '°C'), sonda('r1', 'solare', 'rele', '%')],
                'calore': {'oggi_kwh': 9.6}}
        client = sw.app.test_client()
        with mock.patch.object(sw, 'DIR_RISCALDAMENTO_STORIA', cartella):
            sw._riassunti.clear()
            # 30 giorni: le medie di ogni ora, dai riassunti
            d = sw.storia_riscaldamento('t6', '30g', dati, adesso)
            self.assertEqual((d['passo'], d['inizio'], d['fine']), (3600, mezzanotte(11), mezzanotte(41)))
            punti = d['serie'][0]['punti']
            self.assertEqual(punti[:3], [[mezzanotte(11) + 36000, 61.0], [mezzanotte(11) + 39600, 62.0],
                                         [mezzanotte(11) + 39601, None]])
            self.assertEqual(len(punti), 29 * 2 + 28)       # un buco fra un giorno e l'altro
            self.assertEqual((d['mancano_giorni'], d['primo_giorno'], d['passato'], d['copia_in_corso']),
                             (1, '2026-10-23', False, True))
            s = d['serie'][0]['statistiche']
            self.assertEqual((s['adesso'], s['media'], s['minimo'], s['minimo_t'], s['massimo'], s['massimo_t']),
                             (90.5, round(50.5 + 735 / 29, 1), 61.0, mezzanotte(11) + 36000, 91.0, mezzanotte(40) + 39600))
            # un anno: un punto al giorno, con minimo e massimo; dal primo giorno dello storico con tutto
            a = sw.storia_riscaldamento('t6', 'anno', dati, adesso)
            self.assertEqual((a['passo'], a['inizio'], a['mancano_giorni']),
                             (86400, int(riscaldamento.mezzanotte(adesso, -364)), 325))
            self.assertEqual(a['serie'][0]['punti'][:2], [[mezzanotte(0), 50.5], [mezzanotte(1), 51.5]])
            self.assertIn([mezzanotte(29) + 1, None], a['serie'][0]['punti'])
            self.assertEqual(a['serie'][0]['banda'][0], [mezzanotte(0), 50.0, 51.0])
            t = sw.storia_riscaldamento('t6', 'tutto', dati, adesso)
            self.assertEqual((t['inizio'], t['mancano_giorni'], len(t['serie'][0]['punti'])), (mezzanotte(0), 1, 41))
            # il calore: il totale di ogni giorno, a colonne, anche in 30 giorni
            c = sw.storia_riscaldamento('calore', '30g', dati, adesso)
            self.assertEqual((c['passo'], c['serie'][0]['punti'][0]), (86400, [mezzanotte(11), 2.64]))
            s = c['serie'][0]['statistiche']
            self.assertAlmostEqual(s['totale'], 0.24 * 735)
            self.assertEqual((s['massimo'], s['massimo_t'], s['minimo'], s['adesso']), (9.6, mezzanotte(40), 2.64, 9.6))
            # pompe e valvola: che parte di ogni giorno erano accese, e per quanto (oggi fino ad adesso; il 25/10 ha 25 ore)
            r = sw.storia_riscaldamento('r1', 'anno', dati, adesso)
            self.assertEqual(r['serie'][0]['punti'][0], [mezzanotte(0), 50.0])
            s = r['serie'][0]['statistiche']
            # 39 giorni (il 22/11 manca) piu' oggi fin qui: in Italia il 25/10 ha 25 ore
            accesi = mezzanotte(40) - mezzanotte(0) - (mezzanotte(31) - mezzanotte(30)) + adesso - mezzanotte(40)
            self.assertEqual((s['acceso'], s['acceso_s']), (0.5, round(0.5 * accesi)))
            # sfogliare il passato: un giorno, 7 giorni, un anno
            o = sw.storia_riscaldamento('t6', 'oggi', dati, adesso, fine_giorno='2026-11-20')
            self.assertEqual((o['passato'], o['giorno_fine'], o['inizio'], o['fine']), (True, '2026-11-20', mezzanotte(28), mezzanotte(29)))
            self.assertEqual(o['serie'][0]['punti'][0], [mezzanotte(28) + 36000, 78.0])
            sette = sw.storia_riscaldamento('t6', '7g', dati, adesso, fine_giorno='2026-11-20')
            self.assertEqual((sette['inizio'], sette['fine']), (mezzanotte(22), mezzanotte(29)))
            vecchio = sw.storia_riscaldamento('t6', 'anno', dati, adesso, fine_giorno='2026-11-20')
            self.assertEqual((vecchio['passato'], vecchio['serie'][0]['statistiche']['adesso']), (True, None))
            self.assertEqual(vecchio['serie'][0]['punti'][-1], [mezzanotte(28), 78.5])
            # da oggi in poi non e' passato; 1 ora non si sfoglia
            self.assertFalse(sw.storia_riscaldamento('t6', 'oggi', dati, adesso, fine_giorno='2026-12-05')['passato'])
            # il mese del calendario: medie di ogni ora, l'asse fino alla fine del mese; si sfoglia di mese in mese
            gennaio = int(time.mktime((2027, 1, 1, 0, 0, 0, 0, 0, -1)))
            m = sw.storia_riscaldamento('t6', 'mese', dati, adesso)
            self.assertEqual((m['passo'], m['inizio'], m['fine'], m['passato'], m['giorno_fine'], m['mancano_giorni']),
                             (3600, mezzanotte(39), gennaio, False, '2026-12-02', 0))
            self.assertEqual(m['serie'][0]['punti'][0], [mezzanotte(39) + 36000, 89.0])
            self.assertNotIn('banda', m['serie'][0])
            m = sw.storia_riscaldamento('t6', 'mese', dati, adesso, fine_giorno='2026-11-10')
            self.assertEqual((m['inizio'], m['fine'], m['passato'], m['giorno_fine'], m['mancano_giorni']),
                             (mezzanotte(9), mezzanotte(39), True, '2026-11-30', 1))
            self.assertFalse(sw.storia_riscaldamento('t6', 'mese', dati, adesso, fine_giorno='2026-12-01')['passato'])
            # l'anno solare: da gennaio, un punto al giorno con la fascia; si sfoglia di anno in anno
            y = sw.storia_riscaldamento('t6', 'anno_solare', dati, adesso)
            gennaio_2026 = int(time.mktime((2026, 1, 1, 0, 0, 0, 0, 0, -1)))
            self.assertEqual((y['passo'], y['inizio'], y['fine'], y['mancano_giorni']), (86400, gennaio_2026, gennaio, 296))   # copia in corso
            self.assertEqual(y['serie'][0]['banda'][0], [mezzanotte(0), 50.0, 51.0])
            # durante la copia dal DL2 i giorni prima dello storico mancano: arriveranno
            y = sw.storia_riscaldamento('t6', 'anno_solare', dati, adesso, fine_giorno='2025-03-01')
            self.assertEqual((y['passato'], y['giorno_fine'], y['mancano_giorni']), (True, '2025-12-31', 365))
            self.assertEqual([s['punti'] for s in y['serie']], [[]])
            self.assertFalse(sw.storia_riscaldamento('t6', '1h', dati, adesso, fine_giorno='2026-11-20')['passato'])
            # finita la copia dello storico vecchio, lo si sa
            with open(os.path.join(cartella, 'storico_vecchio.json'), 'w') as f:
                json.dump({'vuoti': [], 'primo_giorno': '2026-10-23'}, f)
            self.assertFalse(sw.storia_riscaldamento('t6', '30g', dati, adesso)['copia_in_corso'])
            # finita la copia, i giorni prima dello storico non mancano: non ci sono mai stati
            self.assertEqual(sw.storia_riscaldamento('t6', 'anno_solare', dati, adesso)['mancano_giorni'], 1)
            y = client.get('/api/riscaldamento/storia?sensore=t6&periodo=anno_solare&fine=2025-01-01').get_json()
            self.assertEqual((y['success'], y['passato'], y['mancano_giorni']), (True, True, 0))
            r = client.get('/api/riscaldamento/storia?sensore=t6&periodo=anno&fine=2026-11-20').get_json()
            self.assertTrue(r['success'])
            for fine in ('2026-1-5', 'domani', '2026-02-30', '../x'):
                self.assertEqual(client.get('/api/riscaldamento/storia?sensore=t6&periodo=oggi&fine=' + fine).status_code, 400, fine)
        pagina = client.get('/riscaldamento').get_data(as_text=True)
        for pezzo in ('data-p="30g"', 'data-p="anno"', 'data-p="mese"', 'data-p="anno_solare"', 'data-p="tutto"', 'id="g_sfoglia"', 'class="tubo freddo ramo-basso"'):
            self.assertIn(pezzo, pagina)


if __name__ == '__main__':
    unittest.main()
