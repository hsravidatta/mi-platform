"""Admin → Platform → Cluster: what Kubernetes is running for the platform, read with the API pod's own service account.

No Kubernetes client library: plain HTTPS to the API server with the pod's token (/var/run/secrets/...). The chart
gives that account read-only access to its namespace (pods, logs, deployments, autoscalers, events, volumes) and to
nodes, plus one write permission when `cluster.restart` is on: patching the platform's own deployments, which is how a
rolling restart is asked for (the same as `kubectl rollout restart`). Outside Kubernetes everything here says so.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import re
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger("mi.cluster")
SA = Path(os.environ.get("MI_K8S_SA_DIR", "/var/run/secrets/kubernetes.io/serviceaccount"))
PART_OF = "app.kubernetes.io/part-of=mi-platform"


class ClusterError(RuntimeError):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status = status


def in_cluster() -> bool:
    return bool(os.environ.get("KUBERNETES_SERVICE_HOST")) and (SA / "token").exists()


def namespace() -> str:
    try:
        return (SA / "namespace").read_text().strip()
    except OSError:
        return os.environ.get("MI_NAMESPACE", "mi")


def _client() -> httpx.Client:
    host, port = os.environ["KUBERNETES_SERVICE_HOST"], os.environ.get("KUBERNETES_SERVICE_PORT", "443")
    if ":" in host:
        host = f"[{host}]"
    return httpx.Client(base_url=f"https://{host}:{port}", verify=str(SA / "ca.crt"), timeout=8, trust_env=False,
                        headers={"Authorization": f"Bearer {(SA / 'token').read_text().strip()}"})


def _get(path: str, params: dict | None = None, text: bool = False) -> Any:
    with _client() as c:
        r = c.get(path, params=params)
    if r.status_code >= 400:
        try:
            msg = r.json().get("message", r.text)
        except Exception:
            msg = r.text
        raise ClusterError(r.status_code, msg[:300])
    return r.text if text else r.json()


def _try(path: str, params: dict | None = None) -> tuple[Any, str]:
    """(result, "") or (None, why): a missing permission or add-on (metrics-server, autoscaling) is shown, not fatal."""
    try:
        return _get(path, params), ""
    except ClusterError as exc:
        why = "no permission" if exc.status == 403 else "not installed" if exc.status == 404 else f"HTTP {exc.status}"
        return None, why
    except Exception as exc:
        return None, type(exc).__name__


# ------------------------------------------------------------------ parsing
def _age(ts: str | None) -> str:
    if not ts:
        return ""
    s = int((dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))).total_seconds())
    return f"{s // 86400}d" if s >= 86400 else f"{s // 3600}h" if s >= 3600 else f"{s // 60}m" if s >= 60 else f"{s}s"


def cpu_m(q: str | None) -> float:
    """Kubernetes CPU quantity → millicores ('250m', '1', '1500000n')."""
    if not q:
        return 0.0
    q = str(q)
    for suf, f in (("n", 1e-6), ("u", 1e-3), ("m", 1.0)):
        if q.endswith(suf):
            return float(q[:-1]) * f
    return float(q) * 1000


def mem_mi(q: str | None) -> float:
    """Kubernetes memory quantity → MiB."""
    if not q:
        return 0.0
    m = re.fullmatch(r"([0-9.]+)([KMGTE]i?|k|m)?", str(q))
    if not m:
        return 0.0
    n, u = float(m.group(1)), m.group(2) or ""
    f = {"Ki": 1 / 1024, "Mi": 1, "Gi": 1024, "Ti": 1024 ** 2, "k": 1000 / 1048576, "K": 1000 / 1048576,
         "M": 1e6 / 1048576, "G": 1e9 / 1048576, "T": 1e12 / 1048576, "m": 1e-3 / 1048576, "": 1 / 1048576}.get(u, 1)
    return n * f


def _pod(p: dict, usage: dict) -> dict:
    st, spec = p.get("status", {}), p.get("spec", {})
    cs = st.get("containerStatuses") or []
    ready = sum(1 for c in cs if c.get("ready"))
    restarts = sum(c.get("restartCount", 0) for c in cs)
    reason, last = st.get("phase", ""), ""
    for c in cs:
        w = (c.get("state") or {}).get("waiting") or {}
        t = (c.get("state") or {}).get("terminated") or {}
        if w.get("reason"):
            reason = w["reason"]
        elif t.get("reason"):
            reason = t["reason"]
        lt = (c.get("lastState") or {}).get("terminated") or {}
        if lt.get("reason"):
            last = f"{lt['reason']} (exit {lt.get('exitCode')}) {_age(lt.get('finishedAt'))} ago"
    if p["metadata"].get("deletionTimestamp"):
        reason = "Terminating"
    owner = next((o["name"] for o in p["metadata"].get("ownerReferences", []) if o.get("kind") == "ReplicaSet"), "")
    u = usage.get(p["metadata"]["name"], {})
    return {"name": p["metadata"]["name"], "component": p["metadata"].get("labels", {}).get("app.kubernetes.io/name", owner),
            "ready": f"{ready}/{len(cs) or len(spec.get('containers', []))}", "ok": bool(cs) and ready == len(cs),
            "status": reason, "restarts": restarts, "last_restart": last, "node": spec.get("nodeName", ""),
            "ip": st.get("podIP", ""), "age": _age(p["metadata"].get("creationTimestamp")),
            "containers": [c["name"] for c in spec.get("containers", [])],
            "cpu_m": round(u["cpu"]) if u else None, "mem_mi": round(u["mem"]) if u else None}


def overview() -> dict:
    if not in_cluster():
        return {"kubernetes": False, "message": "This platform is not running on Kubernetes (Docker Compose or native)."}
    ns = namespace()
    out: dict[str, Any] = {"kubernetes": True, "namespace": ns, "notes": [], "restart_allowed": restart_allowed()}
    ver, _ = _try("/version")
    out["version"] = (ver or {}).get("gitVersion", "")
    # metrics (metrics-server): optional
    pm, why_pm = _try(f"/apis/metrics.k8s.io/v1beta1/namespaces/{ns}/pods")
    usage = {i["metadata"]["name"]: {"cpu": sum(cpu_m(c["usage"].get("cpu")) for c in i.get("containers", [])),
                                     "mem": sum(mem_mi(c["usage"].get("memory")) for c in i.get("containers", []))}
             for i in (pm or {}).get("items", [])}
    out["metrics"] = bool(pm)
    if not pm:
        out["notes"].append(f"CPU and memory use: metrics-server {why_pm} (EKS: add the metrics-server add-on)")
    nm, _ = _try("/apis/metrics.k8s.io/v1beta1/nodes")
    nuse = {i["metadata"]["name"]: i["usage"] for i in (nm or {}).get("items", [])}
    nodes, why_n = _try("/api/v1/nodes")
    out["nodes"] = []
    for n in (nodes or {}).get("items", []):
        lab, cap, alloc = n["metadata"].get("labels", {}), n["status"].get("capacity", {}), n["status"].get("allocatable", {})
        cond = {c["type"]: c["status"] for c in n["status"].get("conditions", [])}
        u = nuse.get(n["metadata"]["name"], {})
        out["nodes"].append({
            "name": n["metadata"]["name"], "ready": cond.get("Ready") == "True",
            "pressure": [k for k in ("MemoryPressure", "DiskPressure", "PIDPressure") if cond.get(k) == "True"],
            "instance": lab.get("node.kubernetes.io/instance-type") or lab.get("beta.kubernetes.io/instance-type", ""),
            "zone": lab.get("topology.kubernetes.io/zone", ""), "kubelet": n["status"].get("nodeInfo", {}).get("kubeletVersion", ""),
            "cpu_m": round(cpu_m(alloc.get("cpu") or cap.get("cpu"))), "mem_mi": round(mem_mi(alloc.get("memory") or cap.get("memory"))),
            "cpu_used_m": round(cpu_m(u.get("cpu"))) if u else None, "mem_used_mi": round(mem_mi(u.get("memory"))) if u else None,
            "age": _age(n["metadata"].get("creationTimestamp"))})
    if nodes is None:
        out["notes"].append(f"Nodes: {why_n}")
    pods, why_p = _try(f"/api/v1/namespaces/{ns}/pods")
    out["pods"] = sorted((_pod(p, usage) for p in (pods or {}).get("items", [])), key=lambda x: (x["ok"], x["component"], x["name"]))
    if pods is None:
        out["notes"].append(f"Pods: {why_p}")
    deps, why_d = _try(f"/apis/apps/v1/namespaces/{ns}/deployments")
    hpas, _ = _try(f"/apis/autoscaling/v2/namespaces/{ns}/horizontalpodautoscalers")
    hpa = {h["spec"]["scaleTargetRef"]["name"]: h for h in (hpas or {}).get("items", [])}
    out["deployments"] = []
    for d in (deps or {}).get("items", []):
        name, spec, st = d["metadata"]["name"], d["spec"], d.get("status", {})
        c0 = (spec["template"]["spec"].get("containers") or [{}])[0]
        req = (c0.get("resources") or {}).get("requests", {})
        h = hpa.get(name)
        mine = [p for p in out["pods"] if p["component"] == name]
        out["deployments"].append({
            "name": name, "tier": d["metadata"].get("labels", {}).get("mi/tier", ""),
            "desired": spec.get("replicas", 1), "ready": st.get("readyReplicas", 0), "updated": st.get("updatedReplicas", 0),
            "image": c0.get("image", "").rsplit("/", 1)[-1], "strategy": spec.get("strategy", {}).get("type", ""),
            "cpu_req_m": round(cpu_m(req.get("cpu"))), "mem_req_mi": round(mem_mi(req.get("memory"))),
            "restarts": sum(p["restarts"] for p in mine), "age": _age(d["metadata"].get("creationTimestamp")),
            "restarted_at": spec["template"]["metadata"].get("annotations", {}).get("kubectl.kubernetes.io/restartedAt", ""),
            "autoscale": {"min": h["spec"].get("minReplicas", 1), "max": h["spec"]["maxReplicas"],
                          "current": h.get("status", {}).get("currentReplicas")} if h else None,
            "mine": PART_OF.split("=")[1] == d["metadata"].get("labels", {}).get("app.kubernetes.io/part-of")})
    out["deployments"].sort(key=lambda x: ({"platform": 0, "data": 1, "lab": 2}.get(x["tier"], 3), x["name"]))
    if deps is None:
        out["notes"].append(f"Deployments: {why_d}")
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)
    evs, _ = _try(f"/api/v1/namespaces/{ns}/events", {"fieldSelector": "type=Warning"})
    rows = []
    for e in (evs or {}).get("items", []):
        ts = e.get("lastTimestamp") or e.get("eventTime") or e["metadata"].get("creationTimestamp")
        try:
            when = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except Exception:
            continue
        if when >= since:
            rows.append({"when": when.isoformat(), "ago": _age(str(ts)), "object": f"{e['involvedObject'].get('kind', '')}/{e['involvedObject'].get('name', '')}",
                         "reason": e.get("reason", ""), "message": (e.get("message") or "")[:300], "count": e.get("count", 1)})
    out["events"] = sorted(rows, key=lambda r: r["when"], reverse=True)[:50]
    pvcs, _ = _try(f"/api/v1/namespaces/{ns}/persistentvolumeclaims")
    scs, _ = _try("/apis/storage.k8s.io/v1/storageclasses")
    prov = {s["metadata"]["name"]: s.get("provisioner", "") for s in (scs or {}).get("items", [])}
    used_by: dict[str, set] = {}
    for p in (pods or {}).get("items", []):
        for v in p["spec"].get("volumes", []):
            if v.get("persistentVolumeClaim"):
                used_by.setdefault(v["persistentVolumeClaim"]["claimName"], set()).add(p["spec"].get("nodeName", ""))
    out["volumes"] = []
    for v in (pvcs or {}).get("items", []):
        name, modes = v["metadata"]["name"], v["spec"].get("accessModes", [])
        sc = v["spec"].get("storageClassName", "")
        nodes_using = sorted(n for n in used_by.get(name, set()) if n)
        warn = ""
        if "ReadWriteMany" not in modes and len(nodes_using) > 1:
            warn = f"used on {len(nodes_using)} nodes but ReadWriteOnce: pods on another node cannot mount it (use EFS)"
        elif "ReadWriteMany" not in modes and len(out["nodes"]) > 1 and name == "mi-state":
            warn = "shared by several services and ReadWriteOnce: on several nodes use EFS (volumes.state in values-prod)"
        out["volumes"].append({"name": name, "size": v["status"].get("capacity", {}).get("storage") or
                               v["spec"].get("resources", {}).get("requests", {}).get("storage", ""),
                               "modes": modes, "class": sc, "provisioner": prov.get(sc, ""), "phase": v["status"].get("phase", ""),
                               "nodes": nodes_using, "warn": warn})
    pdbs, _ = _try(f"/apis/policy/v1/namespaces/{ns}/poddisruptionbudgets")
    pdb_for = {p["metadata"]["name"] for p in (pdbs or {}).get("items", [])}
    for d in out["deployments"]:
        d["pdb"] = d["name"] in pdb_for
    out["profile"] = profile()
    out["flavour"] = flavour(out.get("version", ""), (nodes or {}).get("items", []))
    out["zones"] = sorted({n["zone"] for n in out["nodes"] if n["zone"]})
    out["lab"] = any(d["tier"] == "lab" for d in out["deployments"])
    out["dependencies"] = dependencies(out["deployments"])
    out["readiness"] = readiness(out)
    out["summary"] = summarize(out)
    return out


def profile() -> str:
    """dev | prod, from the chart (values `profile`, set by values-dev / values-prod)."""
    p = os.environ.get("MI_PROFILE", "dev").lower()
    return "prod" if p in ("prod", "production") else "dev"


def flavour(version: str, nodes: list[dict]) -> str:
    labels = [n["metadata"].get("labels", {}) for n in nodes]
    names = [n["metadata"]["name"] for n in nodes]
    if "-eks" in version or any("eks.amazonaws.com/nodegroup" in lab or "eks.amazonaws.com/compute-type" in lab for lab in labels):
        return "Amazon EKS"
    if any(nm.startswith("k3d-") for nm in names):
        return "k3d"
    if "+k3s" in version:
        return "k3s"
    if any("cloud.google.com/gke-nodepool" in lab for lab in labels):
        return "GKE"
    if any("kubernetes.azure.com/agentpool" in lab for lab in labels):
        return "AKS"
    return "Kubernetes"


def _hostport(url: str, default_port: int) -> tuple[str, int]:
    import urllib.parse
    u = urllib.parse.urlparse(url if "://" in url else f"x://{url}")
    return u.hostname or "", u.port or default_port


def dependencies(deps: list[dict]) -> list[dict]:
    """Postgres, Redis, NATS, Temporal: in this cluster (a data-tier service) or outside it (production: RDS,
    ElastiCache, NATS / Temporal of their own), and whether they answer from here."""
    import socket
    import time
    from mi.config import settings
    here = {d["name"]: d for d in deps}
    rows = []
    for name, url, port, svc in (("PostgreSQL", settings.pg_dsn, 5432, "postgres"), ("Redis", settings.redis_url, 6379, "redis"),
                                 ("NATS", settings.nats_url, 4222, "nats"), ("Temporal", settings.temporal_host, 7233, "temporal")):
        host, p = _hostport(url or "", port)
        short = host.split(".")[0]
        inside = short in here and (host == short or host.endswith((".svc", ".svc.cluster.local", ".cluster.local"))
                                    and f".{namespace()}." in f"{host}.")
        t = time.time()
        try:
            socket.create_connection((host, p), timeout=3).close()
            ok, detail = True, f"{host}:{p} answers"
        except OSError as exc:
            ok, detail = False, f"{host}:{p}: {exc}"
        rows.append({"name": name, "where": "in this cluster" if inside else "outside the cluster",
                     "service": short if inside else "", "endpoint": f"{host}:{p}", "ok": ok, "detail": detail,
                     "ms": round((time.time() - t) * 1000)})
    return rows


def readiness(o: dict) -> list[dict]:
    """What production needs, checked against what runs. In dev these are expected gaps (shown, not counted)."""
    deps = {d["name"]: d for d in o["deployments"]}
    multi = len(o["nodes"]) > 1
    items = []

    def add(item: str, ok: bool, detail: str, how: str) -> None:
        items.append({"item": item, "ok": ok, "detail": detail, "how": "" if ok else how})

    inside = [d["name"] for d in o["dependencies"] if d["where"] == "in this cluster"]
    add("Data stores are managed services", not inside,
        "PostgreSQL, Redis, NATS and Temporal run outside the cluster" if not inside else f"in the cluster: {', '.join(inside)}",
        "Amazon RDS (through RDS Proxy) and ElastiCache, NATS and Temporal from their own charts or Temporal Cloud: "
        "values-prod disables the in-cluster ones")
    for svc in ("api", "worker"):
        d = deps.get(svc)
        if not d:
            continue
        n = d["autoscale"]["min"] if d["autoscale"] else d["desired"]
        add(f"{svc}: at least 2 replicas", n >= 2, f"{n} minimum" if d["autoscale"] else f"{d['desired']} replica(s)",
            f"components.{svc}.replicas ≥ 2 or autoscale.min ≥ 2, so a node loss or upgrade does not stop it")
        add(f"{svc}: autoscaling", bool(d["autoscale"]),
            f"{d['autoscale']['min']}–{d['autoscale']['max']} pods on CPU" if d["autoscale"] else "fixed replica count",
            f"components.{svc}.autoscale: {{min, max, cpu}} (HorizontalPodAutoscaler; needs metrics-server)")
        add(f"{svc}: disruption budget", d["pdb"], "node drains take one pod at a time" if d["pdb"] else "none",
            f"components.{svc}.pdb: true")
    zones = o.get("zones", [])
    add("Nodes in 2 or more availability zones", len(zones) >= 2, ", ".join(zones) or "no zone labels",
        "an EKS node group spanning 2–3 subnets in different zones")
    st = next((v for v in o["volumes"] if v["name"] == "mi-state"), None)
    if st:
        add("Shared state volume works across nodes", "ReadWriteMany" in st["modes"] or not multi,
            f"{', '.join(st['modes'])} · {st['class'] or 'default'}" + ("" if multi else " (one node)"),
            "volumes.state: accessMode ReadWriteMany, storageClass efs-sc (Amazon EFS CSI driver)")
    plat = [d for d in o["deployments"] if d["tier"] == "platform"]
    local = [d["name"] for d in plat if d["image"].endswith((":local", ":latest")) or ":" not in d["image"]]
    add("Images from a registry, with a version", not local,
        "every platform image is versioned" if not local else f":local / :latest on {', '.join(local[:4])}",
        "make k8s-push (ECR), then global.imageRegistry and global.imageTag in values-prod.local.yaml")
    nores = [d["name"] for d in plat if not d["cpu_req_m"] or not d["mem_req_mi"]]
    add("CPU and memory requests on every service", not nores, "all set" if not nores else f"missing on {', '.join(nores[:5])}",
        "components.<name>.resources.requests, so the scheduler and autoscaler can plan")
    add("Demo lab switched off", not o.get("lab"), "no emulators or lab hosts" if not o.get("lab") else "emulators and lab hosts run",
        "lab.enabled: false (values-prod)")
    try:
        from mi import health
        tls = {s["name"]: s for s in health.diag_tls(False)["steps"]}
        issued = tls.get("Issued by", {})
        if issued:
            add("Trusted HTTPS certificate", issued["status"] == "ok" and tls.get("Expires", {}).get("status") != "fail",
                issued.get("detail", ""), "make k8s-cert with your certificate, or ACM on the load balancer / cert-manager")
    except Exception as exc:                            # the certificate check is informative here, never fatal
        log.debug("tls check for readiness failed: %s", exc)
    add("metrics-server", bool(o.get("metrics")), "CPU and memory use available" if o.get("metrics") else "not available",
        "EKS add-on metrics-server: autoscaling and the CPU / memory columns need it")
    return items


def summarize(o: dict) -> dict:
    """worst status: fail when a platform deployment has no ready pod or a node is not ready, warn on partial."""
    if not o.get("kubernetes"):
        return {"status": "skip", "message": o.get("message", "")}
    bad = [d for d in o.get("deployments", []) if d["tier"] != "lab" and d["desired"] > 0 and d["ready"] == 0]
    partial = [d for d in o.get("deployments", []) if 0 < d["ready"] < d["desired"]]
    lab_down = [d for d in o.get("deployments", []) if d["tier"] == "lab" and d["desired"] > 0 and d["ready"] == 0]
    nodes_down = [n for n in o.get("nodes", []) if not n["ready"]]
    pods_bad = [p for p in o.get("pods", []) if not p["ok"] and p["status"] not in ("Succeeded", "Completed")]
    vol = [v for v in o.get("volumes", []) if v["warn"]]
    if bad or nodes_down:
        st = "fail"
    elif partial or lab_down or pods_bad or vol:
        st = "warn"
    else:
        st = "ok"
    bits = ([f"{len(bad)} service(s) down: {', '.join(d['name'] for d in bad[:4])}"] if bad else []) + \
           ([f"{len(nodes_down)} node(s) not ready"] if nodes_down else []) + \
           ([f"{len(pods_bad)} pod(s) not ready"] if pods_bad and not bad else []) + \
           ([f"volume {vol[0]['name']}: {vol[0]['warn']}"] if vol else [])
    n_ok = sum(1 for d in o.get("deployments", []) if d["ready"] >= d["desired"])
    return {"status": st, "message": "; ".join(bits) or f"{n_ok}/{len(o.get('deployments', []))} services ready on "
                                                         f"{len(o.get('nodes', []))} node(s)"}


# ------------------------------------------------------------------ actions
def restart_allowed() -> bool:
    return os.environ.get("MI_CLUSTER_RESTART", "0") == "1"


def logs(pod: str, container: str = "", tail: int = 100, previous: bool = False) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", pod or "") or (container and not re.fullmatch(r"[a-z0-9-]{1,63}", container)):
        raise ClusterError(400, "bad pod or container name")
    # only pods in the platform's own namespace: the permission is namespaced, so nothing else can be read
    params = {"tailLines": max(1, min(int(tail), 1000)), "timestamps": "true"}
    if container:
        params["container"] = container
    if previous:
        params["previous"] = "true"
    return _get(f"/api/v1/namespaces/{namespace()}/pods/{pod}/log", params, text=True)


def restart(name: str) -> dict:
    """Rolling restart of one of the platform's own deployments (patch its pod template's restartedAt annotation)."""
    if not restart_allowed():
        raise ClusterError(403, "restart is switched off in this install (Helm value cluster.restart)")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", name or ""):
        raise ClusterError(400, "bad deployment name")
    ns = namespace()
    d = _get(f"/apis/apps/v1/namespaces/{ns}/deployments/{name}")
    if d["metadata"].get("labels", {}).get("app.kubernetes.io/part-of") != "mi-platform":
        raise ClusterError(403, f"{name} is not part of the MI platform")
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = {"spec": {"template": {"metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": now}}}}}
    with _client() as c:
        r = c.patch(f"/apis/apps/v1/namespaces/{ns}/deployments/{name}", json=body,
                    headers={"Content-Type": "application/strategic-merge-patch+json"})
    if r.status_code >= 400:
        raise ClusterError(r.status_code, (r.json().get("message") if r.headers.get("content-type", "").startswith("application/json") else r.text)[:300])
    return {"deployment": name, "restarted_at": now, "strategy": d["spec"].get("strategy", {}).get("type", "")}


def replicas() -> dict[str, int]:
    """Desired replicas per platform deployment (used by Performance & scale); {} outside Kubernetes or without access."""
    if not in_cluster():
        return {}
    d, _ = _try(f"/apis/apps/v1/namespaces/{namespace()}/deployments", {"labelSelector": PART_OF})
    return {x["metadata"]["name"]: x["spec"].get("replicas", 1) for x in (d or {}).get("items", [])}
