"""Teams outgoing webhooks: one token per team (war room, exec), any team or channel names; Workflows URL test;
admin consent seen from the scopes Entra granted."""
import base64
import hashlib
import hmac

import pytest
from fastapi import HTTPException

from mi import m365
from mi.api import app as api
from mi.config import settings

TOK_W = base64.b64encode(b"war-room-team-secret").decode()
TOK_E = base64.b64encode(b"exec-team-secret").decode()


def sign(token: str, raw: bytes) -> str:
    return "HMAC " + base64.b64encode(hmac.new(base64.b64decode(token), raw, hashlib.sha256).digest()).decode()


@pytest.fixture
def two_tokens(monkeypatch):
    monkeypatch.setattr(settings, "teams_hmac_warroom", TOK_W, raising=False)
    monkeypatch.setattr(settings, "teams_hmac_exec", TOK_E, raising=False)
    monkeypatch.setattr(settings, "teams_hmac", "", raising=False)


def test_each_team_is_checked_with_its_own_token(two_tokens):
    raw = b'{"text": "<at>MI</at> status"}'
    api.teams_check_signature("warroom", raw, sign(TOK_W, raw))
    api.teams_check_signature("exec", raw, sign(TOK_E, raw))
    with pytest.raises(HTTPException):                       # the exec team's signature on the war-room URL
        api.teams_check_signature("warroom", raw, sign(TOK_E, raw))
    with pytest.raises(HTTPException):
        api.teams_check_signature("exec", raw, "HMAC nonsense")


def test_single_url_is_refused_once_the_two_team_tokens_are_used(two_tokens):
    with pytest.raises(HTTPException):
        api.teams_check_signature("single", b"{}", "")


def test_single_url_without_any_token_still_works_as_before(monkeypatch):
    for a in ("teams_hmac", "teams_hmac_exec", "teams_hmac_warroom"):
        monkeypatch.setattr(settings, a, "", raising=False)
    api.teams_check_signature("single", b"{}", "")
    with pytest.raises(HTTPException):                       # a team URL needs its token
        api.teams_check_signature("exec", b"{}", "")


def test_no_team_or_channel_names_are_built_in():
    src = open("mi/api/app.py").read() + open("mi/runtime.py").read() + open("mi/health.py").read()
    for name in ("MIM_ELT", "MIM_Warroom", "ELT team"):
        assert name not in src


def test_workflows_url_test_accepts_the_full_url(monkeypatch):
    from mi import health
    seen = {}
    monkeypatch.setattr(health, "network_steps", lambda st, url, label="", allow_path=False: seen.update(allow=allow_path) or False)
    health._diag_teams_url("https://prod-12.westus.logic.azure.com:443/workflows/abc/triggers/manual/paths/invoke?sig=x",
                           "War-room channel", True, False)
    assert seen["allow"] is True


def test_admin_consent_is_read_from_granted_scopes(monkeypatch):
    rows = [{"login": "priya.nair", "display": "Priya Nair",
             "scopes": "openid https://graph.microsoft.com/ChannelMessage.Read.All OnlineMeetingTranscript.Read.All"}]
    monkeypatch.setattr(m365, "tokens", lambda: rows)
    ok, who = m365.admin_consent_seen([m365.READ_SCOPE, m365.TRANSCRIPT_SCOPE])
    assert ok and who == "Priya Nair"
    rows[0]["scopes"] = "openid User.Read ChannelMessage.Send"
    assert m365.admin_consent_seen([m365.READ_SCOPE])[0] is False


def test_old_emulator_connections_do_not_count_against_the_live_test(monkeypatch):
    from mi import health
    monkeypatch.setattr(m365, "mode", lambda: "live")
    monkeypatch.setattr(m365, "tokens", lambda: [])
    monkeypatch.setattr(m365, "foreign_tokens", lambda: [{"login": "a", "display": "Asha"}, {"login": "b", "display": "Ben"}])
    monkeypatch.setattr(health, "network_steps", lambda *a, **k: True)
    monkeypatch.setattr(health.db, "q1", lambda *a, **k: None)
    for a, v in (("entra_tenant_id", "t"), ("entra_client_id", "c"), ("entra_client_secret", "s")):
        monkeypatch.setattr(settings, a, v, raising=False)
    monkeypatch.setattr(settings, "m365_scopes_at_signin", False, raising=False)
    r = health.diag_m365(deep=False)
    old = next(s for s in r["steps"] if s["name"].startswith("Old emulator connections"))
    assert old["status"] == "skip" and old["action"]["post"] == "/api/admin/m365/foreign"
    assert "Asha" in old["detail"]
