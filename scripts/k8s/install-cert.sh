#!/usr/bin/env bash
# Install your own TLS certificate for the MI Cockpit on Kubernetes (k3d on EC2, or EKS with the ingress serving TLS).
#   make k8s-cert CERT=mi.crt KEY=mi.key [CHAIN=ca-chain.crt] [HOST=mi.example.com]
# Checks the files first (key matches, not expired, covers HOST, chain complete), then writes the TLS secret the
# ingress serves (mi-tls). The ingress picks it up within seconds: no restart. Renewal: run it again with the new files.
# `make k8s-up` never replaces a certificate installed this way.
set -euo pipefail
cd "$(dirname "$0")/../.."
NS=${MI_NAMESPACE:-mi}
CERT=${CERT:-}; KEY=${KEY:-}; CHAIN=${CHAIN:-}; HOST=${HOST:-}
die() { echo "ERROR: $*" >&2; exit 1; }
ok() { echo "  ✓ $*"; }
[ -n "$CERT" ] && [ -n "$KEY" ] || die "usage: make k8s-cert CERT=<certificate.crt> KEY=<private.key> [CHAIN=<ca-chain.crt>] [HOST=<dns name>]"
for f in "$CERT" "$KEY" ${CHAIN:+"$CHAIN"}; do [ -r "$f" ] || die "cannot read $f"; done
command -v openssl >/dev/null || die "openssl is not installed (sudo apt-get install -y openssl)"
kubectl get namespace "$NS" >/dev/null 2>&1 || die "no Kubernetes install in namespace $NS: run 'make k8s-up' first"

echo "== Checking the files"
openssl x509 -in "$CERT" -noout 2>/dev/null || die "$CERT is not a PEM certificate (convert: openssl x509 -inform der -in $CERT -out mi.crt)"
openssl pkey -in "$KEY" -noout 2>/dev/null || die "$KEY is not a PEM private key, or it has a passphrase (remove it: openssl pkey -in $KEY -out mi.key)"
[ "$(openssl x509 -in "$CERT" -noout -pubkey | openssl sha256)" = "$(openssl pkey -in "$KEY" -pubout | openssl sha256)" ] \
  || die "the private key does not belong to this certificate"
ok "the private key matches the certificate"
openssl x509 -in "$CERT" -noout -checkend 0 >/dev/null || die "the certificate has expired ($(openssl x509 -in "$CERT" -noout -enddate | cut -d= -f2))"
END=$(openssl x509 -in "$CERT" -noout -enddate | cut -d= -f2)
if openssl x509 -in "$CERT" -noout -checkend $((30*86400)) >/dev/null; then ok "valid until $END"
else echo "  ! valid until $END: less than 30 days left"; fi
SANS=$(openssl x509 -in "$CERT" -noout -ext subjectAltName 2>/dev/null | tail -n +2 | tr -d ' ' || true)
if [ -n "$HOST" ]; then
  openssl x509 -in "$CERT" -noout -checkhost "$HOST" | grep -q "does match" \
    || die "the certificate does not cover $HOST (it covers: ${SANS:-only its subject name})"
  ok "covers $HOST"
else
  echo "  - no HOST given: the certificate covers ${SANS:-only its subject name}"
fi

# full chain: certificate first, then the issuing CA(s) unless the certificate file already has them
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
cp "$CERT" "$TMP/full.crt"
if [ -n "$CHAIN" ]; then printf '\n' >> "$TMP/full.crt"; cat "$CHAIN" >> "$TMP/full.crt"; fi
NCERTS=$(grep -c "BEGIN CERTIFICATE" "$TMP/full.crt")
awk -v d="$TMP" '/BEGIN CERTIFICATE/{n++} n>1{print > d"/rest.pem"}' "$TMP/full.crt"
if [ -s "$TMP/rest.pem" ] && openssl verify -partial_chain -CAfile "$TMP/rest.pem" "$CERT" >/dev/null 2>&1; then
  ok "chain complete: $NCERTS certificate(s), the certificate verifies against its issuer"
elif openssl verify "$CERT" >/dev/null 2>&1; then
  ok "issued by a CA this machine already trusts"
elif [ "$(openssl x509 -in "$CERT" -noout -issuer_hash)" = "$(openssl x509 -in "$CERT" -noout -subject_hash)" ]; then
  echo "  ! self-signed certificate: browsers will warn"
else
  die "the issuing CA certificate is missing: pass CHAIN=<the CA / intermediate certificate file from your CA>"
fi
if openssl verify "$TMP/full.crt" >/dev/null 2>&1 || openssl verify -untrusted "$TMP/rest.pem" "$CERT" >/dev/null 2>&1; then
  PUBLIC=yes; ok "trusted by the public CA list on this machine (Microsoft Teams can call the callback URLs)"
else
  PUBLIC=no; echo "  ! not from a public CA: company browsers that trust your CA are fine, but Microsoft Teams"
  echo "    cannot call /teams/outgoing/... with it (it trusts public CAs only)"
fi

echo "== Installing it as secret mi-tls in namespace $NS"
kubectl -n "$NS" create secret tls mi-tls --cert="$TMP/full.crt" --key="$KEY" --dry-run=client -o yaml \
  | kubectl label --local -f - mi/cert-source=custom -o yaml | kubectl apply -f - >/dev/null
ok "installed (the ingress serves it within a few seconds)"

if [ -n "$HOST" ]; then
  echo "== Using https://$HOST as the platform's address"
  if helm status mi -n "$NS" >/dev/null 2>&1; then
    helm upgrade mi deploy/helm/mi-platform -n "$NS" --reuse-values --set ingress.host="$HOST" --wait --timeout 10m >/dev/null \
      && ok "ingress answers for $HOST" || echo "  ! the ingress host was not changed: run 'make k8s-diagnose'"
  fi
  if [ -f .env ]; then
    if grep -q '^PUBLIC_BASE_URL=' .env; then sed -i "s|^PUBLIC_BASE_URL=.*|PUBLIC_BASE_URL=https://$HOST|" .env
    else echo "PUBLIC_BASE_URL=https://$HOST" >> .env; fi
    python3 scripts/k8s/env2secret.py .env mi-env | kubectl -n "$NS" apply -f - >/dev/null
  fi
  kubectl -n "$NS" exec deploy/api -- python -c "from mi import runtime; runtime.save('public_base_url', 'https://$HOST', 'make k8s-cert')" >/dev/null 2>&1 \
    && ok "public base URL set (Teams links, sign-in redirect, callback URLs)" \
    || echo "  ! set Admin → General → Public base URL to https://$HOST yourself"
  echo "   DNS: point $HOST at this machine's address. Entra app registration: redirect URIs use https://$HOST"
fi
echo "Done. Check it in Admin → Integration health → TLS certificate."
