"""`thebees selfupdate`: pull the latest commits from git and rebuild/reinstall `thebees`."""
import importlib.metadata
import importlib.util
import json
import os
import re
import shlex
import shutil
import site
import subprocess
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = None

PACKAGE_NAME = "thebees"
GIT_TIMEOUT = 120
INSTALL_TIMEOUT = 300
LOG_LIMIT = 20
ALLOWED_VCS_SCHEMES = ("https", "http", "ssh", "git")
GIT_ENV_STRIP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY")
_NAME_LINE_RE = re.compile(r'^\s*name\s*=\s*(?:"([^"]+)"|\'([^\']+)\')\s*(?:#.*)?$')


@dataclass(frozen=True)
class InstallInfo:
    mode: str  # "local" | "vcs" | ""
    repo: str  # absolute local checkout path when mode == "local", else ""
    vcs_url: str  # remote git URL when mode == "vcs", else ""
    requested_revision: str  # optional branch/tag/rev from direct_url vcs_info
    commit_id: str  # installed commit SHA from direct_url vcs_info, if present
    editable: bool
    installer: str  # "uv" | "pip" | ""
    uv_tool: bool
    python_exe: str


class _GitError(Exception):
    pass


def _file_url_to_path(url):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "file":
        return ""
    if parsed.netloc and parsed.netloc not in ("localhost",):
        return ""
    path = urllib.request.url2pathname(parsed.path)
    return os.path.abspath(path) if path else ""


def _checkout_from_source_tree():
    """Fallback when running directly from a git checkout without `direct_url.json` (e.g. PYTHONPATH)."""
    root = Path(__file__).resolve().parents[2]
    if (root / ".git").exists() and (root / "pyproject.toml").is_file():
        return str(root)
    return ""


def _norm_pkg(name):
    return re.sub(r"[-_.]+", "-", (name or "").lower())


def _distribution():
    """Find `thebees` metadata, preferring installed `.dist-info` over a shadowed `src/*.egg-info`."""
    matches = []
    for dist in importlib.metadata.distributions():
        if _norm_pkg(dist.metadata.get("Name")) == PACKAGE_NAME:
            matches.append(dist)
    if not matches:
        try:
            return importlib.metadata.distribution(PACKAGE_NAME)
        except importlib.metadata.PackageNotFoundError:
            return None
    for dist in matches:
        if dist.read_text("direct_url.json") or dist.read_text("INSTALLER"):
            return dist
    return matches[0]


def _is_uv_tool_env(prefix=None):
    base = sys.prefix if prefix is None else prefix
    return bool(base) and os.path.isfile(os.path.join(base, "uv-receipt.toml"))


def _has_pip_module():
    return importlib.util.find_spec("pip") is not None


def _has_control_or_space(text):
    return any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in text)


def _source_inside(repo):
    try:
        src = os.path.realpath(__file__)
        root = os.path.realpath(repo)
        return os.path.commonpath([root, src]) == root
    except (OSError, ValueError):
        return False


def detect_install(repo_override=None):
    """Detect how `thebees` is installed so we know where to pull and how to rebuild it."""
    dist = _distribution()
    installer = ""
    editable = False
    had_direct_dir = False
    repo = ""
    vcs_url = ""
    requested_revision = ""
    commit_id = ""

    if dist is not None:
        raw_installer = dist.read_text("INSTALLER") or ""
        installer = raw_installer.strip().splitlines()[0].strip().lower() if raw_installer.strip() else ""
        raw_direct = dist.read_text("direct_url.json")
        if raw_direct:
            try:
                direct = json.loads(raw_direct)
            except ValueError:
                direct = {}
            if isinstance(direct, dict):
                url = direct.get("url") or ""
                dir_info = direct.get("dir_info") if isinstance(direct.get("dir_info"), dict) else None
                vcs_info = direct.get("vcs_info") if isinstance(direct.get("vcs_info"), dict) else None
                if isinstance(url, str) and url.startswith("file://") and dir_info is not None:
                    repo = _file_url_to_path(url)
                    editable = bool(dir_info.get("editable"))
                    had_direct_dir = bool(repo)
                elif isinstance(url, str) and vcs_info is not None and vcs_info.get("vcs") == "git":
                    vcs_url = url
                    rev = vcs_info.get("requested_revision")
                    if isinstance(rev, str):
                        requested_revision = rev.strip()
                    cid = vcs_info.get("commit_id")
                    if isinstance(cid, str):
                        commit_id = cid.strip()

    if repo_override is not None:
        cleaned = repo_override.strip()
        repo = os.path.abspath(os.path.expanduser(cleaned)) if cleaned else ""
        vcs_url = ""
        requested_revision = ""
        if not had_direct_dir and repo:
            editable = _source_inside(repo)
        return InstallInfo(
            mode="local" if repo else "",
            repo=repo,
            vcs_url="",
            requested_revision="",
            commit_id="",
            editable=editable,
            installer=installer,
            uv_tool=_is_uv_tool_env(),
            python_exe=sys.executable,
        )

    if not repo and not vcs_url:
        repo = _checkout_from_source_tree()
        if repo:
            editable = True

    mode = "local" if repo else ("vcs" if vcs_url else "")
    return InstallInfo(
        mode=mode,
        repo=repo,
        vcs_url=vcs_url,
        requested_revision=requested_revision,
        commit_id=commit_id,
        editable=editable,
        installer=installer,
        uv_tool=_is_uv_tool_env(),
        python_exe=sys.executable,
    )


