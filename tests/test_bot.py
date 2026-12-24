import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot import calendar_nyse as cal
from bot.client import build_payload, parse_order, classify_reject
from bot.config import Config
from bot.engine import Engine, MockTransport
from bot.feed import MockFeed, Quote
from bot.state import load_state, save_state, default_state
from bot.strategy import plan_entry, pace_remaining, target_frac

UTC = timezone.utc
ENTRY_24 = datetime(2026, 12, 24, 17, 57, tzinfo=UTC)   # 12:57 ET early-close entry
EXIT_28 = datetime(2026, 12, 28, 14, 37, tzinfo=UTC)    # 09:37 ET
CLOSED = datetime(2026, 12, 25, 15, 0, tzinfo=UTC)      # Natal


def quotes(now, age_s=1, spread=0.02):
    return MockFeed({s: Quote(s, 700 - spread / 2, 700 + spread / 2, 1000, 1000,
                              now - timedelta(seconds=age_s)) for s in ("SPY", "QQQ")})


def cfg(tmp, **kw):
    # Repo palsu: HEAD=abcd1234... + PREDICTED.json bind-fixture (nonce dummy
    # 40char base32 + receipt non-placeholder) supaya gerbang placeholder
    # live lolos; bind asli repo tetap placeholder = live FATAL.
    repo = Path(tmp) / "repo"
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    (repo / ".git" / "HEAD").write_text("abcd1234" + "0" * 32 + "\n")
    (repo / "PREDICTED.json").write_text(
        '{"handle":"kiwkiw-stocks-professional","order":{"asset_class":"crypto","client_order_id":"mf1:abcdefghijklmnopqrstuvwxyz234567abcdefgh","limit_price":"1","qty":"0.0001","side":"buy","symbol":"BTC-USD","time_in_force":"gtc","type":"limit"},"receipt":{"agent_id":"agt_imgb6yestnsxkssw2ozvdlh2mq","placeholder":false}}')
    base = dict(state_path=f"{tmp}/state.json", lock_path=f"{tmp}/bot.lock",
                kill_path=f"{tmp}/KILL", commit8="abcd1234",
                agent_handle="kiwkiw-stocks-professional", repo_root=str(repo),
                initial_equity=100.0)
    return Config(**{**base, **kw})


class TestCalendar(unittest.TestCase):
    def test_sessions(self):
        self.assertEqual([s.date for s in cal.SESSIONS],
                         ["2026-12-23", "2026-12-24", "2026-12-28", "2026-12-29", "2026-12-30"])
        self.assertTrue(cal.SESSIONS[1].early_close)
        self.assertEqual(cal.phase(ENTRY_24), "entry")
        self.assertEqual(cal.phase(EXIT_28), "exit")
        self.assertEqual(cal.phase(CLOSED), "closed")
        self.assertEqual(len(cal.OVERNIGHTS), 3)  # sisa 24->28, 28->29, 29->30


class TestStrategy(unittest.TestCase):
    def test_vol_cap(self):
        self.assertEqual(target_frac(0.10, 0.10, 0.50), 0.50)   # cap f<=0.50
        self.assertEqual(target_frac(0.10, 0.40, 0.50), 0.25)
        self.assertEqual(target_frac(0.10, None, 0.50), 0.0)

    def test_fee_gate_and_probe_default_off(self):
        c = Config(realized_vol_ann=0.20)  # rem belum terukur, probe off
        self.assertEqual(plan_entry(100, c)[0], {})
        c.probe_enabled = True
        self.assertEqual(plan_entry(100, c)[0], {"SPY": 5.0, "QQQ": 5.0})
        c.measured_rem_bps = 1.0
        # Probe-only keras: rem rendah TIDAK membuka sizing full lagi.
        self.assertEqual(plan_entry(100, c)[0], {"SPY": 5.0, "QQQ": 5.0})
        c.measured_rem_bps = 3.5
        self.assertEqual(plan_entry(100, c)[0], {})  # rem >=3bp sinyal mati

    def test_pace(self):
        p = pace_remaining(0, 3)
        self.assertEqual(p["pace_target"], 12)  # 3 overnight x2x2
        self.assertTrue(p["gate_reachable"])


