"""`swarm panel`: preflight a diff, launch its verifier panel, retarget it at a new commit, clean up after it.

A track has one panel. Its declaration lives in the room's meta as `panel_state:<track>` (expected lenses, base
and head commits, repository, worktrees), which `store.collect_verdicts` reads to hold the quorum. Every commit
a panel reviews gets its own detached worktree under the room's state directory; none is edited in place.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import posixpath
import re
import stat
import subprocess
import sys
from types import SimpleNamespace
from typing import NamedTuple

from swarm import config as swarm_config
from swarm import lenses, panel, spawn, store

OPERATOR_RE = re.compile(r"^[A-Za-z0-9_<>=!&|+*/%~^-]{1,32}$")
FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
CLEAN_TRACK_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
TRACK_KEY_MAX = 24
NO_TRACK_KEY = "main"
AGENT_ID_MAX = 48
WORKTREE_PREFIX = "panel-wt-"
MAX_ATTACHED_BYTES = 1024 * 1024
MUTANT_STATUSES = ("KILLED", "SURVIVED", "TIMEOUT", "UNVERIFIED")
SURFACED_MUTANTS = ("SURVIVED", "TIMEOUT", "UNVERIFIED")
MAX_BRIEF_ROWS = 40
STAGES = ("all", "chaos-first")
GIT_TIMEOUT = 120


class PanelError(Exception):
    """A refusal with the exit code `swarm panel` should return."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Repo(NamedTuple):
    root: str
    worktrees: frozenset


class Context(NamedTuple):
    r: object
    room: str
    track: str
    repo: Repo
    url: str
    frm: str
    readonly: object


# ---- hardened git -----------------------------------------------------------

def _git(cwd, *args, stdin=None):
    """(exit code, stdout bytes, stderr text) of a git call with hooks, fsmonitor and submodule recursion off."""
    try:
        res = panel.hardened_git(cwd, list(args), timeout=GIT_TIMEOUT, stdin=stdin)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, b"", str(exc)
    return res.returncode, res.stdout, res.stderr.decode("utf-8", "replace").strip()


def _git_out(cwd, *args, what, stdin=None):
    status, out, err = _git(cwd, *args, stdin=stdin)
    if status:
        raise PanelError(2, f"{what}: {err or 'git failed'}")
    return out


def _git_text(cwd, *args, what):
    return _git_out(cwd, *args, what=what).decode("utf-8", "replace")


def _load_repo(directory):
    """The repository `directory` belongs to: its main worktree and the real path of every worktree it lists."""
    listing = _git_text(directory, "worktree", "list", "--porcelain", what=f"{directory} is not a git repository")
    paths = [line[len("worktree "):] for line in listing.splitlines() if line.startswith("worktree ")]
    if not paths:
        raise PanelError(2, f"{directory} lists no git worktrees")
    return Repo(os.path.realpath(paths[0]), frozenset(os.path.realpath(p) for p in paths))


def _resolve_commit(cwd, ref):
    if not ref or ref.startswith("-"):
        raise PanelError(2, f"{ref!r} is not a commit")
    status, out, _ = _git(cwd, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    sha = out.decode("ascii", "replace").strip()
    if status or not FULL_SHA_RE.fullmatch(sha):
        raise PanelError(2, f"cannot resolve {ref!r} to a commit")
    return sha


def _is_clean(worktree):
    status, out, _ = _git(worktree, "status", "--porcelain", "--untracked-files=normal")
    return status == 0 and not out.strip()


def _validated_workspace(repo, workspace):
    """(real path, HEAD) of a clean workspace that is one of the repository's worktrees."""
    real = os.path.realpath(workspace)
    if real not in repo.worktrees:
        raise PanelError(2, f"--workspace {workspace} is not a worktree of {repo.root}")
    if not _is_clean(real):
        raise PanelError(2, f"--workspace {workspace} has uncommitted or untracked files; commit them first")
    return real, _resolve_commit(real, "HEAD")


def _is_ancestor(repo_root, older, newer):
    if not isinstance(older, str) or not FULL_SHA_RE.fullmatch(older) or older == newer:
        return False
    return _git(repo_root, "merge-base", "--is-ancestor", older, newer)[0] == 0


# ---- names ------------------------------------------------------------------

def _checked_ident(value, limit, what):
    try:
        store.ident(value)
    except argparse.ArgumentTypeError as exc:
        raise PanelError(2, f"{what} {exc}") from None
    if value in (".", "..") or len(value) > limit:
        raise PanelError(2, f"{what} '{value}' is not usable (at most {limit} characters, not '.' or '..')")
    return value


def track_key(track):
    """A track title as a short path-safe key. A title that is not already one gets a hash of itself appended,
    so two titles that slug alike never share a key."""
    raw = track or ""
    if not raw:
        return NO_TRACK_KEY
    if raw != NO_TRACK_KEY and len(raw) <= TRACK_KEY_MAX and CLEAN_TRACK_RE.fullmatch(raw):
        return _checked_ident(raw, TRACK_KEY_MAX, "track key")
    slug = re.sub(r"[^a-z0-9_-]+", "-", raw.lower()).strip("-_")[: TRACK_KEY_MAX - 7].rstrip("-_") or "track"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:6]
    return _checked_ident(f"{slug}-{digest}", TRACK_KEY_MAX, "track key")


