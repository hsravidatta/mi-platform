#!/usr/bin/env python3
"""Turn .env into a Kubernetes Secret manifest, read the way docker compose reads env_file:
KEY=value, `# comment` lines and inline ` # comment` after unquoted values ignored, surrounding quotes removed,
`export KEY=…` accepted. Usage: env2secret.py .env mi-env | kubectl apply -n mi -f -   (standard library only)
"""
from __future__ import annotations

import base64
import json
import re
import sys


def parse(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_.-]*$", k):
            continue
        v = v.strip()
        if v.startswith("#"):                   # KEY=   # comment  ->  empty, as compose reads it
            v = ""
        elif v[:1] in ("'", '"'):
            q = v[0]
            end = v.find(q, 1)
            v = v[1:end] if end > 0 else v[1:]
            if q == '"':
                v = v.replace("\\n", "\n")
        else:
            v = re.split(r"\s+#", v, maxsplit=1)[0].rstrip()
        out[k] = v
    return out


def manifest(env: dict[str, str], name: str) -> dict:
    return {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
            "metadata": {"name": name, "labels": {"app.kubernetes.io/part-of": "mi-platform"}},
            "data": {k: base64.b64encode(v.encode()).decode() for k, v in sorted(env.items())}}


if __name__ == "__main__":
    path, name = (sys.argv[1] if len(sys.argv) > 1 else ".env"), (sys.argv[2] if len(sys.argv) > 2 else "mi-env")
    with open(path, encoding="utf-8") as f:
        print(json.dumps(manifest(parse(f.read()), name)))
