"""Zero-LLM diff-scoped mutation testing (`thebees mutate`) in pristine scratch copies."""

from __future__ import annotations

import ast
import collections
import contextlib
import dataclasses
import errno
import functools
import hashlib
import io
import itertools
import json
import math
import os
import posixpath
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import tokenize
import warnings
from fnmatch import fnmatchcase
from pathlib import PurePosixPath

from thebees import panel, spawn

OPERATOR_RE = re.compile(r"^[A-Za-z0-9_<>=!&|+*/%~^-]{1,32}$")

PYTHON_SWAPS = {
    ">=": ">", ">": ">=", "<=": "<", "<": "<=", "==": "!=", "!=": "==",
    "and": "or", "or": "and", "True": "False", "False": "True",
}
MASKED_SWAPS = {
    "===": "!==", "!==": "===", ">=": ">", "<=": "<", "==": "!=", "!=": "==",
    "&&": "||", "||": "&&", "true": "false", "false": "true",
}
GUARD_VALUES = ("False", "True")
ALLOWED_OPERATORS = frozenset(
    [f"{old}_to_{new}" for old, new in {**PYTHON_SWAPS, **MASKED_SWAPS}.items()]
    + [f"if_to_{value}" for value in GUARD_VALUES]
)

RANK_COMPARISON, RANK_GUARD, RANK_LOGICAL, RANK_BOOLEAN = range(4)
TOKEN_RANKS = {
    "and": RANK_LOGICAL, "or": RANK_LOGICAL, "&&": RANK_LOGICAL, "||": RANK_LOGICAL,
    "True": RANK_BOOLEAN, "False": RANK_BOOLEAN, "true": RANK_BOOLEAN, "false": RANK_BOOLEAN,
}

MASKED_EXTS = frozenset(
    {".js", ".ts", ".tsx", ".jsx", ".php", ".go", ".rs", ".c", ".cpp", ".java", ".swift"}
)
SCRIPT_EXTS = frozenset({".js", ".ts", ".tsx", ".jsx"})
TEST_GLOBS = ("test_*.py", "*_test.*", "*.spec.*", "*.test.*")

MAX_FILES = 5000
MAX_BYTES = 100 * 1024 * 1024
MAX_TARGET_BYTES = 1024 * 1024
GIT_TIMEOUT = 60
DRAIN_SECONDS = 5
OUTPUT_TAIL_BYTES = 4096
OUTPUT_TAIL_LINES = 15

GIT_EXTRA_OPTIONS = ("--no-optional-locks", "--literal-pathspecs")
DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--text", "-M")
LINK_MODES = frozenset({b"120000", b"160000"})
HUNK_RE = re.compile(rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)

ENV_ALLOWLIST = (
    "PATH", "HOME", "LANG", "LC_ALL", "VIRTUAL_ENV", "UV_CACHE_DIR", "PIP_CACHE_DIR",
    "CARGO_HOME", "RUSTUP_HOME", "GOPATH", "GOMODCACHE", "NODE_PATH",
)
SKIPPED_ERRNOS = frozenset({errno.ENOENT, errno.ELOOP, errno.ENOTDIR, errno.EMLINK})
NOFOLLOW_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

PYTHON_CANARY = 'raise RuntimeError("thebees-mutate-canary")'
SYNTAX_CANARY = ")]}thebees-mutate-canary"

PASSED, FAILED, TIMED_OUT = "passed", "failed", "timed out"
KILLED, SURVIVED, TIMEOUT, UNVERIFIED = "KILLED", "SURVIVED", "TIMEOUT", "UNVERIFIED"
MUTANT_STATUS = {PASSED: SURVIVED, FAILED: KILLED, TIMED_OUT: TIMEOUT}
EXIT_CODES = {"all_killed": 0, "no_candidates": 0, "survived": 1, "unverified": 2}

SANDBOX_NOTICE = (
    "running the test command unsandboxed in a scratch copy: the copy protects workspace bytes, "
    "but the env allowlist is advisory and is not a kernel sandbox for the test command"
)


class MutateError(Exception):
    """A usage or environment failure that ends the run with exit 2."""


@dataclasses.dataclass
class Candidate:
    path: str
    line: int
    col: int
    end: int
    replacement: str
    operator: str
    rank: int