def agent_id(track, lens_label):
    name = f"v-{track_key(track)}-{lens_label}" if track else f"v-{lens_label}"
    return _checked_ident(name, AGENT_ID_MAX, "verifier id")


def _worktree_path(room, track, sha):
    return store.room_file(room, f"{WORKTREE_PREFIX}{track_key(track)}-{sha[:12]}")


# ---- per-commit worktrees ---------------------------------------------------

def _inside(path, root):
    return os.path.realpath(path).startswith(os.path.realpath(root) + os.sep)


def _escaping_link(worktree):
    """The first symlink in `worktree` that resolves, through any number of hops, to somewhere not inside it."""
    for folder, dirs, files in os.walk(worktree, followlinks=False):
        for name in (*dirs, *files):
            full = os.path.join(folder, name)
            if os.path.islink(full) and not _inside(full, worktree):
                return os.path.relpath(full, worktree)
    return None


def _tracked_links(repo_root, sha):
    """(path, target) of every symlink the commit tracks, read from git objects without a checkout."""
    listing = _git_out(repo_root, "ls-tree", "-r", "-z", sha, what=f"cannot list the tree of {sha[:12]}")
    links = []
    for entry in listing.split(b"\0"):
        if entry.startswith(b"120000 "):
            meta, _, path = entry.partition(b"\t")
            links.append((path.decode("utf-8", "replace"), meta.split()[2]))
    if not links:
        return []
    blobs = _git_out(
        repo_root, "cat-file", "--batch", stdin=b"".join(oid + b"\n" for _, oid in links),
        what=f"cannot read the symlinks of {sha[:12]}",
    )
    targets, pos = [], 0
    try:
        for path, _ in links:
            header_end = blobs.index(b"\n", pos)
            size = int(blobs[pos:header_end].split()[2])
            targets.append((path, blobs[header_end + 1:header_end + 1 + size].decode("utf-8", "replace")))
            pos = header_end + size + 2
    except (ValueError, IndexError):
        raise PanelError(2, f"cannot read the symlinks of {sha[:12]}") from None
    return targets


def _refuse_outward_links(repo_root, sha):
    for path, target in _tracked_links(repo_root, sha):
        landing = posixpath.normpath(posixpath.join(posixpath.dirname(path), target))
        if target.startswith("/") or landing.split("/")[0] == "..":
            raise PanelError(
                2, f"commit {sha[:12]} tracks a symlink that points outside the checkout: {panel.safe_path(path)}",
            )


def _remove_worktree(repo_root, path):
    status, _, err = _git(repo_root, "worktree", "remove", "--force", path)
    return status == 0, err


def _reuse_problem(repo_root, path, sha):
    """Why an existing directory cannot serve as the panel worktree of `sha`, or None when it can."""
    if os.path.islink(path) or not os.path.isdir(path):
        return "is not a directory"
    if os.path.realpath(path) not in _load_repo(repo_root).worktrees:
        return "is not a worktree of the repository"
    status, head, _ = _git(path, "rev-parse", "HEAD")
    if status or head.decode("ascii", "replace").strip() != sha:
        return "is not at the expected commit"
    if not _is_clean(path):
        return "has local changes"
    if _escaping_link(path):
        return "holds a symlink that leaves it"
    return None


def _ensure_panel_worktree(repo, room, track, sha):
    """The detached worktree of `sha` for this track, created on first use and reused only while still pristine."""
    path = _worktree_path(room, track, sha)
    if os.path.lexists(path):
        if problem := _reuse_problem(repo.root, path, sha):
            raise PanelError(2, f"{path} exists but {problem}; remove it and run again")
        return path
    _refuse_outward_links(repo.root, sha)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    status, _, err = _git(repo.root, "worktree", "add", "--detach", path, sha)
    if status:
        raise PanelError(2, f"cannot create the panel worktree: {err}")
    if link := _escaping_link(path):
        _remove_worktree(repo.root, path)
        raise PanelError(
            2, f"commit {sha[:12]} has a symlink that leaves the checkout ({panel.safe_path(link)}); "
            "the panel worktree was removed",
        )
    return path


# ---- panel state and roster -------------------------------------------------

def _read_state(r, room, track, *, dry_run=False):
    raw = r.hget(store.k_meta(room), store.panel_state_field(track))
    if raw is None:
        return None, {}
    state = store.parse_panel_state(raw)
    repo_root = state.get("repo_root") if state is not None else None
    if state is None or not isinstance(repo_root, str) or not repo_root.strip():
        if not dry_run:
            sys.stderr.write(
                f"swarm panel spawn: warning: replacing unreadable panel state for track {track or '-'}\n"
            )
        return None, _sha_wts(state) if state is not None else {}
    return state, _sha_wts(state)


def _refuse_other_repo(state, repo):
    """Refuse to mix repositories in one panel: its recorded worktrees belong to the one that declared it."""
    if not state:
        return
    declared = state.get("repo_root")
    if not isinstance(declared, str) or not declared.strip():
        raise PanelError(2, "this track's panel state is missing repo_root; run `swarm panel spawn` to declare it again")
    if os.path.realpath(declared) != repo.root:
        raise PanelError(
            2, f"this track's panel was declared from {store.terminal_line(declared)}, not {repo.root}; "
            "run it from that repository, or pick another --track",
        )


