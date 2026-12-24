"""State v2 atomik + tombstone corrupt + journal pending.

Validate penuh (fix QC H5): tipe salah di field mana pun = corrupt -> tombstone
unik (bukti lama tidak ditimpa) + halt, bukan crash-loop tiap tick.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path

from .calendar_nyse import SESSIONS
from .client import MAX_ORDER_N, TAG_RE, assert_payload
from .config import COMMIT8_RE, ENTRY_USD_HARD_CAP, RACE_SLUG, WHITELIST

RACE_SESSION_DATES = tuple(s.date for s in SESSIONS)
_SESSION_CLOSE = {s.date: s.close_utc.isoformat() for s in SESSIONS}
_KIND_SIDE = {"entry": "buy", "exit": "sell", "forced_exit": "sell"}

VERSION = 2
PENDING_KINDS = ("entry", "exit", "forced_exit")


def default_state(commit8: str = "00000000", agent_handle: str = "") -> dict:
    return {"version": VERSION, "race_slug": RACE_SLUG, "commit8": commit8,
            "agent_handle": agent_handle, "next_order_n": 1,
            "pending": {}, "quarantined_pending": {}, "fills_by_session": {},
            "reject_streak": 0, "halted": False, "halt_reason": "",
            "halt_scope": "all",  # all | entry (kill-loss: exit tetap boleh)
            "peak_equity": None, "cum_pnl_frac": 0.0,
            "entry_equity": None, "measured_rem_bps": None, "rem_samples_bps": [],
            "recovered_from_corrupt": False, "history": []}


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _finite_or_none(v):
    return v is None or (isinstance(v, (int, float)) and not isinstance(v, bool)
                         and math.isfinite(v))


def validate_pending(pending, commit8=None, next_order_n=None) -> None:
    """Invariant journal pending (fix QC ronde3 state-tamper).

    - Maks 1 pending per simbol: duplikat entry $100+$100/simbol (total
      $200) dan buy+sell simbol sama ditolak, bukan di-resend dua-duanya.
    - kind wajib cocok side (entry=buy, exit/forced_exit=sell).
    - session wajib tanggal sesi race persis: session 9999/non-sesi yang
      tidak pernah expiry (softlock pending_block selamanya) ditolak.
    - cid wajib tag commit state dan n < next_order_n (anti tabrakan n).
    - sell qty raksasa ditolak assert_payload (SELL_QTY_HARD_CAP).
    """
    if not isinstance(pending, dict):
        raise ValueError("pending rusak")
    if len(pending) > len(WHITELIST):
        raise ValueError(f"pending {len(pending)} > {len(WHITELIST)} simbol whitelist")
    seen_symbol, buy_usd = {}, {}
    for cid, p in pending.items():
        if not isinstance(p, dict):
            raise ValueError(f"pending {cid} rusak")
        payload = p.get("payload")
        if not isinstance(payload, dict) or payload.get("client_order_id") != cid:
            raise ValueError(f"pending {cid} tidak konsisten")
        assert_payload(payload)  # simbol asing/crypto/cap/sell-raksasa = corrupt
        m = TAG_RE.match(str(cid))
        if not m:
            raise ValueError(f"pending {cid} cid rusak")
        if commit8 is not None and m.group(1) != commit8:
            raise ValueError(f"pending {cid} commit tag != commit state {commit8}")
        if next_order_n is not None and int(m.group(2)) >= next_order_n:
            raise ValueError(f"pending {cid} n >= next_order_n {next_order_n}")
        kind = p.get("kind")
        if kind not in PENDING_KINDS:
            raise ValueError(f"pending {cid} kind rusak")
        if payload.get("side") != _KIND_SIDE[kind]:
            raise ValueError(f"pending {cid} kind {kind} != side {payload.get('side')}")
        symbol = payload["symbol"]
        if symbol in seen_symbol:
            raise ValueError(
                f"pending duplikat simbol {symbol}: {seen_symbol[symbol]} + {cid} "
                "(maks 1 pending/simbol, anti $200/simbol)")
        seen_symbol[symbol] = cid
        if payload["side"] == "buy":
            buy_usd[symbol] = buy_usd.get(symbol, 0.0) + float(payload["notional"])
            if buy_usd[symbol] > ENTRY_USD_HARD_CAP:
                raise ValueError(f"pending buy {symbol} total > cap probe-only")
        session = p.get("session")
        if session not in RACE_SESSION_DATES:
            raise ValueError(
                f"pending {cid} session {session!r} bukan sesi race "
                f"{RACE_SESSION_DATES} (anti softlock session 9999)")
        if "sent" in p and not isinstance(p["sent"], bool):
            raise ValueError(f"pending {cid} sent rusak")
        if "attempts" in p and (not _is_int(p["attempts"]) or p["attempts"] < 0):
            raise ValueError(f"pending {cid} attempts rusak")
        if "quote_mid" in p and (not _finite_or_none(p["quote_mid"])
                                 or (p["quote_mid"] is not None and p["quote_mid"] <= 0)):
            raise ValueError(f"pending {cid} quote_mid rusak")
        if "session_close_utc" in p and p["session_close_utc"] != _SESSION_CLOSE[session]:
            raise ValueError(f"pending {cid} session_close_utc tidak cocok sesi {session}")


def validate(st: dict) -> None:
    if not isinstance(st, dict):
        raise ValueError("state wajib dict")
    # Field baru boleh absen di state lama -> diisi default saat load; yang ada wajib benar.
    if st.get("version") != VERSION or isinstance(st.get("version"), bool):
        raise ValueError(f"state version {st.get('version')} != {VERSION}")
    if st.get("race_slug") != RACE_SLUG:
        raise ValueError("state race lain ditolak")
    if not COMMIT8_RE.match(str(st.get("commit8", ""))):
        raise ValueError("state commit8 rusak")
    if not isinstance(st.get("agent_handle"), str):
        raise ValueError("state agent_handle rusak")
    if not _is_int(st.get("next_order_n")) \
            or not 1 <= st["next_order_n"] <= MAX_ORDER_N:
        # F2: 10^18 (19 digit) tidak muat cid TAG_RE = corrupt/halt,
        # bukan crash ValueError tiap tick plan.
        raise ValueError(f"next_order_n rusak/di luar 1..{MAX_ORDER_N}")
    validate_pending(st.get("pending"), commit8=st.get("commit8"),
                     next_order_n=st["next_order_n"])
    quar = st.get("quarantined_pending", {})
    if not isinstance(quar, dict) or any(
            not isinstance(k, str) or not isinstance(v, dict)
            for k, v in quar.items()):
        # A7: pending in-memory melanggar invariant disimpan di sini
        # (bukti + halt persisten + operator drop), bukan dibuang diam.
        raise ValueError("quarantined_pending rusak")
    fbs = st.get("fills_by_session")
    if not isinstance(fbs, dict) or any(
            k not in RACE_SESSION_DATES or not _is_int(v) or not 0 <= v <= 4
            for k, v in fbs.items()):
        raise ValueError("fills_by_session rusak (kunci wajib sesi race, maks 4/sesi)")
    if not _is_int(st.get("reject_streak")) or st["reject_streak"] < 0:
        raise ValueError("reject_streak rusak")
    if not isinstance(st.get("halted"), bool) or not isinstance(st.get("halt_reason"), str):
        raise ValueError("halted/halt_reason rusak")
    if st.get("halt_scope", "all") not in ("all", "entry"):
        raise ValueError("halt_scope rusak")
    if not _finite_or_none(st.get("peak_equity")) or \
            (st.get("peak_equity") is not None and st["peak_equity"] <= 0):
        raise ValueError("peak_equity rusak")
    if not _finite_or_none(st.get("entry_equity")) or \
            (st.get("entry_equity") is not None and st["entry_equity"] <= 0):
        raise ValueError("entry_equity rusak")
    if not _finite_or_none(st.get("measured_rem_bps")) or \
            (st.get("measured_rem_bps") is not None and st["measured_rem_bps"] < 0):
        raise ValueError("measured_rem_bps rusak")
    cpf = st.get("cum_pnl_frac")
    if isinstance(cpf, bool) or not isinstance(cpf, (int, float)) or not math.isfinite(cpf):
        raise ValueError("cum_pnl_frac rusak")
    if not isinstance(st.get("recovered_from_corrupt"), bool):
        raise ValueError("recovered_from_corrupt rusak")
    if not isinstance(st.get("history", []), list):
        raise ValueError("history rusak")
    samples = st.get("rem_samples_bps", [])
    if not isinstance(samples, list) or any(not _finite_or_none(s) or s is None or s < 0
                                            for s in samples):
        raise ValueError("rem_samples_bps rusak")


def save_state(path: str, st: dict) -> None:
    validate(st)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.tmp.{os.getpid()}")
    data = json.dumps(st, sort_keys=True).encode()
    fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    try:
        view = memoryview(data)
        while view:  # partial-write loop
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, p)
    dfd = os.open(p.parent or ".", os.O_DIRECTORY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def load_state(path: str, commit8: str = "00000000", agent_handle: str = "") -> dict:
    p = Path(path)
    if not p.exists():
        return default_state(commit8, agent_handle)
    try:
        st = json.loads(p.read_text())
        if isinstance(st, dict):  # lengkapi field baru state lama sebelum validate
            for k, v in default_state().items():
                st.setdefault(k, v)
        validate(st)
    except Exception:
        tomb = p.with_suffix(p.suffix + ".corrupt")
        i = 1
        while tomb.exists():  # bukti corrupt lama tidak ditimpa
            tomb = p.with_suffix(p.suffix + f".corrupt.{i}")
            i += 1
        os.replace(p, tomb)
        st = default_state(commit8, agent_handle)
        st["recovered_from_corrupt"] = True
        st["halted"] = True
        st["halt_scope"] = "all"
        st["halt_reason"] = f"state corrupt ditombstone ke {tomb.name}; operator wajib cek venue"
        return st
    return st


def total_fills(st: dict) -> int:
    return sum(st["fills_by_session"].values())
