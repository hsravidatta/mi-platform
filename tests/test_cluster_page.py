"""Admin → Cluster: reads Kubernetes with the API pod's account; admin-only rolling restart; Kubernetes-aware pages."""
import datetime as dt

import pytest

from mi import cluster

NOW = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fake_api(path, params=None, text=False):
    ns = "/api/v1/namespaces/mi"
    if path == "/version":
        return {"gitVersion": "v1.31.4-eks"}
    if path.endswith("/metrics.k8s.io/v1beta1/namespaces/mi/pods"):
        return {"items": [{"metadata": {"name": "api-1"}, "containers": [{"usage": {"cpu": "250000000n", "memory": "300Mi"}}]}]}
    if path.endswith("/metrics.k8s.io/v1beta1/nodes"):
        return {"items": [{"metadata": {"name": "ip-10-0-1-1"}, "usage": {"cpu": "1500m", "memory": "6Gi"}}]}
    if path == "/api/v1/nodes":
        return {"items": [{"metadata": {"name": n, "creationTimestamp": NOW, "labels": {"node.kubernetes.io/instance-type": "m6i.xlarge"}},
                           "status": {"allocatable": {"cpu": "3920m", "memory": "15000Mi"}, "nodeInfo": {"kubeletVersion": "v1.31"},
                                      "conditions": [{"type": "Ready", "status": "True"}]}} for n in ("ip-10-0-1-1", "ip-10-0-2-2")]}
    if path == f"{ns}/pods":
        def pod(name, comp, node, ready=True, restarts=0, waiting=None):
            st = {"ready": ready, "restartCount": restarts, "state": {"waiting": {"reason": waiting}} if waiting else {"running": {}}}
            return {"metadata": {"name": name, "creationTimestamp": NOW, "labels": {"app.kubernetes.io/name": comp}},
                    "spec": {"nodeName": node, "containers": [{"name": comp}],
                             "volumes": [{"name": "state", "persistentVolumeClaim": {"claimName": "mi-state"}}]},
                    "status": {"phase": "Running", "containerStatuses": [st]}}
        return {"items": [pod("api-1", "api", "ip-10-0-1-1"), pod("worker-1", "worker", "ip-10-0-2-2"),
                          pod("intake-1", "intake", "ip-10-0-1-1", ready=False, restarts=7, waiting="CrashLoopBackOff")]}
    if path == "/apis/apps/v1/namespaces/mi/deployments":
        def dep(name, desired, ready, tier="platform"):
            return {"metadata": {"name": name, "creationTimestamp": NOW, "labels": {"mi/tier": tier, "app.kubernetes.io/part-of": "mi-platform"}},
                    "spec": {"replicas": desired, "strategy": {"type": "RollingUpdate"}, "template": {"metadata": {}, "spec": {
                        "containers": [{"image": f"ecr/mi-core:main", "resources": {"requests": {"cpu": "1", "memory": "1Gi"}}}]}}},
                    "status": {"readyReplicas": ready}}
        return {"items": [dep("api", 3, 3), dep("worker", 3, 3), dep("intake", 1, 0)]}
    if "horizontalpodautoscalers" in path:
        return {"items": [{"spec": {"scaleTargetRef": {"name": "worker"}, "minReplicas": 3, "maxReplicas": 10}, "status": {"currentReplicas": 3}}]}
    if path == f"{ns}/events":
        return {"items": [{"lastTimestamp": NOW, "involvedObject": {"kind": "Pod", "name": "intake-1"}, "reason": "BackOff",
                           "message": "Back-off restarting failed container", "count": 9, "metadata": {}}]}
    if path == f"{ns}/persistentvolumeclaims":
        return {"items": [{"metadata": {"name": "mi-state"}, "spec": {"accessModes": ["ReadWriteOnce"], "storageClassName": "gp3"},
                           "status": {"phase": "Bound", "capacity": {"storage": "5Gi"}}}]}
    if "storageclasses" in path:
        return {"items": [{"metadata": {"name": "gp3"}, "provisioner": "ebs.csi.aws.com"}]}
    if "poddisruptionbudgets" in path:
        return {"items": [{"metadata": {"name": "worker"}}]}
    raise cluster.ClusterError(404, "not found")


@pytest.fixture
def k8s(monkeypatch):
    import socket
    from mi import health
    monkeypatch.setattr(cluster, "in_cluster", lambda: True)
    monkeypatch.setattr(cluster, "namespace", lambda: "mi")
    monkeypatch.setattr(cluster, "_get", fake_api)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: type("S", (), {"close": lambda self: None})())
    monkeypatch.setattr(health, "diag_tls", lambda deep=False: {"status": "warn", "steps": [
        {"name": "Issued by", "status": "warn", "detail": "mi-dev (self-signed)"}]})