def _write_state(r, room, track, state):
    r.hset(store.k_meta(room), store.panel_state_field(track), json.dumps(state, sort_keys=True))


def _sha_wts(state):
    recorded = state.get("sha_wts")
    return dict(recorded) if isinstance(recorded, dict) else {}


def _track_verifiers(ctx):
    return [
        m for m in store.list_roster(ctx.r, ctx.room)
        if ctx.readonly(m.get("role")) and m.get("state") != "retired" and (m.get("track") or "") == ctx.track
    ]


def _verdict_statuses(ctx, sha):
    result = store.collect_verdicts(ctx.r, ctx.room, sha=sha, track=ctx.track, is_readonly=ctx.readonly)
    return {row["verifier"]: row["status"] for row in result["rows"]}


def _has_unread_wake(ctx, agent):
    """Whether a post that would wake `agent` sits unread in its inbox."""
    groups = ctx.r.smembers(store.k_groups(ctx.room, agent))
    cursor = ctx.r.get(store.k_cursor(ctx.room, agent)) or "0-0"
    while True:
        msgs, last_seen, _ = store.read_cursor_batch(ctx.r, ctx.room, agent, cursor=cursor, count=500)
        if any(store.wakes(m, agent, groups) for m in msgs if m["kind"] != store.ECHO or store.is_stop(m)):
            return True
        if not last_seen:
            return False
        cursor = last_seen


def _busy_reason(ctx, member):
    agent = member["agent"]
    if member.get("state") != "waiting":
        return f"{agent} is {member.get('state') or 'in an unknown state'}, not waiting"
    if _has_unread_wake(ctx, agent):
        return f"{agent} has unread posts waiting"
    return None


# ---- briefs -----------------------------------------------------------------

def _listed(title, rows):
    if not rows:
        return []
    more = [f"  (+{len(rows) - MAX_BRIEF_ROWS} more)"] if len(rows) > MAX_BRIEF_ROWS else []
    return [title, *(f"  {row}" for row in rows[:MAX_BRIEF_ROWS]), *more]


def _signal_rows(check):
    return [
        f"{panel.safe_path(sig['path'])}:{sig['line']} [{sig['rule']}]"
        + (" removed line" if sig["kind"] == "chaos_removed" else "")
        for sig in (*check["slop_signals"], *check["chaos_signals"])
    ]


def review_brief(*, lens, head, base, range_from, check, invariants=None, mutants=(), note=""):
    """The review request posted to one verifier.

    Everything in it is generated here or validated first: full commit ids, counts, paths reduced to a plain
    character set, closed-vocabulary rule ids and validated mutation rows. No line of the diff, and nothing a
    test printed, is copied into it.
    """
    context = [panel.safe_path(c["path"]) for c in check["repo_context"] if not c["untrusted_in_diff"]]
    lines = [
        f"Panel review, {lens} lens.",
        f"Commit under review (HEAD): {head}",
        f"Merge base: {base}",
        f"Review `git diff {range_from}..{head}` in your workspace, a detached checkout of that commit.",
        f"Diff size: {check['files_changed']} files, +{check['lines_added']}/-{check['lines_removed']} lines.",
        *_listed("Changed files:", [panel.safe_path(p) for p in check["changed_paths"]]),
        *([f"Invariants the change must keep: {invariants}"] if invariants else []),
        *_listed("Repo instruction files the diff does not touch:", context),
        *_listed("Preflight signals, as path:line [rule]:", _signal_rows(check)),
        *_listed("Mutants the tests did not kill, as path:line operator status:", list(mutants)),
        *([f"Coordinator note: {note}"] if note else []),
        f"End your reply with one line: VERDICT: PASS {head} or VERDICT: CHANGES_NEEDED {head}",
    ]
    return "\n".join(lines)


