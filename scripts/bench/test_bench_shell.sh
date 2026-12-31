#!/usr/bin/env bash
# Plain-bash tests for scripts/bench/guard.sh and scripts/bench/bench-lock.sh.
# Run: bash scripts/bench/test_bench_shell.sh  (bash 3.2 compatible, as on macOS)
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GUARD="$HERE/guard.sh"
LOCK="$HERE/bench-lock.sh"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
PASSED=0
FAILED=0

ok() { PASSED=$((PASSED + 1)); echo "ok   - $1"; }
bad() { FAILED=$((FAILED + 1)); echo "FAIL - $1"; }

# expect <wanted-rc> <description> <command...>
expect() {
    local want="$1" desc="$2"
    shift 2
    "$@" >"$WORK/out" 2>&1
    local got=$?
    if [ "$got" -eq "$want" ]; then ok "$desc"; else bad "$desc (rc=$got, want $want)"; cat "$WORK/out"; fi
}

# Clean environment for the guard: only PATH survives.
clean() { env -i PATH="$PATH" "$@"; }

# --- guard: environment switches -------------------------------------------
expect 0 "guard passes a clean environment" clean bash "$GUARD" check-env
for name in ICOM_ALLOW_PTT ICOM_ALLOW_CW_TX ICOM_ALLOW_AUDIO_TX ICOM_ALLOW_POWER_CONTROL RIGPLANE_HW_ALLOW_TX; do
    expect 1 "guard check-env fails when $name=1" clean "$name=1" bash "$GUARD" check-env
    expect 1 "guard check-env fails when $name is set empty" clean "$name=" bash "$GUARD" check-env
    rm -f "$WORK/ran"
    expect 1 "guard run refuses to start a command when $name=0" \
        clean "$name=0" bash "$GUARD" run -- touch "$WORK/ran"
    if [ -e "$WORK/ran" ]; then bad "command ran despite $name"; else ok "command not started with $name set"; fi
done

# --- guard: argv flags -------------------------------------------------------
for flag in --tx-allowed --tuner-allowed --tx-al --tun --tuner-allowed=1; do
    rm -f "$WORK/ran"
    expect 1 "guard run refuses argv containing $flag" \
        clean bash "$GUARD" run -- touch "$WORK/ran" "$flag"
    if [ -e "$WORK/ran" ]; then bad "command ran despite $flag"; else ok "command not started with $flag"; fi
done
rm -f "$WORK/ran"
expect 0 "guard run executes a benign read-only command" \
    clean bash "$GUARD" run -- touch "$WORK/ran" --timeout 6 --template t --read-only --hardware
if [ -e "$WORK/ran" ]; then ok "benign command ran"; else bad "benign command did not run"; fi
expect 2 "guard rejects an unknown mode" clean bash "$GUARD" bogus

# --- guard: macOS SSH Local Network privacy -----------------------------------
cat >"$WORK/uname" <<'EOF'
#!/bin/sh
printf '%s\n' "$BENCH_TEST_UNAME"
EOF
chmod +x "$WORK/uname"

rm -f "$WORK/ran"
expect 1 "guard refuses nohup over SSH on macOS" \
    clean PATH="$WORK:$PATH" BENCH_TEST_UNAME=Darwin SSH_CONNECTION=present \
    nohup bash "$GUARD" run -- touch "$WORK/ran" </dev/null
if [ -e "$WORK/ran" ]; then bad "nohup command ran despite refusal"; else ok "nohup command did not run"; fi
if grep -Fq 'scripts/bench/README.md' "$WORK/out"; then
    ok "nohup refusal points to the README"
else
    bad "nohup refusal did not point to the README"
fi
expect 0 "guard allows a live SSH run on macOS" \
    clean PATH="$WORK:$PATH" BENCH_TEST_UNAME=Darwin SSH_CONNECTION=present \
    bash "$GUARD" run -- true
expect 0 "guard allows nohup from a local terminal on macOS" \
    clean PATH="$WORK:$PATH" BENCH_TEST_UNAME=Darwin \
    nohup bash "$GUARD" run -- true </dev/null
expect 0 "guard allows nohup over SSH on Linux" \
    clean PATH="$WORK:$PATH" BENCH_TEST_UNAME=Linux SSH_CONNECTION=present \
    nohup bash "$GUARD" run -- true </dev/null

