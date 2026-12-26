"""Core library for `thebees climb`: schema, promotion, cache, FIFO eval queue, backends, and atomic dropbox IPC."""

from __future__ import annotations

import collections
import contextlib
import dataclasses
import hashlib
import json
import math
import os
import re
import secrets
import signal
import stat
import statistics
import subprocess
import sys
import threading
import time
import unicodedata
from typing import Any, Callable, Mapping, Protocol, Sequence

from thebees import staging, store

CLIMBS_ROOT_NAME = ".climbs"
OUTBOX_DIR_NAME = ".climb_outbox"
INBOX_DIR_NAME = ".climb_inbox"
PLAN_SCHEMA = 1
EVAL_SCHEMA = 1

VALID_MODES = frozenset({"git", "spec"})
VALID_DIRECTIONS = frozenset({"minimize", "maximize"})
VALID_CONFIRM_AGGS = frozenset({"median", "worst"})
VALID_BUILD_CACHES = frozenset({"disabled", "per-slot"})
EVAL_STATUSES = frozenset({"ok", "invalid_candidate", "infra_error", "timeout"})
CACHEABLE_STATUSES = frozenset({"ok", "invalid_candidate"})
TIERS = ("tight", "medium", "bold")

MAX_EVAL_RESULT_BYTES = 65_536
MAX_BACKEND_STATE_BYTES = 16_384
MAX_FINGERPRINT_BYTES = 65_536
MAX_HASH_FILE_BYTES = 100 * 1024 * 1024
MAX_DROPBOX_BYTES = 65_536
MAX_RAW_DETAIL_CHARS = 4_096
MAX_DISPLAY_DETAIL_CHARS = 512
MAX_GATE_FAILURE_CHARS = 512
OUTPUT_TAIL_BYTES = 4_096
DRAIN_SECONDS = 5.0
HOURLY_WINDOW_S = 3_600.0
COPY_CHUNK_BYTES = 1 << 20

CLIMB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
LANE_TOKEN_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
REQ_ID_RE = re.compile(r"^[0-9a-f]{16,32}$")
REQ_FILENAME_RE = re.compile(r"^([0-9a-f]{16,32})\.req$")
STUDIO_JOB_ID_RE = re.compile(r"^[0-9]{1,12}$")

