"""Shared symlink-, hardlink-, and FIFO-safe file and directory staging helpers."""
from __future__ import annotations

import contextlib
import errno
import fcntl
import math
import os
import re
import stat
import time
import unicodedata
from collections.abc import Iterator, Sequence

DEFAULT_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_RAW_EXCLUDED_DIRS = (
    ".git",
    ".claude",
    ".nanocode",
    ".agents",
    ".thebees",
    ".climb_outbox",
    ".climb_inbox",
)
_RAW_EXCLUDED = (
    *_RAW_EXCLUDED_DIRS,
    "nohup.out",
    "results.tsv",
    "runner.exit",
)

DEFAULT_EXCLUDED_DIRS: frozenset[str] = frozenset(
    unicodedata.normalize("NFC", name).casefold() for name in _RAW_EXCLUDED_DIRS
)
DEFAULT_ALWAYS_EXCLUDED: frozenset[str] = frozenset(
    unicodedata.normalize("NFC", name).casefold() for name in _RAW_EXCLUDED
)

_COPY_CHUNK_BYTES = 1 << 20
_READ_CHUNK_BYTES = 65536
_FLOCK_POLL_S = 0.05
_DIR_OPEN_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class OversizeError(ValueError):
    """Raised when a regular file exceeds its byte limit."""


class HardLinkError(ValueError):
    """Raised when a regular file has more than one hard link."""


def _norm_key(value: str) -> str:
    return unicodedata.normalize("NFC", value).casefold()


def _check_component(name: str, *, label: str = "path component") -> str:
    if not isinstance(name, str) or not name or name in (".", ".."):
        raise ValueError(f"invalid {label}: {name!r}")
    if "\x00" in name or "/" in name or "\\" in name:
        raise ValueError(f"invalid {label}: {name!r}")
    return name


def validate_safe_id(
    value: str,
    *,
    pattern: re.Pattern[str] | None = None,
    label: str = "id",
) -> str:
    """Validate an identifier used in paths, filenames, or command metadata."""
    if not isinstance(value, str) or not value or value in (".", ".."):
        raise ValueError(f"invalid {label}: {value!r}")
    if "\x00" in value or "/" in value or "\\" in value:
        raise ValueError(f"invalid {label}: {value!r}")
    pat = DEFAULT_SAFE_ID_RE if pattern is None else pattern
    if not pat.fullmatch(value):
        raise ValueError(f"invalid {label}: {value!r}")
    return value


def validate_keep_path(
    raw: str,
    *,
    excluded: frozenset[str] = DEFAULT_ALWAYS_EXCLUDED,
) -> str:
    """Validate and normalize a relative POSIX keep path, rejecting excluded roots."""
    if not isinstance(raw, str) or not raw:
        raise ValueError("keep path must be a non-empty string")
    if "\x00" in raw or "\\" in raw:
        raise ValueError(f"keep path contains forbidden separator or NUL: {raw!r}")
    if any(unicodedata.category(ch) == "Cc" for ch in raw):
        raise ValueError(f"keep path contains control characters: {raw!r}")
    if raw.startswith("/"):
        raise ValueError(f"keep path must be relative: {raw!r}")
    raw_parts = raw.split("/")
    if ".." in raw_parts:
        raise ValueError(f"keep path must not contain '..': {raw!r}")
    parts = [part for part in raw_parts if part and part != "."]
    if not parts:
        raise ValueError(f"keep path resolves to empty: {raw!r}")
    excluded_norm = excluded if excluded is DEFAULT_ALWAYS_EXCLUDED else frozenset(_norm_key(x) for x in excluded)
    if _norm_key(parts[0]) in excluded_norm:
        raise ValueError(f"keep path targets excluded entry {parts[0]!r}: {raw!r}")
    for part in parts[1:]:
        if _norm_key(part) in DEFAULT_EXCLUDED_DIRS:
            raise ValueError(f"keep path targets excluded directory {part!r}: {raw!r}")
    return "/".join(parts)


def write_all(fd: int, data: bytes) -> None:
    """Write all bytes to `fd`, failing closed on 0-byte or negative writes."""
    view = memoryview(data)
    written = 0
    while written < len(view):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError("short write")
        written += n


def read_path_nofollow(path: str, *, max_bytes: int) -> bytes:
    """Read a regular single-link file at `path` without following symlinks at the leaf or its parent."""
    if not path or "\x00" in path:
        raise ValueError(f"invalid file path: {path!r}")
    parent, name = os.path.split(path)
    if not name or name in (".", ".."):
        raise ValueError(f"invalid file path: {path!r}")
    # O_NOFOLLOW rejects a symlinked leaf parent while permitting OS prefixes like /var on macOS.
    dir_fd = os.open(parent or ".", _DIR_OPEN_FLAGS)
    try:
        return read_regular_nofollow(dir_fd, name, max_bytes=max_bytes)
    finally:
        os.close(dir_fd)