def test_overview_reads_nodes_services_pods_volumes_events(k8s):
    o = cluster.overview()
    assert o["version"] == "v1.31.4-eks" and len(o["nodes"]) == 2 and o["metrics"]
    dep = {d["name"]: d for d in o["deployments"]}
    assert dep["worker"]["autoscale"] == {"min": 3, "max": 10, "current": 3} and dep["api"]["cpu_req_m"] == 1000
    pod = {p["name"]: p for p in o["pods"]}
    assert pod["intake-1"]["status"] == "CrashLoopBackOff" and pod["intake-1"]["restarts"] == 7 and not pod["intake-1"]["ok"]
    assert pod["api-1"]["cpu_m"] == 250 and pod["api-1"]["mem_mi"] == 300
    assert o["events"][0]["reason"] == "BackOff"
    vol = o["volumes"][0]
    assert "EFS" in vol["warn"] and vol["nodes"] == ["ip-10-0-1-1", "ip-10-0-2-2"]   # RWO volume on two nodes
    assert o["summary"]["status"] == "fail" and "intake" in o["summary"]["message"]


def test_quantities():
    assert cluster.cpu_m("250m") == 250 and cluster.cpu_m("2") == 2000 and round(cluster.cpu_m("1500000n")) == 2
    assert cluster.mem_mi("1Gi") == 1024 and cluster.mem_mi("512Mi") == 512 and round(cluster.mem_mi("1048576")) == 1


def test_restart_needs_the_switch_and_only_touches_platform_deployments(k8s, monkeypatch):
    monkeypatch.setenv("MI_CLUSTER_RESTART", "0")
    with pytest.raises(cluster.ClusterError) as e:
        cluster.restart("api")
    assert e.value.status == 403
    monkeypatch.setenv("MI_CLUSTER_RESTART", "1")
    monkeypatch.setattr(cluster, "_get", lambda path, *a, **k: {"metadata": {"labels": {}}, "spec": {}})
    with pytest.raises(cluster.ClusterError) as e:                    # not labelled part-of=mi-platform
        cluster.restart("coredns")
    assert e.value.status == 403
    with pytest.raises(cluster.ClusterError):
        cluster.restart("../../etc")


def test_logs_reject_odd_names(k8s):
    with pytest.raises(cluster.ClusterError):
        cluster.logs("api; rm -rf /")


def test_outside_kubernetes_it_says_so(monkeypatch):
    monkeypatch.setattr(cluster, "in_cluster", lambda: False)
    o = cluster.overview()
    assert o["kubernetes"] is False and cluster.summarize(o)["status"] == "skip"


def test_internal_traffic_on_kubernetes_never_goes_through_the_proxy():
    from mi import runtime
    assert ".svc" in runtime.INTERNAL_NO_PROXY.split(",") and ".cluster.local" in runtime.INTERNAL_NO_PROXY.split(",")


def test_database_page_is_read_only_on_kubernetes(monkeypatch):
    from fastapi import HTTPException
    from mi.api import admin
    monkeypatch.setattr(cluster, "in_cluster", lambda: True)
    monkeypatch.delenv("MI_DATASTORE_EDIT", raising=False)
    assert admin.platform_facts()["datastore_editable"] is False
    with pytest.raises(HTTPException) as e:
        admin._ds_editable()
    assert e.value.status_code == 409
    monkeypatch.setenv("MI_DATASTORE_EDIT", "1")
    admin._ds_editable()


def test_chart_gives_only_the_api_kubernetes_access_and_restart_is_limited():
    rbac = open("deploy/helm/mi-platform/templates/rbac.yaml").read()
    comp = open("deploy/helm/mi-platform/templates/components.yaml").read()
    assert "verbs: [patch]" in rbac and "resourceNames:" in rbac and "cluster.restart" in rbac
    assert "delete" not in rbac and "create" not in rbac and "secrets" not in rbac
    assert "automountServiceAccountToken: false" in comp


def test_profile_flavour_dependencies_and_readiness(k8s, monkeypatch):
    from mi.config import settings
    monkeypatch.setattr(settings, "pg_dsn", "postgresql://mi:mi@postgres:5432/mi", raising=False)
    monkeypatch.setattr(settings, "redis_url", "rediss://cache.abc.use1.cache.amazonaws.com:6379/0", raising=False)
    monkeypatch.setenv("MI_PROFILE", "prod")
    o = cluster.overview()
    assert o["profile"] == "prod" and o["flavour"] == "Amazon EKS"
    dep = {d["name"]: d for d in o["dependencies"]}
    assert dep["Redis"]["where"] == "outside the cluster" and dep["Redis"]["endpoint"].startswith("cache.abc")
    ready = {r["item"]: r for r in o["readiness"]}
    assert ready["worker: autoscaling"]["ok"] and not ready["api: autoscaling"]["ok"]
    assert ready["worker: disruption budget"]["ok"] and not ready["api: disruption budget"]["ok"]
    assert not ready["Shared state volume works across nodes"]["ok"]           # RWO gp3 on two nodes
    assert not ready["Trusted HTTPS certificate"]["ok"] and ready["Demo lab switched off"]["ok"]
    assert all(r["how"] for r in o["readiness"] if not r["ok"])               # every gap says how to fix it


def test_readiness_never_changes_the_runtime_status(k8s, monkeypatch):
    monkeypatch.setenv("MI_PROFILE", "dev")
    o = cluster.overview()
    o["deployments"] = [d for d in o["deployments"] if d["name"] != "intake"]
    o["pods"] = [p for p in o["pods"] if p["component"] != "intake"]
    o["volumes"] = []
    assert any(not r["ok"] for r in o["readiness"])
    assert cluster.summarize(o)["status"] == "ok"
