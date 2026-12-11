"""Teams: tokens are never used across emulator/live, and Teams people map to Cockpit users by their Entra identity."""
from mi import m365


class FakeDB:
    def __init__(self, tokens=(), links=(), users=()):
        self.tokens, self.links, self.users, self.updates = list(tokens), list(links), list(users), []

    def q(self, sql, args=()):
        if sql.startswith("UPDATE mi_m365_token SET issued_by"):
            self.updates.append(args)
            return []
        if "FROM mi_m365_token" in sql:
            return [dict(t) for t in self.tokens]
        if "FROM mi_user" in sql:
            return [{"login": u["login"]} for u in self.users if u["name"].lower() == args[0]]
        if "FROM mi_aad_link WHERE lower(name)" in sql:
            return [{"login": x["login"]} for x in self.links if (x["name"] or "").lower() == args[0]]
        raise AssertionError(sql)

    def q1(self, sql, args=()):
        if "FROM mi_aad_link WHERE oid" in sql:
            return next(({"login": x["login"]} for x in self.links if x["oid"] == args[0]), None)
        raise AssertionError(sql)


def _setup(monkeypatch, mode, **kw):
    fake = FakeDB(**kw)
    monkeypatch.setattr(m365, "db", fake)
    monkeypatch.setattr(m365, "mode", lambda: mode)
    monkeypatch.setattr(m365.runtime, "decrypt", lambda s: s)
    return fake


def test_emulator_tokens_are_ignored_in_live_mode(monkeypatch):
    emu = {"login": "priya.nair", "display": "Priya Nair", "refresh_token": "emu.eyJ1cG4iOiJwcml5YSJ9", "issued_by": None,
           "scopes": "ChannelMessage.Send"}
    real = {"login": "ravi.k", "display": "Ravi K", "refresh_token": "1.AQ4A-real-entra-token", "issued_by": None,
            "scopes": "ChannelMessage.Send"}
    fake = _setup(monkeypatch, "live", tokens=[emu, real])
    assert [r["login"] for r in m365.tokens()] == ["ravi.k"]
    assert [r["login"] for r in m365.foreign_tokens()] == ["priya.nair"]
    assert ("emulator", "priya.nair") in fake.updates and ("live", "ravi.k") in fake.updates      # backfilled
    try:
        m365.access_token("priya.nair")
        raise AssertionError("an emulator token must not be refreshed against Entra")
    except RuntimeError as exc:
        assert "emulator mode" in str(exc)
    _setup(monkeypatch, "emulator", tokens=[emu, real])
    assert [r["login"] for r in m365.tokens()] == ["priya.nair"]


def test_teams_people_map_without_explicit_setting(monkeypatch):
    _setup(monkeypatch, "live", links=[{"oid": "oid-1", "login": "ravi.k", "name": "Ravi K"}],
           users=[{"login": "priya.nair", "name": "Priya Nair"}, {"login": "p.n2", "name": "Same Name"},
                  {"login": "p.n3", "name": "Same Name"}])
    monkeypatch.setattr(m365.settings, "teams_approvers", {})
    assert m365.cockpit_login("Ravi Kumar (Contoso)", "oid-1") == ("ravi.k", "same Entra identity")
    assert m365.cockpit_login("Priya Nair") == ("priya.nair", "same name")
    assert m365.cockpit_login("Same Name")[0] is None                       # ambiguous: never guessed
    monkeypatch.setattr(m365.settings, "teams_approvers", {"Same Name": "p.n3"})
    assert m365.cockpit_login("Same Name") == ("p.n3", "Teams name → Cockpit login setting")


def test_sign_in_never_asks_for_admin_only_permissions(monkeypatch):
    from mi.api import entra
    monkeypatch.setattr(m365, "mode", lambda: "live")
    for k, v in {"m365_scopes_at_signin": True, "m365_read_messages": True, "m365_read_transcripts": True,
                 "email_mode": "graph"}.items():
        monkeypatch.setattr(m365.settings, k, v, raising=False)
    full = m365.scopes()
    signin = entra._signin_scopes().split()
    assert "ChannelMessage.Read.All" in full and "OnlineMeetingTranscript.Read.All" in full
    assert not set(signin) & set(m365.ADMIN_CONSENT_SCOPES)
    assert {"ChannelMessage.Send", "Mail.Send", "offline_access"} <= set(signin)
    assert entra._signin_scopes(teams=False) == "openid profile email"
    monkeypatch.setattr(m365.settings, "m365_scopes_at_signin", False)
    assert entra._signin_scopes() == "openid profile email"


def test_refused_consent_at_sign_in_retries_plain(monkeypatch):
    import asyncio

    from mi.api import entra

    class Req:
        session = {"entra": {"state": "s", "scope": "openid profile email offline_access ChannelMessage.Send", "next": "/#/mi"}}
    r = asyncio.run(entra.entra_callback(Req(), error="access_denied", error_description="AADSTS65004: User declined"))
    assert r.headers["location"].startswith("/auth/entra/login?basic=1&next=/%23/mi")

    class Plain:
        session = {"entra": {"state": "s", "scope": "openid profile email", "next": "/"}}
    r = asyncio.run(entra.entra_callback(Plain(), error="access_denied", error_description="AADSTS65004"))
    assert r.headers["location"].startswith("/login?err=")                    # a plain sign-in is never retried
