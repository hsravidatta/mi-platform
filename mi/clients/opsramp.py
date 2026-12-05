"""OpsRamp v2 API client: OAuth client-credentials token, alerts/search (pull), create alert."""
from __future__ import annotations

import time

from mi.clients import Logged
from mi.config import settings


class OpsRamp:
    def __init__(self) -> None:
        emulated = "api.opsramp.com" not in settings.opsramp_url
        self.c = Logged("opsramp", settings.opsramp_url, emulated=emulated)
        self._token: str | None = None
        self._exp = 0.0

    def token(self) -> str:
        if self._token and time.time() < self._exp - 60:
            return self._token
        r = self.c.request("POST", "/tenancy/auth/oauth/token", data={
            "grant_type": "client_credentials",
            "client_id": settings.opsramp_client_id,
            "client_secret": settings.opsramp_client_secret,
        }, headers={"Accept": "application/json"})
        r.raise_for_status()
        body = r.json()
        self._token, self._exp = body["access_token"], time.time() + int(body.get("expires_in", 7199))
        return self._token

    def _h(self) -> dict:
        return {"Authorization": f"Bearer {self.token()}", "Accept": "application/json"}

    def search(self, query_string: str, page_no: int = 1, page_size: int = 500) -> dict:
        r = self.c.request("GET", f"/api/v2/tenants/{settings.opsramp_tenant}/alerts/search", headers=self._h(), params={
            "queryString": query_string, "pageNo": page_no, "pageSize": page_size,
            "sortName": "id", "isDescendingOrder": "false"})
        r.raise_for_status()
        return r.json()

    def create_alert(self, alert: dict) -> dict:
        r = self.c.request("POST", f"/api/v2/tenants/{settings.opsramp_tenant}/alert", headers=self._h(), json=alert)
        r.raise_for_status()
        return r.json()
