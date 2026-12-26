"""Shared build-cache wiring for thebees workers and verifiers.

Worktrees and per-commit verifier checkouts (`panel-wt-*`) otherwise each build their own 4-17 GB
`target/` directory. When `build_cache.enabled` is true in `~/.config/thebees/config.yaml`, thebees maps
checkouts of the same repository onto a shared per-repo cache directory under `build_cache.dir` (default
`~/.cache/thebees/build`), isolating `panel-wt-*` verifier checkouts under a reserved `_panel/`
namespace so untrusted PR builds never share artifacts with the primary checkout or builder worktrees.

Safety invariants:
- Opt-in (`enabled: false` by default) and always disableable with `THEBEES_NO_BUILD_CACHE=1`.
- Never overrides an environment variable already set in the caller's environment (including
  `CARGO_TARGET_DIR` and `CARGO_BUILD_TARGET_DIR`).
- Never overrides an explicit `target-dir` configured in `.cargo/config(.toml)` (workspace, ancestors,
  or `$CARGO_HOME`).
- Never follows symlinks when creating or stamping cache paths (`O_NOFOLLOW` + per-component checks),
  and stamps a `.thebees-build-cache` root marker so `thebees gc` only cleans owned cache roots.
- For Codex seats under `workspace-write`, returns writable cache directories so the caller can grant
  write access (`--add-dir` / `sandbox_workspace_write.writable_roots`) and skips `RUSTC_WRAPPER=sccache`
  because Seatbelt blocks local sockets to `sccache-server`.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import math
import os
import re
import shutil
import string
import subprocess
import sys
import time

try:
    import tomllib
except ImportError:  # pragma: no cover - Python 3.10 fallback
    tomllib = None

from thebees import panel

DEFAULT_MAX_AGE_DAYS = 14
SCCACHE_MODES = ("auto", "true", "false")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
CARGO_TARGET_DIR_RE = re.compile(
    r"""^\s*(?:build\s*\.\s*)?(?:"target-dir"|'target-dir'|target-dir)\s*=""",
    re.MULTILINE,
)
SLUG_BAD_RE = re.compile(r"[^a-z0-9._-]+")
STAMP_FILE = ".last_used"
LOCK_DIR = ".locks"
WORKTREE_LOCK_DIR = ".wt-locks"
PANEL_CACHE_SUBDIR = "_panel"
CACHE_ROOT_MARKER = ".thebees-build-cache"
PANEL_WORKTREE_PREFIX = "panel-wt-"
ALLOWED_TEMPLATE_FIELDS = frozenset({"cache_dir", "repo_id", "repo_slug"})

_WARNED_MISSING_SCCACHE = False


def default_cache_dir():
    """Default root directory for shared build caches, honoring THEBEES_BUILD_CACHE_DIR and XDG_CACHE_HOME."""
    override = os.environ.get("THEBEES_BUILD_CACHE_DIR")
    if override:
        return os.path.abspath(os.path.expanduser(override))
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = os.path.expanduser(xdg) if xdg else os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.abspath(os.path.join(base, "thebees", "build"))


def default_config():
    return {
        "enabled": False,
        "dir": None,
        "cargo": True,
        "sccache": "auto",
        "max_age_days": DEFAULT_MAX_AGE_DAYS,
        "env": {},
    }


def _validate_env_template(key, template):
    if "\x00" in template:
        raise SystemExit(f"thebees config: build_cache.env.{key} cannot contain NUL bytes")
    try:
        parsed = list(string.Formatter().parse(template))
    except ValueError as exc:
        raise SystemExit(f"thebees config: build_cache.env.{key} has invalid template syntax: {exc}") from None
    for _, field_name, format_spec, conversion in parsed:
        if field_name is None:
            continue
        if conversion or format_spec or field_name not in ALLOWED_TEMPLATE_FIELDS:
            raise SystemExit(
                f"thebees config: build_cache.env.{key} may only use "
                f"{sorted(ALLOWED_TEMPLATE_FIELDS)!r} placeholders, got {{{field_name}}}"
            )


def parse_config(raw):
    """Validate and normalize the optional `build_cache:` section of config.yaml."""
    out = default_config()
    if raw is None:
        return out
    if not isinstance(raw, dict):
        raise SystemExit(f"thebees config: build_cache must be a mapping, got {raw!r}")
    allowed = set(out.keys())
    unknown = set(raw.keys()) - allowed
    if unknown:
        raise SystemExit(f"thebees config: build_cache has unknown key(s) {sorted(unknown)!r}")
    for key in ("enabled", "cargo"):
        if key in raw:
            if not isinstance(raw[key], bool):
                raise SystemExit(f"thebees config: build_cache.{key} must be true or false, got {raw[key]!r}")
            out[key] = raw[key]
    if "dir" in raw and raw["dir"] is not None:
        if not isinstance(raw["dir"], str) or not raw["dir"].strip() or "\x00" in raw["dir"]:
            raise SystemExit(f"thebees config: build_cache.dir must be a non-empty path string, got {raw['dir']!r}")
        out["dir"] = os.path.abspath(os.path.expanduser(raw["dir"].strip()))
    if "sccache" in raw and raw["sccache"] is not None:
        val = raw["sccache"]
        if isinstance(val, bool):
            out["sccache"] = "true" if val else "false"
        elif isinstance(val, str) and val.lower() in SCCACHE_MODES:
            out["sccache"] = val.lower()
        else:
            raise SystemExit(
                f"thebees config: build_cache.sccache must be 'auto', true, or false, got {val!r}"
            )
    if "max_age_days" in raw and raw["max_age_days"] is not None:
        val = raw["max_age_days"]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val < 0:
            raise SystemExit(f"thebees config: build_cache.max_age_days must be a non-negative finite number, got {val!r}")
        out["max_age_days"] = float(val)
    if "env" in raw and raw["env"] is not None:
        if not isinstance(raw["env"], dict):
            raise SystemExit(f"thebees config: build_cache.env must be a mapping, got {raw['env']!r}")
        cleaned = {}
        for k, v in raw["env"].items():
            if not isinstance(k, str) or not ENV_NAME_RE.fullmatch(k):
                raise SystemExit(f"thebees config: build_cache.env key {k!r} is not a valid environment variable name")
            if not isinstance(v, str):
                raise SystemExit(f"thebees config: build_cache.env.{k} must be a string, got {v!r}")
            _validate_env_template(k, v)
            cleaned[k] = v
        out["env"] = cleaned
    return out


def cache_root(cfg=None):
    """Resolved root directory for shared build caches."""
    override = os.environ.get("THEBEES_BUILD_CACHE_DIR")
    if override:
        return os.path.abspath(os.path.expanduser(override))
    bc = (cfg or {}).get("build_cache") or {}
    configured = bc.get("dir")
    if configured:
        return os.path.abspath(os.path.expanduser(configured))
    return default_cache_dir()


def _safe_slug(name):
    slug = SLUG_BAD_RE.sub("-", (name or "").lower()).strip("._-")[:32]
    return slug or "repo"


def _has_ancestor_dot_git(path):
    cur = path
    while True:
        if os.path.lexists(os.path.join(cur, ".git")):
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent


def repo_identity(workspace, *, strict=False):
    """(repo_id, repo_slug) shared across every worktree of the same git repository.

    When `strict=True` (used by GC liveness scans), any Git execution failure or timeout raises
    `RuntimeError` instead of substituting a path-based fallback hash.
    """
    real_ws = os.path.realpath(workspace)
    anchor = real_ws
    name_hint = os.path.basename(real_ws)
    try:
        res = panel.hardened_git(real_ws, ["rev-parse", "--git-common-dir"], timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        if strict or _has_ancestor_dot_git(real_ws):
            raise RuntimeError(f"git rev-parse --git-common-dir failed for {real_ws}: {exc}") from exc
        res = None
    if res is not None:
        if res.returncode == 0:
            raw = res.stdout.decode("utf-8", "replace").strip()
            if raw:
                common = raw if os.path.isabs(raw) else os.path.join(real_ws, raw)
                anchor = os.path.realpath(common)
                parent = os.path.dirname(anchor) if os.path.basename(anchor) == ".git" else anchor
                name_hint = os.path.basename(parent) or name_hint
        elif _has_ancestor_dot_git(real_ws):
            raise RuntimeError(
                f"git rev-parse --git-common-dir exited {res.returncode} for git workspace {real_ws}"
            )
    slug = _safe_slug(name_hint)
    digest = hashlib.sha1(anchor.encode("utf-8", "replace")).hexdigest()[:10]
    return f"{slug}-{digest}", slug


def is_panel_worktree(workspace):
    """True when `workspace` is a `panel-wt-*` verifier checkout or nested anywhere inside one."""
    if not workspace or "\x00" in workspace:
        return False
    real = os.path.realpath(workspace)
    return any(part.startswith(PANEL_WORKTREE_PREFIX) for part in real.split(os.sep))


_CARGO_SKIP_DIRS = frozenset({".git", "target", "node_modules", ".venv", "venv", ".tox", "__pycache__"})


def _has_cargo_project(workspace):
    """True when `workspace`, an ancestor up to its git root, or any nested crate subdir has `Cargo.toml`."""
    real_ws = os.path.realpath(workspace)
    cur = real_ws
    while True:
        if os.path.isfile(os.path.join(cur, "Cargo.toml")):
            return True
        if os.path.lexists(os.path.join(cur, ".git")):
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    stack = [real_ws]
    while stack:
        folder = stack.pop()
        try:
            with os.scandir(folder) as it:
                for entry in it:
                    name = entry.name
                    if name in _CARGO_SKIP_DIRS or name.startswith("."):
                        continue
                    try:
                        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    if os.path.isfile(os.path.join(entry.path, "Cargo.toml")):
                        return True
                    stack.append(entry.path)
        except OSError:
            continue
    return False


def _toml_pins_target_dir(text):
    if tomllib is not None:
        try:
            data = tomllib.loads(text)
            build = data.get("build")
            if isinstance(build, dict) and "target-dir" in build:
                return True
            return False
        except tomllib.TOMLDecodeError:
            pass
    return bool(CARGO_TARGET_DIR_RE.search(text))


def _cargo_config_candidates(workspace):
    candidates = []
    cur = os.path.realpath(workspace)
    while True:
        candidates.append(os.path.join(cur, ".cargo", "config.toml"))
        candidates.append(os.path.join(cur, ".cargo", "config"))
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    cargo_home = os.environ.get("CARGO_HOME") or os.path.join(os.path.expanduser("~"), ".cargo")
    cargo_home = os.path.expanduser(cargo_home)
    candidates.append(os.path.join(cargo_home, "config.toml"))
    candidates.append(os.path.join(cargo_home, "config"))
    return candidates


def _cargo_config_pins_target_dir(workspace):
    seen = set()
    for path in _cargo_config_candidates(workspace):
        if path in seen:
            continue
        seen.add(path)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue
        if _toml_pins_target_dir(text):
            return True
    return False


def _resolve_strict_subpath(path, root):
    """Return a symlink-free path strictly inside `root`, or None if it escapes or hits a symlink.

    Allows symlinks in ancestor directories *above* `root` (e.g. macOS `/tmp -> /private/tmp` or
    `/var -> /private/var`), while refusing a symlinked `root` itself or any symlink inside `root`.
    """
    if not isinstance(path, str) or not path or "\x00" in path or "\x00" in root:
        return None
    norm_root = os.path.normpath(os.path.abspath(root))
    if os.path.islink(norm_root):
        return None
    real_root = os.path.realpath(norm_root)
    norm_path = os.path.normpath(os.path.abspath(path))
    if norm_path.startswith(norm_root + os.sep):
        rel = os.path.relpath(norm_path, norm_root)
    elif norm_path.startswith(real_root + os.sep):
        rel = os.path.relpath(norm_path, real_root)
    else:
        return None
    parts = [p for p in rel.split(os.sep) if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return None
    cur = real_root
    for part in parts:
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            return None
    if not os.path.realpath(cur).startswith(real_root + os.sep):
        return None
    return cur


def _touch_file_nofollow(path):
    flags = os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        os.utime(fd, None)
    finally:
        os.close(fd)


def _touch_stamp(directory, root=None):
    try:
        if root is not None:
            safe_dir = _resolve_strict_subpath(directory, root)
            if safe_dir is None:
                return False
            real_root = os.path.realpath(os.path.abspath(root))
            if os.path.islink(real_root):
                return False
            os.makedirs(real_root, exist_ok=True)
            _touch_file_nofollow(os.path.join(real_root, CACHE_ROOT_MARKER))
            rel = os.path.relpath(safe_dir, real_root)
            cur = real_root
            for part in rel.split(os.sep):
                cur = os.path.join(cur, part)
                if os.path.islink(cur):
                    return False
                try:
                    os.mkdir(cur)
                except FileExistsError:
                    if os.path.islink(cur) or not os.path.isdir(cur):
                        return False
            target = safe_dir
        else:
            if os.path.islink(directory):
                return False
            os.makedirs(directory, exist_ok=True)
            target = directory
        _touch_file_nofollow(os.path.join(target, STAMP_FILE))
        return True
    except OSError:
        return False


def _cache_rel_ancestors(entry_path, root):
    """Return ordered list of relative path prefixes from top-most child of `root` down to `entry_path`."""
    safe_dir = _resolve_strict_subpath(entry_path, root)
    if safe_dir is None:
        return None, None
    real_root = os.path.realpath(os.path.abspath(root))
    rel = os.path.relpath(safe_dir, real_root)
    parts = [p for p in rel.split(os.sep) if p and p != "."]
    if not parts:
        return None, None
    prefixes = [os.sep.join(parts[: idx + 1]) for idx in range(len(parts))]
    return real_root, prefixes


def _tree_lock_file(real_root, rel_path, *, leaf=False):
    """Single-protocol v1 lock filename under `<real_root>/.locks/`.

    Subtree locks (`sub-<hash>.lock`) guard `rel_path` and every descendant; leaf locks (`leaf-<hash>.lock`)
    guard direct use of `rel_path` so ancestor locks block child deletion without colliding with siblings.
    """
    kind = "leaf" if leaf else "sub"
    digest = hashlib.sha256(f"{kind}\x00{rel_path}".encode("utf-8", "surrogateescape")).hexdigest()[:24]
    return os.path.join(real_root, LOCK_DIR, f"{kind}-{digest}.lock")


def _required_worker_lock_files(directory, root):
    rr, prefixes = _cache_rel_ancestors(directory, root)
    if not prefixes:
        return None, []
    files = [_tree_lock_file(rr, pref, leaf=False) for pref in prefixes]
    files.append(_tree_lock_file(rr, prefixes[-1], leaf=True))
    return rr, sorted(set(files))


CACHE_LOCK_TIMEOUT_SECONDS = 2.0


def _flock_shared_bounded(fd, timeout=CACHE_LOCK_TIMEOUT_SECONDS):
    """Acquire `LOCK_SH` with non-blocking retries up to `timeout` seconds; returns True on success."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.025)
        except OSError:
            return False


