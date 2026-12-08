"""Vault providers, AWX client rules, remediation batching and the AWX emulator (no services needed)."""
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from mi import remediation, vault
from mi.clients.awx import Awx


def test_ssh_key_roundtrip():
    priv, pub = vault.generate_ssh_key("unit")
    assert priv.startswith("-----BEGIN OPENSSH PRIVATE KEY-----") and pub.startswith("ssh-ed25519 ")
    d = vault.describe("k", {"username": "u", "ssh_key": priv})
    assert d["kind"] == "ssh_key" and d["key_ok"] and d["fingerprint"].startswith("SHA256:")
    assert d["public_key"] == pub.rsplit(" ", 1)[0]
    assert "PRIVATE" not in json.dumps(d)            # nothing secret leaves describe()
    assert vault.ssh_public("not a key") == ("", "")


def test_hashicorp_kv2(monkeypatch):
    """Token and AppRole sign-in, KV v2 read/write/list against a fake Vault."""
    store, calls = {}, []
    cfg = {"vault_provider": "hashicorp", "vault_addr": "https://vault.test:8200", "vault_kv_mount": "secret",
           "vault_prefix": "mi-platform/", "vault_auth": "approle", "vault_role_id": "rid", "vault_secret_id": "sid",
           "vault_namespace": "itops"}
    monkeypatch.setattr(vault, "_get", lambda k, d=None: cfg.get(k, d))
    vault._tok.update(token=None, exp=0, key="")

    def resp(code, body=None):
        return httpx.Response(code, json=body, request=httpx.Request("GET", "https://vault.test"))

    def post(url, headers=None, json=None, timeout=None):
        calls.append(("POST", url, dict(headers or {})))
        if url.endswith("/v1/auth/approle/login"):
            assert json == {"role_id": "rid", "secret_id": "sid"}
            return resp(200, {"auth": {"client_token": "s.tok", "lease_duration": 600}})
        assert headers["X-Vault-Token"] == "s.tok" and headers["X-Vault-Namespace"] == "itops"
        store[url.split("/data/", 1)[1]] = json["data"]
        return resp(200, {})

    def get(url, headers=None, timeout=None, params=None):
        key = url.split("/data/", 1)[1]
        return resp(200, {"data": {"data": store[key]}}) if key in store else resp(404, {})

    def request(method, url, headers=None, timeout=None):
        assert method == "LIST" and url.endswith("/v1/secret/metadata/mi-platform")
        return resp(200, {"data": {"keys": [k.split("/", 1)[1] for k in store] + ["sub/"]}})

    monkeypatch.setattr(vault.httpx, "post", post)
    monkeypatch.setattr(vault.httpx, "get", get)
    monkeypatch.setattr(vault.httpx, "request", request)
    monkeypatch.setattr("mi.runtime.audit", lambda *a, **k: None)
    vault.write("prod-linux", {"username": "ansible", "password": "pw"}, "unit")
    assert store == {"mi-platform/prod-linux": {"username": "ansible", "password": "pw"}}
    assert vault.read("prod-linux")["password"] == "pw"
    assert vault._hv_list() == ["prod-linux"]
    assert sum(1 for c in calls if c[1].endswith("/login")) == 1          # AppRole token reused
    with pytest.raises(vault.VaultError, match="not found"):
        vault.read("missing")
    with pytest.raises(vault.VaultError, match="lower-case"):
        vault.write("Bad_Name", {"password": "x"}, "unit")


def test_template_prompts():
    assert Awx.template_check({"ask_limit_on_launch": True, "ask_variables_on_launch": True,
                               "ask_job_type_on_launch": True, "ask_credential_on_launch": True}) == []
    assert Awx.template_check({}) == ["Limit", "Variables", "Job type (for check mode)", "Credentials"]


def test_batches_and_vars(monkeypatch):
    cfg = {"rem_batch_size": 2, "rem_canary": True}
    monkeypatch.setattr(remediation, "_set", lambda k, d=None: cfg.get(k, d))
    assert remediation._batches(["a", "b", "c", "d", "e"], 5) == [["a"], ["b", "c"], ["d", "e"]]
    assert remediation._batches(["a", "b", "c"], 1) == [["a"], ["b"], ["c"]]       # group's max batch wins
    assert remediation._batches(["a"], 5) == [["a"]]
    cfg["rem_canary"] = False
    assert remediation._batches(["a", "b", "c"], 5) == [["a", "b"], ["c"]]
    a = {"allowed_vars": ["service"], "extra_vars": {"service": "orders-api", "port": 8080}}
    v = remediation._vars(a, {"id": "R1", "action": "x", "params": {"service": "nginx", "cmd": "rm -rf /"}}, "INC1")
    assert v == {"service": "nginx", "port": 8080, "mi_incident": "INC1", "mi_step": "R1", "mi_action": "x"}