def _ext(path: str) -> str:
    return PurePosixPath(path).suffix.lower()


def is_target_path(rel: str) -> bool:
    """True for source in a language the mutator can tokenize; tests, docs, and data are excluded."""
    path = PurePosixPath(rel)
    if "tests" in path.parts[:-1] or any(fnmatchcase(path.name, glob) for glob in TEST_GLOBS):
        return False
    return _ext(rel) == ".py" or _ext(rel) in MASKED_EXTS


def _rank(token: str, in_return: bool) -> int:
    rank = TOKEN_RANKS.get(token, RANK_COMPARISON)
    return min(rank, RANK_GUARD) if in_return else rank


def _parse(text: str) -> ast.Module:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return ast.parse(text)


PARSE_ERRORS = (SyntaxError, ValueError, RecursionError, tokenize.TokenError)
LAYOUT_TOKENS = frozenset({tokenize.NL, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT})


def _code_tokens(tokens):
    """Yield (index, token, statement head, starts statement) for OP/NAME tokens outside f-strings."""
    head = None
    fstrings = 0
    for index, tok in enumerate(tokens):
        if tok.type in LAYOUT_TOKENS:
            continue
        if tok.type == tokenize.NEWLINE:
            head = None
            continue
        starts_statement = head is None
        head = head or tok.string
        kind = tokenize.tok_name[tok.type]
        fstrings += kind.endswith("STRING_START") - kind.endswith("STRING_END")
        if not fstrings and tok.type in (tokenize.OP, tokenize.NAME):
            yield index, tok, head, starts_statement


OPENERS = frozenset({tokenize.LPAR, tokenize.LSQB, tokenize.LBRACE})
CLOSERS = frozenset({tokenize.RPAR, tokenize.RSQB, tokenize.RBRACE})


def _guard_colon(tokens, index):
    """The colon ending the `if` at tokens[index], skipping bracketed and lambda colons."""
    depth = lambdas = 0
    for tok in itertools.islice(tokens, index + 1, None):
        kind = tok.exact_type
        if kind in OPENERS:
            depth += 1
        elif kind in CLOSERS:
            depth -= 1
        elif depth:
            continue
        elif kind == tokenize.NAME and tok.string == "lambda":
            lambdas += 1
        elif kind == tokenize.COLON:
            if not lambdas:
                return tok
            lambdas -= 1
    return None


def _guard_candidates(path, lines, tokens, index):
    keyword = tokens[index]
    colon = _guard_colon(tokens, index)
    row = keyword.start[0]
    if colon is None or colon.start[0] != row:
        return
    condition = lines[row - 1][keyword.end[1]:colon.start[1]].strip()
    for value in GUARD_VALUES:
        if condition != value:
            yield Candidate(
                path, row, keyword.end[1], colon.start[1], f" {value}", f"if_to_{value}", RANK_GUARD
            )


def _python_candidates(path, text):
    if "\r" in text.replace("\r\n", ""):
        return
    try:
        _parse(text)
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except PARSE_ERRORS:
        return
    lines = text.split("\n")
    for index, tok, head, starts_statement in _code_tokens(tokens):
        row, col = tok.start
        if starts_statement and tok.string in ("if", "elif"):
            yield from _guard_candidates(path, lines, tokens, index)
        swap = PYTHON_SWAPS.get(tok.string)
        if swap and lines[row - 1][col:tok.end[1]] == tok.string:
            operator = f"{tok.string}_to_{swap}"
            yield Candidate(path, row, col, tok.end[1], swap, operator, _rank(tok.string, head == "return"))


def _quoted(quote: str, multiline: bool) -> str:
    if multiline:
        return rf"{quote}(?:\\.|[^{quote}\\])*(?:{quote}|\Z)"
    return rf"{quote}(?:\\.|[^{quote}\\\n])*(?:{quote}|$)"


