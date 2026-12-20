#!/bin/bash
#
# The live engine's broker hand, unattended (SB-1382). Every 10 minutes in the
# session, from launchd (deploy/io.silverbeer.trd.live-runner.plist):
#
#   1. read `trd engine outbox` — the orders the engine has decided on
#   2. review each one (headless claude → review_equity_order); any order_checks
#      → not placed, and the person is told why
#   3. place the clean ones (place_equity_order, the spec's own ref_id). Trade
#      approvals are ON, so each comes back as an approval, and `outbox ack
#      --notify` sends the Telegram message: "approve BUY X ... in the broker's
#      app". The person approves on their phone. That tap is the human gate.
#   4. read back what the broker did with every open intent (orders + approvals)
#      and book it: `trd engine fills --notify`
#
# The model only makes the calls. What came back is read from the session's
# stream-json transcript by deploy/broker_stream.py — the broker's own JSON, never a
# model's retelling — and every order call is checked against the spec that
# asked for it. An order call nobody asked for halts the engine.
#
# Refuses to place when trade approvals are off: with nobody at the keyboard,
# the phone approval is the only person in the loop.
#
# Every DATABASE WRITE (fills, acks, halts) runs in a one-off k3s pod through
# deploy/trd-pod.sh (SB-1910): the live home is a share into the cluster VM, and
# DuckDB's lock does not cross it, so a write from this Mac races the scan pods
# and loses rows. Reads stay here on read-only connections. The broker calls
# stay here too — the MCP session and its sign-in live on this machine. With the
# cluster unreachable (a real pod round trip, not just kubectl) a pass that has
# work stops before any broker call — an order placed when nothing can book it
# is the one thing worse than none — and the private chat is told once, then
# again when it is back. A halt that did not land is kept in the state dir and
# retried first next pass; nothing is placed until it is recorded. An ack that
# did not land is queued (acks-pending.tsv) and retried first; while any is
# queued BUYS wait, but SELLS (stops, exits) are still placed once this pass's
# own pod round trip worked and none of its writes failed. After 3 failed passes
# an ack moves to acks-dead.tsv with one alert naming the command to run by hand.
# Pod time per pass is capped (RH_POD_BUDGET_SECONDS): past it no new write is
# issued, unrecorded acks are queued, and the pass ends.
#
# Nothing to do (empty outbox, no open intents) costs nothing: no session runs.
# Every run, busy or idle, writes $TRD_LIVE_HOME/runner.json — the heartbeat
# `trd engine watchdog` reads for a live engine.
#
#   live-runner.sh              one pass (what launchd runs)
#   RH_DRY_RUN=1 live-runner.sh one pass that reviews but never places — the
#                               review is a broker simulation, so this proves
#                               the login, the approval check and the specs
#                               without creating an order
#   live-runner.sh install      pin the runner: copy these scripts and install
#                               trd at the checkout's `main` into ~/.trd-runner.
#                               Re-run after every k3s deploy, never automatic —
#                               code that places orders changes when you say so.
set -u
# shellcheck disable=SC2034 # read by broker-lib.sh
RH_TAG=runner
HERE="$(cd "$(dirname "$0")" && pwd)"

if [[ "${1:-}" == install ]]; then
    set -e
    RUNNER_HOME="${TRD_RUNNER_HOME:-$HOME/.trd-runner}"
    REPO="${TRD_REPO:-$HOME/gitrepos/trd}"
    REF="${2:-main}"
    SHA=$(git -C "$REPO" rev-parse --short "$REF")
    TMP=$(mktemp -d)
    git -C "$REPO" archive "$REF" | tar -x -C "$TMP"
    mkdir -p "$RUNNER_HOME/bin"
    # --clear: an existing venv keeps the Python it was made with, so without it a
    # new 3.14 patch never reaches the runner (SB-2276). Run install between passes.
    uv python install -q 3.14
    uv venv -q --clear --python 3.14 "$RUNNER_HOME/venv"
    TRD_GIT_SHA="$SHA" uv pip install -q --python "$RUNNER_HOME/venv/bin/python" --reinstall-package trd "$TMP"
    for f in live-runner.sh broker-lib.sh broker_stream.py broker-auth-probe.sh live-runner-settings.json \
        alloc-report.sh trd-pod.sh; do
        cp "$TMP/deploy/$f" "$RUNNER_HOME/bin/$f"
    done
    chmod +x "$RUNNER_HOME/bin/"*.sh
    echo "$SHA" > "$RUNNER_HOME/VERSION"
    rm -rf "$TMP"
    echo "installed $SHA → $RUNNER_HOME ($("$RUNNER_HOME/venv/bin/trd" version | head -1))"
    "$RUNNER_HOME/venv/bin/python" -c 'import platform, duckdb; print("python", platform.python_version(), "· duckdb", duckdb.__version__)'
    # The IRA report (alloc-report.sh) opens its home READ-ONLY, and a read-only
    # open refuses a database behind this build (SB-1453). Nothing unattended
    # writes that home, so a new migration would sit pending and the 16:25 report
    # would fail every day — it did on 2026-11-03 (SB-1524). Apply it now, while
    # a person is at the keyboard: one short writer open, which is the only time
    # this job's database is ever written by the runner.
    PORTFOLIO="${TRD_PORTFOLIO_HOME:-$HOME/.trd-portfolio}"
    if [[ -f "$PORTFOLIO/trd.duckdb" ]]; then
        set +e
        if TRD_HOME="$PORTFOLIO" "$RUNNER_HOME/venv/bin/trd" account ls > /dev/null 2>&1; then
            echo "migrated $PORTFOLIO to this build"
        else
            echo "WARNING: could not open $PORTFOLIO with this build — the IRA report will fail" >&2
            echo "  try: TRD_HOME=$PORTFOLIO $RUNNER_HOME/venv/bin/trd account ls" >&2
        fi
        set -e
    fi
    exit 0
