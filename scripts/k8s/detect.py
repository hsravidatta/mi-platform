#!/usr/bin/env python3
"""Work out where the platform is being installed, and size it to the machine.

Profile (dev or prod), in this order:
  1. MI_PROFILE=dev|prod in the environment (or .env);
  2. the EC2 instance tag `mi:profile` (needs "Allow tags in instance metadata" on the instance);
  3. the current kubectl context: an EKS cluster -> prod; a k3d cluster or no cluster -> dev (k3d is created);
     any other cluster -> stop and ask for MI_PROFILE (so a production cluster is never treated as a lab by guess).

Sizing (dev only, from this machine's CPUs and memory): small / medium / large -> API workers, worker replicas and
Postgres connections. Production sizing is in values-prod.yaml (the cluster scales, not one machine).

Writes <out>/profile, <out>/sizing.yaml and <out>/detected.json, and prints a summary. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import subprocess
import urllib.request


def sh(*cmd: str) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:
        return ""


def ec2() -> dict:
    """EC2 instance metadata (IMDSv2), 1 s timeouts: empty when not on EC2."""
    base = "http://169.254.169.254/latest"
    try:
        req = urllib.request.Request(f"{base}/api/token", method="PUT",
                                     headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"})
        tok = urllib.request.urlopen(req, timeout=1).read().decode()
    except Exception:
        return {}

    def get(path: str) -> str:
        try:
            r = urllib.request.Request(f"{base}/meta-data/{path}", headers={"X-aws-ec2-metadata-token": tok})
            return urllib.request.urlopen(r, timeout=1).read().decode().strip()
        except Exception:
            return ""
    out = {"instance_type": get("instance-type"), "region": get("placement/region"), "instance_id": get("instance-id"),
           "public_ipv4": get("public-ipv4"), "public_hostname": get("public-hostname"), "private_ipv4": get("local-ipv4")}
    tag = get("tags/instance/mi:profile")
    if tag and "<" not in tag:
        out["tag_profile"] = tag.lower()
    return {k: v for k, v in out.items() if v}


def machine() -> dict:
    mem_kb = 0
    try:
        for line in pathlib.Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                mem_kb = int(line.split()[1])
    except Exception:
        pass
    du = shutil.disk_usage("/")
    return {"cpus": os.cpu_count() or 1, "mem_gb": round(mem_kb / 1024 / 1024, 1), "disk_free_gb": round(du.free / 1e9, 1)}


def kube() -> dict:
    if not shutil.which("kubectl"):
        return {"context": "", "kind": "none"}
    ctx = sh("kubectl", "config", "current-context")
    if not ctx:
        return {"context": "", "kind": "none"}
    server = sh("kubectl", "config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}")
    if ctx.startswith("k3d-"):
        kind = "k3d"
    elif "eks.amazonaws.com" in server or ctx.startswith("arn:aws:eks:"):
        kind = "eks"
    else:
        kind = "other"
    return {"context": ctx, "server": server, "kind": kind}


def env_file_value(key: str) -> str:
    p = pathlib.Path(".env")
    if p.exists():
        for line in p.read_text().splitlines():
            if line.strip().startswith(f"{key}="):
                return line.split("=", 1)[1].split(" #")[0].strip().strip('"').strip("'")
    return ""


SIZES = {   # tier: (API workers, worker replicas, Postgres max_connections, Postgres shared_buffers)
    "small": (1, 1, 150, "256MB"),
    "medium": (2, 2, 300, "512MB"),
    "large": (4, 3, 400, "1GB"),
}


def tier(m: dict) -> str:
    if m["cpus"] >= 8 and m["mem_gb"] >= 30:
        return "large"
    if m["cpus"] >= 4 and m["mem_gb"] >= 14:
        return "medium"
    return "small"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="deploy/helm/mi-platform/.generated")
    a = ap.parse_args()
    m, e, k = machine(), ec2(), kube()
    forced = (os.environ.get("MI_PROFILE") or env_file_value("MI_PROFILE")).lower()
    if forced in ("dev", "prod"):
        profile, why = forced, "MI_PROFILE"
    elif e.get("tag_profile") in ("dev", "prod"):
        profile, why = e["tag_profile"], "EC2 tag mi:profile"
    elif k["kind"] == "eks":
        profile, why = "prod", f"kubectl context {k['context']} is an EKS cluster"
    elif k["kind"] in ("k3d", "none"):
        profile, why = "dev", ("k3d cluster" if k["kind"] == "k3d" else "no Kubernetes cluster yet: a k3d cluster will be created")
    else:
        raise SystemExit(f"kubectl points at {k['context']} ({k.get('server')}), which is neither k3d nor EKS. "
                         "Set MI_PROFILE=dev or MI_PROFILE=prod to say which it is.")
    t = tier(m)
    api_w, reps, pg_max, pg_buf = SIZES[t]
    host = os.environ.get("MI_PUBLIC_HOST") or env_file_value("MI_PUBLIC_HOST") or e.get("public_hostname") \
        or e.get("public_ipv4") or e.get("private_ipv4") or "localhost"
    warnings = []
    if profile == "dev":
        if m["mem_gb"] < 7.5:
            warnings.append(f"only {m['mem_gb']} GB of memory: 8 GB is the minimum, 16 GB recommended")
        if m["disk_free_gb"] < 25:
            warnings.append(f"only {m['disk_free_gb']} GB of free disk: images and data need about 25 GB")
    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "profile").write_text(profile + "\n")
    lines = [f"# generated by scripts/k8s/detect.py for this machine ({t}); do not edit, rerun make k8s-up"]
    if profile == "dev":
        lines += [
            "components:",
            "  api:",
            f"    env: {{API_WORKERS: \"{api_w}\"}}",
            "  worker:",
            f"    replicas: {reps}",
            "  postgres:",
            f"    args: [\"postgres\", \"-c\", \"max_connections={pg_max}\", \"-c\", \"shared_buffers={pg_buf}\"]",
            "  mock-graph:",
            f"    env: {{MAIL_EMU_HOST: mock-mail, GRAPH_PUBLIC_URL: \"http://{host}:8600\"}}",
            "envDefaults:",
            f"  PUBLIC_BASE_URL: \"https://{host}\"",
        ]
    (out / "sizing.yaml").write_text("\n".join(lines) + "\n")
    info = {"profile": profile, "why": why, "tier": t if profile == "dev" else None, "machine": m, "ec2": e,
            "kubernetes": k, "public_host": host, "warnings": warnings}
    (out / "detected.json").write_text(json.dumps(info, indent=2) + "\n")
    print(f"Profile: {profile} ({why})")
    print(f"Machine: {m['cpus']} CPU, {m['mem_gb']} GB memory, {m['disk_free_gb']} GB free disk"
          + (f" · EC2 {e.get('instance_type')} in {e.get('region')}" if e else ""))
    if profile == "dev":
        print(f"Sizing:  {t} -> API workers {api_w}, worker replicas {reps}, Postgres max_connections {pg_max}")
    print(f"Address: https://{host}")
    for w in warnings:
        print(f"WARNING: {w}")


if __name__ == "__main__":
    main()
