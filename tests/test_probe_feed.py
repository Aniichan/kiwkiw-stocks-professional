"""Probe-only keras $100/simbol + feed Yahoo last-price fail-closed.

Hostile: config/env jahat, NaN/inf/negatif/overflow, mutasi sesudah validate,
payload/state tamper, feed stale/kosong/aneh. Nol jaringan (fetch diinjeksi);
fetch nyata read-only dijalankan operator via run_bot.py --feed-check.
"""
import json
import math
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot.client import assert_payload, build_payload
from bot.config import ENTRY_USD_HARD_CAP, Config
from bot.engine import Engine, MockTransport
from bot.feed import FeedBlocked, Quote, YahooChartFeed, validate_quote
from bot.strategy import plan_entry, rem_gate

UTC = timezone.utc
ENTRY_24 = datetime(2026, 12, 24, 17, 57, tzinfo=UTC)  # 12:57 ET early-close


def cfg(tmp, **kw):
    repo = Path(tmp) / "repo"
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    (repo / ".git" / "HEAD").write_text("abcd1234" + "0" * 32 + "\n")
    (repo / "PREDICTED.json").write_text('{"handle":"kiwkiw-stocks-professional","order":{"asset_class":"crypto","client_order_id":"mf1:abcdefghijklmnopqrstuvwxyz234567abcdefgh","limit_price":"1","qty":"0.0001","side":"buy","symbol":"BTC-USD","time_in_force":"gtc","type":"limit"},"receipt":{"agent_id":"agt_imgb6yestnsxkssw2ozvdlh2mq","placeholder":false}}')  # bind-fixture dummy
    base = dict(state_path=f"{tmp}/state.json", lock_path=f"{tmp}/bot.lock",
                kill_path=f"{tmp}/KILL", commit8="abcd1234",
                agent_handle="kiwkiw-stocks-professional", repo_root=str(repo),
                initial_equity=100000.0, probe_enabled=True,
                probe_usd_per_symbol=100.0, max_quote_age_s=300.0)
    return Config(**{**base, **kw})


def yahoo_body(symbol="SPY", price=734.44, prev=728.70, ts=None, **meta):
    m = {"symbol": symbol, "currency": "USD", "regularMarketPrice": price,
         "previousClose": prev,
         "regularMarketTime": int((ts or ENTRY_24).timestamp())}
    m.update(meta)
    return json.dumps({"chart": {"result": [{"meta": m}], "error": None}}).encode()


def yahoo_feed(now=ENTRY_24, **kw):
    def fetch(url):
        sym = url.split("/chart/")[1].split("?")[0]
        return 200, yahoo_body(symbol=sym, ts=now - timedelta(seconds=5), **kw)
    return YahooChartFeed(fetch=fetch)


