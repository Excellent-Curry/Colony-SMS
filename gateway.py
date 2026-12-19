"""SMS gateway adapters (NFR-05). The rest of the app only talks to `SmsGateway`,
so a different Android gateway can be added by writing one more subclass."""
from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from functools import lru_cache

import httpx

from .config import get_settings

logger = logging.getLogger("colony_sms.gateway")


@dataclass
class GatewayResult:
    ok: bool
    message_id: str | None = None
    state: str = "submitted"        # submitted | sent | delivered (only meaningful when ok)
    error: str | None = None
    temporary: bool = True          # failed attempts: worth retrying?
    unreachable: bool = False       # could not even reach the gateway
    raw: str = ""


@dataclass
class StatusResult:
    state: str                      # submitted | sent | delivered | failed
    error: str | None = None


class SmsGateway(ABC):
    name = "base"

    @abstractmethod
    def send(self, to: str, message: str) -> GatewayResult:
        """Submit one SMS. A successful result means *accepted*, not delivered."""

    @abstractmethod
    def get_status(self, message_id: str) -> StatusResult | None:
        """Latest known state of a submitted message, or None if unknown."""

    @abstractmethod
    def is_available(self) -> tuple[bool, str]:
        """(reachable, human-readable detail) for the dashboard."""


class SimulationGateway(SmsGateway):
    """Records messages in memory and logs them; nothing leaves the machine."""
    name = "simulation"

    def __init__(self):
        self.outbox: list[dict] = []

    def send(self, to: str, message: str) -> GatewayResult:
        message_id = f"sim-{len(self.outbox) + 1}"
        self.outbox.append({"id": message_id, "to": to, "message": message})
        logger.info("[SIMULATION] SMS to %s: %s", to, message)
        return GatewayResult(ok=True, message_id=message_id, state="sent", raw="simulated")

    def get_status(self, message_id: str) -> StatusResult | None:
        return StatusResult("delivered")

    def is_available(self) -> tuple[bool, str]:
        return True, "Simulation mode: messages are recorded but no SMS is sent"


class AndroidGateway(SmsGateway):
    """'SMS Gateway for Android' (capcom6) in local-server or cloud mode, using HTTP Basic auth.

    Request:  POST {base}{message_path}  {"message": "...", "phoneNumbers": ["+91..."]}
    Response: {"id": "...", "state": "Pending", ...}
    Status:   GET  {base}{message_path}/{id}  ->  Pending | Processed | Sent | Delivered | Failed
    """
    name = "android"
    _STATE_MAP = {"pending": "submitted", "processed": "submitted", "sent": "sent",
                  "delivered": "delivered", "failed": "failed"}

    def __init__(self, base_url: str, username: str, password: str, message_path: str,
                 health_path: str, timeout: float):
        self.base = base_url.rstrip("/")
        self.auth = (username, password)
        self.message_url = self.base + message_path
        self.health_url = self.base + health_path
        self.timeout = timeout

    def send(self, to: str, message: str) -> GatewayResult:
        try:
            resp = httpx.post(self.message_url, auth=self.auth, timeout=self.timeout,
                              json={"message": message, "phoneNumbers": [to]})
        except httpx.TimeoutException:
            return GatewayResult(False, error="Gateway timed out", unreachable=True)
        except httpx.HTTPError as exc:
            return GatewayResult(False, error=f"Gateway unreachable: {exc.__class__.__name__}",
                                 unreachable=True)
        raw = resp.text[:2000]
        if resp.status_code in (200, 201, 202):
            data = self._json(resp)
            state = self._STATE_MAP.get(str(data.get("state", "")).lower(), "submitted")
            if state == "failed":
                return GatewayResult(False, error="Gateway reported the message as failed", raw=raw)
            return GatewayResult(True, message_id=data.get("id"), state=state, raw=raw)
        if resp.status_code in (401, 403):
            return GatewayResult(False, error="Gateway rejected the credentials (check "
                                 "GATEWAY_USERNAME / GATEWAY_PASSWORD)", temporary=False, raw=raw)
        if resp.status_code in (400, 422):
            return GatewayResult(False, error=f"Gateway rejected the message: {raw[:200]}",
                                 temporary=False, raw=raw)
        return GatewayResult(False, error=f"Gateway error HTTP {resp.status_code}", raw=raw)

    def get_status(self, message_id: str) -> StatusResult | None:
        try:
            resp = httpx.get(f"{self.message_url}/{message_id}", auth=self.auth,
                             timeout=self.timeout)
        except httpx.HTTPError:
            return None
        if resp.status_code != 200:
            return None
        data = self._json(resp)
        state = self._STATE_MAP.get(str(data.get("state", "")).lower())
        if state is None:
            return None
        error = None
        for recipient in data.get("recipients") or []:
            error = error or recipient.get("error")
        return StatusResult(state, error)

    def is_available(self) -> tuple[bool, str]:
        try:
            resp = httpx.get(self.health_url, auth=self.auth, timeout=5)
        except httpx.HTTPError as exc:
            return False, f"Cannot reach the phone ({exc.__class__.__name__})"
        if resp.status_code == 200:
            return True, "Gateway reachable"
        if resp.status_code in (401, 403):
            return False, "Gateway reachable, but the credentials were rejected"
        return False, f"Gateway answered HTTP {resp.status_code}"

    @staticmethod
    def _json(resp: httpx.Response) -> dict:
        try:
            data = resp.json()
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}


# ---- factory ---------------------------------------------------------------
_override: SmsGateway | None = None


def set_gateway(gateway: SmsGateway | None) -> None:
    """Swap the active gateway (used by tests)."""
    global _override
    _override = gateway


@lru_cache
def _build() -> SmsGateway:
    cfg = get_settings()
    if cfg.sms_gateway == "android":
        return AndroidGateway(cfg.gateway_base_url, cfg.gateway_username, cfg.gateway_password,
                              cfg.gateway_message_path, cfg.gateway_health_path,
                              cfg.gateway_timeout)
    if cfg.sms_gateway != "simulation":
        raise ValueError(f"Unknown SMS_GATEWAY '{cfg.sms_gateway}' (use 'simulation' or 'android')")
    return SimulationGateway()


def get_gateway() -> SmsGateway:
    return _override or _build()
