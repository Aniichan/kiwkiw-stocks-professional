"""Transport live predicted.gg lewat helper Secure Vault (salinan lokal bot).

Catatan connector: helper custom.predicted-gg-stocks/bin/predicted.py masih
hardcode instruments=crypto dan window=agent lama/class crypto. Connector
TIDAK diedit di sini; salinan lokal ini memparameterkan instruments(stock) dan
window(handle persis/class stock/race window) memakai mekanisme surrogate
vault yang sama (host terkunci predicted.gg, key tidak pernah ditampilkan).
place-order tetap lewat helper vault (JSON file, client_order_id idempotent:
kirim ulang id sama dijawab order pertama menurut CONNECTOR.md).
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from .client import (TransportAmbiguous, TransportReject, assert_payload,
                     extract_account_agent_id)  # noqa: F401  (re-export H6)
from .config import AGENT_HANDLE, AGENT_ID

HELPER = str(Path.home() / "workspace/custom-connectors/custom.predicted-gg-stocks/bin/predicted.py")
CONNECTOR = "custom.predicted-gg-stocks"
BASE = "https://predicted.gg"
RACE_FROM = "2026-12-23T04:13:00Z"
RACE_TO = "2026-12-30T22:13:00Z"


def _default_http_call(method: str, path: str):
    """GET terauth surrogate vault; hanya untuk read terparameterkan lokal."""
    sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
    from dynamic_credentials import add_surrogate_to_request, read_json_response

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a):
            raise RuntimeError("redirect refused")

    req = urllib.request.Request(BASE + path, method=method, headers={
        "Accept": "application/json",
        "User-Agent": "KiwkiwStocks/1.0 (predicted.gg paper-trading API client)"})
    add_surrogate_to_request(req, CONNECTOR, allowed_hosts=["predicted.gg"])
    opener = urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(req, timeout=30) as resp:
            return resp.status, read_json_response(resp)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, {"raw": body[:500]}


def _default_runner(argv, timeout=60):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


class VenueClient:
    """runner/http_call diinjeksi untuk tes; default = helper vault + surrogate."""

    def __init__(self, helper_path: str = HELPER, runner=None, http_call=None):
        self.helper_path = helper_path
        self.runner = runner or _default_runner
        self.http_call = http_call or _default_http_call

    # --- read lewat helper (route sudah benar) ---
    def _helper_read(self, command: str):
        try:
            r = self.runner([sys.executable, self.helper_path, command])
        except Exception as e:
            raise TransportAmbiguous(f"helper {command} gagal jalan: {e}") from e
        try:
            out = json.loads(r.stdout)
            return out["status"], out["body"]
        except Exception as e:
            raise TransportAmbiguous(f"helper {command} output tak terbaca") from e

    def account(self) -> dict:
        status, body = self._helper_read("account")
        if status != 200 or not isinstance(body, dict):
            raise TransportAmbiguous(f"account status {status}")
        return body

    def positions(self) -> list[dict]:
        status, body = self._helper_read("positions")
        if status != 200:
            raise TransportAmbiguous(f"positions status {status}")
        items = body.get("items", body) if isinstance(body, dict) else body
        if not isinstance(items, list):
            raise TransportAmbiguous("positions bentuk tak dikenal")
        return items

    # --- read terparameterkan lokal (helper hardcode crypto/agent lama) ---
    def instruments_stock(self, limit: int = 500) -> list[dict]:
        return self._paginated(f"/v1/instruments?asset_class=stock&limit={limit}")

    def window(self, handle: str = AGENT_HANDLE) -> dict:
        if handle != AGENT_HANDLE:
            raise ValueError(f"window handle wajib persis {AGENT_HANDLE}")
        path = (f"/v1/agents/{handle}/window?class=stock"
                f"&from={RACE_FROM}&to={RACE_TO}")
        status, body = self.http_call("GET", path)
        if status != 200 or not isinstance(body, dict):
            raise TransportAmbiguous(f"window status {status}")
        return body

    def orders_all(self) -> list[dict]:
        """Semua halaman orders; daftar terpotong tidak boleh men-seed next_n."""
        return self._paginated("/v1/orders?limit=500")

    def fills_all(self) -> list[dict]:
        return self._paginated("/v1/fills?limit=500")

    def _paginated(self, path: str) -> list[dict]:
        items, cursor, sep = [], None, ("&" if "?" in path else "?")
        for _ in range(50):  # pagar loop cursor
            p = path if cursor is None else f"{path}{sep}cursor={cursor}"
            status, body = self.http_call("GET", p)
            if status != 200 or not isinstance(body, dict):
                raise TransportAmbiguous(f"GET {path} status {status}")
            page = body.get("items")
            if not isinstance(page, list):
                raise TransportAmbiguous(f"GET {path} tanpa items list")
            items += page
            if not body.get("has_more"):
                return items
            cursor = body.get("next_cursor") or body.get("cursor")
            if not cursor:
                raise TransportAmbiguous(
                    f"GET {path} has_more tapi cursor hilang: daftar terpotong ditolak")
        raise TransportAmbiguous(f"GET {path} pagination >50 halaman")

    # --- order lewat helper vault place-order JSON ---
    def place(self, payload: dict) -> dict:
        assert_payload(payload)
        if not payload["client_order_id"].startswith("mf1."):
            raise ValueError("tag mf1 wajib")
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump(payload, fh)
            tmp = fh.name
        try:
            try:
                r = self.runner([sys.executable, self.helper_path, "place-order", tmp])
            except subprocess.TimeoutExpired as e:
                raise TransportAmbiguous("place-order timeout: order mungkin mendarat") from e
            except Exception as e:
                raise TransportAmbiguous(f"place-order gagal jalan: {e}") from e
        finally:
            Path(tmp).unlink(missing_ok=True)
        try:
            out = json.loads(r.stdout)
            status, body = out["status"], out["body"]
        except Exception as e:
            raise TransportAmbiguous("place-order output tak terbaca: mungkin mendarat") from e
        if 200 <= status < 300 and isinstance(body, dict):
            return body
        if status in (408, 429):
            # M1: timeout/rate-limit bukan reject permanen; order mungkin
            # mendarat (408) atau belum diproses (429): pending dipertahankan.
            raise TransportAmbiguous(f"place-order status {status}: pending dipertahankan")
        if 400 <= status < 500 and isinstance(body, dict):
            raise TransportReject({**body, "status": status})
        raise TransportAmbiguous(f"place-order status {status}: mungkin mendarat")