@functools.lru_cache(maxsize=None)
def _mask_re(ext: str) -> re.Pattern[str]:
    """One alternation per language whose matches are comments and string literals."""
    php = ext == ".php"
    parts = [r"/\*.*?(?:\*/|\Z)", r"//[^\n]*"]
    if php:
        parts += [
            r"#[^\n]*",
            r"\A.*?(?:<\?(?:php|=)|\Z)",
            r"\?>.*?(?:<\?(?:php|=)|\Z)",
            r"<<<[ \t]*(?P<quote>['\"]?)(?P<tag>[A-Za-z_]\w*)(?P=quote)\n(?:.*?\n[ \t]*(?P=tag)\b|.*\Z)",
        ]
    if ext == ".rs":
        parts.append(r'(?<!\w)b?r(?P<hashes>#*)"(?:.*?"(?P=hashes)|.*\Z)')
    if ext in (".java", ".swift"):
        parts.append(r'"""(?:\\.|[^\\])*?(?:"""|\Z)')
    parts.append(_quoted('"', php or ext == ".rs"))
    if php or ext in SCRIPT_EXTS:
        parts.append(_quoted("'", php))
    else:
        parts.append(r"'(?:\\.[^'\n]{0,8}|[^\\'\n])'")
    parts.append(r"`[^`]*(?:`|\Z)" if ext == ".go" else _quoted("`", True))
    return re.compile("|".join(parts), re.DOTALL | re.MULTILINE)


NON_NEWLINE_RE = re.compile(r"[^\n]")
MASKED_TOKEN_RE = re.compile(
    r"===|!==|<=>|<<=|>>=|&&=|\|\|=|=>|->|<=|>=|==|!=|&&|\|\||"
    r"(?<![\w$.])(?:true|false)(?![\w$])"
)
RETURN_RE = re.compile(r"\s*return\b")


def _masked_candidates(path, text, ext):
    masked = _mask_re(ext).sub(lambda match: NON_NEWLINE_RE.sub(" ", match.group()), text)
    for row, line in enumerate(masked.split("\n"), 1):
        in_return = bool(RETURN_RE.match(line))
        for match in MASKED_TOKEN_RE.finditer(line):
            token = match.group()
            swap = MASKED_SWAPS.get(token)
            if swap:
                operator = f"{token}_to_{swap}"
                yield Candidate(path, row, match.start(), match.end(), swap, operator, _rank(token, in_return))


def extract_candidates(path: str, text: str, added: set[int] | None = None) -> list[Candidate]:
    """Single-token mutations of `text` in source order; `added` limits them to those 1-based lines."""
    ext = _ext(path)
    if ext == ".py":
        found = _python_candidates(path, text)
    elif ext in MASKED_EXTS:
        found = _masked_candidates(path, text, ext)
    else:
        return []
    return sorted(
        (c for c in found if added is None or c.line in added),
        key=lambda c: (c.line, c.col, c.operator),
    )


def mutated_source(text: str, candidate: Candidate) -> str:
    lines = text.split("\n")
    line = lines[candidate.line - 1]
    lines[candidate.line - 1] = line[:candidate.col] + candidate.replacement + line[candidate.end:]
    return "\n".join(lines)


def _still_parses(candidate: Candidate, text: str) -> bool:
    if _ext(candidate.path) != ".py":
        return True
    try:
        _parse(mutated_source(text, candidate))
    except PARSE_ERRORS:
        return False
    return True


def _select(candidates, texts, limit):
    """Comparisons, then guards, then boolean flips; one per line before a second; first `limit` valid."""
    seen_on_line = collections.Counter()
    ranked = []
    for cand in sorted(candidates, key=lambda c: (c.rank, c.path, c.line, c.col, c.operator)):
        ranked.append((cand.rank, seen_on_line[cand.path, cand.line], cand.path, cand.line, cand.col, cand))
        seen_on_line[cand.path, cand.line] += 1
    chosen = []
    for *_, cand in sorted(ranked, key=lambda item: item[:-1]):
        if len(chosen) == limit:
            break
        if _still_parses(cand, texts[cand.path]):
            chosen.append(cand)
    return sorted(chosen, key=lambda c: (c.path, c.line, c.col, c.operator))


def _canary_source(text: str, first: Candidate) -> str:
    """`text` broken at its first statement so any test loading it from the scratch copy must fail."""
    if _ext(first.path) != ".py":
        return mutated_source(text, dataclasses.replace(first, replacement=SYNTAX_CANARY))
    tree = _parse(text)
    index = 0 if ast.get_docstring(tree) is None else 1
    while isinstance(tree.body[index], ast.ImportFrom) and tree.body[index].module == "__future__":
        index += 1
    node = tree.body[index]
    lines = text.split("\n")
    lines.insert(min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))]) - 1, PYTHON_CANARY)
    return "\n".join(lines)