def _vcs_target(info):
    url = info.vcs_url or ""
    parsed = urllib.parse.urlparse(url)
    if (
        parsed.scheme not in ALLOWED_VCS_SCHEMES
        or not parsed.netloc
        or url.startswith("-")
        or _has_control_or_space(url)
    ):
        raise ValueError(f"unsupported git URL: {info.vcs_url!r}")
    target = f"git+{url}"
    if info.requested_revision:
        if info.requested_revision.startswith("-") or _has_control_or_space(info.requested_revision):
            raise ValueError(f"unsafe git revision: {info.requested_revision!r}")
        target = f"{target}@{info.requested_revision}"
    return target


def rebuild_command(info, *, which=shutil.which, has_pip=None):
    """Build the argv to rebuild/reinstall `thebees` for `info`."""
    if info.mode == "local":
        if not info.repo:
            raise ValueError("empty repository path")
        target = os.path.abspath(info.repo)
    elif info.mode == "vcs":
        target = _vcs_target(info)
    else:
        raise ValueError("cannot determine install source")

    uv_bin = which("uv")
    editable_flag = ["-e"] if (info.editable and info.mode == "local") else []

    if info.uv_tool:
        if not uv_bin:
            raise ValueError("installed as a uv tool, but `uv` is not on PATH")
        return [uv_bin, "tool", "install", "--force", "--reinstall-package", PACKAGE_NAME, *editable_flag, target]

    if info.installer == "uv" and uv_bin:
        return [
            uv_bin, "pip", "install",
            "--python", info.python_exe,
            "--reinstall-package", PACKAGE_NAME,
            *editable_flag, target,
        ]

    pip_available = _has_pip_module() if has_pip is None else has_pip
    if pip_available:
        # Static pyproject.toml version (0.1.0) causes `pip install --upgrade git+...` to no-op without --force-reinstall.
        extra = ["--upgrade", "--force-reinstall"] if info.mode == "vcs" else []
        return [info.python_exe, "-m", "pip", "install", *extra, *editable_flag, target]

    if uv_bin:
        return [
            uv_bin, "pip", "install",
            "--python", info.python_exe,
            "--reinstall-package", PACKAGE_NAME,
            *editable_flag, target,
        ]

    raise ValueError("neither `uv` nor `pip` is available to rebuild thebees")


