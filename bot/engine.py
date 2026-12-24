"""Orkestrasi tick anti-double + fix QC ronde2 (H1-H6, M1-M3).

Aturan keras:
- H1 quote: entry fail-closed SEMUA simbol; dict feed kehilangan satu
  simbol / quote bukan Quote = nol order (bukan continue diam-diam).
  Exit tidak butuh quote (sell tetap jalan tanpa feed).
- H2 pending entry expiry: lewat close sesi asal, journal entry dibuang
  (TIF day sudah mati di venue) dan TIDAK di-resend sesi berikut; tick
  lanjut ke plan sah berikutnya (sell holding / flat / entry sesi baru).
  Pending sell tidak expiry: exit tetap dikejar sesi berikut.
- H3 exit tidak dimatikan equity NaN/0, posisi asing, atau ack bentuk
  tak dikenal: equity invalid + foreign hanya memblokir ENTRY (halt
  scope entry); sell SPY/QQQ holding tetap jalan. Ack terbungkus
  {"order": {...}} dikenali; ack cid cocok status tak dikenal = sent,
  pending dipertahankan untuk reconcile, bukan halt.
- H4 jam dicek ulang sebelum kirim (clock diinjeksi runner): entry hanya
  dikirim bila jam segar masih di jendela entry sesi yang sama; sell
  hanya bila market masih buka. Quote age divalidasi ulang jam segar.
- H5 lock: state di-reload dari disk DI DALAM lock tiap tick/reconcile/
  operator op (dua runner tidak bertarung state basi); runner juga
  memegang lock seumur proses (process_lock) sehingga runner kedua
  gagal cepat. operator_unhalt/drop_pending ikut lock yang sama.
- H6 identitas akun: account agent_id wajib == AGENT_ID race sebelum
  TIAP batch kirim (fix ronde4: tidak di-cache seumur proses; account
  berubah salah di tengah jalan = halt all, nol order). Account yang
  diserahkan runner tick ini diverifikasi sekali; tanpa itu transport
  account() di-fetch ulang tiap mau kirim, fetch gagal = nol kirim
  tick ini (bukan halt).
- Ronde4 A7/B/X4/F2: pending in-memory melanggar invariant di-
  quarantine persisten (halt all tersimpan, operator drop per cid lalu
  unhalt; restart tidak menghilangkan halt). Pending sell qty>held
  (sent maupun belum, tidak terlihat di venue) = oversell halt all
  eksplisit, bukan pending_block diam. next_order_n raksasa = halt,
  bukan crash cid.
- M1 408/429 tidak mem-pop pending. Pending journal dicek SEBELUM plan
  baru; resend payload+id sama persis. Kill-loss/foreign = halt entry.
  Halt all (corrupt/breaker/ack cid mismatch/account mismatch) + file
  KILL = reconcile/expiry saja. Unhalt/drop hanya confirm operator.
"""
from __future__ import annotations

import copy
import json
import math
import os
from contextlib import contextmanager
from datetime import datetime, timezone

from . import calendar_nyse as cal
from .client import (MAX_ORDER_N, TransportAmbiguous, TransportReject,
                     assert_payload, build_payload, classify_reject,
                     extract_account_agent_id, max_tagged_n, parse_order,
                     unwrap_order)
from .config import AGENT_ID, ENTRY_USD_HARD_CAP, RACE_SLUG, SELL_QTY_HARD_CAP
from .feed import validate_quote
from .lock import Lock
from .state import (default_state, load_state, save_state, total_fills,
                    validate_pending)
from .strategy import foreign_positions, held_qty, pace_remaining, plan_entry


class AmbiguousSend(TransportAmbiguous):
    """Alias lama: kirim tak jelas, pending dipertahankan, retry id sama."""


class MockTransport:
    def __init__(self, ack_status="filled"):
        self.sent, self.ack_status = [], ack_status

    def place(self, payload):
        self.sent.append(dict(payload))
        qty = float(payload.get("qty") or 0)
        return {"client_order_id": payload["client_order_id"], "status": self.ack_status,
                "filled_qty": qty, "filled_notional": float(payload.get("notional") or 0)}