fi

# shellcheck source=deploy/broker-lib.sh
. "$HERE/broker-lib.sh"

TRD_LIVE_HOME="${TRD_LIVE_HOME:-$HOME/.trd-live}"
TRD="${RUNNER_TRD:-$RUNNER_HOME/venv/bin/trd}"
HEARTBEAT="$TRD_LIVE_HOME/runner.json"
WORK="$RH_STATE_DIR/runner"
LOCK="$RH_STATE_DIR/live-runner.lock"

# No live engine yet: nothing to drain, nothing to say.
[[ -f "$TRD_LIVE_HOME/trd.duckdb" ]] || exit 0
# The session and the broker's after-hours session, plus a quarter hour: fills
# land and approvals expire at 16:00, an after-hours limit order (SB-1964) is
# placed and fills until 20:00, and the ingest after it sweeps the leftovers.
# After hours a pass with nothing to place and nothing at the broker is idle
# (two local reads); an order queued for the open is not in the outbox until
# 09:30. RH_FORCE=1 skips the window — for testing against a throwaway home only.
#
# Overnight (SB-2195): the broker's 24 Hour Market trades 20:00 to 04:00 ET, and a
# human buy or manual close written then goes out as a whole-share all_day_hours
# limit order. Outside the day window the runner runs only in those hours, and
# only while such an order is open — any other night stays silent. One local
# read-only query decides it; nothing at the broker is asked.
rh_overnight_open() {
    local hm
    hm=$(TZ=America/New_York date +%H%M)
    (( 10#$hm >= 2000 || 10#$hm < 415 )) || return 1
    TRD_HOME="$TRD_LIVE_HOME" "$TRD" engine intents --json 2>/dev/null | "$RH_PY" -c '
import json, sys
rows = [r["intent"] for r in json.load(sys.stdin)]
live = ("pending", "submitted", "awaiting_approval")
night = [r for r in rows if r["status"] in live and r.get("market_hours") == "all_day_hours"]
sys.exit(0 if night else 1)'
}
[[ "${RH_FORCE:-0}" == 1 ]] || rh_window 0930 2015 || rh_overnight_open || exit 0

# A pass can run long (pod writes wait on the scan's lock), so age alone cannot
# say a lock is abandoned: it is stale when its pid is gone, or past
# LOCK_MAX_MINUTES whatever the pid says (a pass that long is stuck, and the pod
# budget below keeps a healthy one far shorter).
LOCK_MAX_MINUTES=90
if ! mkdir "$LOCK" 2>/dev/null; then
    lock_pid=$(cat "$LOCK/pid" 2>/dev/null)
    if [[ -n "$lock_pid" ]] && ! kill -0 "$lock_pid" 2>/dev/null; then
        rh_log "stale lock removed (pid $lock_pid is gone)"
    elif [[ -n "$(find "$LOCK" -maxdepth 0 -mmin +"$LOCK_MAX_MINUTES" 2>/dev/null)" ]]; then
        rh_log "stale lock removed (older than ${LOCK_MAX_MINUTES} min, pid ${lock_pid:-unknown})"
    else
        exit 0
    fi
    rm -rf "$LOCK" && mkdir "$LOCK" || exit 1
fi
echo "$$" > "$LOCK/pid"
trap 'rm -rf "$LOCK"' EXIT
mkdir -p "$WORK"

STATUS=ok DETAIL="" PLACED=0 BOOKED=0
heartbeat() {
    "$RH_PY" -c '
import json, sys
from datetime import datetime
status, detail, placed, booked, version, path = sys.argv[1:7]
doc = {"at": datetime.now().isoformat(timespec="seconds"), "status": status,
       "detail": detail, "placed": int(placed), "booked": int(booked), "version": version}
tmp = path + ".tmp"
open(tmp, "w").write(json.dumps(doc) + "\n")
import os; os.replace(tmp, path)
' "$STATUS" "$DETAIL" "$PLACED" "$BOOKED" "$(cat "$RUNNER_HOME/VERSION" 2>/dev/null || echo dev)" "$HEARTBEAT"
}
# Every pass ends here, failed or not, so an exit nobody has acted on is asked
# about again whatever went wrong this time (SB-1735). On 2026-11-17 a stop-out
# waited six hours on an approval whose push never arrived, and every pass of
# this script logged it exactly like an idle one.
NUDGED=0
nudge_exits() {
    [[ "$NUDGED" == 1 || -z "${TRD:-}" ]] && return 0
    NUDGED=1
    local out counts
    if out=$(trd_retry engine nudge --notify --json); then
        counts=$(py 'import json,sys; r=json.loads(sys.argv[1]); print(len(r["waiting"]), len(r["sent"]))' "$out" 2>/dev/null) || return 0
        read -r n_wait n_sent <<<"$counts"
        if [[ "${n_wait:-0}" -gt 0 ]]; then
            DETAIL="${DETAIL:+$DETAIL; }${n_wait} exit(s) waiting, ${n_sent} reminded"
        fi
    else
        rh_log "nudge failed: ${out:0:200}"
    fi
}
finish() { nudge_exits; heartbeat; rh_log "$STATUS placed=$PLACED booked=$BOOKED ${DETAIL}"; exit "${1:-0}"; }
fail() { STATUS="$1"; DETAIL="$2"; finish 1; }

rh_load_env || fail error "no $RH_ENV_FILE"
[[ -n "${RH_ACCOUNT_NUMBER:-}" ]] || fail error "RH_ACCOUNT_NUMBER missing from $RH_ENV_FILE"
[[ -x "$TRD" ]] || fail error "no runner trd at $TRD — run: deploy/live-runner.sh install"
export TRD_HOME="$TRD_LIVE_HOME"
ACCT="$RH_ACCOUNT_NUMBER"
# Where writes run: a pod cloned from the live scan CronJob, mounting THIS home
# (named explicitly, so a throwaway TRD_LIVE_HOME under RH_FORCE stays one home
# end to end; trd-pod.sh refuses a CronJob that mounts any other).
TRD_POD="$HERE/trd-pod.sh"
export TRD_POD_HOME="$TRD_LIVE_HOME"
export TRD_POD_CRONJOB="${TRD_LIVE_CRONJOB:-trd-live-scan}"
export KUBECTL="${KUBECTL:-$(command -v kubectl || echo "$HOME/.rd/bin/kubectl")}"
export TRD_KUBE_CONTEXT="${TRD_KUBE_CONTEXT:-rancher-desktop}"
# The alert routing this Mac used when trd ran here (live.env) goes with each
# pod; the bot token stays in the cluster's Secret, never in a Job spec.
export TRD_POD_PASS_ENV="TELEGRAM_CHAT_ID TRD_BOT_ALLOWED_USER_IDS TRD_LIVE_ALERT_CHAT_ID"
[[ -x "$TRD_POD" ]] || fail error "no $TRD_POD — run: deploy/live-runner.sh install"
# Sticky across passes: a halt the runner asked for that is not yet recorded
# (nothing is placed until it lands), and broker answers (approval / order ids)
# not yet acked — one line each, INTENT<TAB>FLAG<TAB>VALUE<TAB>FAILED_PASSES.
# Rewritten only whole (temp + mv) and only under the pass lock.
HALT_PENDING="$RH_STATE_DIR/halt-pending"
ACKS_PENDING="$RH_STATE_DIR/acks-pending.tsv"
ACKS_DEAD="$RH_STATE_DIR/acks-dead.tsv"
ACKS_ALERTED="$RH_STATE_DIR/acks-pending.alerted"
ACK_MAX_PASSES=3
# A write failed in THIS pass: nothing more is placed, sells included.
WRITE_FAILED=0
# Total seconds of pod writes one pass may spend; past it no new write starts.
# Kept in a file: every write runs inside $( ), a subshell, so a variable it
# set would be gone by the next one.
RH_POD_BUDGET_SECONDS="${RH_POD_BUDGET_SECONDS:-600}"
POD_SPENT="$WORK/pod-seconds"
echo 0 > "$POD_SPENT"
pod_budget_hit() { (( $(cat "$POD_SPENT") >= RH_POD_BUDGET_SECONDS )); }

# trd allows one writer; a scan holding the lock is not a failure, just a wait.
# stdout is the --json document; stderr (warnings, a refused alert) goes to the
# log, so it can never corrupt what is parsed.
trd_retry() {
    local out rc
    for _ in 1 2 3 4 5 6; do
        out=$("$TRD" "$@" 2>>"$RH_LOG"); rc=$?
        if [[ $rc == 0 ]]; then printf '%s' "$out"; return 0; fi
        grep -q DatabaseBusy <<<"$out" || { printf '%s' "$out"; return "$rc"; }
        sleep 10
    done
    printf '%s' "$out"; return 1
}

# The same, for a command that WRITES: it runs in a pod (deploy/trd-pod.sh),
# where the lock is shared with the scan's. The pod already waits out a held
# lock for two minutes, so fewer retries here. Exit 124 = the pod timed out and
# its effect is unknown; every write below is idempotent, so the next pass
# repeating it is safe.
# Every write passes --json, so a busy database answers on stdout; the pod's
# stderr is checked too, for anything that fails before the JSON layer.
# Returns 99 without running once the pass's pod budget is spent.
trd_write_retry() {
    local out rc err="$WORK/pod.err" t0
    for _ in 1 2 3; do
        if pod_budget_hit; then
            printf 'pod budget spent (%ss of %ss) — not run: %s' "$(cat "$POD_SPENT")" "$RH_POD_BUDGET_SECONDS" "$*"
            return 99
        fi
        t0=$(date +%s)
        out=$("$TRD_POD" "$@" 2>"$err"); rc=$?
        echo $(( $(cat "$POD_SPENT") + $(date +%s) - t0 )) > "$POD_SPENT"
        cat "$err" >> "$RH_LOG"
        if [[ $rc == 0 ]]; then printf '%s' "$out"; return 0; fi
        grep -q DatabaseBusy <<<"$out" || grep -q DatabaseBusy "$err" \
            || { printf '%s' "$out"; return "$rc"; }
        sleep 10
    done
    printf '%s' "$out"; return 1
}

py() { "$RH_PY" -c "$@"; }

# note_cluster OK|FAIL DETAIL [RC] — alert when booking through pods stops
# working, remind at most every RH_REPEAT_HOURS in the session, and say when it
# is back. RC is trd-pod.sh's: 2 = it REFUSED (misconfigured: wrong CronJob or
# home, a host write in progress), 3 = the cluster is unreachable.
note_cluster() {
    local status="$1" detail="$2" rc="${3:-}" state="$RH_STATE_DIR/cluster.state" prev=OK last=0 now what
    [[ -r "$state" ]] && read -r prev last < "$state"
    [[ -n "$prev" && -n "$last" ]] || { prev=OK; last=0; }
    now=$(date +%s)
    if [[ "$status" == FAIL ]]; then
        case "$rc" in
            2) what="trd-pod.sh REFUSED to run (misconfigured — not a cluster outage), so nothing can be booked. Read the detail: a CronJob mounting another home, a missing .k3s-owned, or a host write in progress on the Mac." ;;
            3) what="the cluster is unreachable, so nothing can be booked. Check Rancher Desktop on the mini (kubectl --context $TRD_KUBE_CONTEXT -n trd get cronjob)." ;;
            *) what="a pod round trip failed (rc ${rc:-?}), so nothing can be booked." ;;
        esac
        if [[ "$prev" != FAIL ]] || { rh_window 0930 1600 && (( now - last >= RH_REPEAT_HOURS * 3600 )); }; then
            rh_alert "🔴 trd live runner: $what The runner places NO orders until it works.
