#!/usr/bin/env bash
# Regenerate deploy/requirements.lock: the hosted image's dependencies, pinned with hashes, for python 3.12 on
# linux x86_64 (the VM). Edit the versions below, run it, rebuild.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
work="$(mktemp -d)"; trap 'rm -rf "$work"' EXIT
pip install -q --dry-run --ignore-installed --only-binary=:all: --python-version 3.12 \
  --platform manylinux_2_28_x86_64 --platform manylinux_2_17_x86_64 --platform manylinux2014_x86_64 --platform any \
  --target "$work/t" --report "$work/r.json" \
  "google-auth==2.63.7" "google-auth-oauthlib==1.6.0" "requests==2.34.2" "cryptography==51.0.1"
python3 - "$work/r.json" "$here/requirements.lock" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))
out = ["# Pinned, hash-checked dependencies of the hosted image (python:3.12, linux x86_64), installed with",
       "# pip install --require-hashes --no-deps. Regenerate with deploy/lock.sh when the dependencies change."]
for i in sorted(r["install"], key=lambda i: i["metadata"]["name"].lower()):
    out.append(f'{i["metadata"]["name"]}=={i["metadata"]["version"]} --hash=sha256:{i["download_info"]["archive_info"]["hashes"]["sha256"]}')
open(sys.argv[2], "w").write("\n".join(out) + "\n")
PY
echo "wrote $here/requirements.lock"
