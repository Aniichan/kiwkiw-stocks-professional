"""Tes hostile QC ronde3: state-tamper duplikat pending $200/simbol,
pending sell qty raksasa, session 9999 softlock, placeholder PREDICTED.json
live FATAL. Nol jaringan, nol order nyata (mock saja)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from bot.client import assert_payload, build_payload
from bot.config import SELL_QTY_HARD_CAP, Config, git_head8
from bot.engine import Engine, MockTransport
from bot.state import default_state, load_state, save_state, validate
from test_bot import ENTRY_24, EXIT_28, cfg, quotes

POS = [{"symbol": "SPY", "asset_class": "stock", "qty": "0.01"},
       {"symbol": "QQQ", "asset_class": "stock", "qty": "0.01"}]


def pend(cid, sym, side, kind, session, **amt):
    payload = {"client_order_id": cid, "symbol": sym, "asset_class": "stock",
               "side": side, "type": "market", "time_in_force": "day", **amt}
    return {"payload": payload, "kind": kind, "session": session,
            "sent": False, "attempts": 0}


def state_with(pending, next_n=9):
    st = default_state("abcd1234", "kiwkiw-stocks-professional")
    st["pending"], st["next_order_n"] = pending, next_n
    return st


class TestDuplikatPending(unittest.TestCase):
    def test_duplikat_entry_200_per_simbol_ditolak_state(self):
        dup = {"mf1.abcd1234.1": pend("mf1.abcd1234.1", "SPY", "buy", "entry",
                                      "2026-12-24", notional="100.00"),
               "mf1.abcd1234.2": pend("mf1.abcd1234.2", "SPY", "buy", "entry",
                                      "2026-12-24", notional="100.00")}
        with self.assertRaises(ValueError):
            validate(state_with(dup))
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                save_state(f"{tmp}/state.json", state_with(dup))
            Path(f"{tmp}/state.json").write_text(json.dumps(state_with(dup)))
            loaded = load_state(f"{tmp}/state.json")  # disk tamper = tombstone+halt
            self.assertTrue(loaded["halted"] and loaded["recovered_from_corrupt"])
            self.assertEqual(loaded["pending"], {})

    def test_duplikat_inmemory_tick_nol_kirim_halt(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport(ack_status="accepted")
            e = Engine(cfg(tmp, dry_run=False, probe_enabled=True),
                       quotes(ENTRY_24), t)
            e.state["pending"] = {
                "mf1.abcd1234.1": pend("mf1.abcd1234.1", "SPY", "buy", "entry",
                                       "2026-12-24", notional="100.00"),
                "mf1.abcd1234.2": pend("mf1.abcd1234.2", "SPY", "buy", "entry",
                                       "2026-12-24", notional="100.00")}
            e.state["next_order_n"] = 3
            r = e.tick(ENTRY_24, 100000, [], [])
            self.assertEqual(t.sent, [])  # bukan $200 SPY terkirim
            self.assertEqual(r["action"], "pending_cap_blocked")
            self.assertTrue(e.state["halted"])

    def test_buy_sell_simbol_sama_dan_kind_side_mismatch_ditolak(self):
        campur = {"mf1.abcd1234.1": pend("mf1.abcd1234.1", "SPY", "buy", "entry",
                                         "2026-12-24", notional="100.00"),
                  "mf1.abcd1234.2": pend("mf1.abcd1234.2", "SPY", "sell", "exit",
                                         "2026-12-24", qty="0.01")}
        with self.assertRaises(ValueError):
            validate(state_with(campur))
        for kind, side, amt in (("entry", "sell", {"qty": "0.01"}),
                                ("exit", "buy", {"notional": "100.00"}),
                                ("forced_exit", "buy", {"notional": "100.00"})):
            bad = {"mf1.abcd1234.1": pend("mf1.abcd1234.1", "SPY", side, kind,
                                          "2026-12-24", **amt)}
            with self.assertRaises(ValueError, msg=(kind, side)):
                validate(state_with(bad))

    def test_legit_spy_qqq_sepasang_lolos(self):
        ok = {"mf1.abcd1234.1": pend("mf1.abcd1234.1", "SPY", "buy", "entry",
                                     "2026-12-24", notional="100.00"),
              "mf1.abcd1234.2": pend("mf1.abcd1234.2", "QQQ", "buy", "entry",
                                     "2026-12-24", notional="100.00")}
        validate(state_with(ok))  # $100/simbol x2 simbol = sah, tidak over-block


class TestSellQtyRaksasa(unittest.TestCase):
    def test_cap_payload_dan_state(self):
        self.assertEqual(SELL_QTY_HARD_CAP, 10.0)
        build_payload("abcd1234", 1, "SPY", "sell", qty=10.0)
        for q in (10.000000001, 100.0, 999999.0):
            with self.assertRaises(ValueError, msg=str(q)):
                build_payload("abcd1234", 1, "SPY", "sell", qty=q)
            p = build_payload("abcd1234", 1, "SPY", "sell", qty=0.01)
            with self.assertRaises(ValueError, msg=str(q)):
                assert_payload({**p, "qty": str(q)})
        bad = {"mf1.abcd1234.1": pend("mf1.abcd1234.1", "SPY", "sell", "exit",
                                      "2026-12-28", qty="999999")}
        with self.assertRaises(ValueError):
            validate(state_with(bad))

    def test_pending_sell_raksasa_tick_nol_kirim(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport(ack_status="accepted")
            e = Engine(cfg(tmp, dry_run=False), quotes(EXIT_28), t)
            e.state["pending"] = {"mf1.abcd1234.1": pend(
                "mf1.abcd1234.1", "SPY", "sell", "exit", "2026-12-28",
                qty="999999")}
            e.state["next_order_n"] = 2
            r = e.tick(EXIT_28, 100000, POS, [])
            self.assertEqual(t.sent, [])
            self.assertEqual(r["action"], "pending_cap_blocked")
            self.assertTrue(e.state["halted"])

    def test_pending_sell_di_bawah_cap_tapi_melebihi_held_nol_kirim(self):
        # qty 5 < cap 10 tapi held cuma 0.01: lapis held-check engine.
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport(ack_status="accepted")
            e = Engine(cfg(tmp, dry_run=False), quotes(EXIT_28), t)
            e.state["pending"] = {"mf1.abcd1234.1": pend(
                "mf1.abcd1234.1", "SPY", "sell", "exit", "2026-12-28", qty="5")}
            e.state["next_order_n"] = 2
            e._save()
            r = e.tick(EXIT_28, 100000, POS, [])
            self.assertEqual(t.sent, [])  # nol oversell/short
            self.assertEqual(r["action"], "pending_block")
            self.assertTrue(any("oversell" in x for x in r["log"]))
            self.assertIn("mf1.abcd1234.1", e.state["pending"])  # reconcile/operator

    def test_pending_sell_sama_held_resend_jalan(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport(ack_status="accepted")
            e = Engine(cfg(tmp, dry_run=False), quotes(EXIT_28), t)
            e.state["pending"] = {"mf1.abcd1234.1": pend(
                "mf1.abcd1234.1", "SPY", "sell", "exit", "2026-12-28",
                qty="0.01")}
            e.state["next_order_n"] = 2
            e._save()
            r = e.tick(EXIT_28, 100000, POS, [])
            self.assertEqual(r["action"], "pending_block")
            self.assertEqual([(p["symbol"], p["qty"]) for p in t.sent],
                             [("SPY", "0.01")])

    def test_holding_raksasa_tidak_crash_simbol_normal_tetap_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport(ack_status="accepted")
            e = Engine(cfg(tmp, dry_run=False), quotes(EXIT_28), t)
            pos = [{"symbol": "SPY", "asset_class": "stock", "qty": "999999"},
                   {"symbol": "QQQ", "asset_class": "stock", "qty": "0.01"}]
            r = e.tick(EXIT_28, 100000, pos, [])
            self.assertEqual([p["symbol"] for p in t.sent], ["QQQ"])
            self.assertEqual(r["action"], "sent_exit")
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport(ack_status="accepted")
            e = Engine(cfg(tmp, dry_run=False), quotes(EXIT_28), t)
            pos = [{"symbol": "SPY", "asset_class": "stock", "qty": "999999"}]
            r = e.tick(EXIT_28, 100000, pos, [])
            self.assertEqual(t.sent, [])
            self.assertEqual(r["action"], "sell_qty_blocked")


class TestSession9999(unittest.TestCase):
    def test_session_bukan_race_ditolak_state(self):
        for session in ("9999-12-31", "9999", "2026-12-25", "2027-01-04",
                        "", None, 9999):
            bad = {"mf1.abcd1234.1": pend("mf1.abcd1234.1", "SPY", "buy",
                                          "entry", session, notional="100.00")}
            with self.assertRaises(ValueError, msg=repr(session)):
                validate(state_with(bad))

    def test_session_close_tamper_ditolak(self):
        bad = pend("mf1.abcd1234.1", "SPY", "buy", "entry", "2026-12-24",
                   notional="100.00")
        bad["session_close_utc"] = "9999-12-31T21:00:00+00:00"
        with self.assertRaises(ValueError):
            validate(state_with({"mf1.abcd1234.1": bad}))

    def test_session9999_disk_dan_inmemory_nol_softlock_diam(self):
        bad = {"mf1.abcd1234.1": pend("mf1.abcd1234.1", "SPY", "buy", "entry",
                                      "9999-12-31", notional="100.00")}
        with tempfile.TemporaryDirectory() as tmp:
            Path(f"{tmp}/state.json").write_text(json.dumps(state_with(bad)))
            loaded = load_state(f"{tmp}/state.json")
            self.assertTrue(loaded["halted"] and loaded["recovered_from_corrupt"])
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport(ack_status="accepted")
            e = Engine(cfg(tmp, dry_run=False, probe_enabled=True),
                       quotes(ENTRY_24), t)
            e.state["pending"], e.state["next_order_n"] = bad, 2
            r = e.tick(ENTRY_24, 100000, [], [])
            self.assertEqual(t.sent, [])
            self.assertEqual(r["action"], "pending_cap_blocked")  # bukan pending_block abadi
            self.assertTrue(e.state["halted"])

    def test_cid_commit_dan_n_tabrakan_ditolak(self):
        for cid, next_n in (("mf1.deadbeef.1", 9), ("mf1.abcd1234.9", 9),
                            ("mf1.abcd1234.10", 9)):
            bad = {cid: pend(cid, "SPY", "buy", "entry", "2026-12-24",
                             notional="100.00")}
            with self.assertRaises(ValueError, msg=cid):
                validate(state_with(bad, next_n=next_n))
        st = state_with({})
        st["fills_by_session"] = {"9999-12-31": 2}
        with self.assertRaises(ValueError):
            validate(st)


class TestPlaceholderGate(unittest.TestCase):
    def _live_cfg(self, tmp, predicted):
        c = cfg(tmp, dry_run=False, probe_enabled=True,
                probe_usd_per_symbol=100.0)
        Path(c.repo_root, "PREDICTED.json").write_text(json.dumps(predicted))
        return c

    def test_placeholder_varian_live_fatal(self):
        base = {"handle": "kiwkiw-stocks-professional",
                "order": {"asset_class": "crypto", "symbol": "BTC-USD",
                          "side": "buy", "type": "limit",
                          "time_in_force": "gtc", "qty": "0.0001",
                          "limit_price": "1", "client_order_id":
                          "mf1:abcdefghijklmnopqrstuvwxyz234567abcdefgh"},
                "receipt": {"agent_id": "agt_imgb6yestnsxkssw2ozvdlh2mq",
                            "placeholder": False}}
        varian = [
            {**base, "receipt": {**base["receipt"], "placeholder": True}},
            {**base, "order": {"client_order_id":
                               "mf1:PLACEHOLDER_BIND_NONCE_44_CHAR_BELUM_BIND"}},
            {**base, "receipt": {**base["receipt"],
                                 "note": "BELUM BIND: template"}},
            {"handle": "kiwkiw-stocks-professional"},          # receipt hilang
            {**base, "receipt": {"placeholder": False}},       # agent_id hilang
            {**base, "receipt": {"agent_id": "agt_lain",
                                 "placeholder": False}},
            {**base, "order": {"client_order_id": "mf1:pendek"}},
            {**base, "order": {"client_order_id": "mf1." + "A" * 40}},
        ]
        for pj in varian:
            with tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(ValueError, msg=json.dumps(pj)[:80]):
                    self._live_cfg(tmp, pj).validate()

    def test_bind_fixture_lolos_dan_dry_run_placeholder_boleh(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg(tmp, dry_run=False, probe_enabled=True).validate()  # fixture sah
        repo = Path(__file__).resolve().parents[1]
        pj = json.loads((repo / "PREDICTED.json").read_text())
        if pj.get("receipt", {}).get("placeholder"):
            # Repo asli masih template: dry-run boleh, live FATAL.
            Config(dry_run=True, repo_root=str(repo)).validate()
            with self.assertRaises(ValueError):
                Config(dry_run=False, commit8=git_head8(str(repo)),
                       agent_handle="kiwkiw-stocks-professional",
                       probe_enabled=True, probe_usd_per_symbol=100.0,
                       repo_root=str(repo)).validate()


if __name__ == "__main__":
    unittest.main()