Detail: ${detail:0:300}" && last=$now
        fi
    elif [[ "$prev" == FAIL ]]; then
        rh_alert "🟢 trd live runner: the cluster is reachable again — booking and placing resume."
        last=0
    fi
    echo "$status $last" > "$state"
}

# halt_engine REASON — halt, and confirm trd recorded it. Unconfirmed, the
# reason is kept in HALT_PENDING: every later pass retries it before anything
# else and places nothing until it lands.
halt_engine() {
    local reason="$1" out
    if out=$(trd_write_retry engine halt --reason "$reason" --json) \
        && py 'import json,sys; sys.exit(0 if json.loads(sys.argv[1]).get("halted") is True else 1)' "$out" 2>/dev/null; then
        rm -f "$HALT_PENDING"
        rh_log "halt recorded: ${reason:0:200}"
        return 0
    fi
    WRITE_FAILED=1
    rh_log "HALT FAILED: ${out:0:200}"
    if [[ ! -f "$HALT_PENDING" ]]; then
        rh_alert "🚨 trd live runner: HALT FAILED — the engine is NOT halted in trd (${out:0:120}).
Why it tried: ${reason:0:200}
The runner places nothing until the halt is recorded. Decline anything unexpected in the broker app, then: TRD_HOME=$TRD_LIVE_HOME deploy/trd-pod.sh engine halt --reason 'by hand'"
    fi
    printf '%s\n' "$reason" > "$HALT_PENDING"
    return 1
}

