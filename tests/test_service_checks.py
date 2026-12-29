"""Service checks: the service name reaches service templates; lab hosts accept self-signed health URLs."""
import yaml

from mi import remediation


def test_service_templates_always_take_the_service_variable():
    saved_without = {"action": "linux.services.check", "template": "Linux - Check service", "allowed_vars": []}
    assert "service" in remediation.allowed_vars(saved_without)
    v = remediation._vars(saved_without, {"id": "s1", "action": "linux.services.check", "params": {"service": "nginx"}}, "MI1")
    assert v["service"] == "nginx"


def test_other_templates_keep_only_their_allowed_variables():
    sap = {"template": "SAP - Cancel job", "allowed_vars": ["jobname"]}
    assert remediation.allowed_vars(sap) == {"jobname"}
    v = remediation._vars(sap, {"params": {"jobname": "Z", "service": "nginx"}}, "MI1")
    assert "service" not in v and v["jobname"] == "Z"


def test_health_check_skips_certificate_verification_on_lab_hosts_only():
    play = yaml.safe_load(open("automation/playbooks/linux_check_service.yml"))[0]
    uri = next(t for t in play["tasks"] if t["name"] == "Health endpoint answers 200")["ansible.builtin.uri"]
    expr = uri["validate_certs"]
    assert "mi_health_validate_certs" in expr and "'lab'" in expr


def test_the_awx_emulator_passes_lab_or_real_to_the_playbook():
    src = open("mi/mocks/awx_app.py").read()
    i = src.index('hv = {k: v[k] for k in v if k.startswith("ansible_")')
    kept = src[i:i + 300]
    for var in ("mi_env", "mi_health_url", "mi_health_validate_certs"):
        assert f'"{var}"' in kept