class TestClientState(unittest.TestCase):
    def test_payload_stock_day_tag(self):
        p = build_payload("abcd1234", 1, "SPY", "buy", notional=25)
        self.assertEqual((p["asset_class"], p["time_in_force"], p["client_order_id"]),
                         ("stock", "day", "mf1.abcd1234.1"))
        with self.assertRaises(ValueError):
            build_payload("abcd1234", 1, "BTC-USD", "buy", notional=25)

    def test_partial_bukan_filled(self):
        v = parse_order({"client_order_id": "mf1.abcd1234.1", "status": "partially_filled",
                         "filled_qty": "0.01"})
        self.assertEqual((v.status, v.filled_qty), ("partial", 0.01))
        self.assertEqual(classify_reject({"code": "session_closed"}), "session_closed")

    def test_state_corrupt_tombstone(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/state.json"
            Path(path).write_text("{rusak")
            st = load_state(path)
            self.assertTrue(st["recovered_from_corrupt"] and st["halted"])
            self.assertTrue(Path(path + ".corrupt").exists())
            save_state(path, default_state())
            self.assertEqual(load_state(path)["version"], 2)


class TestEngine(unittest.TestCase):
    def test_market_closed_nol_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            e = Engine(cfg(tmp, dry_run=False, probe_enabled=True),
                       quotes(CLOSED), MockTransport())
            r = e.tick(CLOSED, 100, [], [])
            self.assertEqual(r["action"], "market_closed")

    def test_dry_run_default_plan_saja(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport()
            e = Engine(cfg(tmp, probe_enabled=True), quotes(ENTRY_24), t)
            r = e.tick(ENTRY_24, 100, [], [])
            self.assertEqual(r["action"], "dry_run_plan")
            self.assertEqual(t.sent, [])
            self.assertEqual(len(r["payloads"]), 2)

    def test_stale_quote_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            e = Engine(cfg(tmp, probe_enabled=True), quotes(ENTRY_24, age_s=60), MockTransport())
            self.assertEqual(e.tick(ENTRY_24, 100, [], [])["action"], "quote_gate")

    def test_posisi_asing_entry_block_exit_tetap(self):
        # QC ronde2 H3: asing memblokir entry saja, bukan sell SPY/QQQ.
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport()
            e = Engine(cfg(tmp, probe_enabled=True), quotes(ENTRY_24), t)
            r = e.tick(ENTRY_24, 100, [{"symbol": "BTC-USD", "asset_class": "crypto", "qty": "0.1"}], [])
            self.assertEqual(r["action"], "foreign_entry_blocked")
            self.assertTrue(e.state["halted"])
            self.assertEqual(e.state["halt_scope"], "entry")
            self.assertEqual(t.sent, [])

    def test_journal_pending_partial_terminal(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport()
            e = Engine(cfg(tmp, dry_run=False, probe_enabled=True),
                       quotes(ENTRY_24), t)
            r = e.tick(ENTRY_24, 100, [], [])
            self.assertEqual(r["action"], "sent_entry")
            self.assertEqual(len(e.state["pending"]), 2)  # journal sebelum kirim
            venue = [{"client_order_id": p["client_order_id"], "status": "partially_filled",
                      "filled_qty": "0.003"} for p in r["payloads"]]
            e.reconcile(venue)
            self.assertEqual(len(e.state["pending"]), 2)  # partial: journal dipertahankan
            venue = [{**v, "status": "filled", "filled_qty": "0.007"} for v in venue]
            e.reconcile(venue)
            self.assertEqual(e.state["pending"], {})
            self.assertEqual(e.state["fills_by_session"], {"2026-12-24": 2})

    def test_kill_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            c = cfg(tmp, probe_enabled=True)
            Path(c.kill_path).write_text("stop")
            e = Engine(c, quotes(ENTRY_24), MockTransport())
            self.assertEqual(e.tick(ENTRY_24, 100, [], [])["action"], "kill_reconcile_only")

    def test_env_key_ditolak(self):
        os.environ["PREDICTED_API_KEY"] = "jangan"
        try:
            with self.assertRaises(ValueError):
                Config().validate()
        finally:
            del os.environ["PREDICTED_API_KEY"]


if __name__ == "__main__":
    unittest.main()