# ack_intent INTENT FLAG VALUE — record the broker's answer for one placed
# order. Not recorded, it is queued in ACKS_PENDING and retried first next pass
# (its intent stays 'pending', and a queued intent is never placed again).
ack_intent() {
    local intent="$1" flag="$2" value="$3"
    ACK_OUT=$(trd_write_retry engine outbox ack "$intent" "$flag" "$value" --notify --json)
}

ack_by_hand() { printf "TRD_HOME=%s deploy/trd-pod.sh engine outbox ack %s %s '%s'" "$TRD_LIVE_HOME" "$1" "$2" "$3"; }

# queue_acks FILE — append FILE's lines to ACKS_PENDING: the queue as it stands
# plus the new lines, written to a temp file and moved into place, so nothing
# already queued is lost however the pass ends.
queue_acks() {
    [[ -s "$1" ]] || return 0
    local tmp="$ACKS_PENDING.tmp.$$"
    { [[ -f "$ACKS_PENDING" ]] && cat "$ACKS_PENDING"; cat "$1"; } > "$tmp" && mv "$tmp" "$ACKS_PENDING"
}

# remind_acks — while anything stays queued, say so: on the first pass that
# finds it, then at most every RH_REPEAT_HOURS. Quiet once the queue is empty.
remind_acks() {
    local now last=0
    if [[ ! -s "$ACKS_PENDING" ]]; then
        rm -f "$ACKS_ALERTED"
        return 0
    fi
    now=$(date +%s)
    [[ -r "$ACKS_ALERTED" ]] && read -r last < "$ACKS_ALERTED"
    [[ "$last" =~ ^[0-9]+$ ]] || last=0
    (( now - last >= RH_REPEAT_HOURS * 3600 )) || return 0
    rh_alert "⚠ trd live runner: $(wc -l < "$ACKS_PENDING" | tr -d ' ') broker answer(s) still unrecorded in trd ($(cut -f1 "$ACKS_PENDING" | tr '\n' ' ')). New BUYS are paused until they land; sells are still placed. Each is retried every pass, up to $ACK_MAX_PASSES." \
        && echo "$now" > "$ACKS_ALERTED"
}

