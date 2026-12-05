import httpx

from mi import runtime
from mi.clients.servicenow import explain, flatten


def test_secret_roundtrip_and_mask():
    tok = runtime.encrypt("Pa$$w0rd#with$dollars")
    assert runtime.decrypt(tok) == "Pa$$w0rd#with$dollars" and "Pa$$" not in tok
    assert runtime.mask("abcdefghijkl") == "•••• ijkl" and runtime.mask("") == ""


def test_password_hash():
    h = runtime.hash_password("correct horse battery")
    assert runtime.check_password("correct horse battery", h)
    assert not runtime.check_password("wrong", h) and not runtime.check_password("x", None)


def test_flatten_keeps_raw_utc_watermark():
    row = {"number": {"value": "INC1", "display_value": "INC1"},
           "sys_updated_on": {"value": "2026-12-05 09:22:02", "display_value": "05-12-2026 14:52:02"},
           "priority": {"value": "1", "display_value": "1 - Critical"}}
    f = flatten(row)
    assert f["sys_updated_on"] == "05-12-2026 14:52:02" and f["_raw_sys_updated_on"] == "2026-12-05 09:22:02"
    assert f["priority"] == "1 - Critical"


def _resp(status, text, ctype="application/json"):
    return httpx.Response(status, text=text, headers={"content-type": ctype},
                          request=httpx.Request("GET", "https://dev1.service-now.com/api/now/table/incident"))


def test_explain_common_servicenow_failures():
    assert "hibernating" in explain(_resp(200, "<html>Your instance is hibernating</html>", "text/html"))
    assert "401" in explain(_resp(401, '{"error":{"message":"User Not Authenticated"}}'))
    assert "not JSON" in explain(_resp(200, "<html>login</html>", "text/html"))
    assert "403" in explain(_resp(403, '{"error":{"message":"ACL"}}'))


def test_setting_cast():
    d = runtime.BY_KEY
    assert runtime._cast(d["tls_verify"], "false") is False
    assert runtime._cast(d["snow_timeout"], "30") == 30
    assert runtime._cast(d["entra.groups"], '{"SG-X": "mim_manager"}') == {"SG-X": "mim_manager"}
