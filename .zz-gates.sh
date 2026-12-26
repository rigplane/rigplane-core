cd frontend
npm run build >/tmp/mor6689-build.log 2>&1 || { tail -5 /tmp/mor6689-build.log; exit 1; }
echo "=== check"; npm run check 2>&1 | tail -2; npm run lint 2>&1 | tail -3
echo "=== journey"; npx playwright test -c ./playwright.journey.config.ts --output /tmp/mor6689-pw 2>&1 | grep -E "✘|sim-audio|[0-9]+ (passed|failed|flaky)" | tail -15