# preflight — a real pod round trip, then whatever a previous pass left
# unrecorded. Runs once, before any broker call.
PREFLIGHT_DONE=0
preflight() {
    [[ "$PREFLIGHT_DONE" == 1 ]] && return 0
    PREFLIGHT_DONE=1
    local out rc=0
    out=$(trd_write_retry engine status --json) || rc=$?
    if [[ $rc != 0 ]] || ! py 'import json,sys; json.loads(sys.argv[1])' "$out" 2>/dev/null; then
        note_cluster FAIL "${out:0:300}" "$rc"
        if [[ $rc == 2 ]]; then
            fail pod_refused "trd-pod.sh refused (misconfigured) — nothing placed or booked: ${out:0:160}"
        fi
        fail cluster_down "pod round trip failed (rc $rc) — nothing placed or booked: ${out:0:160}"
    fi
    note_cluster OK ""
    if [[ -f "$HALT_PENDING" ]]; then
        halt_engine "$(cat "$HALT_PENDING")" \
            || fail halt_unconfirmed "a halt is still not recorded — nothing placed"
        rh_alert "⛔ trd live engine HALTED (recorded late, after an earlier failure). Check, then: TRD_HOME=$TRD_LIVE_HOME deploy/trd-pod.sh engine resume"
    fi
    if [[ -s "$ACKS_PENDING" ]]; then
        # Rebuilt whole: what is still unrecorded, each with its failed-pass
        # count, into a temp file moved over the queue. Nothing appends to the
        # queue before this runs (it is the first write of a pass, under the lock).
        local left="$ACKS_PENDING.tmp.$$" intent flag value tries
        : > "$left"
        while IFS=$'\t' read -r intent flag value tries; do
            [[ -n "$intent" ]] || continue
            [[ "$tries" =~ ^[0-9]+$ ]] || tries=1
            if ack_intent "$intent" "$flag" "$value"; then
                rh_log "late ack $intent $flag ${value:0:80}"
            elif grep -q IntentAckError <<<"$ACK_OUT"; then
                rh_log "late ack refused $intent: ${ACK_OUT:0:200}"
                rh_alert "⚠ trd live runner: could not record the broker's answer for intent $intent ($flag ${value:0:60}) — trd refused it (${ACK_OUT:0:120}). Check the broker app and 'trd engine intents'."
            elif pod_budget_hit; then
                # Not tried this pass: it does not count against it.
                printf '%s\t%s\t%s\t%s\n' "$intent" "$flag" "$value" "$tries" >> "$left"
            elif (( tries + 1 >= ACK_MAX_PASSES )); then
                printf '%s\t%s\t%s\t%s\t%s\n' "$intent" "$flag" "$value" "$((tries + 1))" "$(date +%FT%T)" >> "$ACKS_DEAD"
                rh_log "ack GIVEN UP $intent after $((tries + 1)) passes: ${ACK_OUT:0:200}"
                rh_alert "🚨 trd live runner: gave up recording the broker's answer for intent $intent after $((tries + 1)) passes (${ACK_OUT:0:120}). It is NOT placed again by the runner. Check the broker app, then record it by hand:
$(ack_by_hand "$intent" "$flag" "$value")"
            else
                printf '%s\t%s\t%s\t%s\n' "$intent" "$flag" "$value" "$((tries + 1))" >> "$left"
            fi
        done < "$ACKS_PENDING"
        mv "$left" "$ACKS_PENDING"
        remind_acks
    fi
    # No budget left = nothing placed this pass: its answers could not be booked.
    if pod_budget_hit; then
        fail pod_budget "pod budget (${RH_POD_BUDGET_SECONDS}s) spent in preflight — nothing placed, queue kept"
    fi
}
# Anything left unrecorded is retried before the outbox is even read: an
# unacked order still reads 'pending' there.
if [[ -f "$HALT_PENDING" || -s "$ACKS_PENDING" ]]; then
    preflight
fi

