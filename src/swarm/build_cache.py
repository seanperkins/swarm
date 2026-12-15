"""Shared build-cache wiring for swarm workers and verifiers.

Worktrees and per-commit verifier checkouts (`panel-wt-*`) otherwise each build their own 4-17 GB
`target/` directory. When `build_cache.enabled` is true in `~/.config/swarm/config.yaml`, swarm maps
all checkouts of the same repository (primary checkout, `.worktrees/*`, and `panel-wt-*`) onto one
shared per-repo cache directory under `build_cache.dir` (default `~/.cache/swarm/build`).

Safety invariants:
- Opt-in (`enabled: false` by default) and always disableable with `SWARM_NO_BUILD_CACHE=1`.
- Never overrides an environment variable already set in the caller's environment.
- Never overrides an explicit `target-dir` configured in `<workspace>/.cargo/config.toml` or `.cargo/config`.
- Never follows symlinks when creating or stamping cache paths.
- For Codex seats under `workspace-write`, returns writable cache directories so the caller can grant
  write access (`--add-dir` / `sandbox_workspace_write.writable_roots`) and skips `RUSTC_WRAPPER=sccache`
  because Seatbelt blocks local sockets to `sccache-server`.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import sys

from swarm import panel

DEFAULT_MAX_AGE_DAYS = 14
SCCACHE_MODES = ("auto", "true", "false")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
CARGO_TARGET_DIR_RE = re.compile(r"^\s*target-dir\s*=", re.MULTILINE)
SLUG_BAD_RE = re.compile(r"[^a-z0-9._-]+")
STAMP_FILE = ".last_used"

_WARNED_MISSING_SCCACHE = False


def default_cache_dir():
    """Default root directory for shared build caches, honoring SWARM_BUILD_CACHE_DIR and XDG_CACHE_HOME."""
    override = os.environ.get("SWARM_BUILD_CACHE_DIR")
    if override:
        return os.path.abspath(os.path.expanduser(override))
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = os.path.expanduser(xdg) if xdg else os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.abspath(os.path.join(base, "swarm", "build"))


def default_config():
    return {
        "enabled": False,
        "dir": None,
        "cargo": True,
        "sccache": "auto",
        "max_age_days": DEFAULT_MAX_AGE_DAYS,
        "env": {},
    }


def parse_config(raw):
    """Validate and normalize the optional `build_cache:` section of config.yaml."""
    out = default_config()
    if raw is None:
        return out
    if not isinstance(raw, dict):
        raise SystemExit(f"swarm config: build_cache must be a mapping, got {raw!r}")
    allowed = set(out.keys())
    unknown = set(raw.keys()) - allowed
    if unknown:
        raise SystemExit(f"swarm config: build_cache has unknown key(s) {sorted(unknown)!r}")
    for key in ("enabled", "cargo"):
        if key in raw:
            if not isinstance(raw[key], bool):
                raise SystemExit(f"swarm config: build_cache.{key} must be true or false, got {raw[key]!r}")
            out[key] = raw[key]
    if "dir" in raw and raw["dir"] is not None:
        if not isinstance(raw["dir"], str) or not raw["dir"].strip():
            raise SystemExit(f"swarm config: build_cache.dir must be a non-empty path string, got {raw['dir']!r}")
        out["dir"] = os.path.abspath(os.path.expanduser(raw["dir"].strip()))
    if "sccache" in raw and raw["sccache"] is not None:
        val = raw["sccache"]
        if isinstance(val, bool):
            out["sccache"] = "true" if val else "false"
        elif isinstance(val, str) and val.lower() in SCCACHE_MODES:
            out["sccache"] = val.lower()
        else:
            raise SystemExit(
                f"swarm config: build_cache.sccache must be 'auto', true, or false, got {val!r}"
            )
    if "max_age_days" in raw and raw["max_age_days"] is not None:
        val = raw["max_age_days"]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
            raise SystemExit(f"swarm config: build_cache.max_age_days must be a non-negative number, got {val!r}")
        out["max_age_days"] = float(val)
    if "env" in raw and raw["env"] is not None:
        if not isinstance(raw["env"], dict):
            raise SystemExit(f"swarm config: build_cache.env must be a mapping, got {raw['env']!r}")
        cleaned = {}
        for k, v in raw["env"].items():
            if not isinstance(k, str) or not ENV_NAME_RE.fullmatch(k):
                raise SystemExit(f"swarm config: build_cache.env key {k!r} is not a valid environment variable name")
            if not isinstance(v, str):
                raise SystemExit(f"swarm config: build_cache.env.{k} must be a string, got {v!r}")
            cleaned[k] = v
        out["env"] = cleaned
    return out


def cache_root(cfg=None):
    """Resolved root directory for shared build caches."""
    override = os.environ.get("SWARM_BUILD_CACHE_DIR")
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


def repo_identity(workspace):
    """(repo_id, repo_slug) shared across every worktree of the same git repository."""
    real_ws = os.path.realpath(workspace)
    anchor = real_ws
    name_hint = os.path.basename(real_ws)
    try:
        res = panel.hardened_git(real_ws, ["rev-parse", "--git-common-dir"], timeout=10)
        if res.returncode == 0:
            raw = res.stdout.decode("utf-8", "replace").strip()
            if raw:
                common = raw if os.path.isabs(raw) else os.path.join(real_ws, raw)
                anchor = os.path.realpath(common)
                parent = os.path.dirname(anchor) if os.path.basename(anchor) == ".git" else anchor
                name_hint = os.path.basename(parent) or name_hint
    except OSError:
        pass
    slug = _safe_slug(name_hint)
    digest = hashlib.sha1(anchor.encode("utf-8", "replace")).hexdigest()[:10]
    return f"{slug}-{digest}", slug


def _has_cargo_project(workspace):
    return os.path.isfile(os.path.join(workspace, "Cargo.toml"))


def _cargo_config_pins_target_dir(workspace):
    for rel in (".cargo/config.toml", ".cargo/config"):
        path = os.path.join(workspace, rel)
        if not os.path.isfile(path) or os.path.islink(path):
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                text = handle.read(65_536)
        except OSError:
            continue
        if CARGO_TARGET_DIR_RE.search(text):
            return True
    return False


def _touch_stamp(directory):
    try:
        os.makedirs(directory, exist_ok=True)
        stamp = os.path.join(directory, STAMP_FILE)
        with open(stamp, "ab"):
            pass
        os.utime(stamp, None)
    except OSError:
        pass


def env_for_workspace(cfg, workspace, base_env=None, *, seat_kind=None, touch=True):
    """Return `(extra_env, writable_dirs)` to inject for a worker/verifier in `workspace`.

    Never overwrites variables already present in `base_env`.
    """
    global _WARNED_MISSING_SCCACHE
    if os.environ.get("SWARM_NO_BUILD_CACHE") in ("1", "true", "TRUE", "yes"):
        return {}, []
    bc = (cfg or {}).get("build_cache")
    if not isinstance(bc, dict) or not bc.get("enabled"):
        return {}, []
    if not workspace or not os.path.isdir(workspace):
        return {}, []

    existing = base_env if base_env is not None else os.environ
    root = cache_root(cfg)
    repo_id, repo_slug = repo_identity(workspace)
    extra = {}
    writable = []

    if bc.get("cargo", True) and _has_cargo_project(workspace):
        if not existing.get("CARGO_TARGET_DIR") and not _cargo_config_pins_target_dir(workspace):
            target_dir = os.path.join(root, "cargo", repo_id)
            if touch:
                _touch_stamp(target_dir)
            extra["CARGO_TARGET_DIR"] = target_dir
            writable.append(target_dir)

        sccache_mode = bc.get("sccache", "auto")
        # Codex workspace-write Seatbelt blocks local sockets to sccache-server; skip RUSTC_WRAPPER there.
        if sccache_mode != "false" and seat_kind != "codex" and not existing.get("RUSTC_WRAPPER"):
            sccache_bin = shutil.which("sccache")
            if sccache_bin:
                extra["RUSTC_WRAPPER"] = sccache_bin
            elif sccache_mode == "true" and not _WARNED_MISSING_SCCACHE:
                _WARNED_MISSING_SCCACHE = True
                sys.stderr.write("swarm build_cache: sccache is set to true but `sccache` was not found on PATH\n")

    custom = bc.get("env") or {}
    if custom:
        subs = {"cache_dir": root, "repo_id": repo_id, "repo_slug": repo_slug}
        for key, template in custom.items():
            if existing.get(key) or key in extra:
                continue
            try:
                value = template.format(**subs)
            except (KeyError, ValueError) as exc:
                sys.stderr.write(f"swarm build_cache: skipping build_cache.env.{key}: {exc}\n")
                continue
            extra[key] = value
            if value.startswith(root + os.sep) or value == root:
                if touch:
                    _touch_stamp(value)
                if value not in writable:
                    writable.append(value)

    return extra, writable
