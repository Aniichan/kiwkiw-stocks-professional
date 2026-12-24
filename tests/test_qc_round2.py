"""Tes hostile QC ronde2: H1 quote hilang, H2 pending expiry, H3 exit
tidak dimatikan equity/asing/ack, H4 runner loop + jam segar, H5 lock/
reload/operator, H6 agent_id, M1 408/429, M2 cid panjang, M3 qty bool.
Nol jaringan, nol order nyata (transport mock/injeksi saja)."""
import json
import math
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from bot.client import (TransportReject, assert_payload, build_payload,
                        classify_reject, extract_account_agent_id,
                        max_tagged_n, parse_order)
from bot.config import AGENT_ID
from bot.engine import Engine, MockTransport
from bot.feed import Quote
from bot.lock import Lock
from bot.state import default_state, save_state
from bot.strategy import foreign_positions, held_qty
from bot.venue import VenueClient
from test_bot import ENTRY_24, EXIT_28, cfg, quotes

UTC = timezone.utc
CLOSE_24 = datetime(2026, 12, 24, 18, 0, tzinfo=UTC)    # 13:00 ET early close
ENTRY_28 = datetime(2026, 12, 28, 20, 57, tzinfo=UTC)    # 15:57 ET
POS = [{"symbol": "SPY", "asset_class": "stock", "qty": "0.01"},
       {"symbol": "QQQ", "asset_class": "stock", "qty": "0.01"}]
GOOD_ACCOUNT = {"agent_id": AGENT_ID, "equity": "100000"}


def live(tmp, transport, feed=None, **kw):
    return Engine(cfg(tmp, dry_run=False, probe_enabled=True, **kw),
                  feed if feed is not None else quotes(ENTRY_24), transport)


class PartialFeed:
    """Feed jahat: dict kehilangan satu simbol (H1)."""
    def __init__(self, keep):
        self.keep = keep

    def get_quotes(self, symbols):
        return {s: Quote(s, 699, 701, 1000, 1000, ENTRY_24)
                for s in self.keep}


