"""labctl: inject and clear lab faults (presenter tool).

  labctl status
  labctl break sap [--mode billing-job-lock]
  labctl fix sap          # break-glass reset; in the demo the agents fix it
  labctl reset
"""
from __future__ import annotations

import argparse
import json

import httpx

from mi.config import settings

H = {"Authorization": f"Bearer {settings.lab_token}"}


def status() -> dict:
    out = {}
    for name, url in (("sap", settings.lab_sap_url), ("salesforce+cpi", settings.lab_sfdc_url)):
        try:
            out[name] = httpx.get(f"{url}/lab/status", timeout=5).json()
        except httpx.HTTPError as exc:
            out[name] = {"error": str(exc)}
    return out


def break_area(area: str, mode: str) -> dict:
    if area != "sap":
        raise SystemExit("milestone 1 lab supports: sap (email and internet labs arrive in milestone 2)")
    return httpx.post(f"{settings.lab_sap_url}/lab/fault", json={"mode": mode}, headers=H, timeout=5).json()


def reset() -> dict:
    a = httpx.post(f"{settings.lab_sap_url}/lab/reset", headers=H, timeout=5).json()
    b = httpx.post(f"{settings.lab_sfdc_url}/lab/reset", headers=H, timeout=5).json()
    try:
        httpx.post(f"{settings.solarwinds_url}/lab/reset", timeout=5)
    except Exception:
        pass
    return {"sap": a, "salesforce+cpi": b}


def main() -> None:
    p = argparse.ArgumentParser(prog="labctl")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    b = sub.add_parser("break")
    b.add_argument("area")
    b.add_argument("--mode", default="billing-job-lock")
    f = sub.add_parser("fix")
    f.add_argument("area")
    sub.add_parser("reset")
    a = p.parse_args()
    if a.cmd == "status":
        res = status()
    elif a.cmd == "break":
        res = break_area(a.area, a.mode)
    else:
        res = reset()
    print(json.dumps(res, indent=2, default=str))


if __name__ == "__main__":
    main()