def append_nofollow(
    dir_fd: int,
    name: str,
    data: bytes,
    *,
    mode: int = 0o600,
    fsync: bool = False,
) -> None:
    """Append `data` to a single-link regular file beneath `dir_fd` without following symlinks or FIFOs."""
    _check_component(name, label="filename")
    fd = os.open(
        name,
        os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK,
        mode,
        dir_fd=dir_fd,
    )
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"unsafe append target: {name!r}")
        os.fchmod(fd, mode)
        write_all(fd, data)
        if fsync:
            os.fsync(fd)
    finally:
        os.close(fd)


def open_or_create_dir_nofollow(root_fd: int, rel_parts: Sequence[str], mode: int = 0o700) -> int:
    """Walk/create every directory component in `rel_parts` beneath `root_fd` with `O_DIRECTORY | O_NOFOLLOW`."""
    fd = os.dup(root_fd)
    try:
        for part in rel_parts:
            _check_component(part, label="directory component")
            try:
                os.mkdir(part, mode, dir_fd=fd)
            except FileExistsError:
                pass
            next_fd = os.open(part, _DIR_OPEN_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_dir_nofollow(root_fd: int, rel_parts: Sequence[str]) -> int:
    """Walk `rel_parts` beneath `root_fd` using `O_RDONLY | O_DIRECTORY | O_NOFOLLOW`."""
    dir_fd = os.dup(root_fd)
    try:
        for part in rel_parts:
            _check_component(part, label="directory component")
            next_fd = os.open(part, _DIR_OPEN_FLAGS, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
        return dir_fd
    except BaseException:
        os.close(dir_fd)
        raise


def open_regular_nofollow(dir_fd: int, name: str, *, max_bytes: int, label: str | None = None) -> tuple[int, os.stat_result]:
    """Open a single-link regular file beneath `dir_fd` without following symlinks or blocking on FIFOs."""
    _check_component(name, label="filename")
    if max_bytes < 0:
        raise ValueError(f"max_bytes must be >= 0, got {max_bytes!r}")
    display = name if label is None else label
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"expected a regular file: {display!r}")
        if info.st_nlink != 1:
            raise HardLinkError(f"file must have exactly one hard link: {display!r}")
        if info.st_size > max_bytes:
            raise OversizeError(f"file exceeds {max_bytes} bytes: {display!r}")
        return fd, info
    except BaseException:
        os.close(fd)
        raise


def read_regular_nofollow(dir_fd: int, name: str, *, max_bytes: int) -> bytes:
    """Read a single-link regular file beneath `dir_fd` without following symlinks or blocking on FIFOs."""
    fd, info = open_regular_nofollow(dir_fd, name, max_bytes=max_bytes, label=name)
    with os.fdopen(fd, "rb") as stream:
        chunks: list[bytes] = []
        total = 0
        while chunk := stream.read(_READ_CHUNK_BYTES):
            total += len(chunk)
            if total > max_bytes:
                raise OversizeError(f"file exceeded {max_bytes} bytes while reading: {name!r}")
            chunks.append(chunk)
        if total != info.st_size:
            raise ValueError(f"file changed while reading: {name!r}")
        return b"".join(chunks)


def write_exclusive_nofollow(dir_fd: int, name: str, data: bytes, mode: int = 0o600) -> None:
    """Create and write a new file exclusively beneath `dir_fd`, forcing `mode` via `fchmod`."""
    _check_component(name, label="filename")
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=dir_fd)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(data)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(name, dir_fd=dir_fd)
        raise


def _open_or_create_parent_nofollow(parent_path: str) -> int:
    """Open `parent_path` without following symlinks on the leaf ancestor or newly created directories."""
    parent_abs = os.path.abspath(parent_path)
    missing: list[str] = []
    cur = parent_abs
    while True:
        try:
            fd = os.open(cur, _DIR_OPEN_FLAGS)
            break
        except FileNotFoundError:
            head, tail = os.path.split(cur)
            if not tail or head == cur:
                raise
            missing.append(tail)
            cur = head
    try:
        return open_or_create_dir_nofollow(fd, list(reversed(missing)), 0o700)
    finally:
        os.close(fd)


def _split_rel_parts(rel_path: str, *, label: str = "relative path") -> list[str]:
    if not isinstance(rel_path, str) or not rel_path:
        raise ValueError(f"{label} must be a non-empty string")
    if "\x00" in rel_path or "\\" in rel_path or rel_path.startswith("/"):
        raise ValueError(f"invalid {label}: {rel_path!r}")
    parts = rel_path.split("/")
    for part in parts:
        _check_component(part, label=f"{label} component")
    return parts