# --- 1. what the engine wants ------------------------------------------------
OUTBOX=$(trd_retry engine outbox --json) || fail error "outbox: ${OUTBOX:0:200}"
printf '%s' "$OUTBOX" > "$WORK/outbox.json"
HALTED=$(py 'import json,sys; print(int(bool(json.load(open(sys.argv[1])).get("halted"))))' "$WORK/outbox.json")
# Halted, trd's outbox lists only manual closes (`trd engine close`, SB-1741) —
# the owner's own exit, which a halt must not block — and human-slot orders
# (SB-1742): the owner's own picks and the exits on them, which the ENGINE's halt
# does not govern. Filtered here as well, so a halted outbox can never hand this
# runner anything the engine decided.
py 'import json,sys; d=json.load(open(sys.argv[1])); o=d.get("orders") or []; json.dump([s for s in o if (s.get("side")=="sell" and s.get("rule")=="manual") or s.get("strategy")=="human"] if d.get("halted") else o, open(sys.argv[2],"w"))' \
    "$WORK/outbox.json" "$WORK/specs.json"
# An intent whose broker answer is queued or given up on was placed already:
# never hand it to the broker a second time.
py '
import json, os, sys
skip = set()
for path in sys.argv[2:]:
    if os.path.exists(path):
        skip |= {line.split("\t")[0] for line in open(path) if line.strip()}
specs = json.load(open(sys.argv[1]))
json.dump([s for s in specs if str(s.get("intent_id")) not in skip], open(sys.argv[1], "w"))
' "$WORK/specs.json" "$ACKS_PENDING" "$ACKS_DEAD"
N_SPECS=$(py 'import json,sys; print(len(json.load(open(sys.argv[1]))))' "$WORK/specs.json")

