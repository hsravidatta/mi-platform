"""TLS certificate: the health check reads the served certificate; `make k8s-cert` and `make k8s-up` keep it."""
import datetime as dt
import socket
import ssl
import threading

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from mi import health
from mi.config import settings


def _cert(tmp_path, days):
    key = ec.generate_private_key(ec.SECP256R1())
    ca = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Corp CA")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "mi.corp.test")]))
            .issuer_name(ca).public_key(key.public_key()).serial_number(7)
            .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=days))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("mi.corp.test")]), False)
            .sign(key, hashes.SHA256()))
    c, k = tmp_path / "c.pem", tmp_path / "k.pem"
    c.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    k.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return c, k


@pytest.fixture
def served(tmp_path, monkeypatch, request):
    c, k = _cert(tmp_path, request.param)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(c, k)
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]

    def loop():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            try:
                ctx.wrap_socket(conn, server_side=True).close()
            except Exception:
                conn.close()
    threading.Thread(target=loop, daemon=True).start()
    monkeypatch.setattr(settings, "public_base_url", "https://mi.corp.test", raising=False)
    monkeypatch.setattr(health, "_tls_targets", lambda: [("127.0.0.1", port, "mi.corp.test")])
    yield
    srv.close()


@pytest.mark.parametrize("served", [200], indirect=True)
def test_a_valid_company_certificate_is_healthy(served):
    r = health.run("tls")
    by = {s["name"]: s for s in r["steps"]}
    assert r["status"] == "ok"
    assert by["Issued by"]["detail"] == "Test Corp CA" and by["Covers mi.corp.test"]["status"] == "ok"
    assert by["Trusted by public CAs"]["status"] == "skip"           # company CA: noted, not a warning


@pytest.mark.parametrize("served", [20], indirect=True)
def test_amber_under_30_days(served):
    assert health.run("tls")["status"] == "warn"


@pytest.mark.parametrize("served", [3], indirect=True)
def test_red_under_7_days(served):
    assert health.run("tls")["status"] == "fail"


def test_k8s_up_keeps_a_certificate_installed_with_make_k8s_cert():
    up = open("scripts/k8s/up.sh").read()
    assert "mi/cert-source" in up and '[ "$CERT_SOURCE" = custom ]' in up
    inst = open("scripts/k8s/install-cert.sh").read()
    assert "mi/cert-source=custom" in inst and "-checkend" in inst and "-checkhost" in inst