def _read_regular(path, what):
    """The bytes of a regular file opened without following a symlink, refused past MAX_ATTACHED_BYTES."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise PanelError(2, f"cannot open {what} {path}: {exc.strerror}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PanelError(2, f"{what} {path} is not a regular file")
        if info.st_size > MAX_ATTACHED_BYTES:
            raise PanelError(2, f"{what} {path} is larger than {MAX_ATTACHED_BYTES} bytes")
        with os.fdopen(os.dup(fd), "rb") as handle:
            return handle.read(MAX_ATTACHED_BYTES)
    finally:
        os.close(fd)


def _checked_invariants(path, workspace, check):
    """The invariants file as a brief may name it, refused when the diff under review could have written it."""
    if not path:
        return None
    _read_regular(path, "--invariants")
    shown = os.path.realpath(path)
    if _inside(shown, workspace):
        rel = os.path.relpath(shown, os.path.realpath(workspace)).replace(os.sep, "/")
        if rel in check["changed_paths"] or rel in check["untracked_paths"]:
            raise PanelError(2, f"--invariants {path} is changed by the diff under review; name a file it does not touch")
        if _git(workspace, "ls-files", "--error-unmatch", "--", rel)[0] != 0:
            raise PanelError(2, f"--invariants {path} is inside the workspace but not a file it tracks")
        shown = rel
    if panel.safe_path(shown) != shown:
        raise PanelError(2, f"--invariants {path} has characters a brief cannot carry")
    return shown


def _mutant_row(mutant):
    """(status, brief row) of one validated mutant."""
    valid = (
        isinstance(mutant, dict)
        and mutant.get("status") in MUTANT_STATUSES
        and isinstance(mutant.get("operator"), str) and OPERATOR_RE.fullmatch(mutant["operator"])
        and type(mutant.get("line")) is int and mutant["line"] >= 0
        and isinstance(mutant.get("path"), str)
    )
    if not valid:
        raise PanelError(2, "--mutate-file has a mutant row that does not match the report schema")
    row = f"{panel.safe_path(mutant['path'])}:{mutant['line']} {mutant['operator']} {mutant['status']}"
    return mutant["status"], row


def _mutant_rows(path, workspace, head, base):
    """Brief rows for the mutants a `swarm mutate --json` report left alive, after checking it is for this diff."""
    if not path:
        return []
    if _inside(path, workspace):
        raise PanelError(2, "--mutate-file must be outside the workspace under review")
    try:
        report = json.loads(_read_regular(path, "--mutate-file"))
    except ValueError:
        raise PanelError(2, f"--mutate-file {path} is not JSON") from None
    if not isinstance(report, dict):
        raise PanelError(2, f"--mutate-file {path} is not a JSON object")
    demands = (
        (type(report.get("version")) is int and report["version"] == 1, "has an unsupported version"),
        (report.get("dirty") is False, "was produced from a workspace with uncommitted changes"),
        (report.get("head") == head, "is for another commit"),
        (report.get("base") == base, "is for another merge base"),
        (report.get("baseline_ok") is True, "has no passing baseline run"),
        (isinstance(report.get("canary_killed"), bool), "has no canary result"),
        (isinstance(report.get("mutants"), list), "has no mutant list"),
    )
    for met, complaint in demands:
        if not met:
            raise PanelError(2, f"--mutate-file {path} {complaint}")
    rows = [_mutant_row(mutant) for mutant in report["mutants"]]
    if not report["canary_killed"]:
        sys.stderr.write(
            "swarm panel spawn: warning: the mutation report's canary survived, so its UNVERIFIED mutants "
            "were never exercised by the tests\n"
        )
    return [row for status, row in rows if status in SURFACED_MUTANTS]


# ---- retargeting and spawning -----------------------------------------------

def _run_quiet(fn, *args, **kwargs):
    """(exit code, stdout, stderr) of a spawn-module command run in this process."""
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = fn(*args, **kwargs) or 0
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
        if exc.code and not isinstance(exc.code, int):
            err.write(str(exc.code))
    return code, out.getvalue(), err.getvalue().strip()


def _retarget_one(ctx, member, new_wt, new_sha, brief, report):
    """Move one verifier to `new_wt`, with its review request queued while no process of its is running."""
    agent = member["agent"]
    key = store.k_member(ctx.room, agent)

    def enqueue():
        fields = store.make_fields(ctx.frm, agent, brief, topic=store.panel_review_topic(new_sha))
        store.append_post(ctx.r, ctx.room, fields)

    ctx.r.hset(key, "workspace", new_wt)
    if not member["present"]:
        enqueue()
        sys.stderr.write(
            f"swarm panel: warning: {agent} is not present; its workspace and review request are set for "
            f"{new_sha[:12]}, respawn it to run the review\n"
        )
        report["not_present"].append(agent)
        return
    restart = SimpleNamespace(
        url=ctx.url, room=ctx.room, agent=agent, force=False, json=True,
        timeout=spawn.RESTART_STOP_TIMEOUT, confirm_timeout=spawn.RESTART_CONFIRM_TIMEOUT,
    )
    code, _, err = _run_quiet(spawn.run_restart, restart, before_launch=enqueue)
    if code == 0:
        report["retargeted"].append(agent)
        return
    if member.get("workspace"):
        ctx.r.hset(key, "workspace", member["workspace"])
    else:
        ctx.r.hdel(key, "workspace")
    report["failed"].append({"agent": agent, "exit": code, "error": err})


def _prune_superseded_worktrees(ctx, state, *, new_sha, new_wt):
    """Remove recorded worktrees for older commits on this track once no live verifier uses them."""
    recorded = _sha_wts(state)
    if len(recorded) <= 1 and new_sha in recorded:
        return []
    roster = store.list_roster(ctx.r, ctx.room)
    in_use = {os.path.realpath(new_wt)} | {
        os.path.realpath(m["workspace"])
        for m in roster
        if m.get("state") != "retired" and m.get("workspace")
    }
    repo = _load_repo(ctx.repo.root)
    state_root = os.path.realpath(store.state_root())
    kept, pruned = {}, []
    for sha, path in recorded.items():
        if sha == new_sha:
            kept[sha] = path
            continue
        if not isinstance(path, str) or not path:
            kept[sha] = path
            continue
        if not os.path.lexists(path):
            continue
        if os.path.realpath(path) in in_use:
            kept[sha] = path
            continue
        if _recorded_path_problem(path, state_root, repo) is not None:
            kept[sha] = path
            continue
        removed, err = _remove_worktree(repo.root, path)
        if removed:
            pruned.append(path)
        else:
            sys.stderr.write(f"swarm panel: warning: cannot prune superseded worktree {path}: {err}\n")
            kept[sha] = path
    if kept != recorded:
        state["sha_wts"] = kept
        _write_state(ctx.r, ctx.room, ctx.track, state)
    return pruned


def _retarget_track_verifiers(ctx, state, new_sha, *, check=None, invariants=None, mutants=(), note="", dry_run=False):
    """Point the track's panel at `new_sha`; the one path `panel spawn` and `panel reverify` share.

    Verifiers that passed `new_sha` or already work in its worktree are left alone. Every other live one must be
    waiting with no unread post that would wake it, and that is checked for all of them before anything changes:
    a refusal here (exit 1) leaves the panel state, the roster and the stream as they were. Then the commit gets
    its worktree, the state names it as head, and each verifier is stopped, given the review request for
    `new_sha`, and started again in the new worktree, in that order, so no process ever reads that request from
    another commit's checkout. Returns (worktree path, report).
    """
    new_wt = _worktree_path(ctx.room, ctx.track, new_sha)
    statuses = _verdict_statuses(ctx, new_sha)
    report = {"passed": [], "current": [], "retargeted": [], "not_present": [], "failed": []}
    targets = []
    for member in _track_verifiers(ctx):
        if statuses.get(member["agent"]) == "PASS":
            report["passed"].append(member["agent"])
        elif member.get("workspace") == new_wt:
            report["current"].append(member["agent"])
        else:
            targets.append(member)
    busy = [reason for m in targets if m["present"] and (reason := _busy_reason(ctx, m))]
    if busy:
        raise PanelError(1, f"{'; '.join(busy)}; nothing was changed, run it again once they are idle")
    if dry_run:
        report["would_retarget"] = [m["agent"] for m in targets]
        return new_wt, report

    existed = os.path.lexists(new_wt)
    _ensure_panel_worktree(ctx.repo, ctx.room, ctx.track, new_sha)
    prev_sha, base_sha = state.get("head_sha"), state["base_sha"]
    try:
        check = check or panel.check_diff(base=base_sha, workspace=new_wt)
        report["required_lenses"] = check["required_lenses"]
        delta = _is_ancestor(ctx.repo.root, prev_sha, new_sha)
        reviewed_prev = _verdict_statuses(ctx, prev_sha) if delta else {}
        briefs = [
            (
                member,
                review_brief(
                    lens=panel.safe_path(member.get("lens") or "verifier"), head=new_sha, base=base_sha,
                    range_from=prev_sha if reviewed_prev.get(member["agent"]) in store.VERDICT_STATUSES else base_sha,
                    check=check, invariants=invariants, mutants=mutants, note=note,
                ),
            )
            for member in targets
        ]
    except Exception:
        if not existed:
            _remove_worktree(ctx.repo.root, new_wt)
        raise

    state.update(head_sha=new_sha, sha_wts={**_sha_wts(state), new_sha: new_wt})
    _write_state(ctx.r, ctx.room, ctx.track, state)
    for member, brief in briefs:
        _retarget_one(ctx, member, new_wt, new_sha, brief, report)
    report["pruned"] = _prune_superseded_worktrees(ctx, state, new_sha=new_sha, new_wt=new_wt)
    return new_wt, report


def _spawn_verifier(ctx, spec, label, base, workspace, sha, brief):
    """Spawn one lens verifier in the panel worktree; returns (agent id, None) or (agent id, failure dict)."""
    agent = agent_id(ctx.track, label)
    args = SimpleNamespace(
        url=ctx.url, room=ctx.room, room_given=True, agent=agent, harness=None, effort=None, model=None,
        role=None, lens=spec, no_snapshot=False, track=ctx.track or None, group=None, workspace=workspace,
        brief=None, brief_text=brief, brief_topic=store.panel_review_topic(sha), frm=ctx.frm, base=base,
    )
    code, _, err = _run_quiet(spawn.run_spawn, args)
    return agent, (None if code == 0 else {"agent": agent, "exit": code, "error": err})


def _resolved_lenses(specs):
    """[(spec, label)] in order, one per label."""
    resolved = {}
    for spec in specs:
        try:
            resolved.setdefault(lenses.resolve_lens(spec).label, spec)
        except lenses.LensError as exc:
            raise PanelError(2, str(exc)) from None
    return [(spec, label) for label, spec in resolved.items()]


def _refuse_mismatched_member(ctx, label):
    """Refuse to spawn over a member that holds the verifier id but is not this track's verifier for this lens."""
    agent = agent_id(ctx.track, label)
    existing = ctx.r.hgetall(store.k_member(ctx.room, agent))
    if not existing:
        return
    same = (
        ctx.readonly(existing.get("role"))
        and (existing.get("lens") or "") == label
        and (existing.get("track") or "") == ctx.track
    )
    if not same:
        raise PanelError(
            2, f"member {agent} already exists with another role, lens or track; "
            "retire it or pick another --track before spawning this panel",
        )


