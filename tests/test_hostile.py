"""Tes hostile fix QC: C2 double, C3 binding, H1 exit, H2 unhalt, H3 purity,
H4 NaN/cap, H5 state, H6 ack/pagination, H7 skala equity, transport/feed."""
import json
import math
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot import calendar_nyse as cal
from bot.client import (TransportAmbiguous, TransportReject, build_payload,
                        classify_reject, parse_order)
from bot.config import Config
from bot.engine import Engine, MockTransport
from bot.feed import AlpacaIexFeed, FeedBlocked, MockFeed, Quote, validate_quote
from bot.lock import Lock
from bot.state import default_state, load_state, save_state
from bot.strategy import plan_entry, target_frac
from bot.venue import VenueClient
from test_bot import ENTRY_24, EXIT_28, cfg, quotes

UTC = timezone.utc
INTRADAY_28 = datetime(2026, 12, 28, 17, 0, tzinfo=UTC)      # 12:00 ET
FORCED_30 = datetime(2026, 12, 30, 20, 45, tzinfo=UTC)       # 15:45 ET sesi terakhir
POS = [{"symbol": "SPY", "asset_class": "stock", "qty": "0.01"},
       {"symbol": "QQQ", "asset_class": "stock", "qty": "0.01"}]


def live(tmp, transport, feed=None, **kw):
    return Engine(cfg(tmp, dry_run=False, probe_enabled=True, **kw),
                  feed or quotes(ENTRY_24), transport)


class FlakyTransport:
    def __init__(self, exc):
        self.sent, self.exc = [], exc

    def place(self, payload):
        self.sent.append(dict(payload))
        raise self.exc


