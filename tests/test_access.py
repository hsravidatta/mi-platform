import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from mi import access
from mi.config import settings

SAP_STEP = {"id": "INC1-R1", "tier": 3, "step": {"action": "sap.job.cancel"}}
SAP_T2 = {"id": "INC1-R2", "tier": 2, "step": {"action": "sap.wp.restart_dialog"}}
HOST_T2 = {"id": "INC1-R9", "tier": 2, "step": {"action": "linux.service.restart"}}
DECLARE = {"id": "INC1-declare", "tier": 2, "step": {}}


@pytest.mark.parametrize("role,approval,ok", [
    ("mim_manager", SAP_STEP, True), ("lob_engineer", SAP_STEP, False), ("lob_engineer", SAP_T2, True),
    ("app_engineer", SAP_T2, True), ("app_engineer", HOST_T2, False), ("app_engineer", DECLARE, False),
    ("infra_engineer", HOST_T2, True), ("infra_engineer", SAP_T2, False), ("elt_viewer", SAP_T2, False),
    ("lob_engineer", DECLARE, True), ("mim_manager", DECLARE, True),
])
def test_approval_matrix(role, approval, ok):
    assert access.can_decide(role, approval)[0] is ok


def test_local_login_role_comes_from_access_yaml(monkeypatch):
    monkeypatch.setattr(settings, "cockpit_users", "ryan.mitchell:pw:elt_viewer,wei.zhang:pw:elt_viewer")
    r = access.local_login("ryan.mitchell", "pw")
    assert r["role"] == "mim_manager" and r["display"] == "Ryan Mitchell"
    assert access.local_login("wei.zhang", "pw")["role"] == "app_engineer"
    assert access.local_login("wei.zhang", "wrong") is None


def test_entra_mapping_precedence():
    listed = access.entra_identity({"preferred_username": "Aiko.Tanaka@northwind.example", "roles": ["MI.Manager"]})
    assert listed["role"] == "infra_engineer" and listed["display"] == "Aiko Tanaka"      # user list wins
    by_role = access.entra_identity({"preferred_username": "new.person@northwind.example", "name": "New Person",
                                     "roles": ["MI.AppEngineer"], "groups": ["SG-MI-Managers"]})
    assert by_role["role"] == "app_engineer" and by_role["display"] == "New Person"       # app role before group
    by_group = access.entra_identity({"preferred_username": "x@northwind.example", "groups": ["SG-Windows-Linux-Engineers"]})
    assert by_group["role"] == "infra_engineer"
    assert access.entra_identity({"preferred_username": "y@northwind.example"})["role"] == "elt_viewer"


def test_id_token_validation(monkeypatch):
    from mi.api import entra
    monkeypatch.setattr(settings, "entra_tenant_id", "tid-1")
    monkeypatch.setattr(settings, "entra_client_id", "cid-1")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(time.time())
    claims = {"iss": "https://login.microsoftonline.com/tid-1/v2.0", "aud": "cid-1", "tid": "tid-1", "iat": now,
              "exp": now + 300, "nonce": "n1", "preferred_username": "maxwell.okafor@northwind.example"}
    tok = jwt.encode(claims, key, algorithm="RS256")
    got = entra.validate_id_token(tok, "n1", signing_key=key.public_key())
    assert access.entra_identity(got)["role"] == "mim_manager"
    with pytest.raises(jwt.InvalidTokenError):
        entra.validate_id_token(tok, "other-nonce", signing_key=key.public_key())
    bad = jwt.encode({**claims, "aud": "someone-else"}, key, algorithm="RS256")
    with pytest.raises(jwt.InvalidTokenError):
        entra.validate_id_token(bad, "n1", signing_key=key.public_key())