class TestH1QuoteHilang(unittest.TestCase):
    def test_satu_simbol_hilang_nol_order(self):
        for keep in (["SPY"], ["QQQ"], []):
            with tempfile.TemporaryDirectory() as tmp:
                t = MockTransport()
                e = live(tmp, t, feed=PartialFeed(keep))
                r = e.tick(ENTRY_24, 100, [], [])
                self.assertEqual(r["action"], "feed_blocked", keep)
                self.assertEqual(t.sent, [])
                self.assertEqual(e.state["pending"], {})

    def test_quote_none_dan_bukan_quote_nol_order(self):
        class NoneFeed:
            def get_quotes(self, symbols):
                return {"SPY": Quote("SPY", 699, 701, 1000, 1000, ENTRY_24),
                        "QQQ": None}

        class JunkFeed:
            def get_quotes(self, symbols):
                return {s: {"bid": 699} for s in symbols}

        class ListFeed:
            def get_quotes(self, symbols):
                return [Quote(s, 699, 701, 1000, 1000, ENTRY_24) for s in symbols]

        for feed in (NoneFeed(), JunkFeed(), ListFeed()):
            with tempfile.TemporaryDirectory() as tmp:
                t = MockTransport()
                e = live(tmp, t, feed=feed)
                r = e.tick(ENTRY_24, 100, [], [])
                self.assertIn(r["action"], ("feed_blocked", "quote_gate"))
                self.assertEqual(t.sent, [])

    def test_exit_quote_hilang_tetap_sell(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport()
            e = Engine(cfg(tmp, dry_run=False), PartialFeed([]), t)
            r = e.tick(EXIT_28, 100, POS, [])
            self.assertEqual(r["action"], "sent_exit")
            self.assertEqual(len(t.sent), 2)


class TestH2PendingExpiry(unittest.TestCase):
    def _pending_entry(self, tmp, t):
        e = live(tmp, t)
        r = e.tick(ENTRY_24, 100, [], [])
        assert r["action"] == "sent_entry", r
        return e

    def test_resend_sesi_berikut_dilarang_expiry(self):
        class Ambiguous:
            def __init__(self):
                self.sent = []

            def place(self, p):
                self.sent.append(dict(p))
                raise TimeoutError("putus")

        with tempfile.TemporaryDirectory() as tmp:
            t = Ambiguous()
            e = self._pending_entry(tmp, t)
            self.assertEqual(len(e.state["pending"]), 2)
            t2 = MockTransport(ack_status="accepted")
            e.transport = t2
            e.feed = quotes(EXIT_28)
            r = e.tick(EXIT_28, 100, [], [])  # sesi berikut, flat
            self.assertEqual(t2.sent, [])     # nol resend buy basi
            self.assertEqual(e.state["pending"], {})
            self.assertEqual(r["action"], "exit_flat")
            self.assertTrue(any("expiry" in x for x in r["log"]))

    def test_expiry_lalu_sell_holding_jalan(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport(ack_status="accepted")
            e = self._pending_entry(tmp, t)   # sent=True, venue belum lapor
            t2 = MockTransport()
            e.transport, e.feed = t2, quotes(EXIT_28)
            r = e.tick(EXIT_28, 100, POS, [])
            self.assertEqual(r["action"], "sent_exit")  # bukan pending_block
            self.assertTrue(all(p["side"] == "sell" for p in t2.sent))

    def test_expiry_saat_market_closed_dan_entry_sesi_baru(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport(ack_status="accepted")
            e = self._pending_entry(tmp, t)
            r = e.tick(CLOSE_24 + timedelta(minutes=1), 100, [], [])
            self.assertEqual(r["action"], "market_closed")
            self.assertEqual(e.state["pending"], {})
            e.feed = quotes(ENTRY_28)
            r2 = e.tick(ENTRY_28, 100, [], [])
            self.assertEqual(r2["action"], "sent_entry")  # probe sesi baru sah
            self.assertTrue(all(p["client_order_id"].endswith((".3", ".4"))
                                for p in r2["payloads"]))

    def test_pending_sell_tidak_expiry(self):
        class Ambiguous:
            def __init__(self):
                self.sent = []

            def place(self, p):
                self.sent.append(dict(p))
                raise TimeoutError("putus")

        with tempfile.TemporaryDirectory() as tmp:
            t = Ambiguous()
            e = Engine(cfg(tmp, dry_run=False), quotes(EXIT_28), t)
            e.tick(EXIT_28, 100, POS, [])
            self.assertEqual(len(e.state["pending"]), 2)
            t2 = MockTransport()
            e.transport = t2
            intraday = datetime(2026, 12, 28, 17, 0, tzinfo=UTC)
            r = e.tick(intraday, 100, POS, [])
            self.assertEqual(r["action"], "pending_block")
            self.assertEqual(len(t2.sent), 2)  # sell di-resend id sama
            self.assertTrue(all(p["side"] == "sell" for p in t2.sent))

    def test_resend_buy_sebelum_close_masih_boleh(self):
        class Ambiguous:
            def __init__(self):
                self.sent = []

            def place(self, p):
                self.sent.append(dict(p))
                raise TimeoutError("putus")

        with tempfile.TemporaryDirectory() as tmp:
            e = self._pending_entry(tmp, Ambiguous())
            t2 = MockTransport(ack_status="accepted")
            e.transport = t2
            r = e.tick(ENTRY_24 + timedelta(minutes=1), 100, [], [])
            self.assertEqual(r["action"], "pending_block")
            self.assertEqual(len(t2.sent), 2)


class TestH3ExitTidakDimatikan(unittest.TestCase):
    def test_equity_nan_nol_exit_jalan_entry_blokir(self):
        for equity in (math.nan, 0.0, -5.0, math.inf, True, "100"):
            with tempfile.TemporaryDirectory() as tmp:
                t = MockTransport()
                e = Engine(cfg(tmp, dry_run=False), quotes(EXIT_28), t)
                r = e.tick(EXIT_28, equity, POS, [])
                self.assertEqual(r["action"], "sent_exit", repr(equity))
                self.assertEqual(len(t.sent), 2)
            with tempfile.TemporaryDirectory() as tmp:
                t = MockTransport()
                e = live(tmp, t)
                r = e.tick(ENTRY_24, equity, [], [])
                self.assertEqual(r["action"], "invalid_equity", repr(equity))
                self.assertEqual(t.sent, [])

    def test_posisi_asing_kecil_sell_jalan_entry_mati(self):
        dust = [{"symbol": "AAPL", "asset_class": "stock", "qty": "0.001"}]
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport()
            e = Engine(cfg(tmp, dry_run=False), quotes(EXIT_28), t)
            r = e.tick(EXIT_28, 100, POS + dust, [])
            self.assertEqual(r["action"], "sent_exit")
            self.assertEqual([p["symbol"] for p in t.sent], ["SPY", "QQQ"])
            self.assertEqual(e.state["halt_scope"], "entry")
            # entry berikutnya tetap mati selama asing ada
            e2_feed = quotes(ENTRY_28)
            e.feed = e2_feed
            # pending sell bersihkan via reconcile filled dulu
            venue = [{"client_order_id": p["client_order_id"], "status": "filled",
                      "filled_qty": "0.01"} for p in t.sent]
            r2 = e.tick(ENTRY_28, 100, dust, venue)
            self.assertEqual(r2["action"], "foreign_entry_blocked")
            self.assertEqual(len(t.sent), 2)

    def test_ack_terbungkus_order_dikenali(self):
        class Wrapped:
            def __init__(self):
                self.sent = []

            def place(self, p):
                self.sent.append(dict(p))
                return {"order": {"client_order_id": p["client_order_id"],
                                  "status": "accepted", "filled_qty": "0"}}

        with tempfile.TemporaryDirectory() as tmp:
            t = Wrapped()
            e = live(tmp, t)
            r = e.tick(ENTRY_24, 100, [], [])
            self.assertEqual(r["action"], "sent_entry")
            self.assertFalse(e.state["halted"])
            self.assertTrue(all(v["sent"] for v in e.state["pending"].values()))
        v = parse_order({"order": {"client_order_id": "mf1.abcd1234.1",
                                   "status": "filled", "filled_qty": "0.01"}})
        self.assertEqual((v.status, v.client_order_id), ("filled", "mf1.abcd1234.1"))
        # cid atas beda dari cid dalam tidak ditutupi bungkus
        v2 = parse_order({"client_order_id": "mf1.abcd1234.99",
                          "order": {"client_order_id": "mf1.abcd1234.1",
                                    "status": "filled", "filled_qty": "1"}})
        self.assertEqual(v2.client_order_id, "mf1.abcd1234.99")

    def test_ack_status_tak_dikenal_bukan_halt(self):
        class Weird:
            def place(self, p):
                return {"client_order_id": p["client_order_id"],
                        "status": "pending_new_v9"}

        with tempfile.TemporaryDirectory() as tmp:
            e = live(tmp, Weird())
            r = e.tick(ENTRY_24, 100, [], [])
            self.assertEqual(r["action"], "sent_entry")
            self.assertFalse(e.state["halted"])
            self.assertEqual(len(e.state["pending"]), 2)

    def test_reconcile_order_terbungkus(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport(ack_status="accepted")
            e = live(tmp, t)
            r = e.tick(ENTRY_24, 100, [], [])
            venue = [{"order": {"client_order_id": p["client_order_id"],
                                "status": "filled", "filled_qty": "0.007"}}
                     for p in r["payloads"]]
            e.reconcile(venue)
            self.assertEqual(e.state["pending"], {})
            self.assertEqual(e.state["fills_by_session"], {"2026-12-24": 2})


class TestH4RunnerDanJam(unittest.TestCase):
    def test_clock_maju_lewat_jendela_nol_kirim(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport()
            e = live(tmp, t)
            e.clock = lambda: CLOSE_24 + timedelta(seconds=5)
            r = e.tick(ENTRY_24, 100, [], [])
            self.assertEqual(r["action"], "entry_window_passed")
            self.assertEqual(t.sent, [])
            self.assertEqual(e.state["pending"], {})  # nol journal

    def test_clock_maju_tengah_batch_buy_kedua_ditahan(self):
        times = iter([ENTRY_24, ENTRY_24, CLOSE_24])
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport(ack_status="accepted")
            e = live(tmp, t)
            e.clock = lambda: next(times, CLOSE_24)
            r = e.tick(ENTRY_24, 100, [], [])
            self.assertEqual(len(t.sent), 1)  # SPY lolos, QQQ jam basi ditahan
            self.assertEqual(len(e.state["pending"]), 2)
            unsent = [v for v in e.state["pending"].values() if not v["sent"]]
            self.assertEqual(len(unsent), 1)
            self.assertTrue(any("dibatalkan" in x for x in r["log"]))

    def test_runner_loop_tahan_gagal_fetch(self):
        import run_bot

        class FlakyVenue:
            def __init__(self):
                self.calls = 0

            def account(self):
                return dict(GOOD_ACCOUNT)

            def positions(self):
                self.calls += 1
                if self.calls == 1:
                    raise TimeoutError("venue putus sekali")
                return []

            def orders_all(self):
                return []

        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport()
            e = live(tmp, t)
            out = []
            rc = run_bot.run_loop(
                e, FlakyVenue(), e.cfg, live=True, loop_s=1,
                sleep_fn=lambda s: None, now_fn=lambda: ENTRY_24,
                max_ticks=2, emit=out.append)
            self.assertEqual(rc, 0)               # loop tidak mati
            self.assertTrue(any("tick_failed" in x for x in out))
            self.assertEqual(len(t.sent), 2)      # tick kedua tetap order

    def test_runner_now_sesudah_fetch_dan_equity_parse(self):
        import run_bot
        self.assertTrue(math.isnan(run_bot.parse_equity({"equity": True})))
        self.assertTrue(math.isnan(run_bot.parse_equity({"equity": "abc"})))
        self.assertTrue(math.isnan(run_bot.parse_equity({"equity": "nan"})))
        self.assertEqual(run_bot.parse_equity({"equity": "100000"}), 100000.0)
        self.assertEqual(run_bot.parse_equity({"cash": 5}), 5.0)

        class SlowVenue:
            def account(self):
                return dict(GOOD_ACCOUNT)

            def positions(self):
                return []

            def orders_all(self):
                return []

        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport()
            e = live(tmp, t)
            # now_fn dipanggil sesudah fetch: jam sudah lewat close
            rc = run_bot.run_loop(
                e, SlowVenue(), e.cfg, live=True, loop_s=0,
                now_fn=lambda: CLOSE_24 + timedelta(minutes=1),
                emit=lambda x: None)
            self.assertEqual(rc, 0)
            self.assertEqual(t.sent, [])


class TestH5LockReloadOperator(unittest.TestCase):
    def test_dua_engine_state_basi_tidak_double(self):
        with tempfile.TemporaryDirectory() as tmp:
            t1, t2 = MockTransport(ack_status="accepted"), MockTransport()
            e1 = live(tmp, t1)
            e2 = live(tmp, t2)  # state basi: pending kosong, n=1
            r1 = e1.tick(ENTRY_24, 100, [], [])
            self.assertEqual(r1["action"], "sent_entry")
            r2 = e2.tick(ENTRY_24, 100, [], [])  # reload dalam lock
            self.assertEqual(r2["action"], "pending_block")
            self.assertEqual(t2.sent, [])
            self.assertEqual(e2.state["next_order_n"], 3)

    def test_operator_ops_ikut_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            e = live(tmp, MockTransport())
            e._halt("uji", "all")
            holder = Lock(e.cfg.lock_path)
            self.assertTrue(holder.acquire())
            try:
                with self.assertRaises(RuntimeError):
                    e.operator_unhalt("UNHALT predicted-stocks-week-01")
                with self.assertRaises(RuntimeError):
                    e.operator_drop_pending("mf1.abcd1234.1",
                                            "DROP mf1.abcd1234.1 VENUE-ABSENT-VERIFIED")
                self.assertEqual(e.tick(ENTRY_24, 100, [], [])["action"], "locked")
            finally:
                holder.release()
            self.assertEqual(e.operator_unhalt(
                "UNHALT predicted-stocks-week-01")["action"], "unhalted")

    def test_process_lock_runner_kedua_gagal(self):
        with tempfile.TemporaryDirectory() as tmp:
            c = cfg(tmp, dry_run=False, probe_enabled=True)
            lock = Lock(c.lock_path)
            self.assertTrue(lock.acquire())
            try:
                t = MockTransport()
                e = Engine(c, quotes(ENTRY_24), t, process_lock=lock)
                r = e.tick(ENTRY_24, 100, [], [])  # pemilik lock jalan
                self.assertEqual(r["action"], "sent_entry")
                e2 = Engine(c, quotes(ENTRY_24), MockTransport())
                self.assertEqual(e2.tick(ENTRY_24, 100, [], [])["action"], "locked")
                with self.assertRaises(RuntimeError):
                    e2.operator_unhalt("UNHALT predicted-stocks-week-01")
            finally:
                lock.release()


class TestH6AgentId(unittest.TestCase):
    def test_extract_bentuk_account(self):
        self.assertEqual(extract_account_agent_id(GOOD_ACCOUNT), AGENT_ID)
        self.assertEqual(extract_account_agent_id(
            {"agent": {"id": AGENT_ID}}), AGENT_ID)
        self.assertEqual(extract_account_agent_id(
            {"data": {"agent_id": AGENT_ID}}), AGENT_ID)
        self.assertIsNone(extract_account_agent_id({"equity": "100000"}))
        self.assertIsNone(extract_account_agent_id(None))
        self.assertIsNone(extract_account_agent_id({"agent_id": 123}))

    def test_account_mismatch_halt_nol_order(self):
        for account in ({"agent_id": "agt_lain", "equity": "100000"},
                        {"equity": "100000"}, {}):
            with tempfile.TemporaryDirectory() as tmp:
                t = MockTransport()
                e = live(tmp, t)
                r = e.tick(ENTRY_24, 100, [], [], account=account)
                self.assertEqual(r["action"], "account_mismatch_halted", account)
                self.assertEqual(t.sent, [])
                self.assertTrue(e.state["halted"])
                self.assertEqual(e.state["halt_scope"], "all")

    def test_transport_account_diverifikasi_sebelum_order_pertama(self):
        class VenueLike(MockTransport):
            def __init__(self, account):
                super().__init__(ack_status="accepted")
                self._account = account

            def account(self):
                return self._account

        with tempfile.TemporaryDirectory() as tmp:
            t = VenueLike({"agent_id": "agt_bukan_race"})
            e = live(tmp, t)
            r = e.tick(ENTRY_24, 100, [], [])
            self.assertEqual(r["action"], "account_unverified")
            self.assertEqual(t.sent, [])
            self.assertTrue(e.state["halted"])
        with tempfile.TemporaryDirectory() as tmp:
            t = VenueLike(dict(GOOD_ACCOUNT))
            e = live(tmp, t)
            r = e.tick(ENTRY_24, 100, [], [], account=dict(GOOD_ACCOUNT))
            self.assertEqual(r["action"], "sent_entry")
            self.assertEqual(len(t.sent), 2)

    def test_account_fetch_gagal_nol_kirim_bukan_halt(self):
        class Down(MockTransport):
            def account(self):
                raise TimeoutError("putus")

        with tempfile.TemporaryDirectory() as tmp:
            t = Down()
            e = live(tmp, t)
            r = e.tick(ENTRY_24, 100, [], [])
            self.assertEqual(r["action"], "account_unverified")
            self.assertEqual(t.sent, [])
            self.assertFalse(e.state["halted"])  # transien, coba tick berikut
            self.assertEqual(e.state["pending"], {})


class TestM1M2M3(unittest.TestCase):
    def test_408_429_tidak_pop_pending(self):
        for detail in ({"status": 408}, {"status": 429},
                       {"code": "rate_limited"}, {"code": "request_timeout"}):
            kind = classify_reject(detail)
            self.assertIn(kind, ("rate_limited", "timeout_ambiguous"), detail)

            class Rejecting:
                def __init__(self):
                    self.sent = []

                def place(self, p):
                    self.sent.append(dict(p))
                    raise TransportReject(detail)

            with tempfile.TemporaryDirectory() as tmp:
                e = live(tmp, Rejecting())
                e.tick(ENTRY_24, 100, [], [])
                self.assertEqual(len(e.state["pending"]), 2, detail)
                self.assertEqual(e.state["reject_streak"], 0, detail)
                self.assertFalse(e.state["halted"], detail)

    def test_venue_408_429_ambiguous_bukan_reject(self):
        for status in (408, 429):
            class R:
                stdout = json.dumps({"status": status, "body": {}})

            v = VenueClient(runner=lambda a, timeout=60, r=R: r())
            with self.assertRaises(Exception) as cm:
                v.place(build_payload("abcd1234", 1, "SPY", "buy", notional=5))
            self.assertEqual(type(cm.exception).__name__, "TransportAmbiguous")

    def test_max_tagged_n_cid_panjang_tidak_crash(self):
        orders = [{"client_order_id": "mf1.abcd1234." + "9" * 5000},
                  {"client_order_id": "mf1.abcd1234.7"},
                  {"client_order_id": 12345},
                  {"client_order_id": None},
                  "bukan dict",
                  {"order": {"client_order_id": "mf1.abcd1234.9"}}]
        self.assertEqual(max_tagged_n(orders, "abcd1234"), 9)
        with tempfile.TemporaryDirectory() as tmp:
            e = live(tmp, MockTransport())
            log = e.reconcile(orders)  # tidak crash
            self.assertEqual(e.state["next_order_n"], 10)
            self.assertTrue(log)

    def test_qty_bool_ditolak_di_semua_jalur(self):
        pos = [{"symbol": "SPY", "asset_class": "stock", "qty": True}]
        self.assertEqual(held_qty(pos, "SPY"), 0.0)
        self.assertEqual(len(foreign_positions(pos)), 1)
        self.assertEqual(parse_order(
            {"status": "filled", "filled_qty": True}).status, "unknown")
        p = build_payload("abcd1234", 1, "SPY", "sell", qty=0.01)
        for bad in (True, 0.01, 1):
            with self.assertRaises(ValueError):
                assert_payload({**p, "qty": bad})
        with self.assertRaises(ValueError):
            build_payload("abcd1234", 1, "SPY", "sell", qty=True)


if __name__ == "__main__":
    unittest.main()
