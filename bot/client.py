"""Payload order saham + parsing venue + klasifikasi transport.

Venue terverifikasi QC read-only: SPY/QQQ stock, min_qty/qty_increment 1e-9,
price_increment 0.01. Notional buy saham + bentuk ack/filled BELUM teramati
(nol order) — parse defensif: angka rusak/NaN = unknown, bukan crash/fill palsu.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

from .config import (AGENT_ID, ASSET_CLASS, COMMIT8_RE, ENTRY_USD_HARD_CAP,
                     SELL_QTY_HARD_CAP, WHITELIST)

TAG_RE = re.compile(r"^mf1\.([0-9a-f]{8})\.(\d{1,18})$")  # M2: n raksasa ditolak, bukan crash int()
MAX_ORDER_N = 10**18 - 1  # F2: n terbesar yang muat TAG_RE (18 digit)
PAYLOAD_FIELDS = {"client_order_id", "symbol", "asset_class", "side", "type",
                  "time_in_force", "qty", "notional"}
MIN_QTY = 1e-9


class TransportReject(RuntimeError):
    """Reject terstruktur venue (4xx): order dipastikan tidak diterima."""
    def __init__(self, detail: dict):
        super().__init__(str(detail)[:300])
        self.detail = detail if isinstance(detail, dict) else {"error": str(detail)}


class TransportAmbiguous(RuntimeError):
    """Timeout/5xx/respons tak terbaca: order mungkin mendarat. Pending dipertahankan."""


def tag(commit8: str, n: int) -> str:
    if not COMMIT8_RE.match(str(commit8)) or isinstance(n, bool) \
            or not isinstance(n, int) or not 1 <= n <= MAX_ORDER_N:
        raise ValueError(f"tag rusak commit8={commit8!r} n={n!r}")
    return f"mf1.{commit8}.{n}"


def unwrap_order(o):
    """Ack/order terbungkus {"order": {...}} dikenali (H3). Bungkus hanya
    dipakai bila level atas tidak punya client_order_id/status sendiri;
    cid atas yang beda dari cid dalam = tidak dipercaya (kembalikan atas,
    biar mismatch terdeteksi, bukan ditutupi bungkus)."""
    if not isinstance(o, dict):
        return o
    inner = o.get("order")
    if isinstance(inner, dict) and "client_order_id" not in o and "status" not in o:
        return inner
    return o


def max_tagged_n(orders, commit8: str) -> int:
    ns = []
    for o in orders or []:
        o = unwrap_order(o)
        if not isinstance(o, dict):
            continue
        cid = o.get("client_order_id", "")
        if not isinstance(cid, str) or len(cid) > 64:  # M2: cid panjang jahat = abaikan
            continue
        m = TAG_RE.match(cid)
        if m and m.group(1) == commit8 and len(m.group(2)) <= 18:
            ns.append(int(m.group(2)))
    return max(ns, default=0)


def _pos_finite(name, v):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0:
        raise ValueError(f"{name} wajib angka finite > 0, dapat {v!r}")
    return float(v)


def build_payload(commit8: str, n: int, symbol: str, side: str,
                  qty: float | None = None, notional: float | None = None) -> dict:
    if symbol not in WHITELIST:
        raise ValueError(f"simbol {symbol} di luar whitelist {WHITELIST} (purity)")
    if side not in ("buy", "sell"):
        raise ValueError("side wajib buy/sell")
    if (qty is None) == (notional is None):
        raise ValueError("tepat satu dari qty/notional")
    # Bentuk payload terkunci probe-only: buy WAJIB notional <= $100 (buy qty
    # bisa menyelundupkan nilai besar tanpa harga = dilarang), sell WAJIB qty
    # (exit penuh holding, tidak ter-cap notional).
    if side == "buy" and qty is not None:
        raise ValueError("buy qty dilarang: entry probe-only wajib notional <= $100")
    if side == "sell" and notional is not None:
        raise ValueError("sell notional dilarang: exit wajib qty holding penuh")
    p = {"client_order_id": tag(commit8, n), "symbol": symbol,
         "asset_class": ASSET_CLASS, "side": side, "type": "market",
         "time_in_force": "day"}
    if qty is not None:
        q = _pos_finite("qty", qty)
        if q < MIN_QTY:
            raise ValueError(f"qty {q} di bawah min_qty venue {MIN_QTY}")
        s = f"{q:.9f}".rstrip("0").rstrip(".")
        if not s or float(s) <= 0:
            raise ValueError(f"qty {q} terformat nol")
        p["qty"] = s
    else:
        v = _pos_finite("notional", notional)
        if v > ENTRY_USD_HARD_CAP:
            raise ValueError(
                f"notional buy ${v} > cap probe-only keras ${ENTRY_USD_HARD_CAP:.0f}/simbol")
        s = f"{v:.2f}"
        if float(s) <= 0:
            raise ValueError(f"notional {v} terformat nol")
        p["notional"] = s
    assert_payload(p)
    return p


def assert_payload(p: dict) -> None:
    """Gerbang payload + normalisasi kanonis qty/notional (fix E8).

    String licik yang nilainya sah (" 100 ", "+100", "1e2", "1_00",
    qty "1_0"/"1e-2") TIDAK dikirim apa adanya (risiko venue reject):
    ditulis ulang in-place ke bentuk kanonis build_payload
    (notional 2 desimal "100.00", qty maks 9 desimal tanpa nol ekor)
    sebelum cap dicek ulang. Nilai di luar cap/min tetap ValueError."""
    if not isinstance(p, dict):
        raise ValueError("payload wajib dict")
    extra = set(p) - PAYLOAD_FIELDS
    if extra:
        raise ValueError(f"field asing ditolak {sorted(extra)}")
    if p.get("asset_class") != ASSET_CLASS:
        raise ValueError("asset_class wajib stock")
    if p.get("symbol") not in WHITELIST:
        raise ValueError("simbol di luar whitelist")
    if p.get("side") not in ("buy", "sell") or p.get("type") != "market":
        raise ValueError("side/type rusak")
    if p.get("time_in_force") != "day":
        raise ValueError("TIF wajib day untuk order race saham")
    if not TAG_RE.match(str(p.get("client_order_id", ""))):
        raise ValueError("client_order_id wajib mf1.<commit8>.<n> (tag 100%)")
    has_q, has_n = "qty" in p, "notional" in p
    if has_q == has_n:
        raise ValueError("tepat satu qty/notional")
    if p.get("side") == "buy" and has_q:
        raise ValueError("buy qty dilarang: entry probe-only wajib notional <= $100")
    if p.get("side") == "sell" and has_n:
        raise ValueError("sell notional dilarang: exit wajib qty holding penuh")
    for k in ("qty", "notional"):
        if k in p:
            if not isinstance(p[k], str):  # M3: qty True/1 numerik bukan bentuk payload sah
                raise ValueError(f"{k} wajib string desimal, dapat {p[k]!r}")
            try:
                v = float(p[k])
            except (TypeError, ValueError):
                raise ValueError(f"{k} non-numerik {p[k]!r}") from None
            if not math.isfinite(v) or v <= 0 or str(p[k]).strip().lower() in ("nan", "inf", "-inf"):
                raise ValueError(f"{k} wajib finite > 0, dapat {p[k]!r}")
            if k == "qty" and v < MIN_QTY:
                raise ValueError("qty di bawah min_qty venue")
            if k == "qty" and v > SELL_QTY_HARD_CAP:
                raise ValueError(
                    f"sell qty {v} > cap keras {SELL_QTY_HARD_CAP:g} saham "
                    "(holding probe $100 mustahil sebesar itu: tamper)")
            if k == "notional" and v > ENTRY_USD_HARD_CAP:
                raise ValueError(
                    f"notional buy ${v} > cap probe-only keras "
                    f"${ENTRY_USD_HARD_CAP:.0f}/simbol")
            # E8: normalisasi kanonis in-place, lalu cap/min dicek ulang
            # pada nilai terformat (pembulatan tidak boleh tembus cap).
            if k == "notional":
                s = f"{v:.2f}"
                if float(s) <= 0 or float(s) > ENTRY_USD_HARD_CAP:
                    raise ValueError(f"notional {p[k]!r} terformat {s} di luar cap/min")
            else:
                s = f"{v:.9f}".rstrip("0").rstrip(".")
                if not s or float(s) < MIN_QTY or float(s) > SELL_QTY_HARD_CAP:
                    raise ValueError(f"qty {p[k]!r} terformat {s!r} di luar cap/min")
            p[k] = s


@dataclass
class OrderView:
    client_order_id: str
    status: str
    filled_qty: float = 0.0
    filled_notional: float = 0.0
    fee: float = 0.0


def _num(o, k):
    v = o.get(k)
    if v is None or v == "" or isinstance(v, bool):  # M3: filled_qty True != 1
        return float("nan") if isinstance(v, bool) else None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return float("nan")
    return f


def parse_order(o: dict) -> OrderView:
    """Angka rusak/negatif/NaN atau filled tanpa filled_qty = unknown (jangan percaya)."""
    o = unwrap_order(o)
    if not isinstance(o, dict):
        return OrderView("", "unknown")
    raw = str(o.get("status", "")).lower()
    status = {"filled": "filled", "partially_filled": "partial", "partial": "partial",
              "open": "open", "new": "open", "accepted": "open",
              "rejected": "rejected", "cancelled": "cancelled", "canceled": "cancelled",
              "expired": "cancelled"}.get(raw, "unknown")
    fq, fn, fee = _num(o, "filled_qty"), _num(o, "filled_notional"), _num(o, "fee")
    for v in (fq, fn, fee):
        if v is not None and (not math.isfinite(v) or v < 0):
            status = "unknown"
    if status == "filled" and (fq is None or fq <= 0):
        status = "unknown"
    if status == "partial" and (fq is None or fq <= 0):
        status = "unknown"
    return OrderView(str(o.get("client_order_id", "")), status,
                     fq or 0.0, fn or 0.0, fee or 0.0)


def classify_reject(err: dict) -> str:
    """Hanya kode terstruktur persis; teks bebas tidak diklasifikasi session_closed."""
    if not isinstance(err, dict):
        return "rejected"
    code = str(err.get("code") or "").lower()
    inner = err.get("error")
    if not code and isinstance(inner, dict):
        code = str(inner.get("code") or "").lower()
    status = err.get("status")
    if isinstance(status, bool):
        status = None
    # M1: 408 timeout = order mungkin mendarat; 429 = belum tentu ditolak
    # permanen. Dua-duanya JANGAN pop pending (retry id sama tick berikut).
    if status == 408 or code in ("request_timeout", "timeout", "gateway_timeout"):
        return "timeout_ambiguous"
    if code in ("rate_limited", "too_many_requests") or status == 429:
        return "rate_limited"
    if code in ("session_closed", "extended_hours_limit_only", "market_closed"):
        return "session_closed"
    return "rejected"


def extract_account_agent_id(account) -> str | None:
    """agent_id dari respons account venue (H6). Bentuk persis belum
    teramati; terima agent_id/agentId di atas, terbungkus
    {"agent": {"id"|"agent_id": ...}} atau {"data"/"account": {...}}.
    Tidak ketemu = None = mismatch fail-closed, bukan dianggap cocok."""
    if not isinstance(account, dict):
        return None
    # X6 anti cherry-pick: SEMUA agent_id/agentId yang hadir (atas maupun
    # terbungkus) wajib string non-kosong dan sepakat; satu saja rusak/
    # beda = None fail-closed, bukan ditutupi nested yang benar.
    found = []

    def collect(node, depth):
        if depth > 4 or not isinstance(node, dict):
            return True
        for k in ("agent_id", "agentId"):
            if k in node:
                v = node[k]
                if not isinstance(v, str) or not v:
                    return False
                found.append(v)
        for k in ("agent", "data", "account"):
            inner = node.get(k)
            if isinstance(inner, dict):
                if k == "agent" and "id" in inner:
                    v = inner["id"]
                    if not isinstance(v, str) or not v:
                        return False
                    found.append(v)
                if not collect(inner, depth + 1):
                    return False
        return True

    if not collect(account, 0) or not found or len(set(found)) != 1:
        return None
    return found[0]


def account_identity_ok(account, expected: str = AGENT_ID) -> bool:
    return extract_account_agent_id(account) == expected
