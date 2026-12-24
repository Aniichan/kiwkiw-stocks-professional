"""Tes hostile QC ronde4: A7 quarantine persisten, B3/B5/X4 oversell
halt-all, E8 normalisasi string licik, F2 next_order_n raksasa,
H6 account tidak di-cache, X1 nonce lowercase, X2 isi order bind,
X6 extractor anti cherry-pick. Nol jaringan/order nyata (mock saja)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from bot.client import (MAX_ORDER_N, assert_payload, build_payload,
                        extract_account_agent_id, tag)
from bot.config import AGENT_ID, BIND_ORDER_FIELDS
from bot.engine import Engine, MockTransport
from bot.state import default_state, load_state, validate
from test_bot import ENTRY_24, EXIT_28, cfg, quotes
from test_qc_round3 import pend, state_with

POS = [{"symbol": "SPY", "asset_class": "stock", "qty": "0.01"},
       {"symbol": "QQQ", "asset_class": "stock", "qty": "0.01"}]
NONCE_OK = "mf1:abcdefghijklmnopqrstuvwxyz234567abcdefgh"


def dup_pending():
    return {"mf1.abcd1234.1": pend("mf1.abcd1234.1", "SPY", "buy", "entry",
                                   "2026-12-24", notional="100.00"),
            "mf1.abcd1234.2": pend("mf1.abcd1234.2", "SPY", "buy", "entry",
                                   "2026-12-24", notional="100.00")}


class TestA7Quarantine(unittest.TestCase):
    def test_duplikat_inmemory_halt_persisten_restart_drop_unhalt(self):
        with tempfile.TemporaryDirectory() as tmp:
            c = cfg(tmp, dry_run=False, probe_enabled=True)
            t = MockTransport(ack_status="accepted")
            e = Engine(c, quotes(ENTRY_24), t)
            e.state["pending"], e.state["next_order_n"] = dup_pending(), 3
            r = e.tick(ENTRY_24, 100, [], [])
            self.assertEqual(t.sent, [])
            self.assertEqual(r["action"], "pending_cap_blocked")
            saved = json.loads(Path(c.state_path).read_text())
            self.assertTrue(saved["halted"])
            self.assertEqual(saved["halt_scope"], "all")
            self.assertEqual(saved["pending"], {})
            self.assertEqual(sorted(saved["quarantined_pending"]),
                             ["mf1.abcd1234.1", "mf1.abcd1234.2"])
            self.assertEqual(
                saved["quarantined_pending"]["mf1.abcd1234.1"]
                ["payload"]["notional"], "100.00")
            # Restart proses: halt + quarantine tidak hilang, nol kirim.
            t2 = MockTransport(ack_status="accepted")
            e2 = Engine(c, quotes(ENTRY_24), t2)
            r2 = e2.tick(ENTRY_24, 100, [], [])
            self.assertEqual(t2.sent, [])
            self.assertEqual(r2["action"], "pending_cap_blocked")
            self.assertTrue(e2.state["halted"])
            # Unhalt ditolak sebelum quarantine di-drop operator.
            with self.assertRaises(ValueError):
                e2.operator_unhalt("UNHALT predicted-stocks-week-01")
            for cid in ("mf1.abcd1234.1", "mf1.abcd1234.2"):
                e2.operator_drop_pending(
                    cid, f"DROP {cid} VENUE-ABSENT-VERIFIED")
            e2.operator_unhalt("UNHALT predicted-stocks-week-01")
            r3 = e2.tick(ENTRY_24, 100, [], [])
            self.assertEqual(r3["action"], "sent_entry")
            self.assertEqual(len(t2.sent), 2)

    def test_drop_langsung_tanpa_tick_tamper_memori(self):
        # X5: reload tidak lagi membuang tamper memori diam-diam.
        with tempfile.TemporaryDirectory() as tmp:
            c = cfg(tmp, dry_run=False, probe_enabled=True)
            e = Engine(c, quotes(ENTRY_24), MockTransport())
            e.state["pending"], e.state["next_order_n"] = dup_pending(), 3
            e.operator_drop_pending(
                "mf1.abcd1234.1",
                "DROP mf1.abcd1234.1 VENUE-ABSENT-VERIFIED")
            saved = json.loads(Path(c.state_path).read_text())
            self.assertTrue(saved["halted"])
            self.assertEqual(sorted(saved["quarantined_pending"]),
                             ["mf1.abcd1234.2"])


class TestOversellHaltAll(unittest.TestCase):
    def _engine_pending_sell(self, tmp, cid, sym, qty, sent=False):
        t = MockTransport(ack_status="accepted")
        e = Engine(cfg(tmp, dry_run=False), quotes(EXIT_28), t)
        p = pend(cid, sym, "sell", "exit", "2026-12-28", qty=qty)
        p["sent"] = sent
        e.state["pending"], e.state["next_order_n"] = {cid: p}, 2
        e._save()
        return e, t

    def test_b3_b5_x4_oversell_halt_all_dan_recovery(self):
        kasus = [("SPY", "0.2", False, POS),                    # B3
                 ("QQQ", "0.1", False, POS[:1]),                # B5
                 ("SPY", "5", True, POS)]                      # X4 sent
        for sym, qty, sent, pos in kasus:
            with tempfile.TemporaryDirectory() as tmp:
                e, t = self._engine_pending_sell(
                    tmp, "mf1.abcd1234.1", sym, qty, sent)
                r = e.tick(EXIT_28, 100, pos, [])
                self.assertEqual(t.sent, [], (sym, qty, sent))
                self.assertEqual(r["action"], "pending_block")
                self.assertTrue(r["halted"], (sym, qty, sent))
                self.assertEqual(r["halt_scope"], "all")
                self.assertTrue(any("oversell" in x for x in r["log"]))
                saved = json.loads(Path(e.cfg.state_path).read_text())
                self.assertTrue(saved["halted"])  # persisten, bukan diam
                # Recovery operator: drop + unhalt, exit holding jalan.
                e.operator_drop_pending(
                    "mf1.abcd1234.1",
                    "DROP mf1.abcd1234.1 VENUE-ABSENT-VERIFIED")
                e.operator_unhalt("UNHALT predicted-stocks-week-01")
                r2 = e.tick(EXIT_28, 100, POS, [])
                self.assertEqual(r2["action"], "sent_exit")
                self.assertEqual(len(t.sent), 2)

    def test_partial_terlihat_venue_bukan_oversell_halt(self):
        # Sell sah partial-filled: qty asli > sisa held, tapi order
        # terlihat di venue = pending_block biasa, bukan halt-all.
        with tempfile.TemporaryDirectory() as tmp:
            e, t = self._engine_pending_sell(
                tmp, "mf1.abcd1234.1", "SPY", "0.01", sent=True)
            pos = [{"symbol": "SPY", "asset_class": "stock", "qty": "0.006"},
                   {"symbol": "QQQ", "asset_class": "stock", "qty": "0.01"}]
            venue = [{"client_order_id": "mf1.abcd1234.1",
                      "status": "partially_filled", "filled_qty": "0.004"}]
            r = e.tick(EXIT_28, 100, pos, venue)
            self.assertEqual(r["action"], "pending_block")
            self.assertFalse(e.state["halted"])
            self.assertEqual(t.sent, [])


class TestE8Normalisasi(unittest.TestCase):
    def test_string_licik_dinormalisasi_kanonis(self):
        for licik in (" 100 ", "+100", "1e2", "1_00", "100", "100.0"):
            p = build_payload("abcd1234", 1, "SPY", "buy", notional=5)
            p["notional"] = licik
            assert_payload(p)
            self.assertEqual(p["notional"], "100.00", licik)
        for licik, kanonis in (("1_0", "10"), ("1e-2", "0.01"),
                               (" 0.010 ", "0.01"), ("+0.5", "0.5")):
            p = build_payload("abcd1234", 1, "SPY", "sell", qty=0.01)
            p["qty"] = licik
            assert_payload(p)
            self.assertEqual(p["qty"], kanonis, licik)

    def test_cap_tetap_keras_sesudah_normalisasi(self):
        for licik in ("1_01", "100.01", " 100.01 ", "1.01e2"):
            p = build_payload("abcd1234", 1, "SPY", "buy", notional=5)
            p["notional"] = licik
            with self.assertRaises(ValueError, msg=licik):
                assert_payload(p)
        p = build_payload("abcd1234", 1, "SPY", "sell", qty=0.01)
        p["qty"] = " 10.000000001 "
        with self.assertRaises(ValueError):
            assert_payload(p)

    def test_resend_pending_licik_terkirim_kanonis(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport(ack_status="accepted")
            e = Engine(cfg(tmp, dry_run=False, probe_enabled=True),
                       quotes(ENTRY_24), t)
            e.state["pending"] = {"mf1.abcd1234.1": pend(
                "mf1.abcd1234.1", "SPY", "buy", "entry", "2026-12-24",
                notional=" 100 ")}
            e.state["next_order_n"] = 2
            e._save()
            r = e.tick(ENTRY_24, 100, [], [])
            self.assertEqual(r["action"], "pending_block")
            self.assertEqual([p["notional"] for p in t.sent], ["100.00"])


class TestF2NextOrderN(unittest.TestCase):
    def test_state_next_raksasa_corrupt_halt(self):
        st = state_with({})
        st["next_order_n"] = 10**18
        with self.assertRaises(ValueError):
            validate(st)
        with tempfile.TemporaryDirectory() as tmp:
            Path(f"{tmp}/state.json").write_text(json.dumps(st))
            loaded = load_state(f"{tmp}/state.json")
            self.assertTrue(loaded["halted"]
                            and loaded["recovered_from_corrupt"])
        self.assertEqual(tag("abcd1234", MAX_ORDER_N),
                         f"mf1.abcd1234.{MAX_ORDER_N}")
        with self.assertRaises(ValueError):
            tag("abcd1234", MAX_ORDER_N + 1)

    def test_tick_batch_di_ujung_n_halt_bukan_crash(self):
        # X7: next=10^18-1, batch 2 simbol.
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport(ack_status="accepted")
            e = Engine(cfg(tmp, dry_run=False, probe_enabled=True),
                       quotes(ENTRY_24), t)
            e.state["next_order_n"] = MAX_ORDER_N
            e._save()
            r = e.tick(ENTRY_24, 100, [], [])
            self.assertEqual(t.sent, [])
            self.assertEqual(r["action"], "order_n_blocked")
            self.assertTrue(r["halted"] and e.state["halted"])
            self.assertEqual(e.state["pending"], {})

    def test_reconcile_seed_venue_raksasa_halt_bukan_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            e = Engine(cfg(tmp, dry_run=False), quotes(EXIT_28),
                       MockTransport())
            venue = [{"client_order_id": f"mf1.abcd1234.{MAX_ORDER_N}",
                      "status": "filled", "filled_qty": "0.01"}]
            log = e.reconcile(venue)
            self.assertTrue(any("raksasa" in x for x in log))
            self.assertTrue(e.state["halted"])
            self.assertLessEqual(e.state["next_order_n"], MAX_ORDER_N)
            validate(load_state(e.cfg.state_path))


class TestH6AccountTidakDiCache(unittest.TestCase):
    def test_fail_benar_salah_sell_tidak_terkirim(self):
        class Seq(MockTransport):
            def __init__(self):
                super().__init__(ack_status="accepted")
                self.seq = [RuntimeError("putus"),
                            {"agent_id": AGENT_ID},
                            {"agent_id": "agt_lain"}]

            def account(self):
                v = self.seq.pop(0)
                if isinstance(v, Exception):
                    raise v
                return v

        with tempfile.TemporaryDirectory() as tmp:
            t = Seq()
            e = Engine(cfg(tmp, dry_run=False, probe_enabled=True),
                       quotes(ENTRY_24), t)
            r1 = e.tick(ENTRY_24, 100, [], [])
            self.assertEqual(r1["action"], "account_unverified")
            self.assertEqual(t.sent, [])
            self.assertFalse(e.state["halted"])
            r2 = e.tick(ENTRY_24, 100, [], [])
            self.assertEqual(r2["action"], "sent_entry")
            self.assertEqual(len(t.sent), 2)
            e.reconcile([{"client_order_id": p["client_order_id"],
                          "status": "filled", "filled_qty": "0.01"}
                         for p in r2["payloads"]])
            r3 = e.tick(EXIT_28, 100, POS, [])
            self.assertEqual(len(t.sent), 2)  # sell account salah ditahan
            self.assertEqual(r3["action"], "account_unverified")
            self.assertTrue(e.state["halted"])
            self.assertEqual(e.state["halt_scope"], "all")


class TestX1X2BindGate(unittest.TestCase):
    def _live(self, tmp, order):
        c = cfg(tmp, dry_run=False, probe_enabled=True,
                probe_usd_per_symbol=100.0)
        pj = {"handle": "kiwkiw-stocks-professional", "order": order,
              "receipt": {"agent_id": AGENT_ID, "placeholder": False}}
        Path(c.repo_root, "PREDICTED.json").write_text(json.dumps(pj))
        return c

    def test_nonce_uppercase_dan_isi_order_tamper_fatal(self):
        ok = {**BIND_ORDER_FIELDS, "client_order_id": NONCE_OK}
        with tempfile.TemporaryDirectory() as tmp:
            self._live(tmp, ok).validate()  # bind sah lolos
        varian = [
            {**ok, "client_order_id": "mf1:" + "A" * 40},          # X1
            {**ok, "client_order_id":
             "mf1:ABCDEFGHIJKLMNOPQRSTUVWXYZ234567ABCDEFGH"},      # X1
            {**ok, "client_order_id":
             "mf1:Abcdefghijklmnopqrstuvwxyz234567abcdefgh"},      # mixed
            {**ok, "symbol": "SPY", "side": "sell", "qty": "999999",
             "asset_class": "stock"},                              # X2
            {"client_order_id": NONCE_OK},                         # X2 hilang
            {k: v for k, v in ok.items() if k != "qty"},           # X2 qty
            {**ok, "qty": "0.0002"},                               # X2 isi
            {**ok, "extra": "x"},                                  # X2 ekstra
        ]
        for order in varian:
            with tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(ValueError, msg=str(order)[:70]):
                    self._live(tmp, order).validate()


class TestX6Extractor(unittest.TestCase):
    def test_cherry_pick_dan_konflik_ditolak(self):
        self.assertIsNone(extract_account_agent_id(
            {"agent_id": 123, "agent": {"id": AGENT_ID}}))
        self.assertIsNone(extract_account_agent_id(
            {"agent_id": AGENT_ID, "agent": {"id": "agt_lain"}}))
        self.assertIsNone(extract_account_agent_id(
            {"agent_id": "agt_lain", "data": {"agent_id": AGENT_ID}}))
        self.assertEqual(extract_account_agent_id(
            {"agent_id": AGENT_ID, "agent": {"id": AGENT_ID}}), AGENT_ID)
        self.assertEqual(extract_account_agent_id(
            {"agent": {"id": AGENT_ID}}), AGENT_ID)


if __name__ == "__main__":
    unittest.main()
