"""`swarm gc`: reclaim orphaned panel worktrees, stale shared build caches, and old room state.

Safe by design:
- Protects every panel worktree and build cache currently referenced by a live (non-retired, present)
  worker/verifier in Redis OR by a live PID file under `<state_dir>/<room>/*.pid`.
- Refuses to touch `panel-wt-*` directories when Redis is unreachable unless `--force` is passed.
- Never follows symlinks and never deletes outside `<state_dir>` or `<build_cache.dir>`.
- Prefers `git -C <repo> worktree remove --force <path>` for linked panel worktrees so repository
  worktree metadata stays clean; falls back to symlink-safe directory removal only for genuinely
  orphaned `panel-wt-*` directories whose owning repo no longer exists or no longer lists them.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import time

from swarm import build_cache, config as swarm_config, panel, panel_cmd, spawn, store

DEFAULT_MAX_AGE_DAYS = build_cache.DEFAULT_MAX_AGE_DAYS


def _dir_bytes(path):
    """Best-effort recursive byte count of `path` without following symlinks."""
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(entry.path)
                    elif stat.S_ISREG(st.st_mode):
                        total += st.st_size
        except OSError:
            continue
    return total


def _fmt_bytes(num):
    size = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{int(num)} B"


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _room_has_live_pid(room_dir):
    try:
        names = os.listdir(room_dir)
    except OSError:
        return False
    for name in names:
        if not name.endswith(".pid"):
            continue
        full = os.path.join(room_dir, name)
        if os.path.islink(full):
            continue
        try:
            with open(full, encoding="utf-8") as handle:
                pid = int(handle.read().strip())
        except (OSError, ValueError):
            continue
        if pid > 0 and _pid_alive(pid):
            return True
    return False


def _active_state(url):
    """Return `(redis_or_none, active_workspaces, active_rooms, active_repo_ids)`."""
    try:
        r = store.connect(url)
    except Exception:  # noqa: BLE001
        return None, set(), set(), set()

    active_workspaces = set()
    active_rooms = set()
    active_repo_ids = set()
    try:
        rows = store.list_rooms(r)
    except Exception:  # noqa: BLE001
        return r, active_workspaces, active_rooms, active_repo_ids

    for row in rows:
        room = row["room"] if isinstance(row, dict) else str(row)
        active_rooms.add(room)
        try:
            roster = store.list_roster(r, room)
        except Exception:  # noqa: BLE001
            continue
        for member in roster:
            if member.get("state") == "retired":
                continue
            if not member.get("present"):
                continue
            ws = member.get("workspace")
            if ws:
                real = os.path.realpath(ws)
                active_workspaces.add(real)
                if os.path.isdir(real):
                    repo_id, _ = build_cache.repo_identity(real)
                    active_repo_ids.add(repo_id)
    return r, active_workspaces, active_rooms, active_repo_ids


def _owner_repo_from_worktree(wt_path):
    """Resolve the owning git repository's root from a linked worktree's `.git` file, or None."""
    dot_git = os.path.join(wt_path, ".git")
    if os.path.islink(dot_git) or not os.path.isfile(dot_git):
        return None
    try:
        with open(dot_git, encoding="utf-8", errors="replace") as handle:
            first = handle.readline().strip()
    except OSError:
        return None
    if not first.startswith("gitdir:"):
        return None
    gitdir = first[len("gitdir:"):].strip()
    if not gitdir:
        return None
    if not os.path.isabs(gitdir):
        gitdir = os.path.join(wt_path, gitdir)
    real_gitdir = os.path.realpath(gitdir)
    # Linked worktrees point at <repo>/.git/worktrees/<name>.
    worktrees_dir = os.path.dirname(real_gitdir)
    if os.path.basename(worktrees_dir) != "worktrees":
        return None
    dot_git_dir = os.path.dirname(worktrees_dir)
    if os.path.basename(dot_git_dir) != ".git":
        return None
    repo_root = os.path.dirname(dot_git_dir)
    return repo_root if os.path.isdir(repo_root) else None


def _safe_rmtree_inside(path, boundary_root):
    """Remove `path` only when it is a non-symlink directory strictly inside `boundary_root`."""
    if os.path.islink(path):
        raise ValueError(f"refusing to remove symlink {path}")
    real_root = os.path.realpath(boundary_root)
    real_path = os.path.realpath(path)
    if not real_path.startswith(real_root + os.sep):
        raise ValueError(f"refusing to remove {path} outside {real_root}")
    shutil.rmtree(path)


def _prune_redis_sha_wt(r, room, wt_path):
    """Drop `wt_path` from any `panel_state:*` `sha_wts` in `room`."""
    if r is None:
        return
    real_target = os.path.realpath(wt_path)
    try:
        states = store.parse_panel_states(r, room)
    except Exception:  # noqa: BLE001
        return
    for track, state in states.items():
        if not isinstance(state, dict):
            continue
        recorded = state.get("sha_wts")
        if not isinstance(recorded, dict):
            continue
        updated = {
            sha: p for sha, p in recorded.items()
            if not (isinstance(p, str) and (p == wt_path or os.path.realpath(p) == real_target))
        }
        if updated != recorded:
            state["sha_wts"] = updated
            r.hset(store.k_meta(room), store.panel_state_field(track), json.dumps(state, sort_keys=True))


def _gc_panels(r, state_root, active_workspaces, *, dry_run, force):
    removed, skipped = [], []
    if r is None and not force:
        skipped.append({
            "kind": "panel_worktree", "path": state_root, "bytes": 0,
            "reason": "Redis unreachable (pass --force to clean panel worktrees offline)",
        })
        return removed, skipped

    if not os.path.isdir(state_root):
        return removed, skipped

    repo_cache = {}
    for room_name in sorted(os.listdir(state_root)):
        room_dir = os.path.join(state_root, room_name)
        if os.path.islink(room_dir) or not os.path.isdir(room_dir):
            continue
        live_pids = _room_has_live_pid(room_dir)
        try:
            entries = sorted(os.listdir(room_dir))
        except OSError:
            continue
        for entry in entries:
            if not entry.startswith(panel_cmd.WORKTREE_PREFIX):
                continue
            wt_path = os.path.join(room_dir, entry)
            if os.path.islink(wt_path) or not os.path.isdir(wt_path):
                skipped.append({"kind": "panel_worktree", "room": room_name, "path": wt_path, "bytes": 0, "reason": "not a directory"})
                continue
            real_wt = os.path.realpath(wt_path)
            if real_wt in active_workspaces:
                skipped.append({
                    "kind": "panel_worktree", "room": room_name, "path": wt_path, "bytes": 0,
                    "reason": "in use by active verifier",
                })
                continue
            if live_pids and r is None:
                skipped.append({
                    "kind": "panel_worktree", "room": room_name, "path": wt_path, "bytes": 0,
                    "reason": "room has live worker PID (Redis unreachable)",
                })
                continue
            size = _dir_bytes(wt_path)
            item = {"kind": "panel_worktree", "room": room_name, "path": wt_path, "bytes": size}
            if dry_run:
                removed.append(item)
                continue

            owner = _owner_repo_from_worktree(wt_path)
            removed_ok = False
            err_msg = ""
            if owner:
                real_owner = os.path.realpath(owner)
                if real_owner not in repo_cache:
                    try:
                        repo_cache[real_owner] = panel_cmd._load_repo(real_owner)
                    except panel_cmd.PanelError:
                        repo_cache[real_owner] = None
                repo = repo_cache[real_owner]
                if repo is not None and real_wt in repo.worktrees:
                    removed_ok, err_msg = panel_cmd._remove_worktree(repo.root, wt_path)
                    if removed_ok:
                        repo_cache[real_owner] = panel_cmd.Repo(repo.root, repo.worktrees - {real_wt})
            if not removed_ok and os.path.exists(wt_path):
                # Only fall back to rmtree when not listed by an existing repo (truly orphaned dir).
                if owner and repo_cache.get(os.path.realpath(owner)) is not None and real_wt in repo_cache[os.path.realpath(owner)].worktrees:
                    skipped.append({**item, "reason": f"git worktree remove failed: {err_msg or 'unknown error'}"})
                    continue
                try:
                    _safe_rmtree_inside(wt_path, state_root)
                    removed_ok = True
                except (OSError, ValueError) as exc:
                    skipped.append({**item, "reason": f"cannot remove orphan: {exc}"})
                    continue
            if removed_ok:
                _prune_redis_sha_wt(r, room_name, wt_path)
                removed.append(item)
    return removed, skipped


def _cache_mtime(path):
    stamp = os.path.join(path, build_cache.STAMP_FILE)
    for candidate in (stamp, path):
        try:
            return os.lstat(candidate).st_mtime
        except OSError:
            continue
    return 0.0


def _gc_caches(cache_dir, active_repo_ids, *, max_age_days, all_caches, dry_run, now=None):
    removed, skipped = [], []
    if not os.path.isdir(cache_dir):
        return removed, skipped
    now = time.time() if now is None else now
    cutoff = now - max_age_days * 86400.0
    real_cache_dir = os.path.realpath(cache_dir)

    for tool_name in sorted(os.listdir(cache_dir)):
        tool_dir = os.path.join(cache_dir, tool_name)
        if os.path.islink(tool_dir) or not os.path.isdir(tool_dir):
            continue
        try:
            entries = sorted(os.listdir(tool_dir))
        except OSError:
            continue
        for repo_id in entries:
            entry_path = os.path.join(tool_dir, repo_id)
            if os.path.islink(entry_path) or not os.path.isdir(entry_path):
                continue
            if repo_id in active_repo_ids:
                skipped.append({
                    "kind": "build_cache", "tool": tool_name, "repo_id": repo_id, "path": entry_path,
                    "bytes": 0, "reason": "in use by active worker",
                })
                continue
            mtime = _cache_mtime(entry_path)
            age_days = max(0.0, (now - mtime) / 86400.0)
            if not all_caches and mtime > cutoff:
                skipped.append({
                    "kind": "build_cache", "tool": tool_name, "repo_id": repo_id, "path": entry_path,
                    "bytes": 0, "reason": f"recent ({age_days:.1f}d < {max_age_days:g}d)",
                })
                continue
            size = _dir_bytes(entry_path)
            item = {
                "kind": "build_cache", "tool": tool_name, "repo_id": repo_id, "path": entry_path,
                "bytes": size, "age_days": round(age_days, 1),
            }
            if dry_run:
                removed.append(item)
                continue
            try:
                _safe_rmtree_inside(entry_path, real_cache_dir)
                removed.append(item)
            except (OSError, ValueError) as exc:
                skipped.append({**item, "reason": f"cannot remove: {exc}"})
    return removed, skipped


def _newest_mtime(room_dir):
    newest = 0.0
    try:
        newest = os.lstat(room_dir).st_mtime
        for entry in os.scandir(room_dir):
            try:
                mt = entry.stat(follow_symlinks=False).st_mtime
                if mt > newest:
                    newest = mt
            except OSError:
                continue
    except OSError:
        pass
    return newest


def _gc_logs(r, state_root, active_rooms, *, max_age_days, dry_run, force, now=None):
    removed, skipped = [], []
    if r is None and not force:
        skipped.append({
            "kind": "room_state", "path": state_root, "bytes": 0,
            "reason": "Redis unreachable (pass --force to clean room logs offline)",
        })
        return removed, skipped
    if not os.path.isdir(state_root):
        return removed, skipped

    now = time.time() if now is None else now
    cutoff = now - max_age_days * 86400.0
    for room_name in sorted(os.listdir(state_root)):
        room_dir = os.path.join(state_root, room_name)
        if os.path.islink(room_dir) or not os.path.isdir(room_dir):
            continue
        if room_name in active_rooms:
            skipped.append({"kind": "room_state", "room": room_name, "path": room_dir, "bytes": 0, "reason": "active room in Redis"})
            continue
        if _room_has_live_pid(room_dir):
            skipped.append({"kind": "room_state", "room": room_name, "path": room_dir, "bytes": 0, "reason": "has live worker PID"})
            continue
        try:
            if any(name.startswith(panel_cmd.WORKTREE_PREFIX) for name in os.listdir(room_dir)):
                skipped.append({
                    "kind": "room_state", "room": room_name, "path": room_dir, "bytes": 0,
                    "reason": "still contains panel-wt-* worktree(s)",
                })
                continue
        except OSError:
            continue
        mtime = _newest_mtime(room_dir)
        age_days = max(0.0, (now - mtime) / 86400.0)
        if mtime > cutoff:
            skipped.append({
                "kind": "room_state", "room": room_name, "path": room_dir, "bytes": 0,
                "reason": f"recent ({age_days:.1f}d < {max_age_days:g}d)",
            })
            continue
        size = _dir_bytes(room_dir)
        item = {"kind": "room_state", "room": room_name, "path": room_dir, "bytes": size, "age_days": round(age_days, 1)}
        if dry_run:
            removed.append(item)
            continue
        try:
            _safe_rmtree_inside(room_dir, state_root)
            removed.append(item)
        except (OSError, ValueError) as exc:
            skipped.append({**item, "reason": f"cannot remove: {exc}"})
    return removed, skipped


def run_gc(args):
    if (refused := spawn.refuse_if_worker("gc")) is not None:
        return refused

    cfg = swarm_config.load()
    bc_cfg = cfg.get("build_cache") or build_cache.default_config()
    max_age = float(args.max_age) if args.max_age is not None else float(bc_cfg.get("max_age_days", DEFAULT_MAX_AGE_DAYS))
    if max_age < 0:
        print("swarm gc: --max-age must be non-negative", file=sys.stderr)
        return 2

    explicit_targets = any((args.panels, args.caches, args.logs))
    do_panels = args.panels or not explicit_targets
    do_caches = args.caches or not explicit_targets
    do_logs = bool(args.logs)

    r, active_workspaces, active_rooms, active_repo_ids = _active_state(args.url)
    state_root = os.path.realpath(store.state_root())
    cache_dir = build_cache.cache_root(cfg)

    removed, skipped = [], []
    if do_panels:
        rem, sk = _gc_panels(r, state_root, active_workspaces, dry_run=args.dry_run, force=args.force)
        removed.extend(rem)
        skipped.extend(sk)
    if do_caches:
        rem, sk = _gc_caches(
            cache_dir, active_repo_ids, max_age_days=max_age, all_caches=args.all_caches, dry_run=args.dry_run,
        )
        removed.extend(rem)
        skipped.extend(sk)
    if do_logs:
        rem, sk = _gc_logs(
            r, state_root, active_rooms, max_age_days=max_age, dry_run=args.dry_run, force=args.force,
        )
        removed.extend(rem)
        skipped.extend(sk)

    total_bytes = sum(item.get("bytes", 0) for item in removed)
    result = {
        "dry_run": bool(args.dry_run),
        "redis_connected": r is not None,
        "state_root": state_root,
        "cache_dir": cache_dir,
        "max_age_days": max_age,
        "removed": removed,
        "skipped": skipped,
        "total_bytes": total_bytes,
    }
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
    else:
        verb = "would reclaim" if args.dry_run else "reclaimed"
        if not removed:
            print(f"swarm gc: nothing to clean ({verb} 0 B; {len(skipped)} skipped)")
        else:
            for item in removed:
                tag = "would remove" if args.dry_run else "removed"
                print(f"  {tag} [{item['kind']}] {_fmt_bytes(item['bytes']):>9}  {item['path']}")
            print(f"swarm gc: {verb} {_fmt_bytes(total_bytes)} across {len(removed)} item(s) ({len(skipped)} skipped)")
        if r is None and not args.force and (do_panels or do_logs):
            print("swarm gc: warning: Redis unreachable; panel worktrees/logs skipped (pass --force to clean offline)", file=sys.stderr)
    return 0