# ---- commands ---------------------------------------------------------------

def _room(args, r):
    return store.moved_to(r, getattr(args, "room", None) or store.env_room())


def _context(args, r, room, track, repo):
    cfg = swarm_config.load()
    return Context(
        r=r, room=room, track=track, repo=repo, url=args.url,
        frm=getattr(args, "frm", None) or "coordinator",
        readonly=lambda role: swarm_config.is_readonly_role(cfg, role),
    )


def _lens_plan(args, check):
    """(every expected lens, the ones this run may spawn), each as [(spec, label)]."""
    if getattr(args, "lenses", None):
        specs = [spec for spec in args.lenses.split(",") if spec]
        skipped = [lens for lens in check["required_lenses"] if lens not in specs]
        if skipped:
            sys.stderr.write(
                f"swarm panel spawn: warning: --lenses leaves out required lens(es) {', '.join(skipped)}\n"
            )
    else:
        specs = check["required_lenses"] + (check["suggested_lenses"] if getattr(args, "include_suggested", False) else [])
    expected = _resolved_lenses(specs)
    if not expected:
        raise PanelError(2, "no lenses to spawn")
    chaos_first = [pair for pair in expected if pair[1] == "chaos"] if getattr(args, "stage", "all") == "chaos-first" else []
    return expected, chaos_first or expected