# --- lock ---------------------------------------------------------------------
export BENCH_LOCK_DIR="$WORK/locks"
expect 0 "lock: first acquire succeeds" bash "$LOCK" acquire ic7300 run-1
expect 3 "lock: second acquire by another owner reports busy" bash "$LOCK" acquire ic7300 run-2
expect 0 "lock: other radios are independent" bash "$LOCK" acquire ftx1 run-2
expect 1 "lock: release by a non-owner is refused" bash "$LOCK" release ic7300 run-2
expect 3 "lock: still held after refused release" bash "$LOCK" acquire ic7300 run-3
expect 0 "lock: owner releases" bash "$LOCK" release ic7300 run-1
expect 0 "lock: acquire after release succeeds" bash "$LOCK" acquire ic7300 run-3
# Age the lock past the stale threshold: a dead job must not block forever.
echo "0 run-3" > "$BENCH_LOCK_DIR/ic7300.lock/owner"
expect 0 "lock: a stale lock is taken over" bash "$LOCK" acquire ic7300 run-4
expect 0 "lock: the new owner can release it" bash "$LOCK" release ic7300 run-4

# --- lock: stale recovery for ownerless and dead-pid locks (S3) -------------------
busy_after_acquire() {
    # A successful takeover must actually hold: a second acquire stays busy.
    expect 3 "lock: $1 is held after takeover" bash "$LOCK" acquire ftx1 "$2"
}
# No owner file at all: the directory mtime ages it, not instant takeover.
rm -rf "$BENCH_LOCK_DIR/ftx1.lock"
mkdir "$BENCH_LOCK_DIR/ftx1.lock"
expect 3 "lock: a fresh ownerless lock is still busy" bash "$LOCK" acquire ftx1 run-5
touch -t 202001010000 "$BENCH_LOCK_DIR/ftx1.lock"
expect 0 "lock: an ownerless lock past the stale bound is taken over" bash "$LOCK" acquire ftx1 run-5
busy_after_acquire "an ownerless lock" run-9
expect 0 "lock: ownerless takeover is releasable" bash "$LOCK" release ftx1 run-5
# A lock whose owner file is unreadable garbage ages by mtime too.
mkdir "$BENCH_LOCK_DIR/ftx1.lock"
echo "not-an-epoch run-x" > "$BENCH_LOCK_DIR/ftx1.lock/owner"
expect 3 "lock: a fresh unparsable owner is still busy" bash "$LOCK" acquire ftx1 run-6
touch -t 202001010000 "$BENCH_LOCK_DIR/ftx1.lock"
expect 0 "lock: an unparsable-owner lock past the stale bound is taken over" bash "$LOCK" acquire ftx1 run-6
busy_after_acquire "an unparsable-owner lock" run-9
expect 0 "lock: unparsable-owner takeover is releasable" bash "$LOCK" release ftx1 run-6
# A leading-zero epoch must be compared numerically, not abort as bad octal.
mkdir "$BENCH_LOCK_DIR/ftx1.lock"
echo "08 run-x" > "$BENCH_LOCK_DIR/ftx1.lock/owner"
expect 0 "lock: a leading-zero epoch does not abort the stale check" bash "$LOCK" acquire ftx1 run-6b
busy_after_acquire "a leading-zero-epoch lock" run-9
expect 0 "lock: leading-zero takeover is releasable" bash "$LOCK" release ftx1 run-6b
# A dead holder pid is stale even with a fresh epoch.
sleep 30 & LIVE_PID=$!
trap 'kill "$LIVE_PID" 2>/dev/null; rm -rf "$WORK"' EXIT
sleep 0.1 & DEAD_PID=$!
wait "$DEAD_PID" 2>/dev/null || true
kill -0 "$DEAD_PID" 2>/dev/null && { echo "test bug: $DEAD_PID should be dead"; exit 1; }
mkdir "$BENCH_LOCK_DIR/ftx1.lock"
echo "$(date +%s) run-dead $DEAD_PID" > "$BENCH_LOCK_DIR/ftx1.lock/owner"
expect 0 "lock: a dead owner pid is taken over" bash "$LOCK" acquire ftx1 run-7
busy_after_acquire "a dead-pid lock" run-9
echo "$(date +%s) run-live $LIVE_PID" > "$BENCH_LOCK_DIR/ftx1.lock/owner"
expect 3 "lock: a live owner pid with a fresh epoch is still busy" bash "$LOCK" acquire ftx1 run-8
expect 0 "lock: live-pid holder releases" bash "$LOCK" release ftx1 run-live
kill "$LIVE_PID" 2>/dev/null || true
wait "$LIVE_PID" 2>/dev/null || true
LIVE_PID=""  # reaped: clear so the EXIT trap cannot signal a reused pid
expect 2 "lock: missing arguments are a usage error" bash "$LOCK" acquire

echo "passed=$PASSED failed=$FAILED"
[ "$FAILED" -eq 0 ]
