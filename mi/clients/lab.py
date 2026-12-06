"""Clients for the demo lab: SAP S/4HANA and Salesforce/CPI emulators (real vendor paths). Demo-only backends, not
integrations: in a real estate their signals arrive through OpsRamp, Dynatrace, AppDynamics and Splunk."""
from __future__ import annotations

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