class TestProbeCapPlan(unittest.TestCase):
    def test_kondisi_full_dulu_tetap_100(self):
        # rem 0 + vol sangat rendah + target/max_frac raksasa (mutasi jahat
        # sesudah validate): dulu $24.000/simbol, sekarang mentok $100.
        c = Config(probe_enabled=True, probe_usd_per_symbol=100.0,
                   realized_vol_ann=0.001, measured_rem_bps=0.0)
        c.target_vol_ann, c.max_frac, c.probe_usd_per_symbol = 100.0, 100.0, 24000.0
        plan, why = plan_entry(100000.0, c)
        self.assertEqual(plan, {"SPY": 100.0, "QQQ": 100.0})
        self.assertIn("probe-only", why)

    def test_probe_off_rem_rendah_flat_bukan_full(self):
        c = Config(probe_enabled=False, realized_vol_ann=0.01,
                   measured_rem_bps=0.0, probe_usd_per_symbol=100.0)
        self.assertEqual(plan_entry(100000.0, c)[0], {})
        self.assertEqual(rem_gate(0.0, 1.5, 3.0), "probe_only")  # tak ada "full"

    def test_nilai_jahat(self):
        for probe, want in [(100.0, 100.0), (100.01, 100.0), (1e308, 100.0),
                            (50.0, 50.0)]:
            c = Config(probe_enabled=True)
            c.probe_usd_per_symbol = probe
            self.assertEqual(plan_entry(100000.0, c)[0],
                             {"SPY": want, "QQQ": want}, probe)
        for probe in (math.nan, math.inf, -math.inf, -5.0, 0.0, True, "100", None):
            c = Config(probe_enabled=True)
            c.probe_usd_per_symbol = probe
            self.assertEqual(plan_entry(100000.0, c)[0], {}, repr(probe))
        for enabled in (1, "yes", None):
            c = Config(probe_enabled=True, probe_usd_per_symbol=100.0)
            c.probe_enabled = enabled
            self.assertEqual(plan_entry(100000.0, c)[0], {}, repr(enabled))
        for equity in (math.nan, math.inf, -100000.0, 0.0, True, "100000"):
            c = Config(probe_enabled=True, probe_usd_per_symbol=100.0)
            self.assertEqual(plan_entry(equity, c)[0], {}, repr(equity))
        c = Config(probe_enabled=True, probe_usd_per_symbol=100.0)
        self.assertEqual(plan_entry(1e308, c)[0], {"SPY": 100.0, "QQQ": 100.0})
        self.assertEqual(plan_entry(100.0, c)[0], {"SPY": 24.0, "QQQ": 24.0})

    def test_rem_jahat_flat(self):
        for rem in (math.nan, math.inf, -1.0, 3.0, 3.5, 1000.0):
            c = Config(probe_enabled=True, probe_usd_per_symbol=100.0)
            c.measured_rem_bps = rem
            self.assertEqual(plan_entry(100000.0, c)[0], {}, rem)


class TestProbeCapConfigEnvPayload(unittest.TestCase):
    def test_validate_cap_100_persis(self):
        Config(probe_usd_per_symbol=100.0).validate()
        for v in (100.01, 1000.0, 24000.0, math.nan, math.inf, -5.0, 0.0):
            with self.assertRaises(ValueError, msg=repr(v)):
                Config(probe_usd_per_symbol=v).validate()
        self.assertEqual(ENTRY_USD_HARD_CAP, 100.0)

    def test_env_jahat_ditolak_atau_diabaikan(self):
        for v in ("24000", "100.01", "nan", "inf", "-inf", "-5", "0",
                  "1e309", "abc", "1_000"):
            with mock.patch.dict(os.environ, {"BOT_PROBE_USD": v}):
                with self.assertRaises(ValueError, msg=v):
                    Config.from_env()
        env = {"BOT_PROBE": "1", "BOT_PROBE_USD": "100",
               "BOT_MAX_FRAC": "100", "BOT_TARGET_VOL": "100",
               "BOT_REALIZED_VOL": "0.0001", "BOT_MEASURED_REM_BPS": "0"}
        with mock.patch.dict(os.environ, env):
            c = Config.from_env()
        self.assertEqual(plan_entry(100000.0, c)[0], {"SPY": 100.0, "QQQ": 100.0})
        with mock.patch.dict(os.environ, {"BOT_MAX_QUOTE_AGE_S": "999999"}):
            with self.assertRaises(ValueError):
                Config.from_env()

    def test_payload_bentuk_dan_cap(self):
        p = build_payload("abcd1234", 1, "SPY", "buy", notional=100.0)
        self.assertEqual(p["notional"], "100.00")
        for kw in (dict(notional=100.01), dict(notional=24000.0),
                   dict(notional=math.inf), dict(notional=-5.0),
                   dict(qty=0.001), dict(qty=1000.0)):  # buy qty = selundupan
            with self.assertRaises(ValueError, msg=str(kw)):
                build_payload("abcd1234", 1, "SPY", "buy", **kw)
        with self.assertRaises(ValueError):  # sell wajib qty (exit penuh)
            build_payload("abcd1234", 1, "SPY", "sell", notional=50.0)
        # QC ronde3: sell qty raksasa ditolak cap keras 10 saham
        # (holding probe $100 mustahil 1000 saham); batas persis lolos.
        self.assertEqual(build_payload("abcd1234", 1, "SPY", "sell",
                                       qty=10.0)["qty"], "10")
        for q in (10.000000001, 1000.0, 999999.0):
            with self.assertRaises(ValueError, msg=str(q)):
                build_payload("abcd1234", 1, "SPY", "sell", qty=q)
        for tamper in ({"notional": "24000.00"}, {"notional": "100.01"},
                       {"notional": "inf"}, {"notional": "1_000"}):
            with self.assertRaises(ValueError, msg=str(tamper)):
                assert_payload({**p, **tamper})
        q = {k: v for k, v in p.items() if k != "notional"}
        with self.assertRaises(ValueError):
            assert_payload({**q, "qty": "1000"})


