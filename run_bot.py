#!/usr/bin/env python3
"""Runner operator (bukan grader). Dry-run default, PROBE-ONLY keras $100/simbol.

Cek feed dulu di open sesi (read-only, nol order, ukur age/latency Yahoo):
  python3 run_bot.py --feed-check

Live probe contoh (sesudah commit final beku, BOT_COMMIT8 = HEAD8 final):
  BOT_DRY_RUN=0 BOT_COMMIT8=<HEAD8> BOT_AGENT_HANDLE=kiwkiw-stocks-professional \
  BOT_PROBE=1 BOT_PROBE_USD=100 python3 run_bot.py --live --loop 20

Fix QC ronde2 di runner:
- H4 loop tahan gagal fetch/tick (satu gagal != runner mati); `now`
  diambil SESUDAH fetch venue, dan engine mengecek ulang jam segar
  (clock nyata) sebelum kirim.
- H5 lock dipegang seumur proses runner; runner kedua gagal cepat.
  operator unhalt/drop-pending ikut lock: stop runner dulu.
- H6 account agent_id diverifikasi tiap tick live sebelum order
  (ronde4: tidak di-cache seumur proses); mismatch = halt + runner
  berhenti. Account fetch gagal = equity NaN dan engine fetch ulang
  sebelum kirim; tetap gagal = nol kirim tick itu (bukan halt).
Feed default Yahoo chart last-price tanpa key (bot/feed.py); --feed blocked
mematikan entry (exit tetap jalan). Age gate feed Yahoo default 300dtk bila
BOT_MAX_QUOTE_AGE_S tidak diset. BOT_PROBE_USD > 100 = startup ditolak.
Nol key dibaca dari env/file oleh bot ini.
Operator: --unhalt "UNHALT predicted-stocks-week-01"
          --drop-pending mf1.<commit8>.<n> "DROP <cid> VENUE-ABSENT-VERIFIED"
"""
from __future__ import annotations

import argparse
import json
import math
import os
import time
from datetime import datetime, timezone

from bot.config import WHITELIST, Config
from bot.engine import Engine
from bot.feed import FeedBlocked, LiveFeedBlocked, YahooChartFeed, validate_quote
from bot.lock import Lock
from bot.venue import VenueClient

YAHOO_DEFAULT_MAX_AGE_S = 300.0


def feed_check(max_age_s: float) -> int:
    """Fetch nyata read-only SPY/QQQ; cetak last/age/latency; nol order."""
    feed = YahooChartFeed()
    now = datetime.now(timezone.utc)
    try:
        quotes = feed.get_quotes(WHITELIST)
    except FeedBlocked as e:
        print(json.dumps({"feed": feed.name, "ok": False, "error": str(e)}))
        return 3
    rows, ok = {}, True
    for s, q in quotes.items():
        bad = validate_quote(q, now, max_age_s, 20.0, 100.0, expected_symbol=s)
        rows[s] = {"last": q.mid, "ts_utc": q.ts.isoformat(),
                   "age_s": round((now - q.ts).total_seconds(), 1),
                   "fetch_latency_s": round(feed.last_latency_s.get(s, -1), 3),
                   "kind": q.kind, "source": q.source,
                   "gate": bad or "lolos"}
        ok = ok and bad is None
    print(json.dumps({"feed": feed.name, "ok": ok, "max_age_s": max_age_s,
                      "checked_utc": now.isoformat(), "quotes": rows}, indent=2))
    return 0 if ok else 3


def parse_equity(account) -> float:
    """Equity venue defensif: bool/NaN/inf/teks rusak = NaN (buy blokir,
    exit tetap jalan di engine), bukan crash runner."""
    if not isinstance(account, dict):
        return float("nan")
    for k in ("equity", "cash"):
        v = account.get(k)
        if isinstance(v, bool) or v is None or v == "":
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            return float("nan")
        return f if math.isfinite(f) and f > 0 else float("nan")
    return float("nan")