def _run_cmd(argv, *, cwd=None, timeout=GIT_TIMEOUT, env=None):
    return subprocess.run(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _git_env():
    env = {k: v for k, v in os.environ.items() if k not in GIT_ENV_STRIP}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(repo, *args):
    return _run_cmd(["git", "-C", repo, *args], timeout=GIT_TIMEOUT, env=_git_env())


def _git_checked(repo, *args, label=None):
    res = _git(repo, *args)
    if res.returncode != 0:
        what = label or f"git {args[0]}"
        detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
        raise _GitError(f"{what} failed: {detail}")
    return res.stdout


def _git_count(repo, rev_range):
    raw = _git_checked(repo, "rev-list", "--count", rev_range, label=f"git rev-list --count {rev_range}").strip()
    try:
        return int(raw)
    except ValueError as exc:
        raise _GitError(f"git rev-list --count {rev_range} returned non-integer {raw!r}") from exc


def _ls_remote_sha(vcs_url, rev):
    """Query the remote git repository for the current commit SHA of `rev` (or `HEAD`)."""
    if not shutil.which("git"):
        raise _GitError("`git` is not on PATH")
    ref = rev or "HEAD"
    if ref == "HEAD":
        patterns = ("HEAD",)
    elif ref.startswith("refs/"):
        patterns = (ref, f"{ref}^{{}}")
    else:
        patterns = (f"refs/heads/{ref}", f"refs/tags/{ref}", f"refs/tags/{ref}^{{}}")
    res = _run_cmd(["git", "ls-remote", "--", vcs_url, *patterns], timeout=GIT_TIMEOUT, env=_git_env())
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
        raise _GitError(f"git ls-remote failed: {detail}")
    lines = [line.split("\t", 1) for line in res.stdout.splitlines() if "\t" in line]
    if not lines:
        return ""
    # Prefer peeled annotated tag (`^{}`), then exact branch/tag/ref match, else first hit.
    peeled = (f"{ref}^{{}}", f"refs/tags/{ref}^{{}}")
    for sha, name in lines:
        if name in peeled:
            return sha
    for sha, name in lines:
        if name in (ref, f"refs/heads/{ref}", f"refs/tags/{ref}"):
            return sha
    return lines[0][0]


def _is_pinned_sha(rev):
    return bool(rev and re.fullmatch(r"[0-9a-fA-F]{7,40}", rev))


def _project_name(pyproject_path):
    """Read `[project].name` from `pyproject.toml`, ignoring comments and other sections."""
    raw = Path(pyproject_path).read_bytes()
    if tomllib is not None:
        try:
            data = tomllib.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return ""
        project = data.get("project") if isinstance(data, dict) else None
        name = project.get("name") if isinstance(project, dict) else None
        return name if isinstance(name, str) else ""

    in_project = False
    for line in raw.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("["):
            in_project = stripped.split("#", 1)[0].strip() == "[project]"
            continue
        if in_project:
            m = _NAME_LINE_RE.match(line)
            if m:
                return m.group(1) or m.group(2) or ""
    return ""


def _verify_thebees_repo(repo):
    if not repo or not os.path.isdir(repo):
        return f"repository path does not exist: {repo or '(empty)'}"
    if not shutil.which("git"):
        return "`git` is not on PATH"
    probe = _git(repo, "rev-parse", "--is-inside-work-tree")
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        return f"{repo} is not a git work tree"
    pyproject = os.path.join(repo, "pyproject.toml")
    if not os.path.isfile(pyproject):
        return f"{repo} has no pyproject.toml"
    try:
        name = _project_name(pyproject)
    except OSError as exc:
        return f"cannot read {pyproject}: {exc}"
    if name != PACKAGE_NAME:
        return f"{repo}/pyproject.toml is not {PACKAGE_NAME}"
    return None


def _fail(message, *, as_json=False, code=1):
    if as_json:
        print(json.dumps({"ok": False, "error": message}))
    else:
        sys.stderr.write(f"thebees selfupdate: {message}\n")
    return code


def _alias_installer_cmd(executable):
    """Build an isolated Python argv that loads the freshly installed `thebees.swarm_alias`."""
    flags = ["-E"]
    if not site.ENABLE_USER_SITE:
        flags.append("-s")
    if sys.version_info >= (3, 11):
        flags.append("-P")
    tail = [executable] if executable else []
    custom_user_site = site.ENABLE_USER_SITE and os.environ.get("PYTHONUSERBASE") and site.USER_SITE
    if custom_user_site:
        bootstrap = (
            "import os, site, sys; "
            "sys.path[:] = [p for p in sys.path if p not in ('', os.getcwd())]; "
            "before = list(sys.path); "
            "site.addsitedir(sys.argv[1]); "
            "added = [p for p in sys.path if p not in before]; "
            "sys.path[:] = added + before; "
            "from thebees.swarm_alias import main; "
            "main(sys.argv[2:])"
        )
        return [sys.executable, *flags, "-c", bootstrap, site.USER_SITE, *tail]
    if sys.version_info < (3, 11):
        bootstrap = (
            "import os, sys; "
            "sys.path[:] = [p for p in sys.path if p not in ('', os.getcwd())]; "
            "from thebees.swarm_alias import main; "
            "main(sys.argv[1:])"
        )
        return [sys.executable, *flags, "-c", bootstrap, *tail]
    return [sys.executable, *flags, "-m", "thebees.swarm_alias", *tail]


def _attach_swarm_alias(report):
    """Install the alias from a fresh, isolated interpreter so it loads the package just installed.

    `-E` ignores PYTHONPATH; `-s` is added only when user site is disabled in the parent process so
    real user-site installs stay importable while venvs/PYTHONNOUSERSITE=1 cannot load a stale user
    package; custom PYTHONUSERBASE installs re-attach only `site.USER_SITE`; `-P` (or sys.path
    scrubbing on 3.10) keeps cwd out of `sys.path`.
    """
    from thebees import swarm_alias
    report["swarm_alias"] = None
    if not swarm_alias.migrated():
        return
    executable = swarm_alias._thebees_executable()
    try:
        result = _run_cmd(
            _alias_installer_cmd(executable),
            cwd=os.path.dirname(sys.executable), timeout=INSTALL_TIMEOUT, env=_git_env(),
        )
        if result.returncode != 0:
            raise RuntimeError((result.stderr or "alias installer failed").strip())
        report["swarm_alias"] = json.loads(result.stdout)
    except Exception as exc:  # noqa: BLE001
        report["swarm_alias"] = {"status": "note", "note": f"cannot install swarm alias: {exc}"}


def _emit_swarm_alias(report, as_json):
    from thebees import swarm_alias
    if not as_json and (line := swarm_alias.report_line(report.get("swarm_alias"))):
        print(line)


def _emit_report(report, as_json):
    if as_json:
        print(json.dumps(report))
        return
    if report["mode"] == "vcs":
        print(f"source:  {report['source']}")
        if report.get("pinned_note"):
            print(f"note:    {report['pinned_note']}")
        if report.get("check"):
            before, remote = report.get("before") or "", report.get("remote") or ""
            if report.get("update_available"):
                print(f"status:  update available: remote at {remote[:7]} (installed {before[:7]})")
            elif before and remote:
                print(f"status:  up to date at {before[:7]}")
            elif remote:
                print(f"status:  remote at {remote[:7]} (installed commit unknown)")
            else:
                print(f"status:  pinned at {before[:7] or report['source']}")
            return
        print(f"rebuilt: {report['rebuild_command']}")
        return

    print(f"repo:    {report['repo']} ({report['branch']})")
    if report.get("check"):
        behind, ahead = report["behind"], report["ahead"]
        if behind == 0:
            note = f" ({ahead} ahead)" if ahead else ""
            print(f"status:  up to date at {report['before'][:7]}{note}")
        else:
            ahead_note = f", {ahead} ahead (diverged; pull --ff-only will refuse)" if ahead else ""
            print(f"status:  {behind} commit(s) behind {report['upstream']}{ahead_note} (at {report['before'][:7]})")
            for line in report["commits"]:
                print(f"  {line}")
            if behind > len(report["commits"]):
                print(f"  ... and {behind - len(report['commits'])} more")
        return

    before, after = report["before"], report["after"]
    count = report["commit_count"]
    if before == after:
        print(f"git:     already up to date at {after[:7]}")
    else:
        print(f"git:     {before[:7]} -> {after[:7]} ({count} commit(s))")
        for line in report["commits"]:
            print(f"  {line}")
        if count > len(report["commits"]):
            print(f"  ... and {count - len(report['commits'])} more")
    print(f"rebuilt: {report['rebuild_command']}")
    if before != after:
        print("note:    running workers reload automatically on their next check")


def run(args):
    as_json = bool(getattr(args, "json", False))
    check_only = bool(getattr(args, "check", False))
    repo_override = getattr(args, "repo", None)

    if os.environ.get("THEBEES_AGENT") or os.environ.get("SWARM_AGENT"):
        return _fail("workers cannot self-update the host installation", as_json=as_json, code=2)

    if repo_override is not None and not repo_override.strip():
        return _fail("--repo cannot be empty", as_json=as_json, code=2)

    info = detect_install(repo_override=repo_override)
    if not info.mode:
        return _fail(
            "could not locate a git checkout or git install URL for thebees; pass --repo PATH",
            as_json=as_json, code=1,
        )

    cmd = None
    if not check_only:
        try:
            cmd = rebuild_command(info)
        except ValueError as exc:
            return _fail(str(exc), as_json=as_json, code=1)

    if info.mode == "vcs":
        try:
            source = _vcs_target(info)
        except ValueError as exc:
            return _fail(str(exc), as_json=as_json, code=1)
        pinned_note = (
            f"install is pinned to revision {info.requested_revision!r}; reinstall without @pin to track a branch"
            if _is_pinned_sha(info.requested_revision) else ""
        )
        if check_only:
            try:
                remote_sha = info.requested_revision if _is_pinned_sha(info.requested_revision) else _ls_remote_sha(
                    info.vcs_url, info.requested_revision,
                )
            except (_GitError, OSError, subprocess.TimeoutExpired) as exc:
                return _fail(str(exc), as_json=as_json, code=1)
            if not remote_sha:
                return _fail(
                    f"remote {info.vcs_url} has no matching ref for {info.requested_revision or 'HEAD'}",
                    as_json=as_json, code=1,
                )
            update_available = bool(
                remote_sha and info.commit_id
                and not remote_sha.startswith(info.commit_id)
                and not info.commit_id.startswith(remote_sha)
            )
            report = {
                "ok": True,
                "mode": "vcs",
                "source": source,
                "before": info.commit_id,
                "remote": remote_sha,
                "update_available": update_available,
                "pinned_note": pinned_note,
                "check": True,
                "swarm_alias": None,
            }
            _emit_report(report, as_json)
            return 0
        try:
            res = _run_cmd(cmd, timeout=INSTALL_TIMEOUT, env=_git_env())
        except (OSError, subprocess.TimeoutExpired) as exc:
            return _fail(f"rebuild failed: {exc}", as_json=as_json, code=1)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            return _fail(f"rebuild failed (exit {res.returncode}): {detail}", as_json=as_json, code=1)
        report = {
            "ok": True,
            "mode": "vcs",
            "source": source,
            "pinned_note": pinned_note,
            "check": False,
            "rebuild_command": shlex.join(cmd),
        }
        _attach_swarm_alias(report)
        _emit_report(report, as_json)
        _emit_swarm_alias(report, as_json)
        return 0

    try:
        if err := _verify_thebees_repo(info.repo):
            return _fail(err, as_json=as_json, code=1)

        branch_res = _git(info.repo, "symbolic-ref", "--short", "-q", "HEAD")
        branch = branch_res.stdout.strip()
        if branch_res.returncode != 0 or not branch:
            return _fail(f"{info.repo} is in detached HEAD state; check out a branch first", as_json=as_json, code=1)

        upstream_res = _git(info.repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
        upstream = upstream_res.stdout.strip()
        if upstream_res.returncode != 0 or not upstream:
            return _fail(f"branch '{branch}' in {info.repo} has no upstream configured", as_json=as_json, code=1)

        before = _git_checked(info.repo, "rev-parse", "HEAD", label=f"git rev-parse HEAD in {info.repo}").strip()

        if check_only:
            _git_checked(info.repo, "fetch", "--quiet", label="git fetch")
            behind = _git_count(info.repo, "HEAD..@{u}")
            ahead = _git_count(info.repo, "@{u}..HEAD")
            log_out = _git_checked(info.repo, "log", "--oneline", "-n", str(LOG_LIMIT), "HEAD..@{u}", label="git log")
            commits = [line for line in log_out.splitlines() if line.strip()]
            report = {
                "ok": True,
                "mode": "local",
                "repo": info.repo,
                "branch": branch,
                "upstream": upstream,
                "before": before,
                "behind": behind,
                "ahead": ahead,
                "commits": commits,
                "check": True,
                "editable": info.editable,
                "swarm_alias": None,
            }
            _emit_report(report, as_json)
            return 0

        status_out = _git_checked(info.repo, "status", "--porcelain", "--untracked-files=no", label="git status")
        if status_out.strip():
            return _fail(
                f"{info.repo} has uncommitted changes; commit or stash them before selfupdate",
                as_json=as_json, code=1,
            )

        _git_checked(info.repo, "pull", "--ff-only", label="git pull --ff-only")

        after = _git_checked(info.repo, "rev-parse", "HEAD", label="git rev-parse HEAD").strip()
        commits = []
        commit_count = 0
        if after != before:
            commit_count = _git_count(info.repo, f"{before}..{after}")
            log_out = _git_checked(info.repo, "log", "--oneline", "-n", str(LOG_LIMIT), f"{before}..{after}", label="git log")
            commits = [line for line in log_out.splitlines() if line.strip()]
    except (_GitError, OSError, subprocess.TimeoutExpired) as exc:
        return _fail(str(exc), as_json=as_json, code=1)

    try:
        build_res = _run_cmd(cmd, cwd=info.repo, timeout=INSTALL_TIMEOUT, env=_git_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _fail(f"rebuild failed: {exc}", as_json=as_json, code=1)
    if build_res.returncode != 0:
        detail = (build_res.stderr or build_res.stdout or "").strip()
        return _fail(f"rebuild failed (exit {build_res.returncode}): {detail}", as_json=as_json, code=1)

    report = {
        "ok": True,
        "mode": "local",
        "repo": info.repo,
        "branch": branch,
        "upstream": upstream,
        "before": before,
        "after": after,
        "updated": before != after,
        "commit_count": commit_count,
        "commits": commits,
        "editable": info.editable,
        "rebuild_command": shlex.join(cmd),
    }
    _attach_swarm_alias(report)
    _emit_report(report, as_json)
    _emit_swarm_alias(report, as_json)
    return 0