class TestProbeCapEngine(unittest.TestCase):
    def test_mutasi_sesudah_ctor_tetap_100(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport()
            e = Engine(cfg(tmp, dry_run=False), yahoo_feed(), t)
            e.cfg.probe_usd_per_symbol = 24000.0
            e.cfg.measured_rem_bps = 0.0
            e.cfg.realized_vol_ann = 0.0001
            e.cfg.max_frac = 100.0
            r = e.tick(ENTRY_24, 100000.0, [], [])
            self.assertEqual(r["action"], "sent_entry")
            self.assertEqual([p["notional"] for p in t.sent], ["100.00", "100.00"])
            self.assertTrue(all(float(p["notional"]) <= 100.0 for p in t.sent))

    def test_pending_tamper_24k_nol_kirim_halt(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = MockTransport()
            e = Engine(cfg(tmp, dry_run=False), yahoo_feed(), t)
            payload = {"client_order_id": "mf1.abcd1234.1", "symbol": "SPY",
                       "asset_class": "stock", "side": "buy", "type": "market",
                       "time_in_force": "day", "notional": "24000.00"}
            e.state["pending"]["mf1.abcd1234.1"] = {
                "payload": payload, "kind": "entry", "session": "2026-12-24",
                "sent": False, "attempts": 0, "quote_mid": 734.44}
            # mutasi in-memory (save_state pun menolak payload ini via
            # state.validate->assert_payload; resend guard lapis berikutnya)
            with self.assertRaises(ValueError):
                e._save()
            r = e.tick(ENTRY_24, 100000.0, [], [])
            self.assertEqual(t.sent, [])
            self.assertEqual(r["action"], "pending_cap_blocked")
            self.assertTrue(e.state["halted"])
        # tamper file state di disk: load = corrupt tombstone + halt, nol kirim
        with tempfile.TemporaryDirectory() as tmp:
            c = cfg(tmp, dry_run=False)
            e = Engine(c, yahoo_feed(), MockTransport())
            st = json.loads(Path(c.state_path).read_text()) \
                if Path(c.state_path).exists() else None
            if st is None:
                e._save()
                st = json.loads(Path(c.state_path).read_text())
            st["pending"]["mf1.abcd1234.1"] = {
                "payload": {"client_order_id": "mf1.abcd1234.1", "symbol": "SPY",
                            "asset_class": "stock", "side": "buy", "type": "market",
                            "time_in_force": "day", "notional": "24000.00"},
                "kind": "entry", "session": "2026-12-24", "sent": False,
                "attempts": 0, "quote_mid": 734.44}
            Path(c.state_path).write_text(json.dumps(st))
            t = MockTransport()
            e2 = Engine(c, yahoo_feed(), t)
            self.assertTrue(e2.state["halted"])
            r = e2.tick(ENTRY_24, 100000.0, [], [])
            self.assertEqual(t.sent, [])
            self.assertNotEqual(r["action"], "sent_entry")


class TestYahooFeedMock(unittest.TestCase):
    def test_parse_fresh_last_price(self):
        feed = yahoo_feed()
        quotes = feed.get_quotes(["SPY", "QQQ"])
        q = quotes["SPY"]
        self.assertEqual((q.kind, q.source, q.bid, q.ask),
                         ("last", "yahoo-chart-last", 734.44, 734.44))
        self.assertIsNone(validate_quote(q, ENTRY_24, 300.0, 20.0, 100.0, "SPY"))

    def test_stale_dan_masa_depan_ditolak_gate(self):
        stale = Quote("SPY", 734.44, 734.44, 0, 0,
                      ENTRY_24 - timedelta(seconds=301), kind="last")
        self.assertIn("stale", validate_quote(stale, ENTRY_24, 300.0, 20.0, 100.0))
        future = Quote("SPY", 734.44, 734.44, 0, 0,
                       ENTRY_24 + timedelta(seconds=60), kind="last")
        self.assertIn("masa depan",
                      validate_quote(future, ENTRY_24, 300.0, 20.0, 100.0))
        crossed = Quote("SPY", 735.0, 734.0, 0, 0, ENTRY_24, kind="last")
        self.assertIsNotNone(validate_quote(crossed, ENTRY_24, 300.0, 20.0, 100.0))
        weird = Quote("SPY", 734.44, 734.44, 0, 0, ENTRY_24, kind="magic")
        self.assertIsNotNone(validate_quote(weird, ENTRY_24, 300.0, 20.0, 100.0))

    def test_engine_entry_dengan_feed_yahoo_mock_dan_stale_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            e = Engine(cfg(tmp), yahoo_feed(), MockTransport())
            r = e.tick(ENTRY_24, 100000.0, [], [])
            self.assertEqual(r["action"], "dry_run_plan")
            self.assertEqual([p["notional"] for p in r["payloads"]],
                             ["100.00", "100.00"])
            self.assertTrue(any("last=$734.44" in x for x in r["log"]))
        with tempfile.TemporaryDirectory() as tmp:
            old = ENTRY_24 - timedelta(hours=11)  # seperti fetch saat market tutup
            e = Engine(cfg(tmp), yahoo_feed(now=old), MockTransport())
            r = e.tick(ENTRY_24, 100000.0, [], [])
            self.assertEqual(r["action"], "quote_gate")

    def test_feed_rusak_fail_closed(self):
        cases = [
            (500, yahoo_body()), (200, b""), (200, b"bukan json"),
            (200, b'{"chart":{"result":[]}}'),
            (200, yahoo_body(symbol="QQQ")),                 # simbol beda
            (200, yahoo_body(price=0)), (200, yahoo_body(price=-5)),
            (200, yahoo_body(price=2e6)), (200, yahoo_body(price="734")),
            (200, yahoo_body(price=900.0)),                  # deviasi >10%
            (200, yahoo_body(prev=None)), (200, yahoo_body(currency="EUR")),
            (200, yahoo_body(regularMarketTime=None)),
            (200, yahoo_body(regularMarketTime="kemarin")),
            (200, b'{"chart":{"result":[{"meta":{"symbol":"SPY",'
                  b'"currency":"USD","regularMarketPrice":NaN,'
                  b'"previousClose":728.7,"regularMarketTime":1798120000}}]}}'),
            (200, b"x" * (YahooChartFeed.MAX_BODY + 1)),
        ]
        for status, body in cases:
            feed = YahooChartFeed(fetch=lambda url, s=status, b=body: (s, b))
            with self.assertRaises(FeedBlocked, msg=f"{status} {body[:40]!r}"):
                feed.get_quotes(["SPY"])

        def boom(url):
            raise TimeoutError("timeout")
        with self.assertRaises(FeedBlocked):
            YahooChartFeed(fetch=boom).get_quotes(["SPY"])
        with self.assertRaises(FeedBlocked):  # simbol asing: fetch tak dipanggil
            YahooChartFeed(fetch=boom).get_quotes(["BTC-USD"])
        with self.assertRaises(FeedBlocked):
            YahooChartFeed(fetch=boom).get_quotes([])

    def test_satu_simbol_rusak_semua_blocked(self):
        def fetch(url):
            if "/QQQ" in url:
                return 503, b"down"
            return 200, yahoo_body(symbol="SPY", ts=ENTRY_24)
        with self.assertRaises(FeedBlocked):
            YahooChartFeed(fetch=fetch).get_quotes(["SPY", "QQQ"])


if __name__ == "__main__":
    unittest.main()
