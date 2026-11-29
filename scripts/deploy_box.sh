#!/bin/bash
# Box deploy (2026-11-29): the box's gateway checkout tracks the public
# origin/main and only ever FAST-FORWARDS. Never force, never edit on the box.
#
# Run ON the box, from the checkout:      scripts/deploy_box.sh
# From another machine (host from env):   ssh "$JARVIS_BOX_HOST" '~/jarvis-gateway/scripts/deploy_box.sh'
#
# Steps: refuse a dirty tree or a non-main branch -> fetch -> merge --ff-only
# -> pytest (on failure, step back to the old commit and stop) -> restart the
# unit -> confirm active. Deployment-private values (tailnet URLs, tokens)
# never live in the repo: .env (0600, gitignored), 0600 token files under
# ~/.config/jarvis-gateway/, and systemd drop-ins.
set -euo pipefail
cd "$(dirname "$0")/.."

UNIT="${JARVIS_GATEWAY_UNIT:-jarvis-gateway.service}"

branch=$(git rev-parse --abbrev-ref HEAD)
[ "$branch" = main ] || { echo "deploy_box: on '$branch', expected main" >&2; exit 1; }
[ -z "$(git status --porcelain --untracked-files=no)" ] || { echo "deploy_box: tracked files modified on the box; refusing" >&2; exit 1; }

git remote get-url origin >/dev/null 2>&1 || { echo "deploy_box: no 'origin' remote (want the public repo)" >&2; exit 1; }
if [ -e .env ] && [ "$(stat -c %a .env)" != 600 ]; then
  echo "deploy_box: warning: .env is mode $(stat -c %a .env), want 600 (chmod 600 .env)" >&2
fi

old=$(git rev-parse HEAD)
echo "[1/4] fetch origin/main, fast-forward only (from ${old:0:7})"
git fetch --quiet origin main
git merge --ff-only origin/main
new=$(git rev-parse HEAD)
if [ "$old" = "$new" ]; then echo "already at ${new:0:7}; nothing to deploy (env-only change? restart $UNIT by hand)"; exit 0; fi

echo "[2/4] pytest"
if ! .venv/bin/python -m pytest -q -p no:cacheprovider tests; then
  echo "deploy_box: tests failed; back to ${old:0:7}" >&2
  git reset --keep "$old"
  exit 1
fi

rollback() {
  echo "deploy_box: $1; back to ${old:0:7} and restarting (see: journalctl -u $UNIT -n 50)" >&2
  git reset --keep "$old"
  sudo -n systemctl restart "$UNIT" || true
  exit 1
}

echo "[3/4] restart $UNIT"
sudo -n systemctl restart "$UNIT" || rollback "restart failed"

echo "[4/4] confirm active (still up after 5 s)"
sleep 5
systemctl is-active --quiet "$UNIT" || rollback "$UNIT is not active after restart"
echo "deployed ${old:0:7} -> ${new:0:7}"
