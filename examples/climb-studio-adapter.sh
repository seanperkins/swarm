#!/bin/bash
# Reference `--backend-cmd` adapter: one climb eval as one studio-queue.sh job. The backend passes an
# allowlisted environment, so put config in the command: 'env CLIMB_STUDIO_BOX=studio2 ... adapter.sh'.
#   CLIMB_STUDIO_BOX, _HOLDS    studio1..9 | A | B | A,B (BOX required, HOLDS borrows those boxes)
#   CLIMB_STUDIO_REMOTE_RUN_CMD trusted command; reads $THEBEES_CANDIDATE_DIR, writes $THEBEES_EVAL_RESULT
#                               and exits 0, also when it judges the candidate invalid_candidate
#   CLIMB_STUDIO_HOST           queue ssh host (studio1)    CLIMB_STUDIO_JOB_PREFIX  (climb)
#   CLIMB_STUDIO_POLL_S (30)    CLIMB_STUDIO_DEADLINE_S     (3600; keep the plan's eval timeout above it)
#   CLIMB_STUDIO_MAX_STAGE_KB   (65536)                     CLIMB_STUDIO_DRY_RUN=1   (print, touch nothing)
# Exit 0: THEBEES_EVAL_RESULT holds the outcome. Exit 2: bad configuration. THEBEES_BACKEND_STATE
# survives only while the job's fate is unknown, so a rerun re-attaches instead of queueing twice.
set -euo pipefail
export LC_ALL=C

SSH_CMD="ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=30"
DRY=${CLIMB_STUDIO_DRY_RUN:-0}

write_atomic() {
	local tmp
	tmp=$(mktemp "$(dirname "$1")/.climb.XXXXXX")
	cat >"$tmp"
	mv -f "$tmp" "$1"
}

emit() {
	echo "climb-studio-adapter: $1: $2" >&2
	[ "$DRY" != 1 ] && [ -n "${THEBEES_EVAL_RESULT:-}" ] || return 0
	python3 -I -c 'import json, sys
print(json.dumps({"schema": 1, "status": sys.argv[1], "pass": False, "detail": sys.argv[2][:2000]}))' \
		"$1" "$2" | write_atomic "$THEBEES_EVAL_RESULT"
}
fail() { emit infra_error "$1"; exit 0; }
reject() { emit infra_error "$1"; exit 2; }

require() {
	local name
	for name in "$@"; do
		[ -n "${!name:-}" ] || reject "$name is not set"
	done
}

matches() {
	[[ $2 =~ $3 ]] || reject "invalid $1: $(printf '%q' "$2")"
}

configure() {
	require THEBEES_CANDIDATE_DIR THEBEES_EVAL_RESULT THEBEES_TICKET_ID THEBEES_BACKEND_STATE \
		THEBEES_CANCEL_FILE CLIMB_STUDIO_BOX CLIMB_STUDIO_REMOTE_RUN_CMD

	local token='^[A-Za-z0-9_,-]{1,48}$' boxes='^(studio[1-9]|A|B|A,B)$'
	local word='^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$' number='^[1-9][0-9]{0,6}$'

	BOX=$CLIMB_STUDIO_BOX
	HOLDS=${CLIMB_STUDIO_HOLDS:-}
	HOST=${CLIMB_STUDIO_HOST:-studio1}
	PREFIX=${CLIMB_STUDIO_JOB_PREFIX:-climb}
	TICKET=$THEBEES_TICKET_ID
	POLL=${CLIMB_STUDIO_POLL_S:-30}
	DEADLINE=${CLIMB_STUDIO_DEADLINE_S:-3600}
	MAX_KB=${CLIMB_STUDIO_MAX_STAGE_KB:-65536}
	STATE=$THEBEES_BACKEND_STATE

	matches CLIMB_STUDIO_BOX "$BOX" "$token"
	matches CLIMB_STUDIO_BOX "$BOX" "$boxes"
	if [ -n "$HOLDS" ]; then
		matches CLIMB_STUDIO_HOLDS "$HOLDS" "$token"
		matches CLIMB_STUDIO_HOLDS "$HOLDS" "$boxes"
	fi
	matches CLIMB_STUDIO_JOB_PREFIX "$PREFIX" "$word"
	matches THEBEES_TICKET_ID "$TICKET" "$word"
	matches CLIMB_STUDIO_HOST "$HOST" '^[A-Za-z0-9_][A-Za-z0-9._@-]{0,127}$'
	matches CLIMB_STUDIO_POLL_S "$POLL" "$number"
	matches CLIMB_STUDIO_DEADLINE_S "$DEADLINE" "$number"
	matches CLIMB_STUDIO_MAX_STAGE_KB "$MAX_KB" "$number"
	NAME=$PREFIX-$TICKET

	case $BOX in A | B | A,B) HOLDS=${HOLDS:-$BOX} ;; esac
	# The queue runs a borrowing job on studio1; any other job runs, and needs its files, on its box.
	if [ -n "$HOLDS" ]; then
		[ "$BOX" = "$HOLDS" ] || [ "$BOX" = studio1 ] || reject "CLIMB_STUDIO_BOX=$BOX conflicts with HOLDS=$HOLDS"
		QUEUE_BOX=studio1
		EXEC_HOST=$HOST
	else
		QUEUE_BOX=$BOX
		EXEC_HOST=$BOX
		[ "$BOX" != studio1 ] || EXEC_HOST=$HOST
	fi
}