def _copy_to_dir_fd(
    source,
    info: os.stat_result,
    dst_dir_fd: int,
    dst_name: str,
    rel_path: str,
    *,
    max_bytes: int,
    replace: bool,
) -> int:
    if replace:
        try:
            os.unlink(dst_name, dir_fd=dst_dir_fd)
        except FileNotFoundError:
            pass
    dst_mode = 0o600 | (stat.S_IMODE(info.st_mode) & 0o100)
    dst_fd = os.open(dst_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, dst_mode, dir_fd=dst_dir_fd)
    copied = 0
    try:
        os.fchmod(dst_fd, dst_mode)
        with os.fdopen(dst_fd, "wb") as target:
            dst_fd = -1
            while chunk := source.read(_COPY_CHUNK_BYTES):
                copied += len(chunk)
                if copied > max_bytes:
                    raise ValueError(f"file exceeded {max_bytes} bytes while staging: {rel_path!r}")
                target.write(chunk)
        if copied != info.st_size:
            raise ValueError(f"file changed while staging: {rel_path!r}")
        return copied
    except BaseException:
        if dst_fd >= 0:
            os.close(dst_fd)
        with contextlib.suppress(OSError):
            os.unlink(dst_name, dir_fd=dst_dir_fd)
        raise


def stage_regular_file_at(
    src_root_fd: int,
    rel_path: str,
    dst_root_fd: int,
    dst_rel_path: str | None = None,
    *,
    max_bytes: int,
    replace: bool = False,
) -> int:
    """Copy one single-link regular file beneath `src_root_fd` to `dst_root_fd` walking every component nofollow."""
    if max_bytes < 0:
        raise ValueError(f"max_bytes must be >= 0, got {max_bytes!r}")
    src_parts = _split_rel_parts(rel_path, label="relative path")
    dst_parts = src_parts if dst_rel_path is None else _split_rel_parts(dst_rel_path, label="destination relative path")

    src_dir_fd = open_dir_nofollow(src_root_fd, src_parts[:-1])
    try:
        src_fd, info = open_regular_nofollow(src_dir_fd, src_parts[-1], max_bytes=max_bytes, label=rel_path)
    finally:
        os.close(src_dir_fd)

    with os.fdopen(src_fd, "rb") as source:
        dst_dir_fd = open_or_create_dir_nofollow(dst_root_fd, dst_parts[:-1], 0o700)
        try:
            return _copy_to_dir_fd(
                source, info, dst_dir_fd, dst_parts[-1], rel_path, max_bytes=max_bytes, replace=replace,
            )
        finally:
            os.close(dst_dir_fd)


def stage_regular_file(src_root_fd: int, rel_path: str, dst_path: str, *, max_bytes: int) -> int:
    """Copy one single-link regular file beneath `src_root_fd` to `dst_path` safely."""
    if max_bytes < 0:
        raise ValueError(f"max_bytes must be >= 0, got {max_bytes!r}")
    parts = _split_rel_parts(rel_path, label="relative path")
    dst_parent, dst_name = os.path.split(os.path.abspath(dst_path))
    _check_component(dst_name, label="destination filename")

    src_dir_fd = open_dir_nofollow(src_root_fd, parts[:-1])
    try:
        src_fd, info = open_regular_nofollow(src_dir_fd, parts[-1], max_bytes=max_bytes, label=rel_path)
    finally:
        os.close(src_dir_fd)

    with os.fdopen(src_fd, "rb") as source:
        dst_dir_fd = _open_or_create_parent_nofollow(dst_parent)
        try:
            return _copy_to_dir_fd(
                source, info, dst_dir_fd, dst_name, rel_path, max_bytes=max_bytes, replace=False,
            )
        finally:
            os.close(dst_dir_fd)


@contextlib.contextmanager
def flock_dir_bounded(dir_path: str, *, timeout_s: float = 10.0) -> Iterator[int]:
    """Acquire an exclusive non-blocking flock on `dir_path` (no symlink follow), failing closed on timeout."""
    if not math.isfinite(timeout_s) or timeout_s < 0:
        raise ValueError(f"timeout_s must be a finite number >= 0, got {timeout_s!r}")
    dir_fd = os.open(dir_path, _DIR_OPEN_FLAGS)
    acquired = False
    deadline = time.monotonic() + timeout_s
    try:
        while True:
            try:
                fcntl.flock(dir_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"timed out acquiring directory lock on {dir_path} after {timeout_s:g}s") from exc
                time.sleep(min(_FLOCK_POLL_S, remaining))
        yield dir_fd
    finally:
        if acquired:
            with contextlib.suppress(OSError):
                fcntl.flock(dir_fd, fcntl.LOCK_UN)
        os.close(dir_fd)