class Engine:
    def __init__(self, cfg, feed=None, transport=None, clock=None,
                 process_lock=None):
        cfg.validate()
        self.cfg, self.feed, self.transport = cfg, feed, transport
        self.clock = clock                  # H4: callable -> datetime aware
        self.process_lock = process_lock    # H5: Lock seumur proses runner
        self._account_verified = False      # H6: hasil cek terakhir (log saja)
        self._account_ok_this_tick = False  # H6 ronde4: bukan cache seumur proses
        self._quarantine_unpersisted = set()  # A7: cid quarantine gagal save
        self.state = load_state(cfg.state_path, cfg.commit8, cfg.agent_handle)
        st = self.state
        err = self._binding_error(st)
        if err:
            raise ValueError(err)
        if not cfg.dry_run and (st["commit8"] == "00000000"
                                or st["agent_handle"] == ""):
            st["commit8"], st["agent_handle"] = cfg.commit8, cfg.agent_handle
            st["history"].append(f"stamp live {cfg.commit8}/{cfg.agent_handle}")
            self._save()
        if cfg.measured_rem_bps is None and st.get("measured_rem_bps") is not None:
            cfg.measured_rem_bps = st["measured_rem_bps"]

    def _binding_error(self, st) -> str | None:
        cfg = self.cfg
        if st["race_slug"] != RACE_SLUG:
            return "state slug beda: FATAL"
        if not cfg.dry_run:
            if st["commit8"] not in ("00000000", cfg.commit8):
                return f"state commit8 {st['commit8']} != config {cfg.commit8}: FATAL"
            if st["agent_handle"] not in ("", cfg.agent_handle):
                return "state agent beda dari config live: FATAL"
        elif st["commit8"] not in ("00000000", cfg.commit8) \
                and cfg.commit8 != "00000000":
            return "state commit8 beda dari config: FATAL"
        # Pending bertag commit lain (termasuk placeholder 00000000 yang
        # mau di-stamp live) tidak boleh di-resend: tagging meleset.
        if cfg.commit8 != "00000000":
            for cid in st.get("pending", {}):
                if not str(cid).startswith(f"mf1.{cfg.commit8}."):
                    return f"pending {cid} tag commit != config {cfg.commit8}: FATAL"
        return None

    def _save(self):
        save_state(self.cfg.state_path, self.state)

    def _halt(self, reason, scope="all"):
        self.state["halted"], self.state["halt_reason"] = True, reason
        self.state["halt_scope"] = scope
        self.state["history"].append(f"halt[{scope}]: {reason}")
        self._save()

    @contextmanager
    def _locked(self):
        """Yield True bila lock dipegang (process_lock sendiri / flock baru)."""
        if self.process_lock is not None and self.process_lock.held:
            yield True
            return
        lock = Lock(self.cfg.lock_path)
        if not lock.acquire():
            yield False
            return
        try:
            yield True
        finally:
            lock.release()

    def _reload_state(self):
        """H5: disk adalah otoritas; state basi runner lain dibuang.

        Mutasi in-memory yang belum disimpan memang tidak dipertahankan
        (semua mutasi sah engine langsung _save). File belum ada (dry-run
        awal) = pertahankan memori. Binding mismatch = ValueError.
        """
        if not os.path.exists(self.cfg.state_path):
            return
        st = load_state(self.cfg.state_path, self.cfg.commit8,
                        self.cfg.agent_handle)
        err = self._binding_error(st)
        if err:
            raise ValueError(err)
        # A7: quarantine yang gagal ter-persist jangan hilang kena reload.
        mem_quar = self.state.get("quarantined_pending") or {}
        missing = {cid: mem_quar[cid] for cid in self._quarantine_unpersisted
                   if cid in mem_quar
                   and cid not in (st.get("quarantined_pending") or {})}
        if missing:
            st.setdefault("quarantined_pending", {}).update(missing)
            st.update(halted=True, halt_scope="all")
        self.state = st
        if self.cfg.measured_rem_bps is None \
                and st.get("measured_rem_bps") is not None:
            self.cfg.measured_rem_bps = st["measured_rem_bps"]

    # --- A7 quarantine pending in-memory melanggar invariant ---
    def _pending_invariant_error(self):
        try:
            validate_pending(self.state.get("pending"),
                             commit8=self.state.get("commit8"),
                             next_order_n=self.state.get("next_order_n"))
        except Exception as e:
            return e
        return None

    def _quarantine_invalid_pending(self, err) -> list[str]:
        """Pindahkan pending invalid ke quarantined_pending + halt all
        PERSISTEN (fix A7). State invalid tidak bisa di-save apa adanya
        (validate menolak), jadi bukti pending dipertahankan di field
        quarantine pada state valid yang tersimpan: restart tetap halt,
        operator drop-pending per cid sesudah verifikasi venue, lalu
        unhalt. Pending sah di disk (bila ada) tetap dipertahankan."""
        raw = self.state.get("pending")
        quar = {}
        items = raw.items() if isinstance(raw, dict) else [("<pending-rusak>", raw)]
        for cid, entry in items:
            try:
                safe = json.loads(json.dumps(entry))
            except Exception:
                safe = {"repr": repr(entry)[:500]}
            quar[str(cid)] = safe if isinstance(safe, dict) else {"value": safe}
        mem_quar = self.state.get("quarantined_pending")
        if isinstance(mem_quar, dict):
            for cid, entry in mem_quar.items():
                quar.setdefault(str(cid), entry if isinstance(entry, dict)
                                else {"value": entry})
        reason = (f"pending melanggar invariant di-quarantine "
                  f"{sorted(quar)}: {err}; operator drop-pending sesudah "
                  "verifikasi venue lalu unhalt")
        base, persist = None, True
        if os.path.exists(self.cfg.state_path):
            disk = load_state(self.cfg.state_path, self.cfg.commit8,
                              self.cfg.agent_handle)
            if self._binding_error(disk):
                persist = False  # state commit lain: jangan ditimpa
            else:
                base = disk
        if base is None:
            base = copy.deepcopy(self.state)
            base["pending"] = {}
        merged = dict(base.get("quarantined_pending") or {})
        merged.update(quar)
        base["quarantined_pending"] = merged
        base.update(halted=True, halt_scope="all", halt_reason=reason)
        if not isinstance(base.get("history"), list):
            base["history"] = []
        base["history"].append(f"halt[all]: {reason}")
        self.state = base
        if persist:
            try:
                self._save()
                self._quarantine_unpersisted -= set(quar)
                return sorted(quar)
            except Exception:
                pass
            # Base lain ikut rusak: fallback state default valid + quarantine
            # (seperti tombstone corrupt), halt tetap persisten.
            base = default_state(self.cfg.commit8, self.cfg.agent_handle)
            base.update(quarantined_pending=merged, halted=True,
                        halt_scope="all", halt_reason=reason,
                        recovered_from_corrupt=True)
            base["history"].append(f"halt[all]: {reason}")
            self.state = base
            try:
                self._save()
                self._quarantine_unpersisted -= set(quar)
                return sorted(quar)
            except Exception:
                pass
        self._quarantine_unpersisted |= set(quar)
        return sorted(quar)

    def _quarantine_if_invalid(self) -> list[str]:
        err = self._pending_invariant_error()
        return self._quarantine_invalid_pending(err) if err else []

    def _fresh_now(self, fallback: datetime) -> datetime:
        if self.clock is None:
            return fallback
        try:
            fresh = self.clock()
        except Exception:
            return fallback
        if isinstance(fresh, datetime) and fresh.tzinfo is not None:
            return fresh
        return fallback

    # --- H6 identitas akun venue ---
    def _verify_account_locked(self, account, log) -> bool:
        got = extract_account_agent_id(account)
        if got == AGENT_ID:
            if not self._account_verified:
                log.append(f"account agent_id terverifikasi {AGENT_ID}")
            self._account_verified = True
            return True
        self._account_verified = False
        reason = (f"account agent_id {got!r} != {AGENT_ID}: "
                  "identitas akun venue mismatch, nol order")
        log.append(reason)
        if not (self.state["halted"] and self.state["halt_scope"] == "all"):
            self._halt(reason, "all")
        return False

    def verify_account(self, account) -> bool:
        """Verifikasi account dari runner (ikut lock + reload, H5/H6)."""
        with self._locked() as ok:
            if not ok:
                raise RuntimeError("lock dipegang proses lain: verifikasi ditunda")
            self._quarantine_if_invalid()
            self._reload_state()
            return self._verify_account_locked(account, [])

    def _ensure_account_verified(self, log) -> bool:
        """Sebelum TIAP batch kirim (fix H6 ronde4): identitas tidak
        di-cache seumur proses. Account runner tick ini yang sudah
        diverifikasi boleh dipakai; selain itu transport account()
        di-fetch ulang sekarang juga. Account salah = halt all;
        fetch gagal = nol kirim tick ini (bukan halt permanen)."""
        if self.cfg.dry_run or self.transport is None \
                or self._account_ok_this_tick:
            return True
        account_fn = getattr(self.transport, "account", None)
        if not callable(account_fn):
            return True  # mock/dry interface; runner live wajib VenueClient
        try:
            account = account_fn()
        except Exception as e:
            log.append(f"account fetch gagal ({type(e).__name__}: {e}): "
                       "identitas belum terverifikasi, nol order tick ini")
            return False
        return self._verify_account_locked(account, log)

    # --- jalur operator (satu-satunya unhalt/drop, confirm persis, ikut lock) ---
    def operator_unhalt(self, confirm: str) -> dict:
        if confirm != f"UNHALT {RACE_SLUG}":
            raise ValueError(f"confirm wajib persis 'UNHALT {RACE_SLUG}'")
        if os.path.exists(self.cfg.kill_path):
            raise ValueError("file KILL masih ada: hapus dulu secara sadar")
        with self._locked() as ok:
            if not ok:
                raise RuntimeError("lock dipegang runner/proses lain: "
                                   "stop runner dulu, lalu unhalt")
            self._quarantine_if_invalid()  # A7: tamper memori jangan hilang
            self._reload_state()
            quar = self.state.get("quarantined_pending") or {}
            if quar:
                raise ValueError(
                    f"quarantined_pending {sorted(quar)} masih ada: "
                    "drop-pending per cid sesudah verifikasi venue, "
                    "baru unhalt")
            self.state.update(halted=False, halt_reason="", halt_scope="all",
                              recovered_from_corrupt=False, reject_streak=0)
            self.state["history"].append("operator_unhalt")
            self._save()
        return {"action": "unhalted"}

    def operator_drop_pending(self, cid: str, confirm: str) -> dict:
        """Buang pending HANYA sesudah operator verifikasi venue tidak punya order ini."""
        if confirm != f"DROP {cid} VENUE-ABSENT-VERIFIED":
            raise ValueError("confirm wajib persis 'DROP <cid> VENUE-ABSENT-VERIFIED'")
        with self._locked() as ok:
            if not ok:
                raise RuntimeError("lock dipegang runner/proses lain: "
                                   "stop runner dulu, lalu drop-pending")
            self._quarantine_if_invalid()  # A7/X5: drop cid quarantine bisa
            self._reload_state()
            quar = self.state.setdefault("quarantined_pending", {})
            if cid in self.state["pending"]:
                del self.state["pending"][cid]
            elif cid in quar:
                del quar[cid]
                self._quarantine_unpersisted.discard(cid)
            else:
                raise ValueError(f"pending {cid} tidak ada")
            self.state["history"].append(f"operator_drop_pending {cid}")
            self._save()
        return {"action": "pending_dropped", "client_order_id": cid}

    def reconcile(self, venue_orders: list[dict]) -> list[str]:
        with self._locked() as ok:
            if not ok:
                raise RuntimeError("lock dipegang proses lain: reconcile ditunda")
            quar = self._quarantine_if_invalid()
            self._reload_state()
            log = ([f"pending invalid di-quarantine {quar}: halt all, "
                    "operator drop-pending lalu unhalt"] if quar else [])
            return log + self._reconcile(venue_orders)

    def _reconcile(self, venue_orders: list[dict]) -> list[str]:
        log = []
        seeded = max_tagged_n(venue_orders, self.cfg.commit8) + 1
        if seeded > MAX_ORDER_N:
            # F2: cid venue n=10^18-1 tidak boleh men-seed next_order_n
            # ke nilai yang tidak muat cid berikutnya / gagal save.
            msg = (f"venue cid n raksasa: seed next_order_n {seeded} > "
                   f"{MAX_ORDER_N}: halt all, nol order baru")
            log.append(msg)
            if not (self.state["halted"]
                    and self.state.get("halt_scope") == "all"):
                self._halt(msg, "all")
        elif seeded > self.state["next_order_n"]:
            self.state["next_order_n"] = seeded
            log.append(f"next_order_n di-seed venue -> {seeded}")
        by_id = {}
        for o in venue_orders or []:
            u = unwrap_order(o)
            if isinstance(u, dict) and isinstance(u.get("client_order_id"), str):
                by_id[u["client_order_id"]] = u
        for cid in list(self.state["pending"]):
            if cid not in by_id:
                log.append(f"pending {cid} belum terlihat di venue: dipertahankan, blokir plan baru")
                continue
            v = parse_order(by_id[cid])
            entry = self.state["pending"][cid]
            sess = entry.get("session", "?")
            if v.status == "filled" or (v.status == "cancelled" and v.filled_qty > 0):
                self.state["fills_by_session"][sess] = \
                    self.state["fills_by_session"].get(sess, 0) + 1
                self._record_rem(entry, v, log)
                del self.state["pending"][cid]
                self.state["reject_streak"] = 0
                log.append(f"{cid} terminal filled_qty={v.filled_qty}: fill sesi {sess}")
            elif v.status == "partial":
                entry["sent"] = True
                log.append(f"{cid} partial filled_qty={v.filled_qty}: journal dipertahankan, "
                           "sell/buy kedua diblokir anti-oversell")
            elif v.status in ("rejected", "cancelled"):
                del self.state["pending"][cid]
                self.state["reject_streak"] += 1
                log.append(f"{cid} {v.status}: journal dibuang, streak={self.state['reject_streak']}")
            else:
                entry["sent"] = True
                log.append(f"{cid} status {v.status}: dipertahankan")
        if self.state["reject_streak"] >= self.cfg.reject_breaker_n and not self.state["halted"]:
            self._halt(f"reject breaker {self.state['reject_streak']}x", "all")
        self._save()
        return log

    def _record_rem(self, entry, v, log):
        """Rem terukur dari fill: 2x(|slippage vs quote_mid| + fee) bp."""
        mid = entry.get("quote_mid")
        if not mid or v.filled_qty <= 0 or v.filled_notional <= 0:
            return
        fill_px = v.filled_notional / v.filled_qty
        slip_bps = abs(fill_px / mid - 1) * 1e4
        fee_bps = (v.fee / v.filled_notional * 1e4) if v.filled_notional else 0.0
        sample = 2 * (slip_bps + fee_bps)
        if not math.isfinite(sample):
            return
        self.state["rem_samples_bps"].append(round(sample, 4))
        samples = sorted(self.state["rem_samples_bps"])
        median = samples[len(samples) // 2] if len(samples) % 2 else \
            (samples[len(samples) // 2 - 1] + samples[len(samples) // 2]) / 2
        self.state["measured_rem_bps"] = round(median, 4)
        if self.cfg.measured_rem_bps is None:
            self.cfg.measured_rem_bps = self.state["measured_rem_bps"]
        log.append(f"rem terukur sample={sample:.2f}bp median={median:.2f}bp "
                   f"n={len(samples)}")

    def _expire_stale_entry_pending(self, now, log):
        """H2: pending entry lewat close sesi asal = expiry, bukan resend.

        Order TIF day sesi asal sudah mati di venue; fill (kalau ada)
        sudah ditangkap reconcile/posisi sebelum ini. Sell pending tidak
        di-expiry. Session tak dikenal tapi tanggalnya sudah lewat juga
        expiry; session rusak tak terparse = halt all (tamper)."""
        changed = False
        for cid, entry in list(self.state["pending"].items()):
            if entry.get("kind") != "entry":
                continue
            sess_date = entry.get("session")
            sess = cal.session_by_date(sess_date) if isinstance(sess_date, str) else None
            if sess is not None:
                expiry = sess.close_utc
            else:
                try:
                    y, m, d = map(int, str(sess_date).split("-"))
                    expiry = datetime(y, m, d, 21, 0, tzinfo=timezone.utc)
                except Exception:
                    log.append(f"pending entry {cid} session rusak {sess_date!r}: "
                               "resend diblokir, halt")
                    if not self.state["halted"]:
                        self._halt(f"pending entry {cid} session rusak", "all")
                    continue
            if now >= expiry:
                del self.state["pending"][cid]
                changed = True
                msg = (f"pending entry {cid} expiry lewat close sesi asal "
                       f"{sess_date}: journal dibuang, nol resend sesi berikut")
                log.append(msg)
                self.state["history"].append(msg)
        if changed:
            self._save()

    def tick(self, now: datetime, equity: float, positions: list[dict],
             venue_orders: list[dict], account: dict | None = None) -> dict:
        with self._locked() as ok:
            if not ok:
                return {"action": "locked", "log": ["proses lain memegang lock"]}
            return self._tick(now, equity, positions, venue_orders, account)

    def _send_window_ok(self, payload, entry, now, log) -> bool:
        """H4: jam segar sebelum kirim; now basi tidak boleh meloloskan order."""
        fresh = self._fresh_now(now)
        if payload.get("side") == "buy":
            sess = cal.session_at(fresh)
            if cal.phase(fresh) != "entry" or sess is None \
                    or (entry.get("session") and sess.date != entry["session"]):
                log.append(f"{payload['client_order_id']} kirim buy dibatalkan: "
                           f"jam segar {fresh.isoformat()} di luar jendela entry "
                           f"sesi {entry.get('session')}; pending dipertahankan "
                           "sampai expiry close")
                return False
            return True
        if not cal.is_market_open(fresh):
            log.append(f"{payload['client_order_id']} kirim sell ditunda: "
                       f"jam segar {fresh.isoformat()} market tutup; "
                       "pending dipertahankan sesi berikut")
            return False
        return True

    def _send_one(self, payload, log, now=None) -> str:
        """Kirim satu payload journal. Return sent|rejected|ambiguous|halt|window_blocked."""
        cid = payload["client_order_id"]
        entry = self.state["pending"][cid]
        try:
            assert_payload(payload)
        except Exception as e:
            log.append(f"{cid} payload ditolak gerbang probe-only ({e}): nol kirim")
            self._halt(f"payload pending melanggar cap/bentuk: {e}", "all")
            return "halt"
        if now is not None and not self._send_window_ok(payload, entry, now, log):
            return "window_blocked"
        entry["attempts"] = entry.get("attempts", 0) + 1
        self._save()
        try:
            ack = self.transport.place(payload)
        except TransportReject as e:
            kind = classify_reject(e.detail)
            if kind in ("rate_limited", "timeout_ambiguous"):
                # M1: 408/429 bukan reject permanen, jangan pop pending.
                log.append(f"{cid} {kind} (408/429): pending dipertahankan, "
                           "retry payload+id sama tick berikut")
                self._save()
                return "ambiguous"
            del self.state["pending"][cid]
            if kind == "session_closed":
                log.append(f"{cid} session_closed terstruktur: pending dibuang, bukan breaker")
            else:
                self.state["reject_streak"] += 1
                log.append(f"{cid} reject {kind}: streak={self.state['reject_streak']}")
                if self.state["reject_streak"] >= self.cfg.reject_breaker_n:
                    self._halt(f"reject breaker {self.state['reject_streak']}x", "all")
            self._save()
            return "rejected"
        except Exception as e:  # timeout/ambiguous/tak dikenal: JANGAN pop
            log.append(f"{cid} ambiguous ({type(e).__name__}: {e}): pending dipertahankan, "
                       "retry payload+id sama tick berikut")
            self._save()
            return "ambiguous"
        ack_u = unwrap_order(ack)  # H3: {"order": {...}} dikenali
        if not isinstance(ack_u, dict):
            log.append(f"{cid} ack bukan dict {ack!r}: pending dipertahankan")
            self._halt(f"ack mismatch untuk {cid}", "all")
            return "halt"
        ack_cid = ack_u.get("client_order_id")
        if ack_cid is not None and ack_cid != cid:
            log.append(f"{cid} ack client_order_id tak cocok {ack!r}: pending dipertahankan")
            self._halt(f"ack mismatch untuk {cid}", "all")
            return "halt"
        entry["sent"] = True
        v = parse_order(ack_u)
        if ack_cid is None:
            log.append(f"{cid} ack tanpa client_order_id status={v.status}: "
                       "dianggap terkirim, pending dipertahankan untuk reconcile")
        if v.status == "rejected":
            del self.state["pending"][cid]
            self.state["reject_streak"] += 1
            log.append(f"{cid} ack rejected: streak={self.state['reject_streak']}")
            self._save()
            return "rejected"
        if v.status == "unknown":
            log.append(f"{cid} ack status tak dikenal: pending dipertahankan, "
                       "reconcile yang memutuskan (bukan halt, exit tidak softlock)")
        else:
            log.append(f"{cid} ack={v.status} filled_qty={v.filled_qty}")
        self._save()
        return "sent"

    def _tick(self, now, equity, positions, venue_orders, account=None):
        cfg, log = self.cfg, []
        self._account_ok_this_tick = False  # H6 ronde4: verifikasi per tick
        if not isinstance(now, datetime) or now.tzinfo is None:
            return {"action": "invalid_input", "log": ["now wajib datetime aware"]}
        if not isinstance(positions, list) or not isinstance(venue_orders, list):
            return {"action": "invalid_input", "log": ["positions/venue_orders wajib list"]}
        # Pending tamper in-memory dicek sebelum reload membuangnya:
        # duplikat/simbol, sell raksasa, session 9999, kind/side, cid/n
        # semua ditolak di sini (ronde3) dan di-quarantine persisten
        # (fix A7 ronde4), nol kirim + halt all tersimpan.
        err = self._pending_invariant_error()
        if err is not None:
            quar = self._quarantine_invalid_pending(err)
            return {"phase": cal.phase(now), "action": "pending_cap_blocked",
                    "halted": True, "halt_scope": "all",
                    "pending": sorted(self.state.get("pending") or {}),
                    "quarantined_pending": quar,
                    "log": log + [f"pending ditolak gerbang state-tamper "
                                  f"({err}): di-quarantine persisten {quar}, "
                                  "nol kirim, halt all tersimpan; operator "
                                  "drop-pending per cid sesudah verifikasi "
                                  "venue lalu unhalt"]}
        try:
            self._reload_state()  # H5 di dalam lock
        except ValueError as e:
            return {"phase": cal.phase(now), "action": "state_binding_fatal",
                    "halted": True, "pending": sorted(self.state["pending"]),
                    "log": [f"{e}: nol order"]}
        quar = self.state.get("quarantined_pending") or {}
        if quar:
            reason = (f"quarantined_pending {sorted(quar)} belum di-drop "
                      "operator: halt all, nol order")
            if not (self.state["halted"]
                    and self.state.get("halt_scope") == "all"):
                self._halt(reason, "all")
            return {"phase": cal.phase(now), "action": "pending_cap_blocked",
                    "halted": True, "halt_scope": "all",
                    "halt_reason": self.state["halt_reason"],
                    "pending": sorted(self.state["pending"]),
                    "quarantined_pending": sorted(quar),
                    "log": log + [reason]}
        if account is not None and not cfg.dry_run:
            if not self._verify_account_locked(account, log):
                return {"phase": cal.phase(now),
                        "action": "account_mismatch_halted", "halted": True,
                        "halt_scope": "all",
                        "pending": sorted(self.state["pending"]), "log": log}
            self._account_ok_this_tick = True
        log += self._reconcile(venue_orders)
        self._expire_stale_entry_pending(now, log)  # H2 sesudah reconcile
        foreign = foreign_positions(positions)
        if foreign:
            # H3: asing (kecil maupun besar) memblokir entry saja; sell
            # SPY/QQQ holding tidak dimatikan. Entry mati sampai operator
            # unhalt dan posisi asing bersih (tick berikut halt lagi).
            msg = (f"posisi asing/short/non-stock {foreign}: entry diblokir, "
                   "exit SPY/QQQ tetap jalan")
            if not self.state["halted"]:
                self._halt(msg, "entry")
            log.append(msg)
        equity_ok = isinstance(equity, (int, float)) and not isinstance(equity, bool) \
            and math.isfinite(equity) and equity > 0
        if equity_ok:
            st = self.state
            st["peak_equity"] = max(st["peak_equity"] or equity, equity)
            st["cum_pnl_frac"] = equity / cfg.initial_equity - 1
            if st["cum_pnl_frac"] <= -cfg.kill_cum_loss_frac and not st["halted"]:
                self._halt(f"kill-loss kumulatif {st['cum_pnl_frac']:.2%} <= "
                           f"-{cfg.kill_cum_loss_frac:.2%}", "entry")
            elif st.get("entry_equity") and \
                    equity / st["entry_equity"] - 1 <= -cfg.kill_overnight_loss_frac \
                    and not st["halted"]:
                self._halt(f"kill-loss overnight {equity / st['entry_equity'] - 1:.2%}", "entry")
            self._save()
        else:
            # H3: equity rusak hanya memblokir buy, bukan exit.
            log.append(f"equity invalid {equity!r}: buy diblokir, exit tetap boleh")
        pace = pace_remaining(total_fills(self.state),
                              sum(1 for a, _ in cal.OVERNIGHTS if a.close_utc > now))
        if pace["alarm"]:
            log.append(pace["alarm"])
        base = {"phase": cal.phase(now), "fills": total_fills(self.state), "pace": pace,
                "halted": self.state["halted"], "halt_reason": self.state["halt_reason"],
                "halt_scope": self.state.get("halt_scope", "all"),
                "pending": sorted(self.state["pending"])}
        kill_file = os.path.exists(cfg.kill_path)
        if kill_file or (self.state["halted"] and base["halt_scope"] == "all"):
            return {**base, "action": "kill_reconcile_only",
                    "log": log + (["file KILL ada"] if kill_file else [])}
        # B3/B5/X4 ronde4: pending sell qty>held yang tidak terlihat di
        # venue (sent maupun belum) = oversell halt ALL eksplisit, bukan
        # pending_block diam/softlock exit. Yang terlihat di venue
        # (partial/open sesudah reconcile) sah: qty asli > sisa held.
        venue_ids = {u["client_order_id"] for u in
                     (unwrap_order(o) for o in venue_orders)
                     if isinstance(u, dict)
                     and isinstance(u.get("client_order_id"), str)}
        oversell = []
        for cid, entry in sorted(self.state["pending"].items()):
            payload = entry.get("payload") or {}
            if payload.get("side") != "sell" or cid in venue_ids:
                continue
            qty = float(payload["qty"])
            held = held_qty(positions, payload["symbol"])
            if qty > held + 1e-9:
                oversell.append(
                    f"pending sell {cid} oversell: qty {qty:g} > held "
                    f"{held:g} {payload['symbol']} sent={bool(entry.get('sent'))} "
                    "tidak terlihat di venue")
        if oversell:
            reason = ("; ".join(oversell) + ": halt all, nol kirim; "
                      "operator verifikasi venue, drop-pending, lalu unhalt")
            log += oversell
            self._halt(reason, "all")
            return {**base, "action": "pending_block", "halted": True,
                    "halt_scope": "all", "halt_reason": reason,
                    "pending": sorted(self.state["pending"]),
                    "log": log + ["oversell pending sell: halt all "
                                  "(bukan softlock diam)"]}
        if not cal.is_market_open(now):
            return {**base, "action": "market_closed",
                    "log": log + [f"di luar sesi NYSE: nol order baru, next_open={cal.next_open(now)}"]}
        ph = cal.phase(now)
        holding = {s: held_qty(positions, s) for s in cfg.symbols}
        is_holding = any(q > 0 for q in holding.values())

        # ANTI-DOUBLE: pending apa pun memblokir plan baru.
        if self.state["pending"]:
            if cfg.dry_run or self.transport is None:
                return {**base, "action": "pending_block",
                        "log": log + ["pending ada: plan baru diblokir (dry-run/no transport)"]}
            candidates = []
            for cid in sorted(list(self.state["pending"])):
                entry = self.state["pending"].get(cid)
                if entry is None or entry.get("sent"):
                    continue
                if entry["payload"].get("side") == "buy" and \
                        (self.state["halted"] or not equity_ok):
                    log.append(f"resend buy {cid} diblokir "
                               f"({'halt entry' if self.state['halted'] else 'equity invalid'}): "
                               "pending dipertahankan")
                    continue
                if entry["payload"].get("side") == "sell":
                    qty = float(entry["payload"]["qty"])
                    held = held_qty(positions, entry["payload"]["symbol"])
                    if qty > held + 1e-9:
                        # Lapis kedua: oversell non-venue sudah halt all
                        # di atas (B3/B5/X4); ini hanya sisa venue-known.
                        log.append(f"resend sell {cid} diblokir oversell: "
                                   f"qty {qty:g} > held {held:g} "
                                   f"{entry['payload']['symbol']}: pending "
                                   "dipertahankan, reconcile/operator yang "
                                   "memutuskan")
                        continue
                candidates.append(cid)
            if candidates and not self._ensure_account_verified(log):
                return {**base, "pending": sorted(self.state["pending"]),
                        "action": "account_unverified",
                        "halted": self.state["halted"], "log": log}
            for cid in candidates:
                entry = self.state["pending"].get(cid)
                if entry is None:
                    continue
                if os.path.exists(cfg.kill_path):
                    log.append("KILL muncul: resend pending dihentikan")
                    break
                log.append(f"resend pending {cid} payload+id sama (attempt "
                           f"{entry.get('attempts', 0) + 1})")
                self._send_one(entry["payload"], log, now=now)
            return {**base, "pending": sorted(self.state["pending"]),
                    "action": "pending_block",
                    "log": log + ["pending journal aktif: nol n baru tick ini"]}

        # Holding selalu sell-dulu (exit/terlewat/forced/entry-window),
        # tanpa gerbang equity/foreign (H3).
        if is_holding and ph in ("exit", "intraday", "forced_exit", "entry"):
            kind = "exit" if ph == "exit" else "forced_exit"
            side = "sell"
            raksasa = [s for s in cfg.symbols if holding[s] > SELL_QTY_HARD_CAP]
            if raksasa:
                msg = (f"holding {[(s, holding[s]) for s in raksasa]} > cap sell "
                       f"{SELL_QTY_HARD_CAP:g} saham: bukan holding probe $100, "
                       "sell simbol itu diblokir (operator manual), simbol "
                       "normal tetap exit")
                log.append(msg)
                if not self.state["halted"]:
                    self._halt(msg, "entry")
            plan = [(s, holding[s], None) for s in cfg.symbols
                    if 0 < holding[s] <= SELL_QTY_HARD_CAP]
            if not plan:
                return {**base, "halted": self.state["halted"],
                        "halt_scope": self.state.get("halt_scope", "all"),
                        "action": "sell_qty_blocked", "log": log}
            if ph == "entry":
                log.append("holding di jendela entry (exit terlewat): sell dulu, nol buy")
        elif ph == "exit":
            return {**base, "action": "exit_flat", "log": log}
        elif ph == "forced_exit":
            return {**base, "action": "forced_exit_flat", "log": log}
        elif ph == "intraday":
            return {**base, "action": "flat_intraday", "log": log}
        else:  # entry, flat
            kind, side = "entry", "buy"
            if self.state["halted"]:  # halt_scope=entry (kill-loss/foreign)
                action = "foreign_entry_blocked" if \
                    self.state["halt_reason"].startswith("posisi asing") \
                    else "kill_loss_entry_blocked"
                return {**base, "action": action, "log": log}
            if not equity_ok:
                return {**base, "action": "invalid_equity", "log": log}
            notionals, why = plan_entry(equity, cfg)
            log.append(f"plan entry: {why} {notionals}")
            if not notionals:
                return {**base, "action": "entry_flat_by_gate", "log": log}
            if any(isinstance(v, bool) or not isinstance(v, (int, float))
                   or not math.isfinite(v) or not 0 < v <= ENTRY_USD_HARD_CAP
                   for v in notionals.values()):
                return {**base, "action": "entry_cap_blocked",
                        "log": log + [f"notional plan {notionals} melanggar cap "
                                      f"probe-only ${ENTRY_USD_HARD_CAP:.0f}: nol order"]}
            plan = [(s, None, notionals[s]) for s in cfg.symbols if s in notionals]

        # Quote gate H1: entry wajib quote SEMUA simbol, fail-closed.
        quotes = {}
        if self.feed is not None:
            try:
                quotes = self.feed.get_quotes(cfg.symbols)
            except Exception as e:
                if kind == "entry":
                    return {**base, "action": "feed_blocked", "log": log + [str(e)]}
                log.append(f"feed gagal ({e}): {kind} tetap jalan tanpa quote gate")
                quotes = {}
        elif kind == "entry":
            return {**base, "action": "feed_blocked",
                    "log": log + ["feed belum terpasang (blocker live entry)"]}
        if kind == "entry":
            if not isinstance(quotes, dict):
                return {**base, "action": "feed_blocked",
                        "log": log + [f"feed mengembalikan bukan dict {type(quotes).__name__}: nol order"]}
            missing = [s for s in cfg.symbols if quotes.get(s) is None]
            if missing:
                return {**base, "action": "feed_blocked",
                        "log": log + [f"quote simbol hilang {missing} dari dict feed: "
                                      "fail-closed semua simbol, nol order"]}
        for symbol, qty, notional in plan:
            q = quotes.get(symbol) if isinstance(quotes, dict) else None
            if q is None:
                continue  # exit tanpa quote boleh; entry sudah fail-closed di atas
            if not all(hasattr(q, a) for a in ("symbol", "bid", "ask", "ts", "kind")):
                if kind == "entry":
                    return {**base, "action": "quote_gate",
                            "log": log + [f"{symbol}: quote bukan Quote sah: nol order"]}
                log.append(f"{symbol}: quote rusak diabaikan untuk {kind}")
                continue
            usd = notional if notional else qty * q.mid
            if kind == "entry" and getattr(q, "kind", "quote") == "last":
                age_s = (now - q.ts).total_seconds() if q.ts else float("nan")
                log.append(f"{symbol}: last=${q.mid:.2f} age={age_s:.0f}s "
                           f"source={q.source or '?'} (bid/ask/depth tak terukur)")
            try:
                bad = validate_quote(q, now, cfg.max_quote_age_s, cfg.max_spread_bps,
                                     usd, expected_symbol=symbol)
            except Exception as e:
                bad = f"quote tak tervalidasi {type(e).__name__}: {e}"
            if bad and kind == "entry":
                return {**base, "action": "quote_gate", "log": log + [f"{symbol}: {bad}"]}
            if bad:
                log.append(f"{symbol}: quote gate {bad} diabaikan untuk {kind}")

        # H4: jam segar sesudah fetch feed, sebelum journal/kirim.
        fresh = self._fresh_now(now)
        if kind == "entry":
            sess_fresh = cal.session_at(fresh)
            if cal.phase(fresh) != "entry" or sess_fresh is None:
                return {**base, "action": "entry_window_passed",
                        "log": log + [f"jam segar {fresh.isoformat()} di luar jendela "
                                      "entry: nol journal, nol order"]}
            for symbol, qty, notional in plan:
                q = quotes[symbol]
                bad = validate_quote(q, fresh, cfg.max_quote_age_s,
                                     cfg.max_spread_bps, notional,
                                     expected_symbol=symbol)
                if bad:
                    return {**base, "action": "quote_gate",
                            "log": log + [f"{symbol}: quote basi di jam segar: {bad}"]}
        elif not cal.is_market_open(fresh):
            return {**base, "action": "market_closed",
                    "log": log + [f"jam segar {fresh.isoformat()} market tutup: nol order"]}

        if not cfg.dry_run and self.transport is not None:
            if not self._ensure_account_verified(log):  # H6 sebelum journal/order
                return {**base, "action": "account_unverified",
                        "halted": self.state["halted"], "log": log}

        sess_obj = cal.session_at(now)
        sess = sess_obj.date
        # F2/X7: next_order_n raksasa (10^18-1 batch 2 simbol, atau
        # tamper in-memory tanpa file) = halt all eksplisit, bukan
        # crash ValueError cid 19 digit tiap tick.
        n0 = self.state["next_order_n"]
        if isinstance(n0, bool) or not isinstance(n0, int) \
                or n0 < 1 or n0 + len(plan) > MAX_ORDER_N:
            reason = (f"next_order_n {n0!r} + batch {len(plan)} melebihi "
                      f"batas cid {MAX_ORDER_N}: halt all, nol journal/order")
            if not (self.state["halted"]
                    and self.state.get("halt_scope") == "all"):
                try:
                    self._halt(reason, "all")
                except Exception:
                    self.state.update(halted=True, halt_scope="all",
                                      halt_reason=reason)
            return {**base, "action": "order_n_blocked", "halted": True,
                    "halt_scope": "all", "halt_reason": reason,
                    "log": log + [reason]}
        payloads, n = [], n0
        for symbol, qty, notional in plan:
            payloads.append(build_payload(cfg.commit8, n, symbol, side, qty, notional))
            n += 1
        if cfg.dry_run or self.transport is None:
            return {**base, "action": "dry_run_plan", "kind": kind, "payloads": payloads,
                    "log": log + ["dry-run: nol order dikirim, state tidak dimutasi"]}
        for p in payloads:
            q = quotes.get(p["symbol"]) if isinstance(quotes, dict) else None
            self.state["pending"][p["client_order_id"]] = {
                "payload": p, "kind": kind, "session": sess, "sent": False,
                "attempts": 0,
                "session_close_utc": sess_obj.close_utc.isoformat(),
                "quote_mid": (q.mid if q is not None and hasattr(q, "mid")
                              and math.isfinite(q.mid) else None),
                "quote_kind": (getattr(q, "kind", None) if q is not None else None),
                "quote_source": (getattr(q, "source", None) if q is not None else None)}
        self.state["next_order_n"] = n
        if kind == "entry":
            self.state["entry_equity"] = equity
        self._save()  # journal SEBELUM kirim
        results = []
        for p in payloads:
            if os.path.exists(cfg.kill_path):
                log.append("KILL muncul tengah batch: sisa pending belum terkirim, "
                           "akan di-resend id sama sesudah KILL dicabut / atau drop operator")
                break
            if p["client_order_id"] in self.state["pending"]:
                results.append(self._send_one(p, log, now=now))
        action = f"sent_{kind}"
        if results and all(r == "window_blocked" for r in results):
            action = "window_blocked_pending"
        return {**base, "pending": sorted(self.state["pending"]),
                "action": action, "kind": kind, "payloads": payloads, "log": log}