_REDACT_PATTERNS = (
    re.compile(r"(?i)\b(?:THEBEES_CLIMB_[A-Za-z0-9_]*|CLIMB_STUDIO_[A-Za-z0-9_]*)\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|[^\n,;]+)"),
    re.compile(r"(?i)\b(?:THEBEES_CLIMB_[A-Za-z0-9_]*|CLIMB_STUDIO_[A-Za-z0-9_]*)\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(?i)[\"']?(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret)[\"']?\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|[^\s,;)\]}]+)"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\$\s*\d+(?:[.,]\d+)?(?:\s*[kKmMbB])?"),
    re.compile(r"(?i)\b(?:cost_usd|remaining_usd|budget|headroom)\b(?:[\"']?\s*[:=]\s*[^\s,;)\]}]+)?"),
)

ENV_ALLOWLIST = (
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "VIRTUAL_ENV", "UV_CACHE_DIR",
    "PIP_CACHE_DIR", "CARGO_HOME", "RUSTUP_HOME", "GOPATH", "GOMODCACHE", "NODE_PATH", "CONDA_PREFIX",
)


def _norm_segment(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


validate_keep_path = staging.validate_keep_path


# ---- validation & paths -----------------------------------------------------

def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _is_real_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_real_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def validate_climb_id(value: str) -> str:
    return staging.validate_safe_id(value, pattern=CLIMB_ID_RE, label="climb_id")


def validate_lane_token(value: str) -> str:
    return staging.validate_safe_id(value, pattern=LANE_TOKEN_RE, label="lane token")


def validate_req_id(value: str) -> str:
    return staging.validate_safe_id(value, pattern=REQ_ID_RE, label="req_id")


def climb_dir(climb_id: str, state_root: str | None = None) -> str:
    cid = validate_climb_id(climb_id)
    base = os.path.abspath(state_root) if state_root is not None else store.state_root()
    return os.path.join(base, CLIMBS_ROOT_NAME, cid)


# ---- strict JSON ------------------------------------------------------------

def _no_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _reject_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant not allowed: {token!r}")


def _parse_strict_json(raw_bytes: bytes) -> Any:
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raise ValueError("JSON input must be bytes")
    text = raw_bytes.decode("utf-8")
    return json.loads(text, object_pairs_hook=_no_duplicate_pairs, parse_constant=_reject_constant)


# ---- schema: Plan & EvalResult ----------------------------------------------

def _validate_argv(value: Any, label: str, *, allow_none: bool = False) -> list[str] | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, list) or not value:
        raise ValueError(f"{label} must be a non-empty list of strings")
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item or "\x00" in item:
            raise ValueError(f"{label} entries must be non-empty strings without NUL")
        cleaned.append(item)
    return cleaned


@dataclasses.dataclass
class Plan:
    climb_id: str
    goal: str
    mode: str
    base_ref: str
    keep: list[str]
    eval_argv: list[str]
    direction: str
    schema: int = PLAN_SCHEMA
    backend_cmd: list[str] | None = None
    fingerprint_cmd: list[str] | None = None
    heldout_argv: list[str] | None = None
    unit: str = ""
    jitter_floor: float = 0.0
    confirm_runs: int = 1
    confirm_agg: str = "median"
    lanes: list[str] = dataclasses.field(default_factory=list)
    max_legs: int = 10
    max_gpu_evals: int = 20
    max_wall_minutes: float = 120.0
    max_evals_per_hour: int = 30
    max_queued: int = 2
    infra_error_limit: int = 3
    eval_timeout_secs: float = 600.0
    leg_max_submissions: int = 20
    leg_quiet_timeout_secs: float = 720.0
    leg_hard_timeout_secs: float = 3600.0
    context_delta_tokens: int = 10_000
    plateau_threshold: int = 80
    stall_headroom_step: int = 10_000
    max_stall_headroom_steps: int = 4
    build_cache: str = "disabled"

    def validate(self) -> Plan:
        if not _is_real_int(self.schema) or self.schema != PLAN_SCHEMA:
            raise ValueError(f"unsupported plan schema: {self.schema!r}")
        self.climb_id = validate_climb_id(self.climb_id)
        if not isinstance(self.goal, str) or not self.goal.strip() or "\x00" in self.goal:
            raise ValueError("goal must be a non-empty string without NUL")
        if self.mode not in VALID_MODES:
            raise ValueError(f"invalid mode: {self.mode!r}")
        if (
            not isinstance(self.base_ref, str)
            or not self.base_ref
            or self.base_ref.startswith("-")
            or _has_control_chars(self.base_ref)
        ):
            raise ValueError(f"invalid base_ref: {self.base_ref!r}")
        if not isinstance(self.keep, list) or not self.keep:
            raise ValueError("keep must be a non-empty list of relative paths")
        norm_keep: list[str] = []
        seen_keep: set[str] = set()
        for entry in self.keep:
            norm = validate_keep_path(entry)
            key = _norm_segment(norm)
            if key in seen_keep:
                raise ValueError(f"duplicate keep path: {entry!r}")
            seen_keep.add(key)
            norm_keep.append(norm)
        self.keep = norm_keep
        self.eval_argv = _validate_argv(self.eval_argv, "eval_argv")  # type: ignore[assignment]
        self.backend_cmd = _validate_argv(self.backend_cmd, "backend_cmd", allow_none=True)
        self.fingerprint_cmd = _validate_argv(self.fingerprint_cmd, "fingerprint_cmd", allow_none=True)
        self.heldout_argv = _validate_argv(self.heldout_argv, "heldout_argv", allow_none=True)
        if self.direction not in VALID_DIRECTIONS:
            raise ValueError(f"invalid direction: {self.direction!r}")
        if not isinstance(self.unit, str) or _has_control_chars(self.unit):
            raise ValueError(f"invalid unit: {self.unit!r}")
        if not _is_real_finite_number(self.jitter_floor) or self.jitter_floor < 0:
            raise ValueError(f"jitter_floor must be finite and >= 0: {self.jitter_floor!r}")
        self.jitter_floor = float(self.jitter_floor)
        if not _is_real_int(self.confirm_runs) or self.confirm_runs < 1:
            raise ValueError(f"confirm_runs must be an integer >= 1: {self.confirm_runs!r}")
        if self.confirm_agg not in VALID_CONFIRM_AGGS:
            raise ValueError(f"invalid confirm_agg: {self.confirm_agg!r}")
        if not isinstance(self.lanes, list):
            raise ValueError("lanes must be a list of lane tokens")
        cleaned_lanes: list[str] = []
        seen_lanes: set[str] = set()
        for lane in self.lanes:
            tok = validate_lane_token(lane)
            if tok in seen_lanes:
                raise ValueError(f"duplicate lane token: {lane!r}")
            seen_lanes.add(tok)
            cleaned_lanes.append(tok)
        self.lanes = cleaned_lanes
        for name, minimum in (
            ("max_legs", 1),
            ("max_gpu_evals", 1),
            ("max_evals_per_hour", 1),
            ("max_queued", 1),
            ("infra_error_limit", 1),
            ("leg_max_submissions", 1),
            ("context_delta_tokens", 1),
            ("stall_headroom_step", 0),
            ("max_stall_headroom_steps", 0),
        ):
            val = getattr(self, name)
            if not _is_real_int(val) or val < minimum:
                raise ValueError(f"{name} must be an integer >= {minimum}: {val!r}")
        if not _is_real_int(self.plateau_threshold) or not (0 <= self.plateau_threshold <= 100):
            raise ValueError(f"plateau_threshold must be in [0, 100]: {self.plateau_threshold!r}")
        for name in ("max_wall_minutes", "eval_timeout_secs", "leg_quiet_timeout_secs", "leg_hard_timeout_secs"):
            val = getattr(self, name)
            if not _is_real_finite_number(val) or val <= 0:
                raise ValueError(f"{name} must be finite and > 0: {val!r}")
            setattr(self, name, float(val))
        from thebees.run_cmd import MAX_TIMEOUT_S

        for name in ("leg_quiet_timeout_secs", "leg_hard_timeout_secs"):
            val = getattr(self, name)
            if val > MAX_TIMEOUT_S:
                raise ValueError(f"{name} must be <= {MAX_TIMEOUT_S:g}: {val!r}")
        if self.build_cache not in VALID_BUILD_CACHES:
            raise ValueError(f"invalid build_cache: {self.build_cache!r}")
        return self

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Plan:
        if not isinstance(data, Mapping):
            raise ValueError("plan must be a JSON object")
        field_names = {f.name for f in dataclasses.fields(cls)}
        unknown = sorted(set(data.keys()) - field_names)
        if unknown:
            raise ValueError(f"unknown plan fields: {', '.join(unknown)}")
        required = ("climb_id", "goal", "mode", "base_ref", "keep", "eval_argv", "direction")
        missing = [name for name in required if name not in data]
        if missing:
            raise ValueError(f"missing required plan fields: {', '.join(missing)}")
        kwargs = {k: list(v) if isinstance(v, list) else v for k, v in data.items()}
        return cls(**kwargs).validate()

    def plan_hash(self) -> str:
        self.validate()
        payload = self.to_dict()
        payload["keep"] = sorted(payload["keep"])
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


@dataclasses.dataclass(frozen=True)
class EvalResult:
    status: str
    score: float | None = None
    passed: bool = False
    complexity: int = 0
    metrics: dict[str, float] = dataclasses.field(default_factory=dict)
    detail: str = ""
    detail_raw: str = ""
    gate_failures: list[str] = dataclasses.field(default_factory=list)
    gate_failures_raw: list[str] = dataclasses.field(default_factory=list)
    schema: int = EVAL_SCHEMA


def _make_eval_result(
    status: str,
    *,
    score: float | None = None,
    passed: bool = False,
    complexity: int = 0,
    metrics: dict[str, float] | None = None,
    detail_raw: str = "",
    gate_failures_raw: Sequence[str] = (),
) -> EvalResult:
    raw_detail = str(detail_raw)[:MAX_RAW_DETAIL_CHARS]
    display_detail = store.terminal_line(raw_detail)[:MAX_DISPLAY_DETAIL_CHARS]
    raw_gates = [str(item)[:MAX_GATE_FAILURE_CHARS] for item in gate_failures_raw]
    display_gates = [store.terminal_line(item)[:MAX_GATE_FAILURE_CHARS] for item in raw_gates]
    return EvalResult(
        status=status,
        score=score,
        passed=passed,
        complexity=complexity,
        metrics=dict(metrics or {}),
        detail=display_detail,
        detail_raw=raw_detail,
        gate_failures=display_gates,
        gate_failures_raw=raw_gates,
    )


def parse_eval_result(raw_bytes: bytes) -> EvalResult:
    data = _parse_strict_json(raw_bytes)
    if not isinstance(data, dict):
        raise ValueError("eval result must be a JSON object")
    schema = data.get("schema")
    if not _is_real_int(schema) or schema != EVAL_SCHEMA:
        raise ValueError(f"eval result schema must be {EVAL_SCHEMA}: {schema!r}")
    status = data.get("status")
    if not isinstance(status, str) or status not in EVAL_STATUSES:
        raise ValueError(f"invalid eval result status: {status!r}")
    passed = data.get("pass", False)
    if not isinstance(passed, bool):
        raise ValueError(f"eval result 'pass' must be a bool: {passed!r}")
    score_val = data.get("score")
    score: float | None
    if score_val is None:
        score = None
    elif _is_real_finite_number(score_val):
        score = float(score_val)
    else:
        raise ValueError(f"eval result score must be a finite number: {score_val!r}")
    if status == "ok" and passed and score is None:
        raise ValueError("eval result with status 'ok' and pass=true requires a numeric score")
    comp_val = data.get("complexity", 0)
    if not _is_real_int(comp_val) or comp_val < 0:
        raise ValueError(f"eval result complexity must be a non-negative integer: {comp_val!r}")
    metrics_raw = data.get("metrics", {})
    if not isinstance(metrics_raw, dict):
        raise ValueError("eval result metrics must be a JSON object")
    metrics: dict[str, float] = {}
    for key, val in metrics_raw.items():
        if not isinstance(key, str):
            raise ValueError(f"metric key must be a string: {key!r}")
        if not _is_real_finite_number(val):
            raise ValueError(f"metric {key!r} must be a finite number: {val!r}")
        metrics[key] = float(val)
    detail_raw = data.get("detail", "")
    if not isinstance(detail_raw, str):
        raise ValueError("eval result detail must be a string")
    gates_raw = data.get("gate_failures", [])
    if not isinstance(gates_raw, list) or not all(isinstance(g, str) for g in gates_raw):
        raise ValueError("eval result gate_failures must be a list of strings")
    return _make_eval_result(
        status,
        score=score,
        passed=passed,
        complexity=comp_val,
        metrics=metrics,
        detail_raw=detail_raw,
        gate_failures_raw=gates_raw,
    )


def read_eval_result_file(path: str, max_bytes: int = MAX_EVAL_RESULT_BYTES) -> EvalResult:
    raw = staging.read_path_nofollow(path, max_bytes=max_bytes)
    return parse_eval_result(raw)


def _serialize_eval_result(result: EvalResult) -> dict[str, Any]:
    return {
        "schema": result.schema,
        "status": result.status,
        "pass": result.passed,
        "score": result.score,
        "complexity": result.complexity,
        "metrics": result.metrics,
        "detail": result.detail_raw or result.detail,
        "gate_failures": list(result.gate_failures_raw or result.gate_failures),
    }


def is_better(direction: str, candidate: float, reference: float, eps: float = 1e-9) -> bool:
    if direction not in VALID_DIRECTIONS:
        raise ValueError(f"unknown direction: {direction!r}")
    if not (_is_real_finite_number(candidate) and _is_real_finite_number(reference) and _is_real_finite_number(eps)):
        raise ValueError("candidate, reference, and eps must be finite numbers")
    if eps < 0:
        raise ValueError("eps must be >= 0")
    cand, ref, margin = float(candidate), float(reference), float(eps)
    return cand < ref - margin if direction == "minimize" else cand > ref + margin


# ---- promotion, confirmation & state ----------------------------------------

@dataclasses.dataclass
class ClimbState:
    incumbent_score: float | None = None
    incumbent_complexity: float = math.inf
    incumbent_sha256: str = ""
    incumbent_leg: str = ""
    peak_raw_score: float | None = None
    gpu_evals_used: int = 0
    evals_timestamps: list[float] = dataclasses.field(default_factory=list)
    legs_completed: int = 0
    consecutive_stalls: int = 0
    consecutive_infra_errors: int = 0
    circuit_open: bool = False
    circuit_reason: str = ""
    slot_lanes: dict[str, str] = dataclasses.field(default_factory=dict)
    started_at: float | None = None


def aggregate_confirm_scores(samples: Sequence[float], direction: str, agg: str) -> float:
    if direction not in VALID_DIRECTIONS:
        raise ValueError(f"unknown direction: {direction!r}")
    if agg not in VALID_CONFIRM_AGGS:
        raise ValueError(f"unknown confirm_agg: {agg!r}")
    if not samples:
        raise ValueError("samples must be non-empty")
    vals: list[float] = []
    for sample in samples:
        if not _is_real_finite_number(sample):
            raise ValueError(f"confirm sample must be a finite number: {sample!r}")
        vals.append(float(sample))
    if agg == "median":
        return float(statistics.median(vals))
    return max(vals) if direction == "minimize" else min(vals)


def evaluate_promotion(
    state: ClimbState,
    plan: Plan,
    confirmed_score: float,
    complexity: float,
    eps: float = 1e-9,
) -> tuple[bool, bool, str]:
    """Return `(promote_incumbent, update_peak_raw, reason)` using `peak_raw_score` as the jitter anchor."""
    if plan.direction not in VALID_DIRECTIONS:
        raise ValueError(f"unknown direction: {plan.direction!r}")
    if not _is_real_finite_number(confirmed_score):
        raise ValueError(f"confirmed_score must be finite: {confirmed_score!r}")
    if not _is_real_finite_number(complexity) or complexity < 0:
        raise ValueError(f"complexity must be finite and >= 0: {complexity!r}")
    if not _is_real_finite_number(plan.jitter_floor) or plan.jitter_floor < 0:
        raise ValueError(f"jitter_floor must be finite and >= 0: {plan.jitter_floor!r}")
    score = float(confirmed_score)
    if state.incumbent_score is None:
        return True, True, "initial_incumbent"
    peak_ref = state.peak_raw_score if state.peak_raw_score is not None else state.incumbent_score
    update_peak = is_better(plan.direction, score, peak_ref, eps=eps)
    if is_better(plan.direction, score, state.incumbent_score, eps=eps):
        return True, update_peak, "strict_improvement"
    if plan.direction == "minimize":
        within_jitter = score <= peak_ref + plan.jitter_floor + eps
    else:
        within_jitter = score >= peak_ref - plan.jitter_floor - eps
    if within_jitter and float(complexity) < state.incumbent_complexity:
        return True, update_peak, "simplicity_within_jitter"
    return False, update_peak, "not_better"


def _check_eval_budget(plan: Plan, state: ClimbState, *, now: float) -> tuple[bool, str]:
    if state.circuit_open:
        return False, f"circuit_open: {state.circuit_reason or 'tripped'}"
    if state.gpu_evals_used >= plan.max_gpu_evals:
        return False, f"max_gpu_evals reached ({state.gpu_evals_used}/{plan.max_gpu_evals})"
    if state.started_at is not None and (now - state.started_at) >= plan.max_wall_minutes * 60.0:
        elapsed_min = (now - state.started_at) / 60.0
        return False, f"max_wall_minutes reached ({elapsed_min:.1f}/{plan.max_wall_minutes})"
    recent = sum(1 for ts in state.evals_timestamps if now - ts < HOURLY_WINDOW_S)
    if recent >= plan.max_evals_per_hour:
        return False, f"max_evals_per_hour reached ({recent}/{plan.max_evals_per_hour})"
    return True, "ok"


def check_headroom_budget(plan: Plan, state: ClimbState, *, now: float | None = None) -> tuple[bool, str]:
    if state.circuit_open:
        return False, f"circuit_open: {state.circuit_reason or 'tripped'}"
    if state.legs_completed >= plan.max_legs:
        return False, f"max_legs reached ({state.legs_completed}/{plan.max_legs})"
    ts = time.time() if now is None else now
    return _check_eval_budget(plan, state, now=ts)


# ---- hashing & EvalCache ----------------------------------------------------

def hash_candidate_files(
    root_dir: str,
    keep: Sequence[str],
    *,
    max_file_bytes: int = MAX_HASH_FILE_BYTES,
) -> str:
    norm_paths = sorted({validate_keep_path(item) for item in keep})
    if not norm_paths:
        raise ValueError("keep must be non-empty")
    digest = hashlib.sha256()
    root_fd = os.open(root_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for rel in norm_paths:
            parts = rel.split("/")
            dir_fd = staging.open_dir_nofollow(root_fd, parts[:-1])
            try:
                fd, info = staging.open_regular_nofollow(dir_fd, parts[-1], max_bytes=max_file_bytes, label=rel)
                try:
                    rel_b = rel.encode("utf-8")
                    digest.update(len(rel_b).to_bytes(8, "big"))
                    digest.update(rel_b)
                    digest.update(info.st_size.to_bytes(8, "big"))
                    total = 0
                    with os.fdopen(fd, "rb", closefd=False) as handle:
                        while chunk := handle.read(COPY_CHUNK_BYTES):
                            total += len(chunk)
                            if total > max_file_bytes:
                                raise staging.OversizeError(f"keep file exceeds {max_file_bytes} bytes: {rel!r}")
                            digest.update(chunk)
                    if total != info.st_size:
                        raise ValueError(f"keep file changed while hashing: {rel!r}")
                finally:
                    os.close(fd)
            finally:
                os.close(dir_fd)
    finally:
        os.close(root_fd)
    return digest.hexdigest()


def allowlisted_eval_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {name: os.environ[name] for name in ENV_ALLOWLIST if name in os.environ}
    if extra:
        for key, value in extra.items():
            env[str(key)] = str(value)
    return env


def _kill_group(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)


def _drain_pipe(pipe, tail: bytearray, cap: int, *, overflow: list[bool] | None = None) -> None:
    with pipe:
        while chunk := pipe.read1(65_536):
            tail += chunk
            if overflow is not None and len(tail) > cap:
                overflow[0] = True
                del tail[cap:]
            elif overflow is None and len(tail) > cap:
                del tail[:-cap]


def compute_backend_fingerprint(
    plan: Plan,
    cwd: str,
    timeout_s: float = 15.0,
    max_output_bytes: int = MAX_FINGERPRINT_BYTES,
) -> str:
    if not plan.fingerprint_cmd:
        return ""
    argv = _validate_argv(plan.fingerprint_cmd, "fingerprint_cmd")
    assert argv is not None
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=allowlisted_eval_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    out_buf, err_buf = bytearray(), bytearray()
    out_overflow = [False]
    readers = [
        threading.Thread(target=_drain_pipe, args=(proc.stdout, out_buf, max_output_bytes), kwargs={"overflow": out_overflow}, daemon=True),
        threading.Thread(target=_drain_pipe, args=(proc.stderr, err_buf, OUTPUT_TAIL_BYTES), daemon=True),
    ]
    for reader in readers:
        reader.start()
    try:
        rc = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        _kill_group(proc.pid)
        proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=DRAIN_SECONDS)
        for reader in readers:
            reader.join(DRAIN_SECONDS)
        raise TimeoutError(f"fingerprint_cmd timed out after {timeout_s}s") from exc
    for reader in readers:
        reader.join(DRAIN_SECONDS)
    if out_overflow[0]:
        raise RuntimeError(f"fingerprint_cmd stdout exceeded {max_output_bytes} bytes")
    if rc != 0:
        detail = store.terminal_line(err_buf.decode("utf-8", errors="replace").strip())[:240]
        raise RuntimeError(f"fingerprint_cmd exited {rc}: {detail}")
    return out_buf.decode("utf-8", errors="replace").strip()


def cache_key(plan_hash: str, base_ref: str, backend_fp: str, candidate_sha256: str) -> str:
    digest = hashlib.sha256()
    for part in (plan_hash, base_ref, backend_fp, candidate_sha256):
        raw = str(part).encode("utf-8")
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)
    return digest.hexdigest()