check_candidate() {
	python3 -I -c 'import os, stat, sys
root, limit = sys.argv[1], int(sys.argv[2]) * 1024
if os.path.islink(root) or not os.path.isdir(root):
    sys.exit("candidate directory is missing or is a symlink")
total = 0
for base, dirs, files in os.walk(root):
    for name in dirs + files:
        info = os.lstat(os.path.join(base, name))
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            sys.exit("not a single-link regular file: %r" % name)
        total += info.st_size
if total > limit:
    sys.exit("candidate is %d bytes, over the %d byte limit" % (total, limit))' \
		"$THEBEES_CANDIDATE_DIR" "$MAX_KB" || { emit invalid_candidate "candidate rejected before staging"; exit 0; }
}

job_script() {
	local inner flag=""
	inner="export THEBEES_CANDIDATE_DIR=\"\$HOME/build/$RUN/candidate\"
export THEBEES_EVAL_RESULT=\"\$HOME/build/$RUN/eval-result.json\"
export THEBEES_BASE_REF=$(printf '%q' "${THEBEES_BASE_REF:-}")
export THEBEES_TICKET_ID=$TICKET
cd \"\$HOME/build/$RUN\"
$CLIMB_STUDIO_REMOTE_RUN_CMD"

	echo "BOX=$QUEUE_BOX"
	[ -z "$HOLDS" ] || echo "HOLDS=$HOLDS"
	echo "DONE_RE='^CLIMB-OK-$MARKER\$'"
	echo "set -euo pipefail"
	echo "export PATH=/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
	if [ -n "$HOLDS" ]; then
		case $HOLDS in studio*) flag=" --both-down" ;; esac
		printf 'bash ~/bench/ds41-tp2x2.sh borrow %s%s -- /bin/bash -eo pipefail -c %q\n' "$HOLDS" "$flag" "$inner"
	else
		printf '/bin/bash -eo pipefail -c %q\n' "$inner"
	fi
	echo "echo CLIMB-OK-$MARKER"
}

on_host() {
	ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=30 "$@"
}

# The script goes over stdin, so no argument is re-parsed by a remote shell.
remote() {
	on_host "$1" bash -s <<<"$2"
}

stage_candidate() {
	remote "$EXEC_HOST" "mkdir -p \"\$HOME/build/$RUN/candidate\"" &&
		rsync -r --no-links --no-specials --no-devices -e "$SSH_CMD" -- \
			"$THEBEES_CANDIDATE_DIR/" "$EXEC_HOST:build/$RUN/candidate/"
}

new_marker() {
	MARKER=$1
	RUN=$NAME-${MARKER:0:8}
}

save_state() {
	local id=null
	[ -z "$JOB" ] || id="\"$JOB\""
	printf '{"name":"%s","marker":"%s","studio_job_id":%s}\n' "$NAME" "$MARKER" "$id" | write_atomic "$STATE"
}