def _cmd_spawn(args, r):
    room = _room(args, r)
    dry_run = bool(getattr(args, "dry_run", False))
    if not dry_run:
        spawn.refuse_if_sandboxed()
    repo = _load_repo(getattr(args, "repo", None) or os.getcwd())
    if not getattr(args, "workspace", None):
        raise PanelError(2, "--workspace is required")
    workspace, head = _validated_workspace(repo, args.workspace)
    merge_base, problem = panel.resolve_merge_base(workspace, getattr(args, "base", None))
    if problem or not merge_base or not FULL_SHA_RE.fullmatch(merge_base):
        raise PanelError(2, f"cannot resolve the merge base: {problem or 'no commit'}")
    min_lenses = getattr(args, "min_lenses", None) or 2
    check = panel.check_diff(base=merge_base, workspace=workspace, min_code_lenses=min_lenses)
    if not check["files_changed"]:
        raise PanelError(2, f"{head[:12]} has no changes since {merge_base[:12]}; nothing to review")

    track = getattr(args, "track", None) or ""
    ctx = _context(args, r, room, track, repo)
    expected, staged = _lens_plan(args, check)
    held = {m.get("lens") or "" for m in _track_verifiers(ctx)}
    to_spawn = [(spec, label) for spec, label in staged if label not in held]
    for _, label in to_spawn:
        _refuse_mismatched_member(ctx, label)
    invariants = _checked_invariants(getattr(args, "invariants", None), workspace, check)
    mutants = _mutant_rows(getattr(args, "mutate_file", None), workspace, head, merge_base)

    state, prior_wts = _read_state(r, room, track, dry_run=dry_run)
    _refuse_other_repo(state, repo)
    state = state or {}
    state.update(
        expected_lenses=[label for _, label in expected], base_sha=merge_base, repo_root=repo.root,
        sha_wts=prior_wts,
    )
    panel_wt, report = _retarget_track_verifiers(
        ctx, state, head, check=check, invariants=invariants, mutants=mutants, dry_run=dry_run,
    )
    result = {
        "room": room, "track": track, "head_sha": head, "base_sha": merge_base, "workspace": panel_wt,
        "expected_lenses": state["expected_lenses"], "required_lenses": check["required_lenses"],
        "suggested_lenses": check["suggested_lenses"], "dry_run": dry_run, **report,
        "spawned": [], "would_spawn": [agent_id(track, label) for _, label in to_spawn] if dry_run else [],
    }
    if not dry_run:
        for spec, label in to_spawn:
            brief = review_brief(
                lens=label, head=head, base=merge_base, range_from=merge_base, check=check,
                invariants=invariants, mutants=mutants,
            )
            agent, failure = _spawn_verifier(ctx, spec, label, merge_base, panel_wt, head, brief)
            result["failed" if failure else "spawned"].append(failure or agent)
    return _finish(args, "spawn", result)


def _pick_track(requested, states):
    if requested is not None:
        if requested not in states:
            raise PanelError(2, f"no panel is declared for track {requested!r}; run `swarm panel spawn` first")
        return requested
    if not states:
        raise PanelError(2, "no panel is declared in this room; run `swarm panel spawn` first")
    if len(states) > 1:
        raise PanelError(2, f"the room has {len(states)} panels; pass --track")
    return next(iter(states))


def _cmd_reverify(args, r):
    room = _room(args, r)
    states = store.parse_panel_states(r, room)
    track = _pick_track(getattr(args, "track", None), states)
    state = states[track]
    if state is None or not FULL_SHA_RE.fullmatch(str(state.get("base_sha") or "")):
        raise PanelError(2, f"the panel state of track {track!r} cannot be read; run `swarm panel spawn` to declare it again")
    dry_run = bool(getattr(args, "dry_run", False))
    if not dry_run:
        spawn.refuse_if_sandboxed()
    repo = _load_repo(getattr(args, "repo", None) or str(state.get("repo_root") or ""))
    _refuse_other_repo(state, repo)
    new_sha = _resolve_commit(repo.root, getattr(args, "sha", None) or "")
    if getattr(args, "workspace", None):
        _, head = _validated_workspace(repo, args.workspace)
        if head != new_sha:
            raise PanelError(2, f"--workspace is at {head[:12]}, not at --sha {new_sha[:12]}")

    ctx = _context(args, r, room, track, repo)
    panel_wt, report = _retarget_track_verifiers(
        ctx, state, new_sha, note=" ".join((getattr(args, "note", None) or "").split()), dry_run=dry_run,
    )
    undeclared = [lens for lens in report.get("required_lenses", ()) if lens not in state["expected_lenses"]]
    if undeclared:
        sys.stderr.write(
            f"swarm panel reverify: warning: the diff now requires lens(es) {', '.join(undeclared)} that the panel "
            "does not expect; run `swarm panel spawn` to add them\n"
        )
    result = {
        "room": room, "track": track, "head_sha": new_sha, "base_sha": state["base_sha"], "workspace": panel_wt,
        "expected_lenses": state["expected_lenses"], "undeclared_required_lenses": undeclared,
        "dry_run": dry_run, **report,
    }
    return _finish(args, "reverify", result)


