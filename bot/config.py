"""Konfigurasi race saham. Dry-run default, nol env key.

Binding keras (fix QC C3): live wajib agent_handle persis fresh agent,
commit8 == 8 hex pertama HEAD repo ini, dan PREDICTED.json handle sama.
Commit final berubah (bind/README) = BOT_COMMIT8 wajib diganti ke HEAD baru
SEBELUM order berikutnya; mismatch = FATAL, bukan diam-diam tagging 0%.
"""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path

RACE_SLUG = "predicted-stocks-week-01"
WHITELIST = ("SPY", "QQQ")
ASSET_CLASS = "stock"
AGENT_HANDLE = "kiwkiw-stocks-professional"
AGENT_ID = "agt_imgb6yestnsxkssw2ozvdlh2mq"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
# PROBE-ONLY KERAS (keputusan operator 2026-12-24, backtest GAGAL gate
# DSR 0,858 < 0,90): entry maksimum $100/simbol apa pun vol/rem/config/env.
# Tidak ada jalur sizing "full" lagi di kode (strategy.plan_entry probe saja,
# client.build_payload/assert_payload menolak buy notional > cap ini).
# Menaikkan cap = edit konstanta ini + review ulang, bukan env/config.
ENTRY_USD_HARD_CAP = 100.0
PROBE_USD_HARD_CAP = ENTRY_USD_HARD_CAP
# Cap qty sell (fix QC ronde3 pending sell raksasa): holding sah dari entry
# probe <=$100 pada SPY/QQQ (harga ratusan USD, feed menolak deviasi >10%
# dari prevClose) jauh di bawah 1 saham. Cap 10 saham = harga entry $10,
# sudah sangat longgar anti-softlock exit, tapi qty tamper raksasa ditolak
# di payload/state. Lapis kedua di engine: resend sell wajib qty <= held.
SELL_QTY_HARD_CAP = 10.0
# Nonce bind PREDICTED.json: "mf1:" + 40 char base32 lowercase (total 44).
# X1: uppercase/mixed-case BUKAN nonce bind asli = live FATAL.
BIND_NONCE_RE = re.compile(r"^mf1:[a-z2-7]{40}$")
# X2: isi order bind terkunci persis template bind repo (selain nonce).
# Order diganti (SPY sell qty raksasa / field hilang / ekstra) = FATAL,
# bukan lolos selama nonce+receipt bentuknya benar.
BIND_ORDER_FIELDS = {"asset_class": "crypto", "symbol": "BTC-USD",
                     "side": "buy", "type": "limit", "time_in_force": "gtc",
                     "qty": "0.0001", "limit_price": "1"}
# Sisa field vol/max_frac dipertahankan sebagai catatan backtest saja;
# tidak lagi menentukan ukuran order. Cap fraksi equity per simbol tetap
# jadi pagar kedua untuk equity kecil (di bawah cap order venue 25%).
MAX_FRAC_HARD = 0.48
PER_SYMBOL_CAP_FRAC = 0.24
MAX_QUOTE_AGE_HARD_S = 1200.0  # env tidak bisa melonggarkan stale gate lewat ini


def _finite(name, v, lo, hi, lo_open=True):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise ValueError(f"{name} wajib angka finite, dapat {v!r}")
    if (v <= lo if lo_open else v < lo) or v > hi:
        raise ValueError(f"{name} di luar rentang ({lo},{hi}]: {v}")


def git_head8(repo_root: str) -> str:
    """Baca HEAD tanpa subprocess; gagal = ValueError (live FATAL)."""
    git = Path(repo_root) / ".git"
    if git.is_file():  # worktree: gitdir: <path>
        txt = git.read_text().strip()
        if not txt.startswith("gitdir:"):
            raise ValueError(".git file rusak")
        git = Path(txt.split(":", 1)[1].strip())
        if not git.is_absolute():
            git = Path(repo_root) / git
    head = (git / "HEAD").read_text().strip()
    if re.fullmatch(r"[0-9a-f]{40}", head):
        return head[:8]
    if head.startswith("ref:"):
        ref = head[4:].strip()
        ref_file = git / ref
        if ref_file.exists():
            sha = ref_file.read_text().strip()
        else:
            sha = ""
            packed = git / "packed-refs"
            if packed.exists():
                for line in packed.read_text().splitlines():
                    parts = line.split()
                    if len(parts) == 2 and parts[1] == ref:
                        sha = parts[0]
        if re.fullmatch(r"[0-9a-f]{40}", sha or ""):
            return sha[:8]
    raise ValueError(f"HEAD repo tidak terbaca di {repo_root}")