load_state() {
	local fields marker
	[ -s "$STATE" ] || return 0
	fields=$(python3 -I -c 'import json, os, re, stat, sys
with os.fdopen(os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
    info = os.fstat(handle.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        sys.exit(1)
    data = json.loads(handle.read(4096))
marker, job = data["marker"], data["studio_job_id"] or "-"
if data["name"] != sys.argv[2] or not re.fullmatch("[0-9a-f]{32}", marker) or not re.fullmatch("-|[0-9]{1,12}", job):
    sys.exit(1)
print(marker, job)' "$STATE" "$NAME") || fail "backend state is unreadable or belongs to another ticket"
	read -r marker JOB <<<"$fields"
	new_marker "$marker"
	[ "$JOB" != - ] || JOB=""
}

# A dropped ssh during `add` leaves a marker without a job id: ask the queue whether it arrived.
recover_job_id() {
	local found
	found=$(remote "$HOST" "for f in \"\$HOME\"/bench/queue/{pending,running,done}/*-$NAME.job; do
	if [ -f \"\$f\" ] && [ ! -L \"\$f\" ] && grep -qF CLIMB-OK-$MARKER \"\$f\"; then b=\${f##*/}; echo \"FOUND \${b%%-*}\"; exit 0; fi
done
echo NONE") || fail "cannot reach $HOST to look for an earlier $NAME job; state kept"
	if [[ $found =~ ^FOUND\ ([0-9]{1,12})$ ]]; then
		JOB=${BASH_REMATCH[1]}
		save_state
	elif [ "$found" != NONE ]; then
		fail "unexpected queue lookup reply; state kept"
	fi
}

discard_stage() {
	remote "$EXEC_HOST" "rm -rf \"\$HOME/build/$RUN\"" ||
		echo "climb-studio-adapter: could not remove build/$RUN on $EXEC_HOST" >&2
}

# Only for a job whose fate is known: nothing is left to re-attach to.
retire() {
	discard_stage
	rm -f "$STATE"
}

submit() {
	local reply added_line
	new_marker "$(openssl rand -hex 16)"
	save_state
	stage_candidate || { retire; fail "staging to $EXEC_HOST failed; nothing was queued"; }
	reply=$(job_script | on_host "$HOST" "bash ~/bench/studio-queue.sh add $NAME -") || true
	added_line=$(grep -E "^QUEUE-ADDED [0-9]{1,12}-$NAME$" <<<"$reply" | head -n 1 || true)
	if [[ $added_line =~ ^QUEUE-ADDED\ ([0-9]{1,12})-$NAME$ ]]; then
		JOB=${BASH_REMATCH[1]}
		save_state
	elif grep -qE '^QUEUE-ADD-REFUSED([[:space:]]|$)' <<<"$reply"; then
		retire
		fail "$reply"
	else
		fail "queue add outcome unknown; state kept for re-attach"
	fi
}

cancel_job() {
	local reply
	reply=$(remote "$HOST" "bash ~/bench/studio-queue.sh cancel $JOB-$NAME") || true
	if grep -qE '^QUEUE-CANCELLED([[:space:]]|$)' <<<"$reply"; then
		retire
		emit timeout "cancelled before dispatch"
	else
		emit timeout "cancelled; job $JOB-$NAME is not pending and was left alone, state kept"
	fi
	exit 0
}

wait_for_result() {
	local end=$((SECONDS + DEADLINE)) waited py_check
	py_check='import os, stat, sys
path, marker = sys.argv[1], sys.argv[2]
MAX_BYTES = 4 * 1024 * 1024
try:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
except FileNotFoundError:
    print("PENDING"); sys.exit(0)
except OSError as exc:
    print("DONE"); print("ERR " + str(exc)); print("FAIL"); sys.exit(0)
with os.fdopen(fd, "rb") as handle:
    info = os.fstat(handle.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        print("DONE"); print("ERR unsafe result file"); print("FAIL"); sys.exit(0)
    header = None
    saw_bad = False
    saw_ok = False
    total = 0
    tail = b""
    target = ("CLIMB-OK-" + marker).encode("ascii")
    while True:
        chunk = handle.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_BYTES:
            print("DONE"); print("ERR result file exceeds byte cap"); print("FAIL"); sys.exit(0)
        buf = tail + chunk
        lines = buf.split(b"\n")
        tail = lines.pop()
        if len(tail) > 4096:
            tail = tail[-4096:]
        for line in lines:
            clean = line.rstrip(b"\r")
            if header is None:
                header = clean[:512]
            if b"RETURN-FAIL" in clean or b"RETURN-REFUSED" in clean:
                saw_bad = True
            if clean == target:
                saw_ok = True
    if tail:
        clean = tail.rstrip(b"\r")
        if header is None:
            header = clean[:512]
        if b"RETURN-FAIL" in clean or b"RETURN-REFUSED" in clean:
            saw_bad = True
        if clean == target:
            saw_ok = True
header_text = (header or b"").decode("utf-8", "replace")
print("DONE")
print(header_text)
print("OK" if header_text.startswith("PASS exit=0 ") and not saw_bad and saw_ok else "FAIL")'
	while :; do
		[ ! -e "$THEBEES_CANCEL_FILE" ] || cancel_job
		REPORT=$(remote "$HOST" "python3 -I - \"\$HOME/bench/queue/done/$JOB-$NAME.result\" \"$MARKER\" <<'PYEOF'
$py_check
PYEOF") || REPORT=""
		[[ $REPORT != DONE* ]] || return 0
		[ "$SECONDS" -lt "$end" ] || fail "no result for job $JOB-$NAME after ${DEADLINE}s; state kept for re-attach"
		for ((waited = 0; waited < POLL; waited++)); do
			[ ! -e "$THEBEES_CANCEL_FILE" ] || break
			sleep 1
		done
	done
}

job_passed() {
	[ "$(sed -n 3p <<<"$REPORT")" = OK ]
}

valid_result() {
	python3 -I -c 'import json, sys

def unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)

def refuse(constant):
    raise ValueError(constant)

with open(sys.argv[1], "rb") as handle:
    raw = handle.read(65537)
if len(raw) > 65536:
    sys.exit(1)
data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=refuse)
statuses = ("ok", "invalid_candidate", "infra_error", "timeout")
if type(data) is not dict or type(data.get("schema")) is not int or data["schema"] != 1 or data.get("status") not in statuses:
    sys.exit(1)' "$1" 2>/dev/null
}

collect() {
	local fetched reason py_fetch
	if ! job_passed; then
		reason="job $JOB-$NAME did not pass: $(sed -n 2p <<<"$REPORT")"
		retire
		fail "$reason"
	fi
	fetched=$(mktemp "$(dirname "$THEBEES_EVAL_RESULT")/.climb.XXXXXX")
	py_fetch='import os, stat, sys
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
with os.fdopen(fd, "rb") as handle:
    info = os.fstat(handle.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        sys.exit(2)
    data = handle.read(65537)
if len(data) > 65536:
    sys.exit(3)
sys.stdout.buffer.write(data)'
	remote "$EXEC_HOST" "python3 -I - \"\$HOME/build/$RUN/eval-result.json\" <<'PYEOF'
$py_fetch
PYEOF" >"$fetched" ||
		{ rm -f "$fetched"; fail "job $JOB-$NAME passed but its result could not be fetched; state kept"; }
	valid_result "$fetched" || { rm -f "$fetched"; fail "job $JOB-$NAME wrote a missing or malformed eval result; state kept"; }
	retire
	mv -f "$fetched" "$THEBEES_EVAL_RESULT"
}

dry_run() {
	new_marker "$(openssl rand -hex 16)"
	cat <<EOF
# $SSH_CMD $EXEC_HOST: mkdir -p ~/build/$RUN/candidate
# rsync -r --no-links --no-specials --no-devices $(printf '%q' "$THEBEES_CANDIDATE_DIR/") $EXEC_HOST:build/$RUN/candidate/
# $SSH_CMD $HOST: bash ~/bench/studio-queue.sh add $NAME -   <<the job below
# then poll $HOST:~/bench/queue/done/<id>-$NAME.result every ${POLL}s for at most ${DEADLINE}s
EOF
	job_script
}

main() {
	JOB=""
	configure
	check_candidate
	if [ "$DRY" = 1 ]; then
		dry_run
		return
	fi
	load_state
	if [ -n "${MARKER:-}" ] && [ -z "$JOB" ]; then
		recover_job_id
	fi
	[ -n "$JOB" ] || submit
	wait_for_result
	collect
}

main
