#!/usr/bin/env bash
# Install Playwright Chromium's system packages without failing a job on a mirror that is mid-sync
# (2026-12-16: "File has unexpected size ... Mirror sync in progress?" broke four e2e jobs in a day).
# Run from frontend/ after `npx playwright install chromium`.
#   1. `playwright install-deps` (apt), up to three times, switching x64 to Azure's mirror after a failure.
#   2. If apt still fails but Chromium already launches on this runner, continue with a warning, unless
#      PLAYWRIGHT_DEPS_REQUIRED=1 (screenshot comparisons depend on the installed fonts).
set -uo pipefail

attempts=${PLAYWRIGHT_DEPS_ATTEMPTS:-3}
pause=${PLAYWRIGHT_DEPS_PAUSE:-20}
apt_dir=${PLAYWRIGHT_APT_DIR:-/etc/apt}

for ((n = 1; n <= attempts; n++)); do
  sudo -E env "PATH=$PATH" npx playwright install-deps chromium && exit 0
  echo "::warning::installing Chromium system packages failed (attempt $n of $attempts)"
  [ "$n" -lt "$attempts" ] || break
  # ports.ubuntu.com (arm64) is left alone: only the retry helps there.
  for list in "$apt_dir"/sources.list "$apt_dir"/sources.list.d/*.list "$apt_dir"/sources.list.d/*.sources; do
    [ -f "$list" ] || continue
    sudo sed -i -E 's#https?://(archive|security)\.ubuntu\.com/ubuntu#http://azure.archive.ubuntu.com/ubuntu#g' "$list"
  done
  sleep $((pause * n))
done

if [ "${PLAYWRIGHT_DEPS_REQUIRED:-0}" != 1 ] &&
  node -e "require('@playwright/test').chromium.launch().then((b) => b.close())"; then
  echo "::warning::apt failed, but Chromium launches with the packages already on this runner; continuing"
  exit 0
fi
echo "::error::Chromium system packages could not be installed"
exit 1