def acquire_cache_locks(dirs, *, root, timeout=CACHE_LOCK_TIMEOUT_SECONDS):
    """Acquire hierarchical shared flocks (`LOCK_SH|LOCK_NB`, bounded retry) outside cleanable targets.

    Takes subtree locks on every ancestor prefix down to each cache dir (so GC cannot delete a stamped parent
    containing a live nested cache) and a leaf lock on the cache dir itself (so GC cannot delete a nested
    child under a live parent cache) without blocking sibling workers. Acquisition is all-or-nothing per
    directory: if any required lock fails or times out, every FD obtained for that directory is released.
    """
    fds = []
    if not root or "\x00" in root:
        return fds
    norm_root = os.path.normpath(os.path.abspath(root))
    if os.path.islink(norm_root):
        return fds
    real_root = os.path.realpath(norm_root)
    lock_dir = os.path.join(real_root, LOCK_DIR)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        os.makedirs(lock_dir, mode=0o700, exist_ok=True)
        if os.path.islink(lock_dir):
            return fds
    except OSError:
        return fds

    locked_paths = set()
    for directory in dirs:
        _, required = _required_worker_lock_files(directory, root)
        if not required:
            continue
        batch = []
        ok = True
        for lp in required:
            if lp in locked_paths:
                continue
            try:
                fd = os.open(lp, flags, 0o600)
            except OSError:
                ok = False
                break
            if _flock_shared_bounded(fd, timeout=timeout):
                batch.append((lp, fd))
            else:
                with contextlib.suppress(OSError):
                    os.close(fd)
                ok = False
                break
        if ok:
            for lp, fd in batch:
                locked_paths.add(lp)
                fds.append(fd)
        else:
            release_cache_locks([fd for _, fd in batch])
    return fds