def _finish(args, action, result):
    lines = [f"panel {action}: track {result['track'] or '-'} at {result['head_sha'][:12]} in room={result['room']}"]
    for label in ("spawned", "would_spawn", "retargeted", "would_retarget", "passed", "current", "not_present", "pruned"):
        if result.get(label):
            lines.append(f"{label}: {', '.join(result[label])}")
    for failure in result["failed"]:
        lines.append(f"failed: {failure['agent']} (exit {failure['exit']}) {failure['error']}")
    print(json.dumps(result) if getattr(args, "json", False) else "\n".join(lines))
    return 1 if result["failed"] else 0


def _recorded_path_problem(path, state_root, repo):
    """Why a worktree path read from Redis must not be removed, or None when it may be."""
    if not isinstance(path, str) or not path:
        return "is not a path"
    real = os.path.realpath(path)
    if not real.startswith(state_root + os.sep):
        return "is outside the swarm state directory"
    if not (os.path.basename(real).startswith(WORKTREE_PREFIX) and os.path.basename(path).startswith(WORKTREE_PREFIX)):
        return "is not named like a panel worktree"
    if real not in repo.worktrees:
        return "is not a worktree of this repository"
    return None


def _clean_track(r, room, track, state, repo, state_root):
    """Remove one track's recorded worktrees and empty its `sha_wts`; returns whether everything checked out."""
    recorded = _sha_wts(state)
    declared = state.get("repo_root")
    if not isinstance(declared, str) or not declared.strip() or os.path.realpath(declared) != repo.root:
        sys.stderr.write(
            f"swarm panel clean: track {track or '-'} belongs to another repository than {repo.root}; skipped\n"
        )
        return False
    ok, kept = True, {}
    for sha, path in recorded.items():
        if isinstance(path, str) and not os.path.lexists(path):
            continue
        if problem := _recorded_path_problem(path, state_root, repo):
            sys.stderr.write(f"swarm panel clean: recorded worktree {path!r} {problem}; left in place\n")
            ok = False
            continue
        if not _is_clean(path):
            sys.stderr.write(f"swarm panel clean: warning: {path} has local changes that are removed with it\n")
        removed, err = _remove_worktree(repo.root, path)
        if not removed:
            sys.stderr.write(f"swarm panel clean: cannot remove {path}: {err}\n")
            kept[sha] = path
            ok = False
    state["sha_wts"] = kept
    _write_state(r, room, track, state)
    return ok


def cleanup_room_panel_worktrees(r, room, *, repo_dir=None, force=False, allow_present=False, track=None, all_repos=False):
    """Remove the panel worktrees a room recorded; returns 0, or 1 when anything was refused or left behind.

    Only `sha_wts` is emptied. Each panel's expected lenses and base and head commits stay in the room's meta,
    so the quorum is as pending or as passed after the cleanup as before it. Unless `force` or `allow_present`
    (for `swarm done`, which has just stopped the workers), nothing is removed while a verifier of a selected
    track is present. By default, a recorded path is removed only when it is a panel worktree under the swarm
    state directory that the repository at `repo_dir` (default: the current directory) lists as its own; with
    `all_repos=True` (used by `swarm done` and `swarm panel clean --all-repos`), each track is validated against
    its own declared `repo_root` with the same state-directory and `panel-wt-` checks.
    """
    states = store.parse_panel_states(r, room)
    if track is not None:
        states = {t: state for t, state in states.items() if t == track}
    corrupt = sorted(t for t, state in states.items() if state is None)
    for name in corrupt:
        sys.stderr.write(f"swarm panel clean: the panel state of track {name or '-'} cannot be read; skipped\n")
    pending = {t: state for t, state in states.items() if state and _sha_wts(state)}
    if not pending:
        return 1 if corrupt else 0
    if not (force or allow_present):
        cfg = swarm_config.load()
        live = sorted(
            m["agent"] for m in store.list_roster(r, room)
            if m["present"] and m.get("state") != "retired" and (m.get("track") or "") in pending
            and swarm_config.is_readonly_role(cfg, m.get("role"))
        )
        if live:
            sys.stderr.write(
                f"swarm panel clean: verifier(s) {', '.join(live)} are still present; stop them or pass --force. "
                "Nothing was removed.\n"
            )
            return 1
    state_root = os.path.realpath(store.state_root())
    if not all_repos:
        try:
            repo = _load_repo(repo_dir or os.getcwd())
        except PanelError as exc:
            sys.stderr.write(f"swarm panel clean: {exc}; nothing was removed\n")
            return 1
        results = [_clean_track(r, room, name, state, repo, state_root) for name, state in sorted(pending.items())]
        return 0 if all(results) and not corrupt else 1

    loaded_repos = {}
    results = []
    for name, state in sorted(pending.items()):
        declared = state.get("repo_root")
        if not isinstance(declared, str) or not declared.strip():
            sys.stderr.write(f"swarm panel clean: track {name or '-'} has no repo_root; skipped\n")
            results.append(False)
            continue
        key = os.path.realpath(declared)
        if key not in loaded_repos:
            try:
                loaded_repos[key] = _load_repo(declared)
            except PanelError as exc:
                sys.stderr.write(f"swarm panel clean: track {name or '-'} ({declared}): {exc}; skipped\n")
                loaded_repos[key] = None
        repo = loaded_repos[key]
        if repo is None:
            results.append(False)
            continue
        results.append(_clean_track(r, room, name, state, repo, state_root))
    return 0 if all(results) and not corrupt else 1


