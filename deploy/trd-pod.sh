#!/bin/bash
#
# Run one trd command in a one-off k3s pod against an engine home (SB-1910).
#
#   TRD_HOME=~/.trd-live   deploy/trd-pod.sh engine halt --reason "checking something"
#   TRD_HOME=~/.trd-live   deploy/trd-pod.sh engine close AAPL --notify
#   TRD_HOME=~/.trd-engine deploy/trd-pod.sh engine add NVDA
#
# Why: the engine homes are hostPath shares from this Mac into the cluster VM,
# and DuckDB's file lock does not cross that share. A writer here and a scan pod
# both get the lock, and rows are silently lost or the file corrupts. Pod to pod
# the lock works, so every write to a k3s-owned home goes through a pod — and
# trd itself refuses a host writer on a home marked `.k3s-owned` (written by
# scripts/deploy-k3s.sh). Read-only commands still run fine on the Mac.
#
# WHICH home is never guessed: TRD_POD_HOME, else TRD_HOME, else refused. The
# CronJob to clone is TRD_POD_CRONJOB, else the one the home's .k3s-owned marker
# names (namespace/name). The Job is refused unless the volume it mounts at /data
# IS that home — so a command meant for one engine can never land on another.
#
# The Job is built from that CronJob (same image, mounts, secrets and TZ), with
# the entrypoint replaced by `trd <your args>`, working directory /data.
#
#   stdout     the command's stdout (the --json document), nothing else
#   stderr     the command's stderr, after it finishes
#   exit code  the command's own; 2 refused (bad arguments, no home, a CronJob
#              that mounts another home, a host write in progress), 3 cluster or
#              CronJob unreachable, 124 timed out (deadline), 125 it ran but its
#              output could not be read
#
# Arguments: one that names a path — absolute, ./ or ../, or a bare name that is
# an existing file here, alone or as --opt=PATH — is resolved against $PWD. Under
# the home it becomes /data/...; an existing path anywhere else is refused, since
# the pod cannot see it. Anything else passes through untouched, so free text
# that happens to start with "/" (`--error "/v1/orders: 400"`) is not a path.
#
# Environment:
#   TRD_POD_HOME / TRD_HOME   the engine home (required)
#   TRD_POD_CRONJOB           CronJob to clone (default: from the home's marker)
#   TRD_POD_NAMESPACE         default: from the marker, else trd
#   TRD_KUBE_CONTEXT          kube context (default rancher-desktop) — never the
#                             current one, which can point anywhere
#   TRD_POD_TIMEOUT           the Job's deadline in seconds (default 360)
#   TRD_POD_PASS_ENV          "VAR1 VAR2": copy these from this shell into the
#                             pod (alert routing such as TRD_LIVE_ALERT_CHAT_ID).
#                             Names with TOKEN/SECRET/KEY/PASSWORD are refused:
#                             the Job spec is readable, secrets come from Secrets
#   TRD_POD_DRY_RUN=1         print the Job it would create, create nothing
#   KUBECTL                   kubectl to use (default: PATH, else ~/.rd/bin/kubectl)
set -u

TIMEOUT="${TRD_POD_TIMEOUT:-360}"
CTX="${TRD_KUBE_CONTEXT:-rancher-desktop}"
PY="${TRD_POD_PY:-python3}"
KUBECTL="${KUBECTL:-$(command -v kubectl || echo "$HOME/.rd/bin/kubectl")}"

die() { local rc="$1"; shift; echo "trd-pod: $*" >&2; exit "$rc"; }