def release_cache_locks(fds):
    for fd in fds or ():
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def lock_workspace_caches(cfg, workspace, *, seat_kind=None, timeout=CACHE_LOCK_TIMEOUT_SECONDS):
    """Acquire shared `LOCK_SH` flocks BEFORE stamping `.last_used` for every cache dir used by `workspace`."""
    try:
        _, writable = env_for_workspace(cfg, workspace, base_env={}, seat_kind=seat_kind, touch=False)
    except RuntimeError:
        return []
    if not writable:
        return []
    root = cache_root(cfg)
    held = []
    for d in writable:
        fds = acquire_cache_locks([d], root=root, timeout=timeout)
        if not fds:
            continue
        if _touch_stamp(d, root=root):
            held.extend(fds)
        else:
            release_cache_locks(fds)
    return held


def is_cache_leaf_locked(entry_path, *, root):
    """True if `entry_path` itself (or any proper ancestor) has an active direct `leaf` lock."""
    real_root, prefixes = _cache_rel_ancestors(entry_path, root)
    if not prefixes:
        return True
    base_flags = os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    for pref in prefixes:
        lp = _tree_lock_file(real_root, pref, leaf=True)
        try:
            fd = os.open(lp, base_flags, 0o600)
        except FileNotFoundError:
            continue
        except OSError:
            return True
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError):
                return True
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)
    return False


