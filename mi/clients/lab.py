"""Clients for the SAP / Salesforce / CPI lab emulators (real vendor paths) and the public Salesforce Trust API."""
from __future__ import annotations

import httpx

from mi.clients import Logged
from mi.config import settings


class SapLab:
    """SAP S/4HANA emulator: OData API_SALES_ORDER_SRV + Basis (SM50/SM12/SM37/ST22) endpoints."""

    def __init__(self) -> None:
        self.c = Logged("sap", settings.lab_sap_url, emulated=True,
                        headers={"Authorization": f"Bearer {settings.lab_token}"})

    def get(self, path: str, **params) -> dict:
        r = self.c.request("GET", path, params=params)
        r.raise_for_status()
        return r.json()

    def post(self, path: str, body: dict | None = None) -> dict:
        r = self.c.request("POST", path, json=body or {})
        r.raise_for_status()
        return r.json()


class SfdcLab:
    """Salesforce org + SAP Integration Suite (CPI) emulator."""

    def __init__(self) -> None:
        self.c = Logged("salesforce+cpi", settings.lab_sfdc_url, emulated=True,
                        headers={"Authorization": f"Bearer {settings.lab_token}"})

    def get(self, path: str, **params) -> dict:
        r = self.c.request("GET", path, params=params)
        r.raise_for_status()
        return r.json()

    def post(self, path: str, body: dict | None = None) -> dict:
        r = self.c.request("POST", path, json=body or {})
        r.raise_for_status()
        return r.json()


def trust_status() -> dict:
    """Real public Trust API when SFDC_INSTANCE_KEY is set; emulated answer otherwise or when unreachable."""
    key = settings.sfdc_instance_key
    if key:
        try:
            c = Logged("salesforce-trust", settings.sfdc_trust_url, emulated=False, timeout=4)
            r = c.request("GET", f"/v1/instances/{key}/status")
            if r.status_code == 200:
                body = r.json()
                return {"instance": key, "status": body.get("status", "UNKNOWN"), "source": "api.status.salesforce.com"}
        except httpx.HTTPError:
            pass
    return {"instance": key or "emulated", "status": "OK", "source": "emulated"}