[[ $# -gt 0 ]] || die 2 "usage: TRD_HOME=<engine home> $0 <trd arguments...>"
[[ "$TIMEOUT" =~ ^[0-9]+$ ]] || die 2 "TRD_POD_TIMEOUT must be whole seconds"

HOME_DIR="${TRD_POD_HOME:-${TRD_HOME:-}}"
[[ -n "$HOME_DIR" ]] || die 2 "which engine? Set TRD_HOME (or TRD_POD_HOME) to its home, e.g. TRD_HOME=~/.trd-live $0 $*"
[[ -d "$HOME_DIR" ]] || die 2 "$HOME_DIR is not a directory"
HOME_DIR=$(cd "$HOME_DIR" && pwd -P)

# A host write under TRD_ALLOW_HOST_WRITE holds this marker. One older than two
# hours (HOST_WRITE_MARKER_MAX_AGE in trd) was stranded by a killed process:
# warned about and ignored, as a pod's own connect() does, so it cannot stop
# every write forever.
HW_MARKER="$HOME_DIR/.host-write-in-progress"
if [[ -e "$HW_MARKER" ]]; then
    if [[ -n "$(find "$HW_MARKER" -maxdepth 0 -mmin +120 2>/dev/null)" ]]; then
        echo "trd-pod: WARNING: $HW_MARKER is over 2h old — treated as stale and IGNORED. Remove it once nothing on the Mac is writing." >&2
    else
        die 2 "$HOME_DIR is being written from this Mac (TRD_ALLOW_HOST_WRITE; $HW_MARKER). Wait for it, or remove the marker if nothing is running."
    fi
fi

NS="${TRD_POD_NAMESPACE:-}"
CJ="${TRD_POD_CRONJOB:-}"
if [[ -z "$CJ" ]]; then
    [[ -r "$HOME_DIR/.k3s-owned" ]] \
        || die 2 "$HOME_DIR has no .k3s-owned marker, so no CronJob owns it. Set TRD_POD_CRONJOB, or run trd here directly."
    read -r owner < "$HOME_DIR/.k3s-owned"
    [[ "$owner" == */* ]] || die 2 "$HOME_DIR/.k3s-owned should read namespace/cronjob, not '$owner'"
    CJ="${owner#*/}"
    NS="${NS:-${owner%%/*}}"
fi
NS="${NS:-trd}"

k() { "$KUBECTL" --context "$CTX" --request-timeout=20s -n "$NS" "$@"; }

JOB="trd-pod-$(date +%s)-$RANDOM"
# Where the pod writes its stderr. `kubectl logs` merges both streams, and stdout
# has to stay the bare --json document the caller parses.
ERR_FILE="$HOME_DIR/.pod-io/$JOB.err"
TMP=$(mktemp -d)
CREATED=0
# shellcheck disable=SC2329 # run by the EXIT trap
cleanup() {
    if [[ "$CREATED" == 1 ]]; then
        k delete job "$JOB" --ignore-not-found --wait=false >/dev/null 2>&1
    fi
    # On every exit, timeouts included: the pod's stderr, then the file is gone.
    if [[ -f "$ERR_FILE" ]]; then
        cat "$ERR_FILE" >&2
        rm -f "$ERR_FILE"
    fi
    rm -rf "$TMP"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

if ! k create job "$JOB" --from="cronjob/$CJ" --dry-run=client -o json \
    >"$TMP/job.json" 2>"$TMP/kubectl.err"; then
    cat "$TMP/kubectl.err" >&2
    die 3 "cannot read cronjob/$CJ in namespace $NS (context $CTX) — is the cluster up?"
fi

# shellcheck disable=SC2016 # $@ belongs to the pod's sh, not this script
PATCH='
import json, os, re, sys

path, job, home, deadline, *args = sys.argv[1:]
cwd = os.getcwd()


def refuse(rc, why):
    print("trd-pod: " + why, file=sys.stderr)
    sys.exit(rc)


def in_pod(value):
    """The argument as the pod must see it, or refused."""
    if value.startswith(("/", "./", "../")) or value in (".", ".."):
        resolved = os.path.realpath(os.path.join(cwd, value))
    elif value and os.path.isfile(os.path.join(cwd, value)):
        resolved = os.path.realpath(os.path.join(cwd, value))
    else:
        return value
    if resolved == home or resolved.startswith(home + os.sep):
        return "/data" + resolved[len(home):]
    if os.path.exists(resolved):
        refuse(2, "%s is outside %s, the only directory the pod can see. Put it under "
               "%s (e.g. %s/runner-io/) and pass that path." % (value, home, home, home))
    return value  # free text that only looks like a path


rewritten = []
for arg in args:
    if arg.startswith("--") and "=" in arg:
        name, value = arg.split("=", 1)
        rewritten.append(name + "=" + in_pod(value))
    else:
        rewritten.append(in_pod(arg))

doc = json.load(open(path))
meta = doc.setdefault("metadata", {})
meta["name"] = job
# Not owned by the CronJob: this script deletes it, and Forbid must never
# count a one-off against the next scheduled scan.
meta.pop("ownerReferences", None)
spec = doc["spec"]
spec["backoffLimit"] = 0
spec["activeDeadlineSeconds"] = int(deadline)
spec["ttlSecondsAfterFinished"] = 600
pod = spec["template"]["spec"]
pod["restartPolicy"] = "Never"
container = pod["containers"][0]

# The home this Job would write must be the home asked for.
volume = next((m["name"] for m in container.get("volumeMounts", [])
               if m.get("mountPath") == "/data"), None)
host = next((v.get("hostPath", {}).get("path") for v in pod.get("volumes", [])
             if v.get("name") == volume), None)
if not host or os.path.realpath(host) != home:
    refuse(2, "the CronJob mounts %s at /data, not %s — refusing to write the wrong home"
           % (host or "nothing", home))

container.pop("args", None)
container["workingDir"] = "/data"
err = "/data/.pod-io/%s.err" % job
container["command"] = [
    "sh", "-c", "mkdir -p /data/.pod-io && exec trd \"$@\" 2>>" + err, "trd", *rewritten,
]
env = container.get("env", [])
extra = {"TRD_DB_WAIT_SECONDS": "120"}  # a scan may hold the lock; wait it out
for name in os.environ.get("TRD_POD_PASS_ENV", "").split():
    if re.search("TOKEN|SECRET|KEY|PASSWORD", name.upper()):
        refuse(2, "TRD_POD_PASS_ENV will not copy %s: the Job spec is readable by "
               "anyone with kubectl; secrets come from the Secret" % name)
    if name in os.environ:
        extra[name] = os.environ[name]
env = [e for e in env if e.get("name") not in extra]
env += [{"name": k, "value": v} for k, v in extra.items()]
container["env"] = env
json.dump(doc, sys.stdout, indent=1)
'
"$PY" -c "$PATCH" "$TMP/job.json" "$JOB" "$HOME_DIR" "$TIMEOUT" "$@" >"$TMP/patched.json"
rc=$?
[[ $rc == 0 ]] || exit "$rc"

if [[ "${TRD_POD_DRY_RUN:-0}" == 1 ]]; then
    cat "$TMP/patched.json"
    exit 0
fi

k create -f "$TMP/patched.json" >/dev/null || die 3 "could not create job $JOB"
CREATED=1

# The Job's own deadline ends it first; this is the backstop.
give_up=$((SECONDS + TIMEOUT + 30))
while :; do
    state=$(k get job "$JOB" -o jsonpath='{.status.succeeded}/{.status.failed}/{.status.conditions[?(@.type=="Failed")].reason}' 2>/dev/null)
    IFS=/ read -r ok failed reason <<<"$state"
    [[ "${ok:-}" =~ ^[1-9] ]] && break
    if [[ "${failed:-}" =~ ^[1-9] ]]; then
        [[ "${reason:-}" == DeadlineExceeded ]] \
            && die 124 "job $JOB hit its ${TIMEOUT}s deadline — deleted; its effect is unknown"
        break
    fi
    [[ $SECONDS -lt $give_up ]] \
        || die 124 "job $JOB did not finish in ${TIMEOUT}s — deleted; its effect is unknown"
    sleep 2
done

if ! k logs "job/$JOB" >"$TMP/out" 2>"$TMP/logs.err"; then
    cat "$TMP/logs.err" >&2
    die 125 "job $JOB ran, but its output could not be read — check what it did before re-running"
fi
cat "$TMP/out"
rc=$(k get pods -l "job-name=$JOB" \
    -o jsonpath='{.items[0].status.containerStatuses[0].state.terminated.exitCode}' 2>/dev/null)
if [[ ! "$rc" =~ ^[0-9]+$ ]]; then
    # The Job's failed count can land before its DeadlineExceeded condition does,
    # so a deadline kill reaches here with no exit code: ask once more.
    for _ in 1 2 3; do
        reason=$(k get job "$JOB" -o jsonpath='{.status.conditions[?(@.type=="Failed")].reason}' 2>/dev/null)
        [[ "$reason" == DeadlineExceeded ]] \
            && die 124 "job $JOB hit its ${TIMEOUT}s deadline — deleted; its effect is unknown"
        [[ -n "$reason" ]] && break
        sleep 1
    done
    echo "trd-pod: job $JOB ended without an exit code (eviction?)" >&2
    rc=1
fi
exit "$rc"
