#!/usr/bin/env bash
# Milestone 2: pull pinned local models (Laya decision model, Qwen3 embeddings/reranker) listed in
# models/models.lock.yaml. Weights are pulled, never committed. Needs git-lfs.
set -euo pipefail
cd "$(dirname "$0")/.."
python3 - <<'PY'
import subprocess, yaml, pathlib
lock = yaml.safe_load(open("models/models.lock.yaml"))
for m in lock["models"]:
    dest = pathlib.Path("models") / m["dir"]
    if m["revision"].startswith("<"):
        print(f"skip {m['repo']}: pin a commit SHA in models.lock.yaml first"); continue
    if not dest.exists():
        subprocess.run(["git", "clone", "--filter=blob:none", f"https://huggingface.co/{m['repo']}", str(dest)], check=True)
    subprocess.run(["git", "-C", str(dest), "checkout", m["revision"]], check=True)
    subprocess.run(["git", "-C", str(dest), "lfs", "pull"], check=True)
    print("ok", m["repo"], m["revision"])
PY
