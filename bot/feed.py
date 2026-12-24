"""Feed saham: Yahoo chart last-price (gratis, tanpa key) + mock + interface key.

Venue tidak mengirim market data. Sumber publik diuji nyata dari VM operator
2026-12-24 14:50 WIB (market tutup): Stooq = halaman JS-verify/404 (diblokir),
Nasdaq api.nasdaq.com = timeout 15dtk x2, Yahoo v7 quote = Unauthorized
(butuh crumb), Yahoo v8 chart = JALAN tanpa key (meta regularMarketPrice +
regularMarketTime). Jadi feed live = YahooChartFeed di bawah.

Jujur soal batasnya: ini LAST PRICE, bukan quote bid/ask — bid/ask/depth
TIDAK terukur dari sumber ini dan tidak dikarang (Quote.kind="last",
bid=ask=last, spread/depth gate dilewati khusus kind ini; freshness +
sanity harga tetap fail-closed). Endpoint Yahoo tidak resmi/tidak
terdokumentasi publik; lisensi/ToS Yahoo tidak memberi hak redistribusi
atau jaminan SLA — dipakai read-only volume rendah (1 fetch/simbol/tick)
untuk probe paper $100, bukan produk data. Delay saat sesi BELUM terukur
(pengukuran pertama wajib di open sesi, lihat README --feed-check);
age gate fail-closed bila timestamp lebih tua dari cap operator.
Alpaca IEX/Tiingo tetap interface injeksi (butuh key vault, belum ada).
"""
from __future__ import annotations

import json
import math
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone

from .config import WHITELIST


class FeedBlocked(RuntimeError):
    pass


@dataclass
class Quote:
    symbol: str
    bid: float
    ask: float
    bid_size: float = 0.0
    ask_size: float = 0.0
    ts: datetime | None = None
    kind: str = "quote"   # "quote" = bid/ask asli; "last" = last price saja
    source: str = ""

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2

    @property
    def spread_bps(self) -> float:
        if not (math.isfinite(self.bid) and math.isfinite(self.ask)) or self.mid <= 0:
            return float("inf")
        return (self.ask - self.bid) / self.mid * 1e4


def validate_quote(q: Quote, now: datetime, max_age_s: float, max_spread_bps: float,
                   order_usd: float, expected_symbol: str | None = None) -> str | None:
    """None = lolos. NaN/inf/simbol salah/ts naive/masa depan = tolak (fix QC H4)."""
    if expected_symbol is not None and q.symbol != expected_symbol:
        return f"quote simbol {q.symbol!r} != {expected_symbol!r}"
    for name, v in (("bid", q.bid), ("ask", q.ask), ("bid_size", q.bid_size),
                    ("ask_size", q.ask_size), ("order_usd", order_usd)):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            return f"quote {name} non-finite {v!r}"
    if q.kind not in ("quote", "last"):
        return f"quote kind tak dikenal {q.kind!r}"
    if q.kind == "last":
        if q.bid != q.ask or q.bid <= 0:
            return "last-price invalid (bid wajib == ask == last > 0)"
    elif q.bid <= 0 or q.ask <= 0 or q.bid >= q.ask or q.bid_size < 0 or q.ask_size < 0:
        return "quote crossed/invalid"
    if order_usd <= 0:
        return "order_usd invalid"
    if q.ts is None:
        return "quote tanpa timestamp = stale tak terdeteksi, tolak"
    if q.ts.tzinfo is None or now.tzinfo is None:
        return "timestamp naive ditolak"
    age = (now - q.ts).total_seconds()
    if age < -2:
        return f"quote dari masa depan {age:.0f}s"
    if age > max_age_s:
        return f"quote stale {age:.0f}s > {max_age_s:.0f}s"
    if q.kind == "last":
        # Spread/depth tidak terukur dari feed last-price: dilewati secara
        # eksplisit (bukan dianggap 0/aman), freshness+sanity di atas tetap
        # fail-closed. Order probe maks $100/simbol (cap keras di client).
        return None
    if not math.isfinite(q.spread_bps) or q.spread_bps > max_spread_bps:
        return f"spread {q.spread_bps:.1f}bps > {max_spread_bps:.0f}bps"
    depth_usd = min(q.bid_size * q.bid, q.ask_size * q.ask)
    if depth_usd < order_usd:
        return f"depth ${depth_usd:.0f} < order ${order_usd:.0f}"
    return None


class MockFeed:
    def __init__(self, quotes: dict[str, Quote]):
        self.quotes = quotes

    def get_quotes(self, symbols) -> dict[str, Quote]:
        missing = [s for s in symbols if s not in self.quotes]
        if missing:
            raise FeedBlocked(f"mock feed simbol hilang {missing} = nol order tick ini")
        return {s: self.quotes[s] for s in symbols}


class _InjectedLiveFeed:
    """Interface live: fetcher(symbol)->Quote wajib diinjeksi sesudah key vault ada."""
    name = "live"

    def __init__(self, fetcher=None):
        self.fetcher = fetcher

    def get_quotes(self, symbols) -> dict[str, Quote]:
        if self.fetcher is None:
            raise FeedBlocked(
                f"BLOCKER feed {self.name}: key belum ada di Secure Vault dan "
                "endpoint belum diverifikasi; entry nol order (exit tetap jalan "
                "tanpa quote gate di engine)")
        out = {}
        for s in symbols:
            q = self.fetcher(s)
            if not isinstance(q, Quote) or q.symbol != s:
                raise FeedBlocked(f"feed {self.name} quote simbol salah untuk {s}")
            out[s] = q
        return out