def _printable(text: str) -> str:
    return "".join(ch if ch.isprintable() else "?" for ch in text)


def _git(workspace: str, *args: str, stdin: bytes | None = None) -> bytes:
    try:
        res = panel.hardened_git(
            workspace, list(args), timeout=GIT_TIMEOUT, stdin=stdin, git_options=GIT_EXTRA_OPTIONS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MutateError(f"git {args[0]} could not run: {exc}") from exc
    if res.returncode != 0:
        detail = res.stderr.decode("utf-8", "replace").strip().splitlines()[-1:]
        raise MutateError(_printable(f"git {args[0]} failed: {''.join(detail) or res.returncode}"))
    return res.stdout


def _git_line(workspace: str, *args: str) -> str:
    return _git(workspace, *args).decode("utf-8", "replace").strip()


def _status(workspace: str) -> bytes:
    return _git(workspace, "status", "--porcelain", "--untracked-files=normal")


def _merge_base(workspace: str, base: str | None) -> str:
    for ref in [base] if base else ["main", "master"]:
        with contextlib.suppress(MutateError):
            return _git_line(workspace, "merge-base", "HEAD", ref)
    raise MutateError(f"no merge base between HEAD and {_printable(base or 'main or master')}")


def _nul_paths(listing: bytes) -> list[str]:
    return [os.fsdecode(raw) for raw in listing.split(b"\0") if raw]


def _hunk_lines(patch: bytes) -> set[int]:
    return {
        line
        for start, count in HUNK_RE.findall(patch)
        for line in range(int(start), int(start) + int(count or 1))
    }


def _raw_changed_entries(workspace, revs, wanted):
    """Yield `(old_path, new_path)` for each non-deleted, non-link wanted path in `git diff --raw`."""
    fields = _git(workspace, *DIFF, "--raw", "-z", "--no-abbrev", *revs, "--").split(b"\0")
    index = 0
    while fields[index].startswith(b":"):
        old_mode, new_mode, _, _, status = fields[index][1:].split(b" ")
        path_count = 2 if status[:1] in (b"R", b"C") else 1
        paths = [os.fsdecode(raw) for raw in fields[index + 1:index + 1 + path_count]]
        index += 1 + path_count
        if status[:1] == b"D" or {old_mode, new_mode} & LINK_MODES or not wanted(paths[-1]):
            continue
        yield paths[0], paths[-1]


def _changed_lines(workspace, revs, wanted, *, base_paths=None):
    """Map each wanted changed path to its added line numbers, from `git diff --raw` plus -U0 hunks."""
    targets = {}
    for old_path, new_path in _raw_changed_entries(workspace, revs, wanted):
        if base_paths is not None:
            base_paths[new_path] = old_path
        paths = [old_path, new_path] if old_path != new_path else [new_path]
        targets[new_path] = _hunk_lines(_git(workspace, *DIFF, "-U0", *revs, "--", *paths))
    return targets


def _git_blob(workspace: str, rev: str, rel: str) -> bytes | None:
    res = panel.hardened_git(
        workspace, ["cat-file", "blob", f"{rev}:{rel}"], timeout=GIT_TIMEOUT, git_options=GIT_EXTRA_OPTIONS
    )
    return res.stdout if res.returncode == 0 else None


def _diff_staged_lines(scratch_root: str, base_bytes: bytes, staged_file: str) -> set[int]:
    """1-based added/changed line numbers in `staged_file` vs raw `base_bytes`, via bounded git --no-index."""
    base_file = os.path.join(scratch_root, "base-blob")
    try:
        with open(base_file, "wb") as handle:
            handle.write(base_bytes)
        res = panel.hardened_git(
            scratch_root,
            [
                "diff", "--no-index", "--no-ext-diff", "--no-textconv", "--no-color", "--text",
                "--diff-algorithm=histogram", "-U0", "--", base_file, staged_file,
            ],
            timeout=GIT_TIMEOUT,
            git_options=GIT_EXTRA_OPTIONS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MutateError(f"git diff --no-index could not run: {exc}") from exc
    finally:
        with contextlib.suppress(OSError):
            os.unlink(base_file)
    if res.returncode not in (0, 1):
        detail = _printable(res.stderr.decode("utf-8", "replace").strip())
        raise MutateError(f"git diff --no-index failed: {detail or res.returncode}")
    return _hunk_lines(res.stdout)


def _open_under(root_fd: int, rel: str, flags: int) -> int:
    """Open `rel` beneath `root_fd` without following a symlink in any segment."""
    parts = rel.split("/")
    if not all(parts) or any(part in (".", "..") for part in parts):
        raise MutateError("git listed a path that escapes the workspace")
    dir_fd = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, NOFOLLOW_DIR, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
        return os.open(parts[-1], flags | os.O_NOFOLLOW, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)


def _stage_file(root_fd: int, rel: str, dest: str, budget: int) -> int | None:
    """Copy one regular file into the stage; None when it vanished or is a symlink, gitlink, or device."""
    try:
        fd = _open_under(root_fd, rel, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno in SKIPPED_ERRNOS:
            return None
        raise MutateError(f"cannot read a listed workspace file: {exc.strerror}") from exc
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        os.close(fd)
        return None
    copied = 0
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with os.fdopen(fd, "rb") as source, open(dest, "xb") as target:
        os.fchmod(target.fileno(), stat.S_IMODE(info.st_mode) | 0o600)
        while chunk := source.read(1 << 20):
            copied += len(chunk)
            if copied > budget:
                raise MutateError(f"workspace exceeds {MAX_BYTES} bytes")
            target.write(chunk)
    return copied


def _stage_tree(workspace: str, stage: str) -> set[str]:
    """Copy every tracked and untracked-unignored regular file into `stage`; return the staged paths."""
    listing = _git(workspace, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    rels = sorted(set(_nul_paths(listing)))
    if len(rels) > MAX_FILES:
        raise MutateError(f"workspace lists more than {MAX_FILES} files")
    os.mkdir(stage, 0o700)
    staged = set()
    budget = MAX_BYTES
    root_fd = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for rel in rels:
            copied = _stage_file(root_fd, rel, os.path.join(stage, rel), budget)
            if copied is not None:
                staged.add(rel)
                budget -= copied
    finally:
        os.close(root_fd)
    return staged


def _blob_sha(path: str) -> str:
    digest = hashlib.sha1(b"blob %d\0" % os.path.getsize(path), usedforsecurity=False)
    with open(path, "rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def _staged_blob_matches(workspace: str, stage: str, rel: str, sha: str) -> bool:
    path = os.path.join(stage, rel)
    if _blob_sha(path) == sha:
        return True
    with open(path, "rb") as handle:
        cleaned = _git(workspace, "hash-object", f"--path={rel}", "--stdin", stdin=handle.read())
    return cleaned.decode().strip() == sha


def _matches_head(workspace: str, head: str, stage: str, staged: set[str]) -> bool:
    """True when the stage holds exactly HEAD's regular blobs, so a mid-staging edit cannot hide."""
    expected = {}
    for entry in filter(None, _git(workspace, "ls-tree", "-r", "-z", head).split(b"\0")):
        meta, _, raw_path = entry.partition(b"\t")
        mode, _, sha = meta.split(b" ")
        if mode not in LINK_MODES:
            expected[os.fsdecode(raw_path)] = sha.decode()
    if set(expected) != staged:
        return False
    return all(_staged_blob_matches(workspace, stage, rel, sha) for rel, sha in expected.items())


def _staged_text(stage: str, rel: str) -> str | None:
    path = os.path.join(stage, rel)
    if os.path.getsize(path) > MAX_TARGET_BYTES:
        return None
    with open(path, "rb") as handle:
        data = handle.read()
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _kill_group(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)


def _drain(pipe, tail: bytearray) -> None:
    with pipe:
        while chunk := pipe.read1(65536):
            tail += chunk
            del tail[:-OUTPUT_TAIL_BYTES]


class _Scratch:
    """A 0700 scratch root and the one live test process; SIGTERM and SIGINT kill it, then remove the root."""

    def __init__(self):
        self.root = tempfile.mkdtemp(prefix="thebees-mutate-")
        self.nonce = secrets.token_hex(4)
        self.runs = itertools.count(1)
        self._child = None
        self._spawning = False
        self._pending = None
        self._previous = {}

    def __enter__(self):
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGTERM, signal.SIGINT):
                self._previous[signum] = signal.signal(signum, self._on_signal)
        return self

    def __exit__(self, *exc_info):
        try:
            self.close()
        finally:
            for signum, previous in self._previous.items():
                signal.signal(signum, previous or signal.SIG_DFL)

    def close(self):
        self.kill_child()
        shutil.rmtree(self.root, ignore_errors=True)

    def _on_signal(self, signum, frame):
        if self._spawning:
            self._pending = signum
            return
        self.close()
        raise SystemExit(128 + signum)

    def spawn(self, argv, cwd, env):
        """Start argv in its own process group; a signal landing mid-spawn waits until the pid is known."""
        self._spawning = True
        try:
            proc = subprocess.Popen(
                argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
            )
            tails = [bytearray(), bytearray()]
            readers = [
                threading.Thread(target=_drain, args=pair, daemon=True)
                for pair in zip((proc.stdout, proc.stderr), tails)
            ]
            for reader in readers:
                reader.start()
            self._child = (proc, readers, tails)
        except OSError as exc:
            raise MutateError(f"cannot run the test command: {exc.strerror}") from exc
        finally:
            self._spawning = False
            if self._pending is not None:
                self._on_signal(self._pending, None)
        return proc

    def kill_child(self) -> bytes:
        """SIGKILL the test's process group, then drain its pipes; return the output tail."""
        child, self._child = self._child, None
        if child is None:
            return b""
        proc, readers, tails = child
        _kill_group(proc.pid)
        proc.kill()
        proc.wait()
        for reader in readers:
            reader.join(DRAIN_SECONDS)
        return b"".join(tails)


def _child_env(run_dir: str, run_tmp: str, nonce: str) -> dict[str, str]:
    env = {name: os.environ[name] for name in ENV_ALLOWLIST if name in os.environ}
    source_dir = os.path.join(run_dir, "src")
    search = [source_dir] if os.path.isdir(source_dir) else []
    search += [run_dir, *filter(None, [os.environ.get("PYTHONPATH")])]
    env.update(
        PYTHONPATH=os.pathsep.join(search),
        TMPDIR=run_tmp,
        THEBEES_AGENT=f"mutate-{nonce}",
        SWARM_AGENT=f"mutate-{nonce}",
    )
    return env


def _run_test(scratch, argv, run_dir, env, timeout):
    """Run argv to completion or timeout; return (outcome, output tail). Its group never outlives it."""
    proc = scratch.spawn(argv, run_dir, env)
    try:
        outcome = PASSED if proc.wait(timeout=timeout) == 0 else FAILED
    except subprocess.TimeoutExpired:
        outcome = TIMED_OUT
    finally:
        tail = scratch.kill_child()
    return outcome, tail


def _overwrite(run_dir: str, rel: str, text: str) -> None:
    root_fd = os.open(run_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fd = _open_under(root_fd, rel, os.O_WRONLY | os.O_TRUNC)
    finally:
        os.close(root_fd)
    with os.fdopen(fd, "wb") as handle:
        handle.write(text.encode("utf-8"))


def _run_once(scratch, stage, argv, timeout, change=None):
    """Run argv in a fresh copy of the stage, with `change` (path, text) applied; delete the copy."""
    number = next(scratch.runs)
    run_dir = os.path.join(scratch.root, f"run-{number}")
    run_tmp = os.path.join(scratch.root, f"tmp-{number}")
    try:
        shutil.copytree(stage, run_dir)
        os.mkdir(run_tmp, 0o700)
        if change:
            _overwrite(run_dir, *change)
        return _run_test(scratch, argv, run_dir, _child_env(run_dir, run_tmp, scratch.nonce), timeout)
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)
        shutil.rmtree(run_tmp, ignore_errors=True)


def _note(quiet: bool, text: str) -> None:
    if not quiet:
        print(f"thebees mutate: {_printable(text)}", file=sys.stderr)


def _note_output(quiet: bool, output: bytes) -> None:
    if quiet:
        return
    for line in output.decode("utf-8", "replace").splitlines()[-OUTPUT_TAIL_LINES:]:
        print(f"  | {_printable(line)[:200]}", file=sys.stderr)


def _report(base, head, dirty, baseline_ok, canaries, results):
    counts = collections.Counter(status for _, status in results)
    canary_killed = baseline_ok and all(canaries.values())
    if not results:
        status = "no_candidates"
    elif not canary_killed:
        status = "unverified"
    elif counts[SURVIVED] or counts[TIMEOUT]:
        status = "survived"
    else:
        status = "all_killed"
    report = {
        "version": 1,
        "status": status,
        "base": base,
        "head": head,
        "dirty": dirty,
        "baseline_ok": baseline_ok,
        "canary_killed": canary_killed,
        "canary_results": [{"path": path, "killed": killed} for path, killed in canaries.items()],
        "summary": {
            "total": len(results),
            "killed": counts[KILLED],
            "survived": counts[SURVIVED],
            "timeout": counts[TIMEOUT],
            "unverified": counts[UNVERIFIED],
        },
        "mutants": [
            {"id": f"M{number}", "path": c.path, "line": c.line, "operator": c.operator, "status": outcome}
            for number, (c, outcome) in enumerate(results, 1)
        ],
    }
    return EXIT_CODES[status], report


def _run_mutants(scratch, stage, argv, timeout, texts, chosen, quiet):
    """One canary per file, then that file's mutants; a surviving canary leaves them UNVERIFIED."""
    canaries = {}
    results = []
    for path, group in itertools.groupby(chosen, key=lambda c: c.path):
        group = list(group)
        canary = (path, _canary_source(texts[path], group[0]))
        canaries[path] = _run_once(scratch, stage, argv, timeout, canary)[0] == FAILED
        _note(quiet, f"canary {path} {'killed' if canaries[path] else 'survived'}")
        for cand in group:
            status = UNVERIFIED
            if canaries[path]:
                mutant = (path, mutated_source(texts[path], cand))
                status = MUTANT_STATUS[_run_once(scratch, stage, argv, timeout, mutant)[0]]
            results.append((cand, status))
            _note(quiet, f"{path}:{cand.line} {cand.operator} {status}")
    return canaries, results


def _selected(rel: str, filters: list[str]) -> bool:
    return not filters or any(f == "." or rel == f or rel.startswith(f + "/") for f in filters)


def _run(workspace, base, paths, max_mutants, timeout, argv, quiet):
    if not argv:
        raise MutateError("a test command is required: thebees mutate [options] -- TEST_CMD [ARGS...]")
    if base and base.startswith("-"):
        raise MutateError("--base must be a ref, not an option")
    if max_mutants < 1 or not math.isfinite(timeout) or timeout <= 0:
        raise MutateError("--max and --timeout must be positive")
    if os.path.realpath(_git_line(workspace, "rev-parse", "--show-toplevel")) != os.path.realpath(workspace):
        raise MutateError("--workspace must be the root of a git work tree")
    head = _git_line(workspace, "rev-parse", "--verify", "HEAD^{commit}")
    merge_base = _merge_base(workspace, base)
    if "/" in argv[0]:
        argv = [os.path.join(workspace, argv[0]), *argv[1:]]

    filters = [posixpath.normpath(path) for path in paths or []]

    def wanted(rel):
        return is_target_path(rel) and _selected(rel, filters)

    status_before = _status(workspace)
    base_paths: dict[str, str] = {}
    committed = _changed_lines(workspace, [merge_base, head], wanted, base_paths=base_paths)
    targets: dict[str, set[int] | None] = dict(committed)
    if status_before:
        for old_path, new_path in _raw_changed_entries(workspace, [merge_base], wanted):
            targets.setdefault(new_path, set())
            base_paths.setdefault(new_path, old_path)
    untracked = _nul_paths(_git(workspace, "ls-files", "-z", "--others", "--exclude-standard"))
    targets.update((rel, None) for rel in untracked if wanted(rel))
    if not targets:
        return _report(merge_base, head, bool(status_before), True, {}, [])

    with _Scratch() as scratch:
        stage = os.path.join(scratch.root, "stage")
        staged = _stage_tree(workspace, stage)
        dirty = (
            bool(status_before or _status(workspace))
            or _git_line(workspace, "rev-parse", "HEAD") != head
            or not _matches_head(workspace, head, stage, staged)
        )
        texts = {rel: _staged_text(stage, rel) for rel in sorted(targets) if rel in staged}
        texts = {rel: text for rel, text in texts.items() if text is not None}
        if status_before:
            for rel, text in texts.items():
                if targets[rel] is None:
                    continue
                if rel in committed and _git_blob(workspace, head, rel) == text.encode("utf-8"):
                    targets[rel] = committed[rel]
                else:
                    base_raw = _git_blob(workspace, merge_base, base_paths.get(rel, rel))
                    if base_raw is None:
                        targets[rel] = None
                    else:
                        targets[rel] = _diff_staged_lines(scratch.root, base_raw, os.path.join(stage, rel))
        found = [c for rel, text in texts.items() for c in extract_candidates(rel, text, targets[rel])]
        chosen = _select(found, texts, max_mutants)
        if not chosen:
            return _report(merge_base, head, dirty, True, {}, [])
        if not spawn.sandboxed():
            _note(quiet, SANDBOX_NOTICE)
        outcome, output = _run_once(scratch, stage, argv, timeout)
        if outcome != PASSED:
            _note(quiet, f"baseline test command {outcome} in the scratch copy; no mutants were run")
            _note_output(quiet, output)
            return _report(merge_base, head, dirty, False, {}, [(c, UNVERIFIED) for c in chosen])
        canaries, results = _run_mutants(scratch, stage, argv, timeout, texts, chosen, quiet)
        return _report(merge_base, head, dirty, True, canaries, results)


def run_mutations(
    *,
    workspace: str = ".",
    base: str | None = None,
    paths: list[str] | None = None,
    max_mutants: int = 12,
    timeout: float = 60.0,
    test_cmd: list[str] | None = None,
    quiet: bool = False,
) -> tuple[int, dict]:
    """Mutate lines changed since `base` in scratch copies of `workspace`; return (exit code, report).

    The report is the frozen v1 schema, or `{"version": 1, "error": ...}` with exit 2 when the run
    could not finish: exit 1 always means a mutant survived, never an I/O failure.
    """
    try:
        return _run(os.path.abspath(workspace), base, paths, max_mutants, timeout, list(test_cmd or []), quiet)
    except MutateError as exc:
        return 2, {"version": 1, "error": str(exc)}
    except OSError as exc:
        return 2, {"version": 1, "error": f"scratch I/O failed: {exc.strerror or type(exc).__name__}"}


def _table(report: dict) -> str:
    rows = [("ID", "STATUS", "OPERATOR", "LOCATION")] if report["mutants"] else []
    rows += [
        (m["id"], m["status"], m["operator"], f"{_printable(m['path'])}:{m['line']}")
        for m in report["mutants"]
    ]
    widths = [max(len(row[column]) for row in rows) for column in range(3)] if rows else []
    lines = ["  ".join([*(cell.ljust(width) for cell, width in zip(row, widths)), row[3]]) for row in rows]
    if not report["baseline_ok"]:
        lines.append("baseline: failed")
    lines += [
        f"canary: {_printable(c['path'])} {'killed' if c['killed'] else 'SURVIVED'}"
        for c in report["canary_results"]
    ]
    summary = report["summary"]
    lines.append(
        f"summary: {summary['total']} mutants, {summary['killed']} killed, {summary['survived']} survived, "
        f"{summary['timeout']} timeout, {summary['unverified']} unverified"
    )
    tree = "dirty" if report["dirty"] else "clean"
    lines.append(f"status: {report['status']} (base {report['base'][:12]} head {report['head'][:12]}, {tree})")
    return "\n".join(lines)


def cmd_mutate(args) -> int:
    """CLI handler for `thebees mutate [options] -- TEST_CMD [ARGS...]` (no Redis required)."""
    if os.environ.get("THEBEES_AGENT") or os.environ.get("SWARM_AGENT"):
        print(
            "thebees mutate: refused inside a thebees worker (THEBEES_AGENT is set); the coordinator runs it",
            file=sys.stderr,
        )
        return 2
    code, report = run_mutations(
        workspace=args.workspace or ".",
        base=args.base,
        paths=args.path,
        max_mutants=args.max,
        timeout=args.timeout,
        test_cmd=args.tail,
        quiet=args.quiet,
    )
    if "error" in report:
        print(f"thebees mutate: {report['error']}", file=sys.stderr)
        return code
    print(json.dumps(report) if args.json else _table(report))
    return code
