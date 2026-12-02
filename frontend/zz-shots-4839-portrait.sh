#!/bin/bash
# THROWAWAY runner for the PR #4839 portrait shots on the Mac mini (never committed).
set -euo pipefail
tag="${1:?after|before}"
port="${2:?preview port}"
cd "$(dirname "$0")"
if [ ! -d node_modules ]; then
  echo "[shots] no node_modules: APFS-cloning the shots-4839 copy (same package-lock)"
  cp -Rc "$HOME/validation/mini-test/shots-4839/rigplane-core/frontend/node_modules" node_modules
fi
git log -1 --format='[shots] HEAD %H %s'
npm run build 2>&1 | tail -4
export RP_I18N_PREVIEW_PORT="$port"
export SHOTS_OUT="$HOME/validation/mini-test/shots-4839-portrait"
export SHOTS_TAG="$tag"
npx playwright test -c ./playwright.i18n.config.ts zz-shots-4839 -g portrait
ls -la "$SHOTS_OUT"