class EvalCache:
    """Append-only JSONL evaluation cache protected by a fail-closed directory flock."""

    def __init__(
        self,
        path: str,
        *,
        lock_timeout_s: float = 10.0,
        warn_fn: Callable[[str], None] | None = None,
    ):
        self.path = os.path.abspath(path)
        self.lock_timeout_s = lock_timeout_s
        self._warn = warn_fn or (lambda msg: sys.stderr.write(f"thebees climb: {msg}\n"))
        os.makedirs(os.path.dirname(self.path) or ".", mode=0o700, exist_ok=True)

    def _parent_and_name(self) -> tuple[str, str]:
        return os.path.dirname(self.path) or ".", os.path.basename(self.path)

    def _read_raw_locked(self, dir_fd: int, name: str) -> bytes | None:
        try:
            return staging.read_regular_nofollow(dir_fd, name, max_bytes=MAX_HASH_FILE_BYTES)
        except FileNotFoundError:
            return None

    def _quarantine_bytes(self, dir_fd: int, name: str, raw: bytes) -> None:
        qname = f"{name}.quarantine.{time.time_ns()}.{secrets.token_hex(4)}"
        staging.write_exclusive_nofollow(dir_fd, qname, raw, 0o600)
        self._warn(f"quarantined truncated cache tail to {qname} ({len(raw)} bytes)")

    def _parse_entries(self, raw: bytes) -> tuple[dict[str, EvalResult], int]:
        entries: dict[str, EvalResult] = {}
        last_good_end = 0
        offset = 0
        lines = raw.splitlines(keepends=True)
        for idx, line in enumerate(lines):
            is_last = idx == len(lines) - 1
            if not line.endswith(b"\n"):
                self._warn(f"skipping truncated trailing cache line ({len(line)} bytes)")
                break
            stripped = line.strip()
            offset += len(line)
            if not stripped:
                last_good_end = offset
                continue
            try:
                rec = _parse_strict_json(stripped)
                if not isinstance(rec, dict) or not isinstance(rec.get("key"), str) or "result" not in rec:
                    raise ValueError("missing key or result")
                result_bytes = json.dumps(rec["result"], allow_nan=False).encode("utf-8")
                parsed = parse_eval_result(result_bytes)
                if parsed.status in CACHEABLE_STATUSES:
                    entries[rec["key"]] = parsed
            except (ValueError, UnicodeDecodeError) as exc:
                self._warn(f"skipping invalid cache line {idx + 1}: {store.terminal_line(exc)}")
                if is_last:
                    break
            last_good_end = offset
        return entries, last_good_end

    def get(self, key: str) -> EvalResult | None:
        parent, name = self._parent_and_name()
        with staging.flock_dir_bounded(parent, timeout_s=self.lock_timeout_s) as dir_fd:
            raw = self._read_raw_locked(dir_fd, name)
            if not raw:
                return None
            entries, _ = self._parse_entries(raw)
            return entries.get(key)

    def put(self, key: str, result: EvalResult) -> bool:
        if result.status not in CACHEABLE_STATUSES:
            return False
        parent, name = self._parent_and_name()
        payload = {
            "key": key,
            "result": _serialize_eval_result(result),
        }
        line = (json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
        with staging.flock_dir_bounded(parent, timeout_s=self.lock_timeout_s) as dir_fd:
            existing = self._read_raw_locked(dir_fd, name)
            if existing:
                _, good_end = self._parse_entries(existing)
                if good_end < len(existing):
                    self._quarantine_bytes(dir_fd, name, existing[good_end:])
                    tfd = os.open(name, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
                    try:
                        info = os.fstat(tfd)
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                            raise ValueError(f"unsafe cache file: {name!r}")
                        os.ftruncate(tfd, good_end)
                    finally:
                        os.close(tfd)
            staging.append_nofollow(dir_fd, name, line, mode=0o600, fsync=True)
        return True


# ---- backends ---------------------------------------------------------------

def validate_backend_state_file(path: str, max_bytes: int = MAX_BACKEND_STATE_BYTES) -> dict[str, Any]:
    raw = staging.read_path_nofollow(path, max_bytes=max_bytes)
    data = _parse_strict_json(raw)
    if not isinstance(data, dict):
        raise ValueError("backend state must be a JSON object")
    if "studio_job_id" in data and data["studio_job_id"] is not None:
        job_id = data["studio_job_id"]
        if not isinstance(job_id, str) or not STUDIO_JOB_ID_RE.fullmatch(job_id):
            raise ValueError(f"invalid studio_job_id: {job_id!r}")
    return data


@dataclasses.dataclass
class EvalTicket:
    ticket_id: str
    leg_id: str
    generation: int
    candidate_dir: str
    candidate_sha256: str
    cache_key: str
    backend_state_key: str = ""
    cancelled: bool = False


class EvalBackend(Protocol):
    def run(
        self,
        ticket: EvalTicket,
        plan: Plan,
        result_path: str,
        cancel_file: str,
        backend_state_path: str,
    ) -> EvalResult: ...


def _run_backend_argv(
    argv: Sequence[str],
    *,
    ticket: EvalTicket,
    plan: Plan,
    result_path: str,
    cancel_file: str,
    backend_state_path: str,
    validate_state: bool = False,
    include_subprocess_env: bool = False,
    active_pids: set[int] | None = None,
    cancelled_pids: set[int] | None = None,
    pids_lock: threading.Lock | None = None,
) -> EvalResult:
    extra: dict[str, str] = {}
    if include_subprocess_env:
        if "SSH_AUTH_SOCK" in os.environ:
            extra["SSH_AUTH_SOCK"] = os.environ["SSH_AUTH_SOCK"]
        for key, value in os.environ.items():
            if key.startswith("CLIMB_STUDIO_"):
                extra[key] = value
    extra.update(
        {
            "THEBEES_CANDIDATE_DIR": ticket.candidate_dir,
            "THEBEES_BASE_REF": plan.base_ref,
            "THEBEES_EVAL_RESULT": result_path,
            "THEBEES_TICKET_ID": ticket.backend_state_key or ticket.ticket_id,
            "THEBEES_BACKEND_STATE": backend_state_path,
            "THEBEES_CANCEL_FILE": cancel_file,
        }
    )
    env = allowlisted_eval_env(extra=extra)
    try:
        proc = subprocess.Popen(
            list(argv),
            cwd=ticket.candidate_dir,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        return _make_eval_result("infra_error", detail_raw=f"cannot start eval command: {exc}")

    if active_pids is not None and pids_lock is not None:
        with pids_lock:
            active_pids.add(proc.pid)

    out_buf, err_buf = bytearray(), bytearray()
    readers = [
        threading.Thread(target=_drain_pipe, args=(proc.stdout, out_buf, OUTPUT_TAIL_BYTES), daemon=True),
        threading.Thread(target=_drain_pipe, args=(proc.stderr, err_buf, OUTPUT_TAIL_BYTES), daemon=True),
    ]
    for reader in readers:
        reader.start()
    was_cancelled = False
    try:
        rc = proc.wait(timeout=plan.eval_timeout_secs)
    except subprocess.TimeoutExpired:
        _kill_group(proc.pid)
        proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=DRAIN_SECONDS)
        for reader in readers:
            reader.join(DRAIN_SECONDS)
        return _make_eval_result("timeout", detail_raw=f"eval timed out after {plan.eval_timeout_secs}s")
    finally:
        if active_pids is not None and pids_lock is not None:
            with pids_lock:
                active_pids.discard(proc.pid)
                if cancelled_pids is not None and proc.pid in cancelled_pids:
                    cancelled_pids.discard(proc.pid)
                    was_cancelled = True

    for reader in readers:
        reader.join(DRAIN_SECONDS)
    if was_cancelled:
        return _make_eval_result("timeout", detail_raw="eval cancelled by operator")
    stderr_tail = err_buf.decode("utf-8", errors="replace").strip()

    if validate_state and os.path.lexists(backend_state_path):
        try:
            validate_backend_state_file(backend_state_path)
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            return _make_eval_result("infra_error", detail_raw=f"invalid backend state: {exc}")

    try:
        result = read_eval_result_file(result_path)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        detail = f"invalid or missing eval result (exit {rc}): {exc}"
        if stderr_tail:
            detail = f"{detail}; stderr: {stderr_tail}"
        return _make_eval_result("infra_error", detail_raw=detail)

    if rc != 0 and result.status == "ok":
        detail = f"eval command exited {rc} despite status='ok'"
        if stderr_tail:
            detail = f"{detail}; stderr: {stderr_tail}"
        return _make_eval_result("infra_error", detail_raw=detail)
    return result


class LocalBackend:
    """Executes `plan.eval_argv` directly with an allowlisted env and strict result readback."""

    def __init__(self) -> None:
        self._pids_lock = threading.Lock()
        self._active_pids: set[int] = set()
        self._cancelled_pids: set[int] = set()

    def cancel_active(self) -> None:
        with self._pids_lock:
            pids = list(self._active_pids)
            self._cancelled_pids.update(pids)
        for pid in pids:
            _kill_group(pid)

    def run(
        self,
        ticket: EvalTicket,
        plan: Plan,
        result_path: str,
        cancel_file: str,
        backend_state_path: str,
    ) -> EvalResult:
        argv = _validate_argv(plan.eval_argv, "eval_argv")
        assert argv is not None
        return _run_backend_argv(
            argv,
            ticket=ticket,
            plan=plan,
            result_path=result_path,
            cancel_file=cancel_file,
            backend_state_path=backend_state_path,
            validate_state=False,
            active_pids=self._active_pids,
            cancelled_pids=self._cancelled_pids,
            pids_lock=self._pids_lock,
        )


class SubprocessBackend:
    """Executes `plan.backend_cmd` with allowlisted env and validated backend-state readback."""

    def run(
        self,
        ticket: EvalTicket,
        plan: Plan,
        result_path: str,
        cancel_file: str,
        backend_state_path: str,
    ) -> EvalResult:
        argv = _validate_argv(plan.backend_cmd, "backend_cmd")
        assert argv is not None
        return _run_backend_argv(
            argv,
            ticket=ticket,
            plan=plan,
            result_path=result_path,
            cancel_file=cancel_file,
            backend_state_path=backend_state_path,
            validate_state=True,
            include_subprocess_env=True,
        )


# ---- FIFO EvalQueue ---------------------------------------------------------

class EvalQueue:
    """Single-consumer FIFO eval queue with synchronous confirmation runs and circuit breaker."""

    def __init__(
        self,
        plan: Plan,
        state: ClimbState,
        backend: EvalBackend,
        cache: EvalCache | None = None,
        *,
        work_dir: str,
        backend_state_dir: str | None = None,
        clock: Callable[[], float] = time.time,
        retry_after_s: float = 5.0,
        on_ticket_outcome: Callable[[EvalTicket, dict[str, Any]], None] | None = None,
    ):
        self.plan = plan
        self.state = state
        self.backend = backend
        self.cache = cache
        self.work_dir = os.path.abspath(work_dir)
        self.backend_state_dir = (
            os.path.abspath(backend_state_dir)
            if backend_state_dir is not None
            else os.path.join(self.work_dir, "backend_state")
        )
        os.makedirs(self.work_dir, mode=0o700, exist_ok=True)
        os.makedirs(self.backend_state_dir, mode=0o700, exist_ok=True)
        self.clock = clock
        self.retry_after_s = retry_after_s
        self._on_ticket_outcome = on_ticket_outcome
        self._cond = threading.Condition()
        self._pending: collections.deque[EvalTicket] = collections.deque()
        self._pending_by_leg: dict[str, str] = {}
        self._waiters: dict[str, threading.Event] = {}
        self._outcomes: dict[str, dict[str, Any]] = {}
        self._active_ticket: EvalTicket | None = None
        self._active_cancel_files: set[str] = set()
        self._stop = False
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        with self._cond:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop = False
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()

    def is_idle(self) -> bool:
        with self._cond:
            return not self._pending and self._active_ticket is None

    def drain_idle(self, timeout_s: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout_s)
        with self._cond:
            while self._pending or self._active_ticket is not None:
                if self._thread is None or not self._thread.is_alive():
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=min(remaining, 0.1))
            return True

    def stop(self, timeout_s: float = 10.0) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()
            thread = self._thread
        if thread is not None:
            thread.join(timeout_s)

    def enqueue(self, ticket: EvalTicket) -> dict[str, Any]:
        with self._cond:
            if not isinstance(ticket.ticket_id, str) or not CLIMB_ID_RE.fullmatch(ticket.ticket_id):
                return {"status": "invalid_ticket_id", "ticket_id": ticket.ticket_id}
            if self.state.circuit_open:
                return {"status": "circuit_open", "reason": self.state.circuit_reason, "ticket_id": ticket.ticket_id}
            if ticket.leg_id in self._pending_by_leg:
                return {
                    "status": "leg_busy",
                    "ticket_id": self._pending_by_leg[ticket.leg_id],
                    "retry_after_s": self.retry_after_s,
                }
            if self._active_ticket is not None and self._active_ticket.leg_id == ticket.leg_id:
                return {
                    "status": "leg_busy",
                    "ticket_id": self._active_ticket.ticket_id,
                    "retry_after_s": self.retry_after_s,
                }
            if (
                ticket.ticket_id in self._pending_by_leg.values()
                or (self._active_ticket is not None and self._active_ticket.ticket_id == ticket.ticket_id)
            ):
                return {
                    "status": "ticket_busy",
                    "ticket_id": ticket.ticket_id,
                    "retry_after_s": self.retry_after_s,
                }
            if len(self._pending_by_leg) >= self.plan.max_queued:
                return {"status": "queue_full", "retry_after_s": self.retry_after_s}
            self._outcomes.pop(ticket.ticket_id, None)
            self._pending.append(ticket)
            self._pending_by_leg[ticket.leg_id] = ticket.ticket_id
            self._waiters[ticket.ticket_id] = threading.Event()
            position = len(self._pending_by_leg)
            self._cond.notify()
            return {"status": "queued", "ticket_id": ticket.ticket_id, "position": position}

    def wait(self, ticket_id: str, timeout_s: float | None = None) -> dict[str, Any]:
        with self._cond:
            if ticket_id in self._outcomes:
                return self._outcomes[ticket_id]
            event = self._waiters.get(ticket_id)
        if event is None:
            return {"status": "unknown_ticket", "ticket_id": ticket_id}
        if not event.wait(timeout_s):
            return {"status": "pending", "ticket_id": ticket_id}
        with self._cond:
            return self._outcomes[ticket_id]

    def cancel_leg_unstarted(self, leg_id: str, generation: int) -> list[str]:
        cancelled: list[str] = []
        with self._cond:
            for ticket in self._pending:
                if ticket.leg_id == leg_id and ticket.generation == generation and not ticket.cancelled:
                    ticket.cancelled = True
                    if self._pending_by_leg.get(leg_id) == ticket.ticket_id:
                        del self._pending_by_leg[leg_id]
                    self._outcomes[ticket.ticket_id] = {
                        "status": "cancelled",
                        "ticket_id": ticket.ticket_id,
                        "leg_id": leg_id,
                        "generation": generation,
                    }
                    event = self._waiters.get(ticket.ticket_id)
                    if event is not None:
                        event.set()
                    cancelled.append(ticket.ticket_id)
        return cancelled

    def _pop_next_locked(self) -> EvalTicket | None:
        while self._pending:
            ticket = self._pending.popleft()
            if ticket.cancelled:
                continue
            if self._pending_by_leg.get(ticket.leg_id) == ticket.ticket_id:
                del self._pending_by_leg[ticket.leg_id]
            self._active_ticket = ticket
            return ticket
        return None

    def _finish_ticket(self, ticket: EvalTicket, outcome: dict[str, Any]) -> dict[str, Any]:
        with self._cond:
            if self._active_ticket is ticket:
                self._active_ticket = None
            self._outcomes[ticket.ticket_id] = outcome
            event = self._waiters.get(ticket.ticket_id)
            if event is not None:
                event.set()
            self._cond.notify_all()
        return outcome

    def cancel_active(self) -> list[str]:
        with self._cond:
            paths = list(self._active_cancel_files)
        touched: list[str] = []
        for path in paths:
            parent, name = os.path.split(path)
            with contextlib.suppress(OSError):
                dir_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
                    os.close(fd)
                    touched.append(path)
                finally:
                    os.close(dir_fd)
        cancel_fn = getattr(self.backend, "cancel_active", None)
        if callable(cancel_fn):
            cancel_fn()
        return touched

    def snapshot_state(self) -> ClimbState:
        with self._cond:
            return dataclasses.replace(
                self.state,
                evals_timestamps=list(self.state.evals_timestamps),
                slot_lanes=dict(self.state.slot_lanes),
            )

    def _run_backend_once(self, ticket: EvalTicket, run_idx: int) -> EvalResult:
        state_key = ticket.backend_state_key or ticket.ticket_id
        tid = staging.validate_safe_id(state_key, pattern=CLIMB_ID_RE, label="backend_state_key")
        if not _is_real_int(run_idx) or run_idx < 0:
            raise ValueError(f"run_idx must be >= 0: {run_idx!r}")
        os.makedirs(self.backend_state_dir, mode=0o700, exist_ok=True)
        run_dir = os.path.join(self.work_dir, f"{tid}-r{run_idx}-{secrets.token_hex(4)}")
        os.makedirs(run_dir, mode=0o700, exist_ok=False)
        result_path = os.path.join(run_dir, "result.json")
        cancel_file = os.path.join(run_dir, "cancel")
        backend_state_path = os.path.join(self.backend_state_dir, f"{tid}-r{run_idx}.json")
        with self._cond:
            self._active_cancel_files.add(cancel_file)
        try:
            return self.backend.run(ticket, self.plan, result_path, cancel_file, backend_state_path)
        finally:
            with self._cond:
                self._active_cancel_files.discard(cancel_file)

    def _record_gpu_eval(self, now: float) -> None:
        with self._cond:
            self.state.gpu_evals_used += 1
            cutoff = now - HOURLY_WINDOW_S
            self.state.evals_timestamps = [t for t in self.state.evals_timestamps if t > cutoff]
            self.state.evals_timestamps.append(now)

    def _record_infra_error(self, detail: str) -> tuple[bool, str]:
        with self._cond:
            self.state.consecutive_infra_errors += 1
            if self.state.consecutive_infra_errors >= self.plan.infra_error_limit:
                self.state.circuit_open = True
                self.state.circuit_reason = (
                    f"consecutive infra errors ({self.state.consecutive_infra_errors}/"
                    f"{self.plan.infra_error_limit}): {detail}"
                )
            return self.state.circuit_open, self.state.circuit_reason

    def _reset_infra_errors(self) -> None:
        with self._cond:
            self.state.consecutive_infra_errors = 0

    def _outcome(
        self,
        status: str,
        ticket: EvalTicket,
        *,
        result: EvalResult | None = None,
        reason: str = "",
        cache_hit: bool = False,
        promoted: bool = False,
        runs: int = 0,
        **extra: Any,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": status,
            "ticket_id": ticket.ticket_id,
            "reason": reason,
            "runs": runs,
        }
        if result is not None:
            payload["result"] = result
            payload["cache_hit"] = cache_hit
            payload["promoted"] = promoted
        payload.update(extra)
        return payload

    def _classify_run(
        self,
        ticket: EvalTicket,
        res: EvalResult,
        *,
        runs: int,
        samples: list[float] | None = None,
        is_confirm: bool = False,
    ) -> dict[str, Any] | None:
        extra: dict[str, Any] = {}
        if samples is not None:
            extra["samples"] = samples
        if is_confirm:
            extra["peak_updated"] = False
        if res.status == "infra_error":
            tripped, circuit_reason = self._record_infra_error(res.detail)
            return self._outcome(
                "infra_error",
                ticket,
                result=res,
                reason=circuit_reason if tripped else res.detail,
                runs=runs,
                circuit_open=tripped,
                **extra,
            )
        if res.status == "timeout":
            return self._outcome("timeout", ticket, result=res, reason=res.detail, runs=runs, **extra)
        if res.status != "ok" or not res.passed or res.score is None:
            if self.cache is not None:
                self.cache.put(ticket.cache_key, res)
            if is_confirm:
                extra["confirmed"] = False
            return self._outcome(
                res.status,
                ticket,
                result=res,
                reason="confirm_failed_gate" if is_confirm else "invalid_or_failed_gate",
                runs=runs,
                **extra,
            )
        return None

    def _process_ticket(self, ticket: EvalTicket) -> dict[str, Any]:
        with self._cond:
            if self.state.circuit_open:
                return {"status": "circuit_open", "reason": self.state.circuit_reason, "ticket_id": ticket.ticket_id}

        if self.cache is not None:
            cached = self.cache.get(ticket.cache_key)
            if cached is not None:
                return self._outcome(cached.status, ticket, result=cached, cache_hit=True, reason="cache_hit", runs=0)

        now = self.clock()
        with self._cond:
            ok, reason = _check_eval_budget(self.plan, self.state, now=now)
        if not ok:
            return self._outcome("budget_exhausted", ticket, reason=reason, runs=0)

        first = self._run_backend_once(ticket, 0)
        self._record_gpu_eval(now)
        if (early := self._classify_run(ticket, first, runs=1)) is not None:
            if early["status"] not in ("infra_error", "timeout"):
                self._reset_infra_errors()
            return early

        assert first.score is not None
        with self._cond:
            prelim_promote, prelim_peak, prelim_reason = evaluate_promotion(
                self.state, self.plan, first.score, first.complexity
            )

        samples = [first.score]
        if self.plan.confirm_runs > 1 and (prelim_promote or prelim_peak):
            for run_idx in range(1, self.plan.confirm_runs):
                step_now = self.clock()
                with self._cond:
                    ok, budget_reason = _check_eval_budget(self.plan, self.state, now=step_now)
                if not ok:
                    self._reset_infra_errors()
                    return self._outcome(
                        "ok",
                        ticket,
                        result=first,
                        samples=samples,
                        peak_updated=False,
                        confirmed=False,
                        reason=f"confirm_budget_exhausted: {budget_reason}",
                        runs=len(samples),
                    )
                extra = self._run_backend_once(ticket, run_idx)
                self._record_gpu_eval(step_now)
                if (early := self._classify_run(ticket, extra, runs=len(samples) + 1, samples=samples, is_confirm=True)) is not None:
                    if early["status"] not in ("infra_error", "timeout"):
                        self._reset_infra_errors()
                    return early
                assert extra.score is not None
                samples.append(extra.score)
            confirmed_score = aggregate_confirm_scores(samples, self.plan.direction, self.plan.confirm_agg)
            final_result = dataclasses.replace(first, score=confirmed_score)
            with self._cond:
                promote, update_peak, promo_reason = evaluate_promotion(
                    self.state, self.plan, confirmed_score, first.complexity
                )
        else:
            confirmed_score = first.score
            final_result = first
            promote, update_peak, promo_reason = prelim_promote, prelim_peak, prelim_reason

        self._reset_infra_errors()
        with self._cond:
            if update_peak:
                self.state.peak_raw_score = confirmed_score
            if promote:
                self.state.incumbent_score = confirmed_score
                self.state.incumbent_complexity = final_result.complexity
                self.state.incumbent_sha256 = ticket.candidate_sha256
                self.state.incumbent_leg = ticket.leg_id

        if self.cache is not None:
            self.cache.put(ticket.cache_key, final_result)

        return self._outcome(
            "ok",
            ticket,
            result=final_result,
            samples=samples,
            confirmed_score=confirmed_score,
            promoted=promote,
            peak_updated=update_peak,
            confirmed=True,
            reason=promo_reason,
            runs=len(samples),
        )

    def _execute_ticket(self, ticket: EvalTicket) -> dict[str, Any]:
        with self._cond:
            prev_promo = (
                self.state.incumbent_score,
                self.state.incumbent_complexity,
                self.state.incumbent_sha256,
                self.state.incumbent_leg,
                self.state.peak_raw_score,
            )
        try:
            outcome = self._process_ticket(ticket)
        except Exception as exc:
            detail = store.terminal_line(f"{type(exc).__name__}: {exc}")[:512]
            tripped, circuit_reason = self._record_infra_error(detail)
            outcome = self._outcome(
                "infra_error",
                ticket,
                result=_make_eval_result("infra_error", detail_raw=detail),
                reason=circuit_reason if tripped else detail,
                circuit_open=tripped,
                runs=0,
            )
        if self._on_ticket_outcome is not None:
            try:
                self._on_ticket_outcome(ticket, outcome)
            except Exception as exc:
                with self._cond:
                    (
                        self.state.incumbent_score,
                        self.state.incumbent_complexity,
                        self.state.incumbent_sha256,
                        self.state.incumbent_leg,
                        self.state.peak_raw_score,
                    ) = prev_promo
                detail = store.terminal_line(f"outcome_callback: {type(exc).__name__}: {exc}")[:512]
                tripped, circuit_reason = self._record_infra_error(detail)
                outcome = self._outcome(
                    "infra_error",
                    ticket,
                    result=_make_eval_result("infra_error", detail_raw=detail),
                    reason=circuit_reason if tripped else detail,
                    circuit_open=tripped,
                    runs=outcome.get("runs", 0),
                )
        return self._finish_ticket(ticket, outcome)

    def run_one(self) -> dict[str, Any] | None:
        with self._cond:
            ticket = self._pop_next_locked()
        if ticket is None:
            return None
        return self._execute_ticket(ticket)

    def _loop(self) -> None:
        while True:
            with self._cond:
                ticket = self._pop_next_locked()
                while ticket is None and not self._stop:
                    self._cond.wait(timeout=0.1)
                    ticket = self._pop_next_locked()
                if ticket is None and self._stop:
                    return
            assert ticket is not None
            self._execute_ticket(ticket)


# ---- atomic dropbox IPC -----------------------------------------------------

def resolve_climb_workspace(start_dir: str | None = None) -> str:
    if start_dir is None:
        env_ws = os.environ.get("THEBEES_CLIMB_WS")
        if env_ws:
            ws = os.path.abspath(env_ws)
            if not os.path.isdir(ws) or os.path.islink(ws):
                raise FileNotFoundError(f"THEBEES_CLIMB_WS is not a real directory: {ws!r}")
            return ws
    cur = os.path.abspath(start_dir or os.getcwd())
    if os.path.isfile(cur):
        cur = os.path.dirname(cur)
    while True:
        candidate = os.path.join(cur, OUTBOX_DIR_NAME)
        if os.path.isdir(candidate) and not os.path.islink(candidate):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            raise FileNotFoundError(f"could not locate {OUTBOX_DIR_NAME} above {start_dir or os.getcwd()!r}")
        cur = parent


def submit_via_dropbox(
    payload: Mapping[str, Any],
    *,
    leg_ws: str | None = None,
    wait: bool = True,
    poll_interval_s: float = 0.05,
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    ws = os.path.abspath(leg_ws) if leg_ws is not None else resolve_climb_workspace()
    req_id = secrets.token_hex(16)
    validate_req_id(req_id)
    data = json.dumps(dict(payload), allow_nan=False, separators=(",", ":")).encode("utf-8")
    outbox_fd = os.open(os.path.join(ws, OUTBOX_DIR_NAME), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        tmp_name = f"{req_id}.tmp"
        req_name = f"{req_id}.req"
        staging.write_exclusive_nofollow(outbox_fd, tmp_name, data, 0o600)
        try:
            os.replace(tmp_name, req_name, src_dir_fd=outbox_fd, dst_dir_fd=outbox_fd)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=outbox_fd)
            raise
    finally:
        os.close(outbox_fd)

    if not wait:
        return {"status": "submitted", "req_id": req_id}

    inbox_path = os.path.join(ws, INBOX_DIR_NAME)
    reply_name = f"{req_id}.json"
    deadline = time.monotonic() + max(0.0, timeout_s)
    hardlink_retries = 0
    while True:
        inbox_fd = os.open(inbox_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                raw = staging.read_regular_nofollow(inbox_fd, reply_name, max_bytes=MAX_DROPBOX_BYTES)
            except FileNotFoundError:
                raw = None
            except staging.HardLinkError:
                # Transient st_nlink == 2 window between os.link and os.unlink in DropboxServer._write_reply.
                if hardlink_retries < 5:
                    hardlink_retries += 1
                    raw = None
                else:
                    raise
            else:
                with contextlib.suppress(OSError):
                    os.unlink(reply_name, dir_fd=inbox_fd)
        finally:
            os.close(inbox_fd)
        if raw is not None:
            parsed = _parse_strict_json(raw)
            if not isinstance(parsed, dict):
                raise ValueError("dropbox reply must be a JSON object")
            return parsed
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"status": "timeout", "req_id": req_id}
        time.sleep(min(poll_interval_s, remaining))


class DropboxServer:
    """Host-side dropbox consumer enforcing strict dir-fd, regex, size, count, and rate limits."""

    def __init__(
        self,
        handler: Callable[[str, str, dict[str, Any]], dict[str, Any]],
        *,
        max_unread: int = 16,
        max_req_bytes: int = MAX_DROPBOX_BYTES,
        max_reqs_per_minute: int = 60,
        max_reply_bytes: int = MAX_DROPBOX_BYTES,
    ):
        self.handler = handler
        self.max_unread = max_unread
        self.max_req_bytes = max_req_bytes
        self.max_reqs_per_minute = max_reqs_per_minute
        self.max_reply_bytes = max_reply_bytes
        self._leg_history: dict[str, collections.deque[float]] = {}

    def _write_reply(self, inbox_fd: int, req_id: str, reply: Mapping[str, Any]) -> str:
        encoded = json.dumps(dict(reply), allow_nan=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > self.max_reply_bytes:
            encoded = json.dumps(
                {"status": "error", "error": "reply exceeds size cap"},
                separators=(",", ":"),
            ).encode("utf-8")
        tmp_name = f".{req_id}.{secrets.token_hex(4)}.tmp"
        reply_name = f"{req_id}.json"
        wrote_tmp = False
        try:
            staging.write_exclusive_nofollow(inbox_fd, tmp_name, encoded, 0o600)
            wrote_tmp = True
            # os.link publishes complete bytes atomically while failing with FileExistsError on symlinks/collisions.
            os.link(tmp_name, reply_name, src_dir_fd=inbox_fd, dst_dir_fd=inbox_fd, follow_symlinks=False)
        except FileExistsError:
            return "reply_exists"
        finally:
            if wrote_tmp:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name, dir_fd=inbox_fd)
        return "replied"

    def _rate_allowed(self, leg_id: str, now: float) -> bool:
        hist = self._leg_history.setdefault(leg_id, collections.deque())
        cutoff = now - 60.0
        while hist and hist[0] <= cutoff:
            hist.popleft()
        if len(hist) >= self.max_reqs_per_minute:
            return False
        hist.append(now)
        return True

    def poll_once(self, leg_id: str, leg_ws: str, *, now: float | None = None) -> list[dict[str, Any]]:
        ts = time.time() if now is None else now
        outbox_fd = os.open(os.path.join(leg_ws, OUTBOX_DIR_NAME), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            inbox_fd = os.open(os.path.join(leg_ws, INBOX_DIR_NAME), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                matched: list[tuple[int, str, str]] = []
                for name in os.listdir(outbox_fd):
                    m = REQ_FILENAME_RE.fullmatch(name)
                    if m is None:
                        continue
                    try:
                        st = os.stat(name, dir_fd=outbox_fd, follow_symlinks=False)
                        mtime_ns = st.st_mtime_ns
                    except FileNotFoundError:
                        continue
                    matched.append((mtime_ns, name, m.group(1)))
                matched.sort(key=lambda item: (item[0], item[1]))
                events: list[dict[str, Any]] = []
                for _mtime_ns, name, req_id in matched[: self.max_unread]:
                    try:
                        raw = staging.read_regular_nofollow(outbox_fd, name, max_bytes=self.max_req_bytes)
                    except staging.OversizeError as exc:
                        with contextlib.suppress(FileNotFoundError, OSError):
                            os.unlink(name, dir_fd=outbox_fd)
                        if not self._rate_allowed(leg_id, ts):
                            events.append({"req_id": req_id, "status": "rate_limited", "reply_state": "skipped_rate_limited"})
                            continue
                        reply = {"status": "error", "error": store.terminal_line(exc)}
                        reply_state = self._write_reply(inbox_fd, req_id, reply)
                        events.append({"req_id": req_id, "status": "rejected", "reply_state": reply_state})
                        continue
                    except (OSError, ValueError) as exc:
                        with contextlib.suppress(FileNotFoundError, OSError):
                            os.unlink(name, dir_fd=outbox_fd)
                        events.append({"req_id": req_id, "status": "rejected", "error": store.terminal_line(exc)})
                        continue
                    try:
                        os.unlink(name, dir_fd=outbox_fd)
                    except FileNotFoundError:
                        continue
                    if not self._rate_allowed(leg_id, ts):
                        reply = {"status": "rate_limited", "retry_after_s": 60.0}
                        reply_state = self._write_reply(inbox_fd, req_id, reply)
                        events.append({"req_id": req_id, "status": "rate_limited", "reply_state": reply_state})
                        continue
                    try:
                        payload = _parse_strict_json(raw)
                        if not isinstance(payload, dict):
                            raise ValueError("request payload must be a JSON object")
                    except (UnicodeDecodeError, ValueError) as exc:
                        reply = {"status": "error", "error": store.terminal_line(exc)}
                        reply_state = self._write_reply(inbox_fd, req_id, reply)
                        events.append({"req_id": req_id, "status": "rejected", "reply_state": reply_state})
                        continue
                    reply = self.handler(leg_id, req_id, payload)
                    reply_state = self._write_reply(inbox_fd, req_id, reply)
                    events.append({"req_id": req_id, "status": "ok", "reply_state": reply_state, "reply": reply})
                return events
            finally:
                os.close(inbox_fd)
        finally:
            os.close(outbox_fd)


# ---- lane/tier portfolio & redaction ----------------------------------------

def assign_lane_and_tier(
    slot_idx: int,
    total_slots: int,
    wave: int,
    consecutive_stalls: int,
    lanes: Sequence[str],
) -> tuple[str, str]:
    if not _is_real_int(total_slots) or total_slots < 1:
        raise ValueError(f"total_slots must be >= 1: {total_slots!r}")
    if not _is_real_int(slot_idx) or not (0 <= slot_idx < total_slots):
        raise ValueError(f"slot_idx must be in [0, {total_slots}): {slot_idx!r}")
    if not _is_real_int(wave) or wave < 0:
        raise ValueError(f"wave must be >= 0: {wave!r}")
    if not _is_real_int(consecutive_stalls) or consecutive_stalls < 0:
        raise ValueError(f"consecutive_stalls must be >= 0: {consecutive_stalls!r}")
    clean_lanes = [validate_lane_token(lane) for lane in lanes]
    tier = TIERS[(slot_idx + wave + consecutive_stalls) % len(TIERS)]
    if total_slots == 1 or not clean_lanes:
        return "any", tier
    if total_slots >= 3 and slot_idx == total_slots - 1:
        return "any", "bold"
    lane = clean_lanes[(slot_idx + wave + consecutive_stalls) % len(clean_lanes)]
    return lane, tier


def redact_for_referee(text: str, max_chars: int = 280) -> str:
    cleaned = store.terminal_line(text)
    for pattern in _REDACT_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_chars]
