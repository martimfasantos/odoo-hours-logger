from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import httpx

from app.schemas import OdooRef


class OdooAuthError(RuntimeError):
    """Raised when Odoo sign-in fails: no login/API key set, or the key was rejected."""


class OdooUnreachable(RuntimeError):
    """Raised when Odoo cannot be reached (e.g. VPN is off)."""


def to_odoo_utc(dt: datetime) -> str:
    """Convert a tz-aware datetime to Odoo's UTC string format."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def parse_odoo_utc(odoo_str: str, local_tz: str) -> datetime:
    """Parse an Odoo UTC string ("YYYY-MM-DD HH:MM:SS") and return a
    tz-aware datetime in the given local timezone."""
    dt_utc = datetime.strptime(odoo_str, "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=timezone.utc
    )
    return dt_utc.astimezone(ZoneInfo(local_tz))


_MISSING_CREDENTIALS_MSG = "Add your Odoo login and API key in Settings."
_API_KEY_REJECTED_MSG = (
    "Odoo rejected your API key — create a new one in Odoo and paste it "
    "into Settings → Odoo API key."
)


class OdooClient:
    """Odoo client over the external `/jsonrpc` API, signed in with a login and API key."""

    def __init__(self, base_url: str, local_tz: str, db: str, login: str,
                 api_key: str, network_member_id: Optional[int] = None,
                 http_client=None):
        self.base_url = base_url.rstrip("/")
        self.local_tz = local_tz
        self.db = db
        self.login = login
        self.api_key = api_key
        self._network_member_id_override = network_member_id
        self._uid: Optional[int] = None
        self._network_member_id: Optional[int] = None
        if http_client is None:
            # Short connect timeout so an unreachable Odoo (e.g. VPN off) fails
            # fast and surfaces the "check your VPN" prompt quickly; allow a
            # longer read timeout for normal (slower) responses.
            http_client = httpx.Client(timeout=httpx.Timeout(20.0, connect=6.0))
        self._http = http_client

    # -- low-level transport ------------------------------------------------

    def _call(self, service: str, method: str, args: list):
        envelope = {"jsonrpc": "2.0", "method": "call",
                    "params": {"service": service, "method": method,
                               "args": args}}
        try:
            resp = self._http.post(f"{self.base_url}/jsonrpc", json=envelope)
        except httpx.RequestError as exc:
            raise OdooUnreachable(
                "Could not reach Odoo — check your VPN connection."
            ) from exc
        content_type = resp.headers.get("content-type", "")
        if "json" not in content_type.lower():
            raise RuntimeError(
                "Odoo did not return JSON — check the Odoo URL in Settings.")
        data = resp.json()
        if data.get("error"):
            message = _error_message(data["error"])
            if (data["error"].get("data") or {}).get("name") == "odoo.exceptions.AccessDenied":
                raise OdooAuthError(_API_KEY_REJECTED_MSG)
            raise RuntimeError(message)
        return data.get("result")

    def call_kw(self, model: str, method: str, args: list,
                kwargs: Optional[dict] = None):
        return self._call("object", "execute_kw",
                          [self.db, self.uid(), self.api_key, model, method,
                           args, kwargs or {}])

    # -- identity -----------------------------------------------------------

    def uid(self) -> int:
        if self._uid is None:
            if not (self.login and self.api_key):
                raise OdooAuthError(_MISSING_CREDENTIALS_MSG)
            uid = self._call("common", "authenticate",
                             [self.db, self.login, self.api_key, {}])
            if not uid:
                raise OdooAuthError(_API_KEY_REJECTED_MSG)
            self._uid = uid
        return self._uid

    def network_member_id(self) -> int:
        if self._network_member_id_override:
            return self._network_member_id_override
        if self._network_member_id is None:
            rows = self.call_kw(
                "network_member", "search_read",
                [[["user", "=", self.uid()]]],
                {"fields": ["id"], "limit": 1},
            )
            if not rows:
                raise RuntimeError(
                    "No network_member linked to this user")
            self._network_member_id = rows[0]["id"]
        return self._network_member_id

    # -- reads --------------------------------------------------------------

    def list_contracts(self, query: str = "", limit: int = 500) -> list[OdooRef]:
        domain: list = [["network_member", "=", self.network_member_id()]]
        if query:
            domain.append(["display_name", "ilike", query])
        rows = self.call_kw(
            "contract", "search_read",
            [domain],
            {"fields": ["display_name", "start_date", "end_date"],
             "limit": limit},
        )
        # Odoo sends `false` for an empty date field.
        refs = [OdooRef(id=row["id"], name=row.get("display_name") or "",
                        start_date=row.get("start_date") or None,
                        end_date=row.get("end_date") or None)
                for row in rows]
        # Sorted here: Odoo 19 can't use the unstored display_name as an `order`.
        return sorted(refs, key=lambda ref: ref.name.casefold())

    def existing_entries(self, start: datetime, end: datetime) -> list[dict]:
        start_utc = to_odoo_utc(start)
        end_utc = to_odoo_utc(end)
        rows = self.call_kw(
            "timesheet_entry", "search_read",
            [[["network_member_user_id", "=", self.uid()],
              ["start_time", "<=", end_utc],
              ["end_time", ">=", start_utc]]],
            {"fields": ["contract", "start_time", "end_time",
                        "work_description", "duration_h",
                        "internal_cost", "external_cost"],
             "context": self._context()},
        )
        normalized = []
        for row in rows or []:
            contract = row.get("contract")
            if isinstance(contract, (list, tuple)) and contract:
                contract_id = contract[0]
                contract_name = contract[1] if len(contract) > 1 else ""
            else:
                contract_id = None
                contract_name = ""
            normalized.append({
                "contract_id": contract_id,
                "contract_name": contract_name or "",
                "start_time": row.get("start_time"),
                "end_time": row.get("end_time"),
                "work_description": row.get("work_description") or "",
                "duration_h": float(row.get("duration_h") or 0.0),
                "internal_cost": float(row.get("internal_cost") or 0.0),
                "external_cost": float(row.get("external_cost") or 0.0),
            })
        return normalized

    def contract_rates(self, contract_ids: list[int]) -> dict[int, dict]:
        """Fetch per-contract rate attributes, keyed by contract id."""
        if not contract_ids:
            return {}
        rows = self.call_kw(
            "contract", "read",
            [list(contract_ids)],
            {"fields": ["internal_rate", "external_rate", "margin"]},
        )
        out: dict[int, dict] = {}
        for row in rows or []:
            out[row["id"]] = {
                "internal_rate": float(row.get("internal_rate") or 0.0),
                "external_rate": float(row.get("external_rate") or 0.0),
                "margin": float(row.get("margin") or 0.0),
            }
        return out

    # -- writes -------------------------------------------------------------

    def create_timesheet(self, contract_id: int, description: str,
                         start: datetime, end: datetime) -> int:
        start_utc = to_odoo_utc(start)
        end_utc = to_odoo_utc(end)
        uid = self.uid()
        member_id = self.network_member_id()
        vals = {
            "network_member": member_id,
            "contract": contract_id,
            "work_description": description,
            "start_time": start_utc,
            "end_time": end_utc,
        }
        context = {
            "lang": "en_US",
            "tz": self.local_tz,
            "uid": uid,
            "allowed_company_ids": [1],
            "default_start_time": start_utc,
            "default_end_time": end_utc,
        }
        return self.call_kw("timesheet_entry", "create", [vals],
                            {"context": context})

    # -- misc ---------------------------------------------------------------

    def test_connection(self) -> bool:
        return bool(self.uid())

    def _context(self) -> dict:
        return {
            "lang": "en_US",
            "tz": self.local_tz,
            "uid": self.uid(),
            "allowed_company_ids": [1],
        }


def _error_message(error) -> str:
    if isinstance(error, dict):
        data = error.get("data") or {}
        return (data.get("message") or error.get("message")
                or error.get("data", {}).get("debug") or str(error))
    return str(error)