@pytest.fixture()
def awx(tmp_path, monkeypatch):
    monkeypatch.setenv("AWX_EMU_STATE", str(tmp_path / "awx.json"))
    import importlib

    from mi.mocks import awx_app
    importlib.reload(awx_app)
    return TestClient(awx_app.app), awx_app


def test_awx_emulator(awx):
    c, mod = awx
    H = {"Authorization": "Bearer t"}
    assert c.get("/api/v2/job_templates/").status_code == 401
    t = {x["name"]: x for x in c.get("/api/v2/job_templates/", headers=H).json()["results"]}
    tid = t["Linux - Restart service"]["id"]
    assert c.post(f"/api/v2/job_templates/{tid}/launch/", headers=H, json={}).status_code == 400          # no limit
    assert c.post(f"/api/v2/job_templates/{tid}/launch/", headers=H, json={"limit": "evil-host"}).status_code == 400
    assert c.post(f"/api/v2/job_templates/{tid}/launch/", headers=H, json={"limit": "lab-linux-1", "credentials": [99]}).status_code == 400
    cred = c.post("/api/v2/credentials/", headers=H, json={"name": "MI - x", "credential_type": 1, "inputs": {"username": "u", "ssh_key_data": "KEY"}}).json()
    assert cred["inputs"]["ssh_key_data"] == "$encrypted$"
    c.post("/_lab/break", json={"host": "lab-linux-1"})
    assert c.get("/_lab/health/lab-linux-1/orders-api").status_code == 503

    def run(name, job_type="run"):
        j = c.post(f"/api/v2/job_templates/{t[name]['id']}/launch/", headers=H,
                   json={"limit": "lab-linux-1", "job_type": job_type, "credentials": [cred["id"]], "extra_vars": {"service": "orders-api"}}).json()
        for _ in range(50):
            s = c.get(f"/api/v2/jobs/{j['job']}/", headers=H).json()
            if s["status"] in ("successful", "failed", "error"):
                return s, c.get(f"/api/v2/jobs/{j['job']}/job_host_summaries/", headers=H).json()["results"]
            time.sleep(0.2)
        raise AssertionError("job did not finish")
    s, _ = run("Linux - Check service")
    assert s["status"] == "failed"
    s, hs = run("Linux - Restart service", "check")                       # dry run changes nothing
    assert s["status"] == "successful" and hs[0]["changed"] == 1
    assert c.get("/_lab/health/lab-linux-1/orders-api").status_code == 503
    s, _ = run("Linux - Restart service")
    assert s["status"] == "successful" and c.get("/_lab/health/lab-linux-1/orders-api").status_code == 200
    c.post("/_lab/fail-next", json={"host": "lab-linux-1"})
    s, hs = run("Linux - Check service")
    assert s["status"] == "failed" and hs[0]["dark"] == 1


def test_awx_emulator_hosts_and_trace(awx):
    c, mod = awx
    H = {"Authorization": "Bearer t"}
    h = c.post("/api/v2/inventories/1/hosts/", headers=H, json={"name": "my-vm", "variables": json.dumps({"ansible_host": "10.0.0.9"})}).json()
    assert json.loads(h["variables"])["mi_emulated"] is False                       # added hosts are real
    assert c.post("/api/v2/inventories/1/hosts/", headers=H, json={"name": "my-vm"}).status_code == 400
    c.patch(f"/api/v2/hosts/{h['id']}/", headers=H, json={"variables": json.dumps({"ansible_host": "10.0.0.10", "ansible_port": 2222})})
    v = json.loads(next(x for x in c.get("/api/v2/inventories/1/hosts/", headers=H).json()["results"] if x["name"] == "my-vm")["variables"])
    assert (v["ansible_host"], v["ansible_port"]) == ("10.0.0.10", 2222)
    assert c.patch("/api/v2/hosts/3/", headers=H, json={"variables": "{}"}).status_code == 403   # built-in lab host
    t = c.post("/_lab/trace", headers=H, json={"host": "vm-sap-app-01"}).json()["steps"]
    assert t[-1]["name"] == "Real or emulated" and t[-1]["ok"] is False                 # emulated: never connects
    t = c.post("/_lab/trace", headers=H, json={"host": "nope"}).json()["steps"]
    assert t[0]["ok"] is False and "Add to AWX inventory" in t[0]["hint"]
    assert c.post("/_lab/trace", json={"host": "my-vm"}).status_code == 401