class AlpacaIexFeed(_InjectedLiveFeed):
    name = "Alpaca IEX"


class TiingoFeed(_InjectedLiveFeed):
    name = "Tiingo"


class LiveFeedBlocked(_InjectedLiveFeed):
    name = "live (belum dipilih)"


class YahooChartFeed:
    """Last price SPY/QQQ dari Yahoo v8 chart, tanpa key, fail-closed.

    fetch(url)->(status, bytes) diinjeksi untuk tes; default urllib host
    terkunci query1.finance.yahoo.com, redirect ditolak, timeout 8dtk,
    body maks 2MB. Semua simbol wajib lolos parse+sanity atau FeedBlocked
    (all-or-nothing: satu simbol rusak = nol entry tick ini).
    Sanity aneh = blocked: simbol meta beda, currency bukan USD, harga
    non-finite/<=0/>1e6, deviasi >10% dari previousClose, timestamp
    hilang/bukan int/di masa depan jauh, JSON rusak/NaN literal.
    """

    name = "yahoo-chart-last"
    HOST = "query1.finance.yahoo.com"
    MAX_BODY = 2_000_000
    MAX_DEV_PREV_CLOSE = 0.10

    def __init__(self, fetch=None, timeout_s: float = 8.0):
        self.fetch = fetch or self._default_fetch
        self.timeout_s = timeout_s
        self.last_latency_s: dict[str, float] = {}
        self.last_age_s: dict[str, float] = {}

    def _url(self, symbol: str) -> str:
        return (f"https://{self.HOST}/v8/finance/chart/{symbol}"
                "?interval=1m&range=1d")

    def _default_fetch(self, url: str):
        if not url.startswith(f"https://{self.HOST}/"):
            raise FeedBlocked(f"feed host di luar kunci: {url[:60]}")

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a):
                raise FeedBlocked("feed redirect ditolak (host terkunci)")

        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) KiwkiwStocks/1.0",
            "Accept": "application/json"})
        opener = urllib.request.build_opener(NoRedirect())
        try:
            with opener.open(req, timeout=self.timeout_s) as resp:
                return resp.status, resp.read(self.MAX_BODY + 1)
        except FeedBlocked:
            raise
        except Exception as e:
            raise FeedBlocked(f"feed fetch gagal {type(e).__name__}: {e}") from e

    def _parse(self, symbol: str, status, body) -> Quote:
        if status != 200:
            raise FeedBlocked(f"feed {symbol} HTTP {status}")
        if not body or len(body) > self.MAX_BODY:
            raise FeedBlocked(f"feed {symbol} body kosong/terlalu besar "
                              f"({0 if not body else len(body)}B)")
        try:
            data = json.loads(
                body,
                parse_constant=lambda c: (_ for _ in ()).throw(
                    ValueError(f"konstanta JSON terlarang {c}")))
            meta = data["chart"]["result"][0]["meta"]
        except Exception as e:
            raise FeedBlocked(f"feed {symbol} JSON/meta rusak: {e}") from e
        if not isinstance(meta, dict):
            raise FeedBlocked(f"feed {symbol} meta bukan dict")
        if meta.get("symbol") != symbol:
            raise FeedBlocked(f"feed meta simbol {meta.get('symbol')!r} != {symbol}")
        if meta.get("currency") != "USD":
            raise FeedBlocked(f"feed {symbol} currency {meta.get('currency')!r} != USD")
        price = meta.get("regularMarketPrice")
        if isinstance(price, bool) or not isinstance(price, (int, float)) \
                or not math.isfinite(price) or not 0 < price <= 1e6:
            raise FeedBlocked(f"feed {symbol} harga aneh {price!r}")
        prev = meta.get("previousClose") or meta.get("chartPreviousClose")
        if isinstance(prev, bool) or not isinstance(prev, (int, float)) \
                or not math.isfinite(prev) or prev <= 0:
            raise FeedBlocked(f"feed {symbol} previousClose hilang/aneh {prev!r}")
        if abs(price / prev - 1) > self.MAX_DEV_PREV_CLOSE:
            raise FeedBlocked(
                f"feed {symbol} harga {price} deviasi "
                f"{abs(price / prev - 1):.1%} dari prevClose {prev} = aneh, blocked")
        ts_raw = meta.get("regularMarketTime")
        if isinstance(ts_raw, bool) or not isinstance(ts_raw, int) or ts_raw <= 0:
            raise FeedBlocked(f"feed {symbol} regularMarketTime hilang/aneh {ts_raw!r}")
        ts = datetime.fromtimestamp(ts_raw, tz=timezone.utc)
        return Quote(symbol, float(price), float(price), 0.0, 0.0, ts,
                     kind="last", source=self.name)

    def get_quotes(self, symbols) -> dict[str, Quote]:
        symbols = list(symbols)
        bad = [s for s in symbols if s not in WHITELIST]
        if bad or not symbols:
            raise FeedBlocked(f"feed simbol di luar whitelist {bad or symbols}")
        out = {}
        for s in symbols:
            t0 = time.monotonic()
            try:
                status, body = self.fetch(self._url(s))
            except FeedBlocked:
                raise
            except Exception as e:
                raise FeedBlocked(f"feed {s} fetch gagal {type(e).__name__}: {e}") from e
            self.last_latency_s[s] = time.monotonic() - t0
            q = self._parse(s, status, body)
            self.last_age_s[s] = (datetime.now(timezone.utc) - q.ts).total_seconds()
            out[s] = q
        return out