class TestAntiDouble(unittest.TestCase):
    def test_tick_berulang_tidak_n_baru(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport(ack_status="accepted")
            e = live(tmp, t)
            r1 = e.tick(ENTRY_24, 100, [], [])
            r2 = e.tick(ENTRY_24, 100, [], [])  # posisi venue belum update
            self.assertEqual(r1["action"], "sent_entry")
            self.assertEqual(r2["action"], "pending_block")
            self.assertEqual(len(t.sent), 2)  # nol kirim kedua
            self.assertEqual(e.state["next_order_n"], 3)

    def test_ambiguous_resend_id_sama(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = FlakyTransport(TimeoutError("jaringan putus"))
            e = live(tmp, t)
            e.tick(ENTRY_24, 100, [], [])
            self.assertEqual(len(e.state["pending"]), 2)  # exception generik tidak pop
            t2 = MockTransport(ack_status="accepted")
            e.transport = t2
            r = e.tick(ENTRY_24, 100, [], [])
            self.assertEqual(r["action"], "pending_block")
            self.assertEqual([p["client_order_id"] for p in t2.sent],
                             ["mf1.abcd1234.1", "mf1.abcd1234.2"])  # id sama persis
            self.assertEqual(e.state["next_order_n"], 3)

    def test_reject_terstruktur_pop_session_closed_bukan_breaker(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = FlakyTransport(TransportReject({"code": "session_closed"}))
            e = live(tmp, t)
            e.tick(ENTRY_24, 100, [], [])
            self.assertEqual(e.state["pending"], {})
            self.assertEqual(e.state["reject_streak"], 0)

    def test_ack_mismatch_halt_pending_bertahan(self):
        class BadAck:
            def place(self, p):
                return {"client_order_id": "mf1.abcd1234.99", "status": "filled",
                        "filled_qty": "1"}
        with tempfile.TemporaryDirectory() as tmp:
            e = live(tmp, BadAck())
            e.tick(ENTRY_24, 100, [], [])
            self.assertTrue(e.state["halted"])
            self.assertEqual(len(e.state["pending"]), 2)

    def test_exit_pending_tidak_oversell(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport(ack_status="accepted")
            e = Engine(cfg(tmp, dry_run=False), quotes(EXIT_28), t)
            r1 = e.tick(EXIT_28, 100, POS, [])
            r2 = e.tick(EXIT_28, 100, POS, [])  # posisi masih terbaca held
            self.assertEqual((r1["action"], r2["action"]), ("sent_exit", "pending_block"))
            self.assertEqual(len(t.sent), 2)
            self.assertTrue(all(p["side"] == "sell" for p in t.sent))


class TestBinding(unittest.TestCase):
    def test_commit8_bukan_head_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                live(tmp, MockTransport(), commit8="450895ae")  # commit lama QC

    def test_agent_salah_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                cfg(tmp, dry_run=False, agent_handle="kiwkiw-steady-race").validate()

    def test_state_stamp_dan_mismatch_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            c = cfg(tmp, dry_run=False)
            save_state(c.state_path, default_state())  # placeholder dry-run
            e = Engine(c, quotes(ENTRY_24), MockTransport())
            self.assertEqual((e.state["commit8"], e.state["agent_handle"]),
                             ("abcd1234", "kiwkiw-stocks-professional"))
            st = default_state("deadbeef", "kiwkiw-stocks-professional")
            save_state(c.state_path, st)
            with self.assertRaises(ValueError):
                Engine(cfg(tmp, dry_run=False), quotes(ENTRY_24), MockTransport())


class TestExitKillPurity(unittest.TestCase):
    def test_exit_terlewat_intraday_sell(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport()
            e = Engine(cfg(tmp, dry_run=False), quotes(INTRADAY_28), t)
            r = e.tick(INTRADAY_28, 100, POS, [])
            self.assertEqual(r["action"], "sent_forced_exit")
            self.assertTrue(all(p["side"] == "sell" for p in t.sent))

    def test_forced_exit_sesi_terakhir_tanpa_feed(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport()
            e = Engine(cfg(tmp, dry_run=False), None, t)  # feed blocker
            r = e.tick(FORCED_30, 100, POS, [])
            self.assertEqual(r["action"], "sent_forced_exit")
            self.assertEqual(cal.phase(FORCED_30), "forced_exit")

    def test_partial_terminal_remainder_dijual(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport(ack_status="accepted")
            e = Engine(cfg(tmp, dry_run=False), quotes(EXIT_28), t)
            r = e.tick(EXIT_28, 100, POS, [])
            venue = [{**{"client_order_id": p["client_order_id"]},
                      "status": "expired", "filled_qty": "0.004"} for p in r["payloads"]]
            e.reconcile(venue)  # terminal partial: pending bersih, fill tercatat
            self.assertEqual(e.state["pending"], {})
            sisa = [{"symbol": s, "asset_class": "stock", "qty": "0.006"}
                    for s in ("SPY", "QQQ")]
            r2 = e.tick(INTRADAY_28, 100, sisa, venue)
            self.assertEqual(r2["action"], "sent_forced_exit")

    def test_unhalt_dan_drop_pending_confirm_persis(self):
        with tempfile.TemporaryDirectory() as tmp:
            e = live(tmp, MockTransport())
            e._halt("uji", "all")
            with self.assertRaises(ValueError):
                e.operator_unhalt("UNHALT")
            e.operator_unhalt("UNHALT predicted-stocks-week-01")
            self.assertFalse(e.state["halted"])
            e.tick(ENTRY_24, 100, [], [])
            cid = sorted(e.state["pending"])[0]
            with self.assertRaises(ValueError):
                e.operator_drop_pending(cid, "DROP")
            e.operator_drop_pending(cid, f"DROP {cid} VENUE-ABSENT-VERIFIED")
            self.assertNotIn(cid, e.state["pending"])

    def test_kill_loss_wired_entry_block_exit_boleh(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport()
            e = live(tmp, t)  # initial_equity=100 di helper tes
            r = e.tick(ENTRY_24, 97, [], [])  # -3% <= -2%
            self.assertEqual(r["action"], "kill_loss_entry_blocked")
            self.assertEqual(t.sent, [])
            r2 = e.tick(EXIT_28, 97, POS, [])
            self.assertEqual(r2["action"], "sent_exit")  # exit tidak ikut terblokir

    def test_purity_asset_class_short_qty_rusak(self):
        for pos in ([{"symbol": "SPY", "asset_class": "perp", "qty": "1"}],
                    [{"symbol": "SPY", "asset_class": "stock", "qty": "-1"}],
                    [{"symbol": "SPY", "qty": "1"}],
                    [{"symbol": "spy", "asset_class": "stock", "qty": "1"}],
                    [{"symbol": "SPY", "asset_class": "stock", "qty": "abc"}]):
            with tempfile.TemporaryDirectory() as tmp:
                e = Engine(cfg(tmp, probe_enabled=True), quotes(ENTRY_24), MockTransport())
                r = e.tick(ENTRY_24, 100, pos, [])
                # H3 ronde2: purity rusak = entry mati, exit tidak dimatikan
                self.assertEqual(r["action"], "foreign_entry_blocked", pos)
                self.assertTrue(e.state["halted"])
                self.assertEqual(e.state["halt_scope"], "entry")


class TestAngkaJahat(unittest.TestCase):
    def test_nan_quote_vol_equity(self):
        now = ENTRY_24
        q = Quote("SPY", math.nan, 701, 1000, 1000, now)
        self.assertIsNotNone(validate_quote(q, now, 10, 20, 5, "SPY"))
        q2 = Quote("QQQ", 699, 701, 1000, 1000, now)
        self.assertIsNotNone(validate_quote(q2, now, 10, 20, 5, "SPY"))  # simbol salah
        q3 = Quote("SPY", 699, 701, 1000, 1000, now + timedelta(seconds=30))
        self.assertIsNotNone(validate_quote(q3, now, 10, 20, 5, "SPY"))  # masa depan
        self.assertEqual(target_frac(0.10, math.nan, 0.48), 0.0)
        c = Config(probe_enabled=True, realized_vol_ann=0.2, measured_rem_bps=math.nan)
        self.assertEqual(plan_entry(100000, c)[0], {})
        self.assertEqual(plan_entry(math.nan, Config(probe_enabled=True))[0], {})

    def test_payload_nol_nan_cap(self):
        for kw in (dict(qty=0.0000000004), dict(qty=math.nan), dict(qty=math.inf),
                   dict(notional=0.004), dict(notional=math.nan)):
            with self.assertRaises(ValueError, msg=str(kw)):
                build_payload("abcd1234", 1, "SPY", "buy", **kw)
        p = build_payload("abcd1234", 1, "SPY", "sell", qty=0.000000001)
        self.assertEqual(p["qty"], "0.000000001")  # min_qty venue 1e-9 lolos
        with self.assertRaises(ValueError):
            Config(probe_usd_per_symbol=10000).validate()  # probe cap
        with self.assertRaises(ValueError):
            Config(max_frac=0.50).validate()  # 25%/simbol menempel cap venue
        with self.assertRaises(ValueError):
            Config(realized_vol_ann=math.nan).validate()
        with self.assertRaises(ValueError):
            Config(rem_full_max_bps=3.0, rem_probe_max_bps=1.5).validate()

    def test_skala_equity_100k_probe_only_bukan_24k(self):
        # Dulu kondisi ini menghasilkan $24.000/simbol; sekarang probe-only.
        c = Config(realized_vol_ann=0.05, measured_rem_bps=1.0)
        self.assertEqual(plan_entry(100000, c)[0], {})  # probe off = flat
        c.probe_enabled = True
        c.probe_usd_per_symbol = 100.0
        plan, _ = plan_entry(100000, c)
        self.assertEqual(plan, {"SPY": 100.0, "QQQ": 100.0})

    def test_parse_order_rusak_unknown_bukan_crash(self):
        for o in ({"status": "filled"}, {"status": "filled", "filled_qty": "abc"},
                  {"status": "filled", "filled_qty": "nan"},
                  {"status": "partially_filled", "filled_qty": "-1"}):
            self.assertEqual(parse_order(o).status, "unknown", o)
        self.assertEqual(classify_reject({"error": "session_closed please"}), "rejected")


class TestStateLock(unittest.TestCase):
    def test_state_validate_penuh_corrupt_tidak_crashloop(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/state.json"
            st = default_state("abcd1234", "kiwkiw-stocks-professional")
            st["fills_by_session"] = ["bukan", "dict"]
            Path(path).write_text(json.dumps(st))
            loaded = load_state(path)
            self.assertTrue(loaded["halted"] and loaded["recovered_from_corrupt"])
            # corrupt kedua tidak menimpa tombstone pertama
            Path(path).write_text("{rusak lagi")
            load_state(path)
            self.assertTrue(Path(path + ".corrupt").exists())
            self.assertTrue(Path(path + ".corrupt.1").exists())

    def test_pending_payload_crypto_corrupt(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/state.json"
            st = default_state("abcd1234", "kiwkiw-stocks-professional")
            st["pending"] = {"mf1.abcd1234.1": {
                "payload": {"client_order_id": "mf1.abcd1234.1", "symbol": "BTC-USD",
                            "asset_class": "crypto", "side": "buy", "type": "market",
                            "time_in_force": "day", "qty": "0.1"},
                "kind": "entry", "session": "2026-12-24"}}
            Path(path).write_text(json.dumps(st))
            self.assertTrue(load_state(path)["halted"])

    def test_lock_flock_dua_pengambil(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Lock(f"{tmp}/l"), Lock(f"{tmp}/l")
            self.assertTrue(a.acquire())
            self.assertFalse(b.acquire())
            a.release()
            self.assertTrue(b.acquire())
            b.release()


class TestVenueFeed(unittest.TestCase):
    def test_place_order_helper_json_dan_klasifikasi(self):
        seen = {}

        class R:
            stdout = json.dumps({"status": 200, "body": {
                "client_order_id": "mf1.abcd1234.1", "status": "accepted"}})

        def runner(argv, timeout=60):
            seen["argv"] = argv
            seen["payload"] = json.loads(Path(argv[3]).read_text())
            return R()

        v = VenueClient(runner=runner)
        ack = v.place(build_payload("abcd1234", 1, "SPY", "buy", notional=5))
        self.assertEqual(ack["status"], "accepted")
        self.assertEqual(seen["argv"][2], "place-order")
        self.assertEqual(seen["payload"]["asset_class"], "stock")

        class R500:
            stdout = json.dumps({"status": 500, "body": {}})
        with self.assertRaises(TransportAmbiguous):
            VenueClient(runner=lambda a, timeout=60: R500()).place(
                build_payload("abcd1234", 1, "SPY", "buy", notional=5))

        class R400:
            stdout = json.dumps({"status": 400, "body": {"code": "session_closed"}})
        with self.assertRaises(TransportReject):
            VenueClient(runner=lambda a, timeout=60: R400()).place(
                build_payload("abcd1234", 1, "SPY", "buy", notional=5))

    def test_instruments_window_parameter_stock_pagination(self):
        paths = []

        def http(method, path):
            paths.append(path)
            if "instruments" in path:
                if "cursor=" not in path:
                    return 200, {"items": [{"symbol": "SPY"}], "has_more": True,
                                 "next_cursor": "abc"}
                return 200, {"items": [{"symbol": "QQQ"}], "has_more": False}
            return 200, {"gates": {}}

        v = VenueClient(http_call=http)
        self.assertEqual([i["symbol"] for i in v.instruments_stock()], ["SPY", "QQQ"])
        self.assertIn("asset_class=stock", paths[0])
        v.window()
        self.assertIn("/v1/agents/kiwkiw-stocks-professional/window?class=stock", paths[-1])
        with self.assertRaises(ValueError):
            v.window("kiwkiw-steady-race")

    def test_pagination_cursor_hilang_ditolak(self):
        v = VenueClient(http_call=lambda m, p: (200, {"items": [], "has_more": True}))
        with self.assertRaises(TransportAmbiguous):
            v.orders_all()

    def test_feed_live_tanpa_key_blocker_jujur(self):
        with self.assertRaises(FeedBlocked):
            AlpacaIexFeed().get_quotes(["SPY"])
        feed = AlpacaIexFeed(fetcher=lambda s: Quote(s, 699, 701, 10, 10, ENTRY_24))
        self.assertEqual(feed.get_quotes(["SPY"])["SPY"].symbol, "SPY")

    def test_env_key_varian_ditolak(self):
        os.environ["PREDICTED_GG_API_KEY"] = "jangan"
        try:
            with self.assertRaises(ValueError):
                Config().validate()
        finally:
            del os.environ["PREDICTED_GG_API_KEY"]

    def test_rem_terukur_dari_fill(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport(ack_status="accepted")
            e = live(tmp, t)
            r = e.tick(ENTRY_24, 100, [], [])
            venue = [{"client_order_id": p["client_order_id"], "status": "filled",
                      "filled_qty": "0.007142857", "filled_notional": "5.01",
                      "fee": "0"} for p in r["payloads"]]
            e.reconcile(venue)
            self.assertIsNotNone(e.state["measured_rem_bps"])
            self.assertGreater(e.state["measured_rem_bps"], 0)


if __name__ == "__main__":
    unittest.main()
