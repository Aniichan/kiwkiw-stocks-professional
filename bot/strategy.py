"""Strategi murni: PROBE-ONLY overnight SPY/QQQ, flat intraday, sisa cash.

Keputusan operator 2026-12-24: backtest overnight drift GAGAL gate
(DSR 0,858 < 0,90), jadi sizing vol-target "full" (dulu s.d. $24.000/simbol
di equity $100k) DIHAPUS dari jalur entry. Entry maksimum
ENTRY_USD_HARD_CAP=$100/simbol apa pun vol/rem/config/env; rem >= ambang
probe atau NaN = flat; probe tidak diaktifkan eksplisit = flat (tidak ada
fallback full). target_frac dipertahankan hanya sebagai catatan backtest,
tidak dipakai menentukan ukuran order. NaN di mana pun = nol alokasi.
"""
from __future__ import annotations

import math

from .calendar_nyse import OVERNIGHTS
from .config import (ASSET_CLASS, ENTRY_USD_HARD_CAP, PER_SYMBOL_CAP_FRAC,
                     WHITELIST)

MIN_FILLS_GATE = 10
PACE_TARGET_FILLS = len(OVERNIGHTS) * len(WHITELIST) * 2  # 12


def _ok(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def target_frac(target_vol: float, realized_vol: float | None, max_frac: float) -> float:
    if not (_ok(target_vol) and _ok(max_frac)) or target_vol <= 0 or max_frac <= 0:
        return 0.0
    if realized_vol is None or not _ok(realized_vol) or realized_vol <= 0:
        return 0.0
    return max(0.0, min(max_frac, target_vol / realized_vol))


def rem_gate(rem_bps: float | None, full_max: float, probe_max: float) -> str:
    """Hanya probe_only|blocked: rem rendah TIDAK lagi membuka sizing full."""
    if rem_bps is None:
        return "probe_only"
    if not _ok(rem_bps) or rem_bps < 0 or not (_ok(full_max) and _ok(probe_max)):
        return "blocked"  # rem rusak = mati, bukan lolos
    if rem_bps < probe_max:
        return "probe_only"
    return "blocked"


def plan_entry(equity: float, cfg) -> tuple[dict[str, float], str]:
    """Probe-only keras. cfg di sini bisa objek hasil mutasi sesudah validate
    (config jahat): semua nilai sizing dibaca defensif dan hasil akhir
    di-clamp ke ENTRY_USD_HARD_CAP, jadi $24k mustahil dari jalur ini."""
    if not _ok(equity) or equity <= 0:
        return {}, f"flat (equity invalid {equity!r})"
    gate = rem_gate(getattr(cfg, "measured_rem_bps", None),
                    getattr(cfg, "rem_full_max_bps", None),
                    getattr(cfg, "rem_probe_max_bps", None))
    if gate == "blocked":
        return {}, "flat (rem gate blocked: rem >= ambang probe atau rusak)"
    if getattr(cfg, "probe_enabled", None) is not True:
        return {}, "flat (probe-only: probe tidak aktif eksplisit, nol fallback full)"
    probe = getattr(cfg, "probe_usd_per_symbol", None)
    if not _ok(probe) or probe <= 0:
        return {}, f"flat (probe_usd invalid {probe!r})"
    # Clamp berlapis: cap keras $100, lalu fraksi equity (equity kecil).
    # probe finite raksasa (1e308) -> $100; equity raksasa -> tetap $100.
    per = min(float(probe), ENTRY_USD_HARD_CAP, equity * PER_SYMBOL_CAP_FRAC)
    if not math.isfinite(per) or per <= 0:
        return {}, "flat (hasil sizing invalid)"
    return ({s: per for s in WHITELIST},
            f"probe-only keras per=${per:.2f} (cap ${ENTRY_USD_HARD_CAP:.0f}/simbol, "
            f"gate={gate}, vol/rem tidak membuka sizing full)")


def _qty(p):
    if isinstance(p.get("qty"), bool):  # M3: qty True bukan 1 saham
        return None
    try:
        q = float(p.get("qty"))
    except (TypeError, ValueError):
        return None
    return q if math.isfinite(q) else None


def foreign_positions(positions: list[dict]) -> list[dict]:
    """FATAL: simbol asing, asset_class bukan stock/hilang, short, qty rusak.

    Posisi qty 0 diabaikan. Simbol whitelist tapi asset_class lain (perp/option/
    crypto simbol sama) = asing. Short SPY/QQQ = asing (desain long-only).
    """
    out = []
    for p in positions or []:
        if not isinstance(p, dict):
            out.append({"symbol": "?", "qty": "?", "reason": "posisi non-dict"})
            continue
        q = _qty(p)
        if q is None:
            out.append({**p, "reason": "qty non-numerik/NaN"})
        elif q == 0:
            continue
        elif p.get("symbol") not in WHITELIST:
            out.append({**p, "reason": "simbol di luar whitelist"})
        elif p.get("asset_class") != ASSET_CLASS:
            out.append({**p, "reason": f"asset_class {p.get('asset_class')!r} != stock"})
        elif q < 0:
            out.append({**p, "reason": "short dilarang (long-only)"})
    return out


def held_qty(positions: list[dict], symbol: str) -> float:
    total = 0.0
    for p in positions or []:
        if isinstance(p, dict) and p.get("symbol") == symbol \
                and p.get("asset_class") == ASSET_CLASS:
            q = _qty(p)
            if q is not None:
                total += q
    return total


def pace_remaining(fills_done: int, overnights_left: int) -> dict:
    max_possible = fills_done + overnights_left * len(WHITELIST) * 2
    return {"fills_done": fills_done, "gate": MIN_FILLS_GATE,
            "pace_target": PACE_TARGET_FILLS,
            "max_fills_still_possible": max_possible,
            "gate_reachable": max_possible >= MIN_FILLS_GATE,
            "alarm": (None if max_possible >= MIN_FILLS_GATE else
                      f"ALARM pace: maks fills {max_possible} < gate {MIN_FILLS_GATE}; "
                      "gate tak terkejar tanpa probe/churn tambahan (keputusan operator)")}