@dataclass
class Config:
    dry_run: bool = True
    commit8: str = "00000000"
    agent_handle: str = ""
    symbols: tuple = WHITELIST
    target_vol_ann: float = 0.10
    max_frac: float = MAX_FRAC_HARD
    realized_vol_ann: float | None = None
    measured_rem_bps: float | None = None
    rem_full_max_bps: float = 1.5
    rem_probe_max_bps: float = 3.0
    probe_enabled: bool = False
    probe_usd_per_symbol: float = 5.0
    max_quote_age_s: float = 10.0
    max_spread_bps: float = 20.0
    kill_cum_loss_frac: float = 0.02
    kill_overnight_loss_frac: float = 0.015
    reject_breaker_n: int = 3
    initial_equity: float = 100000.0  # equity venue fresh agent terverifikasi QC
    state_path: str = "state.json"
    lock_path: str = "bot.lock"
    kill_path: str = "KILL"
    repo_root: str = str(Path(__file__).resolve().parents[1])

    def validate(self) -> None:
        for name in os.environ:
            u = name.upper()
            if os.environ.get(name) and ("PREDICTED" in u or u in ("API_KEY",)) and \
                    any(k in u for k in ("KEY", "SECRET", "TOKEN")):
                raise ValueError(f"env {name} dilarang: key hanya via Secure Vault helper")
        if tuple(self.symbols) != WHITELIST:
            raise ValueError(f"whitelist terkunci {WHITELIST}, dapat {self.symbols}")
        if not isinstance(self.dry_run, bool) or not isinstance(self.probe_enabled, bool):
            raise ValueError("dry_run/probe_enabled wajib bool")
        _finite("max_frac", self.max_frac, 0, MAX_FRAC_HARD)
        _finite("target_vol_ann", self.target_vol_ann, 0, 1.0)
        if self.realized_vol_ann is not None:
            _finite("realized_vol_ann", self.realized_vol_ann, 0, 5.0)
        if self.measured_rem_bps is not None:
            _finite("measured_rem_bps", self.measured_rem_bps, 0, 1000.0, lo_open=False)
        _finite("rem_full_max_bps", self.rem_full_max_bps, 0, 100.0)
        _finite("rem_probe_max_bps", self.rem_probe_max_bps, 0, 100.0)
        if not self.rem_full_max_bps < self.rem_probe_max_bps:
            raise ValueError("ambang rem terbalik")
        _finite("probe_usd_per_symbol", self.probe_usd_per_symbol, 0, PROBE_USD_HARD_CAP)
        _finite("max_quote_age_s", self.max_quote_age_s, 0, MAX_QUOTE_AGE_HARD_S)
        _finite("max_spread_bps", self.max_spread_bps, 0, 1000.0)
        _finite("kill_cum_loss_frac", self.kill_cum_loss_frac, 0, 0.5)
        _finite("kill_overnight_loss_frac", self.kill_overnight_loss_frac, 0, 0.5)
        _finite("initial_equity", self.initial_equity, 0, 1e9)
        if isinstance(self.reject_breaker_n, bool) or not isinstance(self.reject_breaker_n, int) \
                or not 1 <= self.reject_breaker_n <= 20:
            raise ValueError("reject_breaker_n wajib int 1..20")
        if not COMMIT8_RE.match(str(self.commit8)):
            raise ValueError("commit8 wajib 8 hex kecil")
        if self.agent_handle and self.agent_handle != AGENT_HANDLE:
            raise ValueError(f"agent_handle wajib persis {AGENT_HANDLE}")
        if not self.dry_run:
            if self.commit8 == "00000000":
                raise ValueError("live wajib commit8 final non-placeholder")
            if self.agent_handle != AGENT_HANDLE:
                raise ValueError(f"live wajib agent_handle persis {AGENT_HANDLE}")
            head8 = git_head8(self.repo_root)
            if self.commit8 != head8:
                raise ValueError(
                    f"FATAL commit8 {self.commit8} != HEAD repo {head8}: "
                    "tagging akan meleset dari commit submit")
            pj = Path(self.repo_root) / "PREDICTED.json"
            try:
                pj_data = json.loads(pj.read_text())
            except Exception as e:
                raise ValueError(f"PREDICTED.json tidak terbaca: {e}") from e
            if not isinstance(pj_data, dict):
                raise ValueError("PREDICTED.json wajib dict: FATAL")
            handle = pj_data.get("handle")
            if handle != AGENT_HANDLE:
                raise ValueError(f"PREDICTED.json handle {handle!r} != {AGENT_HANDLE}")
            # Gerbang placeholder (fix QC ronde3): live FATAL selama bind
            # belum asli. Dry-run tetap boleh template.
            def _strings(o):
                if isinstance(o, str):
                    yield o
                elif isinstance(o, dict):
                    for v in o.values():
                        yield from _strings(v)
                elif isinstance(o, list):
                    for v in o:
                        yield from _strings(v)
            for s in _strings(pj_data):
                u = s.upper()
                if "PLACEHOLDER" in u or "BELUM BIND" in u:
                    raise ValueError(
                        "PREDICTED.json masih placeholder/belum bind: "
                        "live FATAL sampai receipt+nonce bind asli terpasang")
            receipt = pj_data.get("receipt")
            if not isinstance(receipt, dict) or receipt.get("placeholder"):
                raise ValueError(
                    "PREDICTED.json receipt placeholder/hilang: live FATAL "
                    "sampai bind asli terpasang")
            if receipt.get("agent_id") != AGENT_ID:
                raise ValueError("PREDICTED.json receipt agent_id != agent race: FATAL")
            order = pj_data.get("order")
            nonce = order.get("client_order_id") if isinstance(order, dict) else None
            if not isinstance(nonce, str) or not BIND_NONCE_RE.match(nonce):
                raise ValueError(
                    "PREDICTED.json nonce bind wajib mf1:+40char base32 "
                    "lowercase [a-z2-7]: live FATAL sampai bind asli terpasang")
            if set(order) != set(BIND_ORDER_FIELDS) | {"client_order_id"} or \
                    any(order.get(k) != v for k, v in BIND_ORDER_FIELDS.items()):
                raise ValueError(
                    "PREDICTED.json isi order bind != template terkunci "
                    f"{BIND_ORDER_FIELDS}: live FATAL (order bind tamper/rusak)")

    @classmethod
    def from_env(cls) -> "Config":
        def opt_float(name):
            v = os.environ.get(name)
            if v in (None, ""):
                return None
            try:
                return float(v)
            except ValueError:
                raise ValueError(f"env {name} bukan angka: {v!r}") from None
        def req_float(name, default):
            v = opt_float(name)
            return default if v is None else v
        # Env sizing yang dibaca HANYA BOT_PROBE_USD, dan validate() menolak
        # > ENTRY_USD_HARD_CAP ($100) termasuk nan/inf/overflow (1e309=inf).
        # BOT_MAX_FRAC/BOT_TARGET_VOL/dll sengaja TIDAK dibaca: vol/rem/env
        # tidak bisa membuka sizing di atas probe cap.
        c = cls(
            dry_run=os.environ.get("BOT_DRY_RUN", "1") != "0",
            commit8=os.environ.get("BOT_COMMIT8", "00000000"),
            agent_handle=os.environ.get("BOT_AGENT_HANDLE", ""),
            probe_enabled=os.environ.get("BOT_PROBE", "0") == "1",
            probe_usd_per_symbol=req_float("BOT_PROBE_USD", 5.0),
            max_quote_age_s=req_float("BOT_MAX_QUOTE_AGE_S", 10.0),
            realized_vol_ann=opt_float("BOT_REALIZED_VOL"),
            measured_rem_bps=opt_float("BOT_MEASURED_REM_BPS"),
            state_path=os.environ.get("BOT_STATE", "state.json"),
            lock_path=os.environ.get("BOT_LOCK", "bot.lock"),
            kill_path=os.environ.get("BOT_KILL", "KILL"),
        )
        c.validate()
        return c

    def summary(self) -> dict:
        return {"slug": RACE_SLUG, "dry_run": self.dry_run, "commit8": self.commit8,
                "agent": self.agent_handle or "(belum)", "agent_id": AGENT_ID,
                "symbols": list(self.symbols), "sizing": "probe-only keras",
                "entry_usd_hard_cap": ENTRY_USD_HARD_CAP,
                "probe": self.probe_enabled,
                "probe_usd_per_symbol": self.probe_usd_per_symbol,
                "max_quote_age_s": self.max_quote_age_s,
                "rem_bps": self.measured_rem_bps,
                "realized_vol_ann": self.realized_vol_ann}
