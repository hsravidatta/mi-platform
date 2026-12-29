"""scripts/k8s: .env -> Secret like compose's env_file, and dev/prod detection with machine sizing."""
import base64
import importlib.util
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "k8s" / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_env_file_parsed_like_compose():
    e = _load("env2secret")
    env = e.parse('# comment\nA=1   # inline\nB="two # not a comment"\nC=\'x\'\nexport D=4\nE=   # empty\nF=a=b\n')
    assert env == {"A": "1", "B": "two # not a comment", "C": "x", "D": "4", "E": "", "F": "a=b"}
    m = e.manifest(env, "mi-env")
    assert m["kind"] == "Secret" and base64.b64decode(m["data"]["F"]).decode() == "a=b"


def test_every_example_key_survives():
    e = _load("env2secret")
    env = e.parse((ROOT / ".env.example").read_text())
    assert "PG_MAX_CONNECTIONS" in env and not any("#" in v for k, v in env.items() if k != "LLM_PRICES")


def test_sizing_tiers():
    d = _load("detect")
    assert d.tier({"cpus": 2, "mem_gb": 8}) == "small"
    assert d.tier({"cpus": 4, "mem_gb": 16}) == "medium"
    assert d.tier({"cpus": 8, "mem_gb": 32}) == "large"


def test_profile_rules(monkeypatch, tmp_path):
    d = _load("detect")
    monkeypatch.setattr(d, "machine", lambda: {"cpus": 4, "mem_gb": 16, "disk_free_gb": 80})
    monkeypatch.setattr(d, "ec2", lambda: {"instance_type": "m6i.xlarge", "region": "ap-south-1", "public_hostname": "ec2-x.compute.amazonaws.com"})
    monkeypatch.delenv("MI_PROFILE", raising=False)
    monkeypatch.chdir(tmp_path)

    def run(kind, ctx=""):
        monkeypatch.setattr(d, "kube", lambda: {"context": ctx, "kind": kind, "server": ""})
        monkeypatch.setattr("sys.argv", ["detect.py", "--out", str(tmp_path / "g")])
        d.main()
        return json.loads((tmp_path / "g" / "detected.json").read_text())
    assert run("none")["profile"] == "dev"
    assert run("k3d", "k3d-mi")["profile"] == "dev"
    info = run("eks", "arn:aws:eks:ap-south-1:1:cluster/mi")
    assert info["profile"] == "prod" and info["tier"] is None
    try:
        run("other", "gke_x")
        raise AssertionError("an unknown cluster must stop")
    except SystemExit as exc:
        assert "MI_PROFILE" in str(exc)
    monkeypatch.setenv("MI_PROFILE", "prod")
    assert run("k3d", "k3d-mi")["profile"] == "prod"
    monkeypatch.setenv("MI_PROFILE", "dev")
    run("none")
    s = (tmp_path / "g" / "sizing.yaml").read_text()
    assert 'API_WORKERS: "2"' in s and "replicas: 2" in s and "https://ec2-x.compute.amazonaws.com" in s