@contextlib.contextmanager
def try_lock_cache_tree_exclusive(entry_path, *, root, create=True):
    """Try to acquire exclusive non-blocking flocks proving neither `entry_path`, any descendant, nor any
    containing ancestor is in use by a live worker.
    """
    real_root, prefixes = _cache_rel_ancestors(entry_path, root)
    if not prefixes:
        yield False
        return
    ordered_files = sorted({
        _tree_lock_file(real_root, prefixes[-1], leaf=False),
        *(_tree_lock_file(real_root, anc, leaf=True) for anc in prefixes[:-1]),
    })

    base_flags = os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags = base_flags | (os.O_CREAT if create else 0)
    if create:
        lock_dir = os.path.join(real_root, LOCK_DIR)
        try:
            os.makedirs(lock_dir, mode=0o700, exist_ok=True)
            if os.path.islink(lock_dir):
                yield False
                return
        except OSError:
            yield False
            return

    held = []
    try:
        for lp in ordered_files:
            try:
                fd = os.open(lp, flags, 0o600)
            except FileNotFoundError:
                if not create:
                    continue
                yield False
                return
            except OSError:
                yield False
                return
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError):
                with contextlib.suppress(OSError):
                    os.close(fd)
                yield False
                return
            held.append(fd)
        yield True
    finally:
        release_cache_locks(held)


