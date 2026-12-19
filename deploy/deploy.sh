#!/usr/bin/env bash
# Deploy (or update) the hosted Gmail Cleaner on the VM that already runs the Cred demo and the other demos (its
# Caddy serves this too). Run from the repository root:
#
#   CLOUD_KEY_FILE=~/.config/cred-demo/groq_key \
#   ALLOWED_EMAILS=you@gmail.com \
#   deploy/deploy.sh ubuntu@130.210.42.157 [ssh key]
#
# ALLOWED_EMAILS may be left out: then the site runs the public demo only. Sign-in with Google also needs the Web
# OAuth client's JSON at ~/.config/gmail-cleaner/web_client.json (override with GOOGLE_CLIENT_FILE); without it the
# server starts in demo-only mode (it fails closed). See docs/HOSTING.md.
#
# It builds the image here (the VM has 1 GB of memory) and streams it over ssh. Secrets travel over ssh's stdin
# into files only the container's user can read (uid 10001, mode 400), never on a command line. The token key is
# made once on the VM and never leaves it.
set -euo pipefail

target="${1:?usage: deploy.sh user@host [ssh-key]}"
key="${2:-$HOME/.ssh/oracle_cred}"
host="${target#*@}"
base="${SITE_BASE:-${host//./-}.sslip.io}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/.." && pwd)"
client_file="${GOOGLE_CLIENT_FILE:-$HOME/.config/gmail-cleaner/web_client.json}"
ssh_=(ssh -i "$key" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 "$target")
: "${CLOUD_KEY_FILE:?set CLOUD_KEY_FILE to a file holding the cloud API key}"

[[ -z "$(git -C "$repo" status --porcelain -- gmail_cleaner deploy)" ]] || echo "note: uncommitted changes in gmail_cleaner/ or deploy/ ARE in the image" >&2

remote_arch="$("${ssh_[@]}" uname -m)"
[[ "$remote_arch" == "$(uname -m)" ]] || { echo "VM is $remote_arch, this machine is $(uname -m)" >&2; exit 1; }
"${ssh_[@]}" 'sudo docker network inspect vm_default >/dev/null && test -d /srv/caddy-sites' \
  || { echo "deploy the Cred demo first (its network vm_default and /srv/caddy-sites)" >&2; exit 1; }

echo "== building the image"
DOCKER_BUILDKIT=0 docker build -q -f "$here/Dockerfile" -t gmail-cleaner-hosted:deploy "$repo" >/dev/null
echo "== streaming it to the VM"
docker save gmail-cleaner-hosted:deploy | gzip -1 | "${ssh_[@]}" 'gunzip | sudo docker load -q'

echo "== settings and secrets"
tar -C "$here" -c compose.yaml | "${ssh_[@]}" 'mkdir -p ~/gmail-cleaner && chmod 700 ~/gmail-cleaner && tar -x -C ~/gmail-cleaner'
printf 'SITE_BASE=%s\nALLOWED_EMAILS=%s\nGMAIL_MODEL=%s\n' "$base" "${ALLOWED_EMAILS:-}" "${GMAIL_MODEL:-openai/gpt-oss-20b}" \
  | "${ssh_[@]}" 'umask 077 && cat > ~/gmail-cleaner/.env'
install_secret() {  # name, from stdin
  "${ssh_[@]}" "sudo rm -f ~/gmail-cleaner/$1 && sudo install -o 10001 -g 10001 -m 400 /dev/stdin ~/gmail-cleaner/$1"
}
tr -d '[:space:]' < "$CLOUD_KEY_FILE" | install_secret cloud_key
if [[ -f "$client_file" ]]; then
  python3 - "$client_file" "https://gmail.$base/oauth/callback" <<'PY' || exit 1
import json, sys
w = json.load(open(sys.argv[1])).get("web")
if not w:
    sys.exit("the client file isn't a Web application client (it has no \"web\" section)")
if sys.argv[2] not in w.get("redirect_uris", []):
    sys.exit(f"add {sys.argv[2]} to the client's Authorized redirect URIs, then download the JSON again")
PY
  install_secret google_client < "$client_file"
  echo "   Google sign-in: on for ${ALLOWED_EMAILS:-nobody (set ALLOWED_EMAILS)}"
else
  echo '{}' | install_secret google_client
  echo "   Google sign-in: off (no $client_file); the public demo runs"
fi
# the Fernet key: made once, on the VM (32 random bytes, url-safe base64)
"${ssh_[@]}" 'test -s ~/gmail-cleaner/token_key || (head -c 32 /dev/urandom | base64 | tr "+/" "-_" \
  | sudo install -o 10001 -g 10001 -m 400 /dev/stdin ~/gmail-cleaner/token_key)'
sed "s/SITE_BASE/$base/g" "$here/gmail.caddy" | "${ssh_[@]}" 'sudo tee /srv/caddy-sites/gmail-cleaner.caddy >/dev/null'

echo "== starting"
"${ssh_[@]}" 'cd ~/gmail-cleaner && sudo docker compose up -d --remove-orphans && sudo docker image prune -f >/dev/null \
  && sudo docker exec vm-caddy-1 caddy reload --config /etc/caddy/Caddyfile'

echo "== waiting for HTTPS"
for _ in $(seq 1 30); do
  if curl -fsS -m 10 -o /dev/null "https://gmail.$base/"; then echo "live: https://gmail.$base/"; exit 0; fi
  sleep 10
done
echo "not answering: https://gmail.$base/ (sudo docker compose logs in ~/gmail-cleaner)" >&2
exit 1