# Which intents are out at the broker, for step 4 — read BEFORE placing, so a
# pass never reads back an approval it created seconds ago.
INTENTS=$(trd_retry engine intents --json) || fail error "intents: ${INTENTS:0:200}"
printf '%s' "$INTENTS" > "$WORK/intents.json"
read -r N_OPEN SINCE APPROVAL_IDS < <(py '
import json, sys
from datetime import timedelta
rows = [r["intent"] for r in json.load(open(sys.argv[1]))]
out = [r for r in rows if r["status"] in ("submitted", "awaiting_approval")]
ids = [r["approval_id"] for r in out if r.get("approval_id")]
since = min((r["created_at"][:10] for r in out), default="-")
if since != "-":
    from datetime import date
    since = (date.fromisoformat(since) - timedelta(days=1)).isoformat()
print(len(out), since, json.dumps(ids, separators=(",", ":")))
' "$WORK/intents.json")

if [[ "$N_SPECS" == 0 && "$N_OPEN" == 0 ]]; then
    DETAIL="idle$([[ "$HALTED" == 1 ]] && echo ' (halted)')"
    finish 0
fi

# Booking needs the cluster. Checked before any broker call, never after: an
# order placed now could not be acked or its fill recorded.
preflight

# --- 2. review --------------------------------------------------------------
if [[ "$N_SPECS" -gt 0 ]]; then
    "$RH_PY" "$RH_LIB_DIR/broker_stream.py" args --specs "$WORK/specs.json" --account "$ACCT" --tool review > "$WORK/review-args.json"
    rh_session "$WORK/review.jsonl" "You are a relay with no discretion. Load the tools with ToolSearch (query 'select:mcp__robinhood-trading__get_trade_approval_setting,mcp__robinhood-trading__review_equity_order'). Call get_trade_approval_setting with account_number \"$ACCT\". Then call review_equity_order once for EACH argument object in this JSON array, passing the object exactly as given — do not change, round, add or drop any field: $(cat "$WORK/review-args.json"). Call nothing else, place nothing, then reply DONE." \
        ToolSearch mcp__robinhood-trading__get_trade_approval_setting mcp__robinhood-trading__review_equity_order
    "$RH_PY" "$RH_LIB_DIR/broker_stream.py" review --stream "$WORK/review.jsonl" --specs "$WORK/specs.json" --account "$ACCT" > "$WORK/review.json"

    AUTH=$(py 'import json,sys; print(json.load(open(sys.argv[1]))["auth"] or "")' "$WORK/review.json")
    read -r APPROVALS_ON N_CLEAN UNEXPECTED < <(py '
import json, sys
r = json.load(open(sys.argv[1]))
print({True: "on", False: "off", None: "unknown"}[r["approvals_on"]], len(r["clean"]), len(r["unexpected"]))
' "$WORK/review.json")
    if [[ -n "$AUTH" ]]; then
        rh_note_login FAIL auth "$AUTH"
        fail auth_failed "$AUTH"
    fi
    if [[ "$APPROVALS_ON" != on ]]; then
        rh_note_login FAIL approvals_off "get_trade_approval_setting: $APPROVALS_ON"
        fail approvals_off "approvals $APPROVALS_ON — nothing placed"
    fi
    rh_note_login OK ok approvals=on
    if [[ "$UNEXPECTED" != 0 ]]; then
        WHY=$(py 'import json,sys; print("; ".join(json.load(open(sys.argv[1]))["unexpected"])[:300])' "$WORK/review.json")
        if halt_engine "live runner: unexpected broker call during review: $WHY"; then
            rh_alert "⛔ trd live engine HALTED by the runner: the review session made a call no order asked for.
$WHY
Nothing was placed. Check, then: TRD_HOME=$TRD_LIVE_HOME deploy/trd-pod.sh engine resume"
        fi
        fail error "unexpected call in review — halted"
    fi
    # Blocked specs stay pending and lapse at their expiry on their own; the person is
    # told once per intent, not every ten minutes.
    py '
import json, sys, os
r = json.load(open(sys.argv[1])); seen_path = sys.argv[2]
seen = set(open(seen_path).read().split()) if os.path.exists(seen_path) else set()
for b in r["blocked"]:
    if str(b["intent_id"]) not in seen:
        print(json.dumps(b))
        seen.add(str(b["intent_id"]))
open(seen_path, "w").write("\n".join(sorted(seen)))
' "$WORK/review.json" "$WORK/blocked.seen" | while read -r line; do
        MSG=$(py '
import json, sys
b = json.loads(sys.argv[1])
print("%s %s %s sh (intent %s) — %s" % (b["side"].upper(), b["symbol"], b["quantity"], b["intent_id"], b["why"]))
' "$line")
        rh_alert "💵 LIVE: NOT placed — the broker's review flagged it
$MSG
It stays in the outbox and lapses at its expiry. Nothing for you to approve."
        rh_log "blocked: $MSG"
    done

    # --- 3. place ------------------------------------------------------------
    if [[ "${RH_DRY_RUN:-0}" == 1 ]]; then
        DETAIL="dry run: $N_CLEAN of $N_SPECS reviewed clean, nothing placed"
        N_CLEAN=0
    fi
    # A write that failed THIS pass stops all placing. Acks still queued from an
    # earlier pass stop BUYS only: a stop-loss or exit must not wait on a
    # bookkeeping backlog, and this pass's preflight round trip already worked.
    if [[ "$WRITE_FAILED" == 1 && "$N_CLEAN" -gt 0 ]]; then
        DETAIL="${DETAIL:+$DETAIL; }a write failed this pass — $N_CLEAN clean order(s) NOT placed"
        N_CLEAN=0
    fi
    BUYS_HELD=0
    [[ -s "$ACKS_PENDING" ]] && BUYS_HELD=1
    if [[ "$N_CLEAN" -gt 0 ]]; then
        read -r N_CLEAN N_HELD < <(py '
import json, sys
clean = set(json.load(open(sys.argv[1]))["clean"])
specs = [s for s in json.load(open(sys.argv[2])) if s["intent_id"] in clean]
kept = [s for s in specs if sys.argv[4] != "1" or s.get("side") == "sell"]
json.dump(kept, open(sys.argv[3], "w"))
print(len(kept), len(specs) - len(kept))
' "$WORK/review.json" "$WORK/specs.json" "$WORK/clean.json" "$BUYS_HELD")
        if [[ "$N_HELD" -gt 0 ]]; then
            DETAIL="${DETAIL:+$DETAIL; }$N_HELD buy(s) held — earlier broker answers still unrecorded"
        fi
    fi
    if [[ "$N_CLEAN" -gt 0 ]]; then
        "$RH_PY" "$RH_LIB_DIR/broker_stream.py" args --specs "$WORK/clean.json" --account "$ACCT" --tool place > "$WORK/place-args.json"
        rh_session "$WORK/place.jsonl" "You are a relay with no discretion. Load mcp__robinhood-trading__place_equity_order with ToolSearch (query 'select:mcp__robinhood-trading__place_equity_order'). Call place_equity_order once for EACH argument object in this JSON array, passing the object exactly as given, ref_id included — do not change, round, add or drop any field, and never invent a ref_id: $(cat "$WORK/place-args.json"). These orders were already reviewed; the customer approves each in the Robinhood app. If a call fails, do not retry it with different arguments. Call nothing else, then reply DONE." \
            ToolSearch mcp__robinhood-trading__place_equity_order
        "$RH_PY" "$RH_LIB_DIR/broker_stream.py" placed --stream "$WORK/place.jsonl" --specs "$WORK/clean.json" --account "$ACCT" > "$WORK/placed.json"

        # Record every answer, then deal with surprises. An ack that fails is
        # queued in ACKS_PENDING and retried first next pass (preflight), never
        # answered by placing again: a queued intent is left out of the specs.
        NEW_FAILED="$WORK/acks-new.tsv"
        : > "$NEW_FAILED"
        while IFS=$'\t' read -r intent kind value; do
            case "$kind" in
                approval) flag=--approval-id ;;
                order) flag=--broker-order-id ;;
                *) flag=--error ;;
            esac
            if ack_intent "$intent" "$flag" "$value"; then
                out="$ACK_OUT"
                [[ "$kind" == error ]] || PLACED=$((PLACED + 1))
                # Whether the person was actually told (SB-1735): "None" = nothing to send.
                told=$(py 'import json,sys; print(json.loads(sys.argv[1]).get("notified"))' "$out" 2>/dev/null || echo unknown)
                rh_log "ack $intent $kind ${value:0:80} notified=$told"
                [[ "$kind" == approval && "$told" == False ]] && rh_alert "⚠ trd live runner: intent $intent is waiting on a broker approval, and the Telegram request did not go out (notified=$told). Check the broker app."
                # A rejected SELL is alerted by the ack itself (SB-1741): a manual
                # close is never re-issued, so a silent rejection leaves it held.
                [[ "$kind" == error && "$told" == False ]] && rh_alert "⚠ trd live runner: sell intent $intent was REJECTED by the broker (${value:0:120}) and the Telegram alert did not go out. Check 'trd engine intents'."
            else
                WRITE_FAILED=1
                printf '%s\t%s\t%s\t%s\n' "$intent" "$flag" "$value" 1 >> "$NEW_FAILED"
                rh_log "ACK FAILED $intent $kind $value: ${ACK_OUT:0:200}"
                rh_alert "⚠ trd live runner: placed but could not record it — intent $intent, $kind $value. Do NOT re-place: the next pass records it first, and no buy is placed until it does. By hand: $(ack_by_hand "$intent" "$flag" "$value")"
            fi
        done < <(py '
import json, sys
for a in json.load(open(sys.argv[1]))["acks"]:
    print(a["intent_id"], a["kind"], a["value"].replace("\t", " ").replace("\n", " "), sep="\t")
' "$WORK/placed.json")
        queue_acks "$NEW_FAILED"
        if [[ -s "$NEW_FAILED" ]]; then date +%s > "$ACKS_ALERTED"; fi  # each was just alerted

        UNEXPECTED=$(py 'import json,sys; print("; ".join(json.load(open(sys.argv[1]))["unexpected"])[:300])' "$WORK/placed.json")
        if [[ -n "$UNEXPECTED" ]]; then
            if halt_engine "live runner: order call no spec asked for: $UNEXPECTED"; then
                rh_alert "⛔ trd live engine HALTED by the runner: an order call did not match any outbox spec.
$UNEXPECTED
If an approval for it is waiting in the broker's app, DECLINE it. Then check and: TRD_HOME=$TRD_LIVE_HOME deploy/trd-pod.sh engine resume"
            fi
            fail error "unexpected order call — halted"
        fi
        PLACE_AUTH=$(py 'import json,sys; print(json.load(open(sys.argv[1]))["auth"] or "")' "$WORK/placed.json")
        if [[ -n "$PLACE_AUTH" ]]; then
            rh_note_login FAIL auth "$PLACE_AUTH"
            fail auth_failed "$PLACE_AUTH"
        fi
    fi
fi

# --- 4. read back and book ---------------------------------------------------
if pod_budget_hit; then
    fail pod_budget "pod budget (${RH_POD_BUDGET_SECONDS}s) spent — remaining acks queued, fills left for the next pass"
fi
if [[ "$N_OPEN" -gt 0 ]]; then
    APPROVAL_ARG=""
    [[ "$APPROVAL_IDS" != "[]" ]] && APPROVAL_ARG=" Then call get_trade_approvals with account_number \"$ACCT\" and approval_ids $APPROVAL_IDS."
    rh_session "$WORK/fills.jsonl" "You are a relay with no discretion. Load the tools with ToolSearch (query 'select:mcp__robinhood-trading__get_equity_orders,mcp__robinhood-trading__get_trade_approvals'). Call get_equity_orders with account_number \"$ACCT\", created_at_gte \"$SINCE\" and agent_initiated true.$APPROVAL_ARG Call nothing else, then reply DONE." \
        ToolSearch mcp__robinhood-trading__get_equity_orders mcp__robinhood-trading__get_trade_approvals
    if ! "$RH_PY" "$RH_LIB_DIR/broker_stream.py" snapshot --stream "$WORK/fills.jsonl" --account "$ACCT" > "$WORK/snapshot.json"; then
        AUTH=$(py 'import json,sys; print(json.load(open(sys.argv[1])).get("auth") or "")' "$WORK/snapshot.json")
        if [[ -n "$AUTH" ]]; then
            rh_note_login FAIL auth "$AUTH"
            fail auth_failed "$AUTH"
        fi
        fail error "no usable orders read for the fill snapshot"
    fi
    rh_note_login OK ok "orders read"
    # Inside the live home, the only directory the pod can see.
    mkdir -p "$TRD_LIVE_HOME/runner-io"
    cp "$WORK/snapshot.json" "$TRD_LIVE_HOME/runner-io/snapshot.json"
    if FILLS=$(trd_write_retry engine fills "$TRD_LIVE_HOME/runner-io/snapshot.json" --notify --json); then
        BOOKED=$(py 'import json,sys; print(sum(1 for a in json.loads(sys.argv[1]).get("applied", []) if a.get("to_status") == "filled"))' "$FILLS" 2>/dev/null || echo 0)
        # Kept two weeks: the broker's own record of what trd booked from.
        cp "$WORK/snapshot.json" "$WORK/snapshot-$(date +%Y%m%dT%H%M%S).json"
        find "$WORK" -name 'snapshot-*.json' -mtime +14 -delete
    else
        # A conflict exits non-zero and has already alerted (--notify); say so
        # in the heartbeat rather than hiding it.
        WRITE_FAILED=1
        STATUS=error DETAIL="fills: ${FILLS:0:200}"
    fi
fi

finish 0