def _panel_wt_root_for(workspace, state_root):
    """If `workspace` is inside a `panel-wt-*` directory under `state_root`, return that `panel-wt-*` realpath."""
    if not workspace or "\x00" in workspace or not state_root or "\x00" in state_root:
        return None
    real_root = os.path.realpath(state_root)
    real_ws = os.path.realpath(workspace)
    if not real_ws.startswith(real_root + os.sep):
        return None
    rel = os.path.relpath(real_ws, real_root)
    parts = rel.split(os.sep)
    for idx, part in enumerate(parts):
        if part.startswith(PANEL_WORKTREE_PREFIX):
            return os.path.join(real_root, *parts[: idx + 1])
    return None


def _worktree_lock_path(state_root, real_wt):
    real_root = os.path.realpath(state_root)
    digest = hashlib.sha256(os.path.realpath(real_wt).encode("utf-8", "surrogateescape")).hexdigest()[:24]
    return os.path.join(real_root, WORKTREE_LOCK_DIR, f"{digest}.lock")


def lock_panel_worktree(workspace, state_root, *, timeout=CACHE_LOCK_TIMEOUT_SECONDS):
    """Acquire a bounded shared `LOCK_SH|LOCK_NB` flock pinning `workspace`'s `panel-wt-*` checkout locally."""
    wt_root = _panel_wt_root_for(workspace, state_root)
    if wt_root is None:
        return None
    lock_path = _worktree_lock_path(state_root, wt_root)
    lock_dir = os.path.dirname(lock_path)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        os.makedirs(lock_dir, mode=0o700, exist_ok=True)
        if os.path.islink(lock_dir):
            return None
        fd = os.open(lock_path, flags, 0o600)
    except OSError:
        return None
    if _flock_shared_bounded(fd, timeout=timeout):
        return fd
    with contextlib.suppress(OSError):
        os.close(fd)
    return None