def run_loop(engine, venue, cfg, live: bool, loop_s: int,
             sleep_fn=time.sleep, now_fn=lambda: datetime.now(timezone.utc),
             max_ticks: int | None = None, emit=print) -> int:
    """Loop tahan gagal (H4). Return 0 selesai, 3 gagal sekali-jalan,
    4 account mismatch (halt). Loop mode: gagal fetch/tick dicatat lalu
    lanjut tick berikut, bukan mati."""
    ticks = 0
    while True:
        ticks += 1
        try:
            if live:
                account = None
                try:
                    account = venue.account()
                except Exception as e:
                    emit(json.dumps({"action": "account_fetch_failed",
                                     "error": f"{type(e).__name__}: {e}",
                                     "note": "equity NaN; engine fetch ulang "
                                             "identitas sebelum kirim, gagal "
                                             "= nol kirim tick ini"}))
                equity = parse_equity(account)
                positions = venue.positions()
                orders = venue.orders_all()
            else:
                account, equity, positions, orders = None, cfg.initial_equity, [], []
            now = now_fn()  # H4: now sesudah fetch, bukan sebelum
            result = engine.tick(now, equity, positions, orders, account=account)
            emit(json.dumps(result, indent=2, default=str))
            if result.get("action") == "account_mismatch_halted":
                return 4
        except KeyboardInterrupt:
            raise
        except Exception as e:
            emit(json.dumps({"action": "tick_failed",
                             "error": f"{type(e).__name__}: {e}",
                             "note": "loop lanjut tick berikut" if loop_s
                                     else "sekali-jalan gagal"}))
            if not loop_s:
                return 3
        if not loop_s or (max_ticks is not None and ticks >= max_ticks):
            return 0
        sleep_fn(loop_s)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="wajib BOT_DRY_RUN=0 juga")
    ap.add_argument("--loop", type=int, default=0, help="detik antar tick; 0 = sekali")
    ap.add_argument("--feed", choices=("yahoo", "blocked"), default="yahoo")
    ap.add_argument("--feed-check", action="store_true",
                    help="fetch feed read-only lalu keluar (nol order)")
    ap.add_argument("--unhalt")
    ap.add_argument("--drop-pending", nargs=2, metavar=("CID", "CONFIRM"))
    args = ap.parse_args()

    cfg = Config.from_env()
    if args.feed == "yahoo" and "BOT_MAX_QUOTE_AGE_S" not in os.environ:
        cfg.max_quote_age_s = YAHOO_DEFAULT_MAX_AGE_S
        cfg.validate()
    if args.feed_check:
        return feed_check(cfg.max_quote_age_s)
    if args.live and cfg.dry_run:
        print("TOLAK: --live tapi BOT_DRY_RUN bukan 0")
        return 2
    if not args.live and not cfg.dry_run:
        print("TOLAK: BOT_DRY_RUN=0 tanpa --live eksplisit")
        return 2
    venue = VenueClient()
    feed = YahooChartFeed() if args.feed == "yahoo" else LiveFeedBlocked()
    if args.unhalt or args.drop_pending:
        # Operator op ikut lock sejak sebelum konstruksi engine (H5);
        # runner hidup memegang lock = ditolak, stop runner dulu.
        op_lock = Lock(cfg.lock_path)
        if not op_lock.acquire():
            print("TOLAK: lock dipegang runner/proses lain; stop runner dulu")
            return 5
        try:
            engine = Engine(cfg, feed=feed, transport=None,
                            process_lock=op_lock)
            print(engine.operator_unhalt(args.unhalt) if args.unhalt
                  else engine.operator_drop_pending(*args.drop_pending))
        except RuntimeError as e:
            print(f"TOLAK: {e}")
            return 5
        finally:
            op_lock.release()
        return 0
    process_lock = Lock(cfg.lock_path)  # H5: seumur proses runner
    if not process_lock.acquire():
        print("TOLAK: runner/proses lain memegang lock; nol tick, nol order")
        return 5
    try:
        engine = Engine(cfg, feed=feed,
                        transport=venue if args.live else None,
                        clock=lambda: datetime.now(timezone.utc),
                        process_lock=process_lock)
        print(json.dumps({**cfg.summary(), "feed": feed.name}, indent=2))
        return run_loop(engine, venue, cfg, live=args.live, loop_s=args.loop)
    finally:
        process_lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