def _cmd_clean(args, r):
    repo_dir = getattr(args, "repo", None)
    all_repos = bool(getattr(args, "all_repos", False))
    if all_repos and repo_dir:
        raise PanelError(2, "--all-repos cannot be combined with --repo")
    return cleanup_room_panel_worktrees(
        r, _room(args, r), repo_dir=repo_dir, force=bool(getattr(args, "force", False)),
        track=getattr(args, "track", None), all_repos=all_repos,
    )


ACTIONS = {"spawn": _cmd_spawn, "reverify": _cmd_reverify, "clean": _cmd_clean}


def cmd_panel(args):
    """CLI handler for `swarm panel <check|spawn|reverify|clean>`."""
    action = getattr(args, "panel_action", None)
    if action == "check":
        return panel.cmd_panel_check(args)
    handler = ACTIONS.get(action)
    if handler is None:
        sys.stderr.write("swarm panel: choose one of check, spawn, reverify, clean\n")
        return 2
    if (refused := spawn.refuse_if_worker(f"panel {action}")) is not None:
        return refused
    try:
        r = store.connect(args.url)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"swarm: cannot reach Redis at {args.url}: {exc}\n")
        sys.stderr.write("  run `swarm doctor` or start Redis locally\n")
        return 3
    try:
        return handler(args, r)
    except PanelError as exc:
        sys.stderr.write(f"swarm panel {action}: {exc}\n")
        return exc.code


def add_arguments(options):
    """Add the `swarm panel` actions and their flags to the `panel` subcommand parser."""
    actions = options.add_subparsers(dest="panel_action", required=True)

    def action(name, help_text, *, room=True):
        sub = actions.add_parser(name, help=help_text, allow_abbrev=False, argument_default=argparse.SUPPRESS)
        sub.add_argument("--json", action="store_true", help="machine-readable output")
        if room:
            sub.add_argument("--room", type=store.room_arg, help="room name, or . for this git repository's name")
            sub.add_argument("--track", help="title of the track the panel verifies")
            sub.add_argument("--repo", help="the coordinator's repository (default: the current directory)")
        return sub

    sub = action("check", "deterministic preflight check for a diff or plan (same as panel-check)", room=False)
    sub.add_argument("--base", help="base git ref for the merge-base diff (default: main or master)")
    sub.add_argument("--workspace", default=".", help="git workspace directory (default: .)")
    sub.add_argument("--diff-file", help="unified diff file to analyze instead of git diff")
    sub.add_argument("--plan", help="plan markdown file to analyze instead of a diff")
    sub.add_argument("--min-lenses", type=store.positive_int, default=2, help="fewest lenses a code diff gets (default 2)")

    sub = action("spawn", "spawn the verifier panel a clean workspace's diff requires, once per lens")
    sub.add_argument("--workspace", required=True, help="clean git worktree whose HEAD is under review")
    sub.add_argument("--base", help="base git ref for the merge-base diff (default: main or master)")
    sub.add_argument("--lenses", help="comma list of lenses to expect instead of the preflight's")
    sub.add_argument("--include-suggested", action="store_true", help="also spawn the suggested lenses")
    sub.add_argument("--min-lenses", type=store.positive_int, default=2, help="fewest lenses a code diff gets (default 2)")
    sub.add_argument("--stage", choices=STAGES, default="all", help="chaos-first spawns only the chaos lens for now")
    sub.add_argument("--invariants", help="file of invariants for the verifiers, untouched by the diff")
    sub.add_argument("--mutate-file", help="`swarm mutate --json` report for this commit, kept outside the workspace")
    sub.add_argument("--from", dest="frm", type=store.ident, default="coordinator", help="who posts the review requests")
    sub.add_argument("--dry-run", action="store_true", help="show what would be spawned and change nothing")

    sub = action("reverify", "move a track's panel to a new commit and ask it to review again")
    sub.add_argument("--sha", required=True, help="the commit to review now")
    sub.add_argument("--workspace", help="clean git worktree that must be at --sha")
    sub.add_argument("--note", help="a line for the verifiers about what changed")
    sub.add_argument("--from", dest="frm", type=store.ident, default="coordinator", help="who posts the review requests")
    sub.add_argument("--dry-run", action="store_true", help="show who would be retargeted and change nothing")

    sub = action("clean", "remove a room's panel worktrees, keeping what the panels expect")
    sub.add_argument("--force", action="store_true", help="remove them even while verifiers are present")
    sub.add_argument("--all-repos", action="store_true", help="clean panel worktrees across every declared track repository")
    return actions