@contextlib.contextmanager
def try_lock_worktree_exclusive(state_root, real_wt, *, create=True):
    """Try to acquire an exclusive `LOCK_EX|LOCK_NB` flock on `real_wt`'s local worktree pin."""
    lock_path = _worktree_lock_path(state_root, real_wt)
    base_flags = os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags = base_flags | (os.O_CREAT if create else 0)
    if create:
        lock_dir = os.path.dirname(lock_path)
        try:
            os.makedirs(lock_dir, mode=0o700, exist_ok=True)
            if os.path.islink(lock_dir):
                yield False
                return
        except OSError:
            yield False
            return
    try:
        fd = os.open(lock_path, flags, 0o600)
    except FileNotFoundError:
        if not create:
            yield True
            return
        yield False
        return
    except OSError:
        yield False
        return
    locked = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        if locked:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def env_for_workspace(cfg, workspace, base_env=None, *, seat_kind=None, touch=True, respect_disable_env=True, strict_git=False):
    """Return `(extra_env, writable_dirs)` to inject for a worker/verifier in `workspace`.

    Never overwrites variables already present in `base_env`.
    """
    global _WARNED_MISSING_SCCACHE
    existing = base_env if base_env is not None else os.environ
    disable_flag = existing.get("THEBEES_NO_BUILD_CACHE")
    if respect_disable_env and disable_flag in ("1", "true", "TRUE", "yes"):
        return {}, []
    if respect_disable_env and os.environ.get("THEBEES_NO_BUILD_CACHE") in ("1", "true", "TRUE", "yes"):
        return {}, []
    bc = (cfg or {}).get("build_cache")
    if not isinstance(bc, dict) or not bc.get("enabled"):
        return {}, []
    if not workspace or "\x00" in workspace or not os.path.isdir(workspace):
        return {}, []
    root = cache_root(cfg)
    try:
        repo_id, repo_slug = repo_identity(workspace, strict=strict_git)
    except RuntimeError:
        if strict_git:
            raise
        return {}, []
    is_panel = is_panel_worktree(workspace)
    scope_root = os.path.join(root, PANEL_CACHE_SUBDIR) if is_panel else root
    extra = {}
    writable = []

    if bc.get("cargo", True) and _has_cargo_project(workspace):
        if (
            not existing.get("CARGO_TARGET_DIR")
            and not existing.get("CARGO_BUILD_TARGET_DIR")
            and not _cargo_config_pins_target_dir(workspace)
        ):
            raw_target = os.path.join(scope_root, "cargo", repo_id)
            safe_target = _resolve_strict_subpath(raw_target, root)
            if safe_target is not None:
                if not touch or _touch_stamp(safe_target, root=root):
                    extra["CARGO_TARGET_DIR"] = safe_target
                    writable.append(safe_target)

        sccache_mode = bc.get("sccache", "auto")
        # Codex workspace-write Seatbelt blocks local sockets to sccache-server; skip RUSTC_WRAPPER there.
        if sccache_mode != "false" and seat_kind != "codex" and not existing.get("RUSTC_WRAPPER"):
            sccache_bin = shutil.which("sccache")
            if sccache_bin:
                extra["RUSTC_WRAPPER"] = sccache_bin
            elif sccache_mode == "true" and not _WARNED_MISSING_SCCACHE:
                _WARNED_MISSING_SCCACHE = True
                sys.stderr.write("thebees build_cache: sccache is set to true but `sccache` was not found on PATH\n")

    custom = bc.get("env") or {}
    if custom:
        template_vars = {"cache_dir": scope_root, "repo_id": repo_id, "repo_slug": repo_slug}
        real_root = os.path.realpath(os.path.abspath(root))
        panel_prefix = real_root + os.sep + PANEL_CACHE_SUBDIR
        for key, template in custom.items():
            if existing.get(key) or key in extra:
                continue
            try:
                value = template.format(**template_vars)
            except (KeyError, ValueError, IndexError, AttributeError, TypeError) as exc:
                sys.stderr.write(f"thebees build_cache: skipping build_cache.env.{key}: {exc}\n")
                continue
            resolved_under_root = _resolve_strict_subpath(value, root)
            if resolved_under_root is not None:
                in_panel_ns = resolved_under_root == panel_prefix or resolved_under_root.startswith(panel_prefix + os.sep)
                if is_panel and not in_panel_ns:
                    sys.stderr.write(
                        f"thebees build_cache: skipping build_cache.env.{key}: panel verifier path must stay inside {PANEL_CACHE_SUBDIR}\n"
                    )
                    continue
                if not is_panel and in_panel_ns:
                    sys.stderr.write(
                        f"thebees build_cache: skipping build_cache.env.{key}: reserved {PANEL_CACHE_SUBDIR} namespace\n"
                    )
                    continue
                if not touch or _touch_stamp(resolved_under_root, root=root):
                    extra[key] = resolved_under_root
                    if resolved_under_root not in writable:
                        writable.append(resolved_under_root)
            elif (
                "{cache_dir}" in template
                or (
                    is_panel
                    and (
                        os.path.isabs(value)
                        or os.sep in value
                        or (os.altsep and os.altsep in value)
                        or value in (".", "..")
                    )
                )
                or os.path.normpath(os.path.abspath(value)).startswith(
                    os.path.normpath(os.path.abspath(root)) + os.sep
                )
            ):
                sys.stderr.write(
                    f"thebees build_cache: skipping build_cache.env.{key}: path escapes cache_dir or traverses a symlink\n"
                )
            else:
                extra[key] = value

    return extra, writable
