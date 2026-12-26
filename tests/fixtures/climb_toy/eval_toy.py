"""Deterministic toy evaluator writing THEBEES_EVAL_RESULT JSON (no shell)."""

from __future__ import annotations

import importlib.util
import json
import os
import sys


def _load_schedule(candidate_dir: str):
    path = os.path.join(candidate_dir, "schedule.py")
    spec = importlib.util.spec_from_file_location("climb_toy_schedule", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> int:
    heldout = "--heldout" in sys.argv[1:]
    cand_dir = os.environ["THEBEES_CANDIDATE_DIR"]
    result_path = os.environ["THEBEES_EVAL_RESULT"]
    for forbidden in ("THEBEES_REDIS_URL", "SWARM_REDIS_URL", "THEBEES_CLIMB_SECRET", "THEBEES_CLIMB_WS"):
        if forbidden in os.environ:
            raise AssertionError(f"forbidden env leaked into evaluator: {forbidden}")

    mod = _load_schedule(cand_dir)
    if not getattr(mod, "VALID", True):
        payload = {
            "schema": 1,
            "status": "invalid_candidate",
            "pass": False,
            "detail": "toy gate failed",
            "gate_failures": ["valid_flag_false"],
        }
    else:
        score = float(mod.SCORE)
        if heldout:
            score += float(getattr(mod, "HELDOUT_DELTA", 0.0))
        payload = {
            "schema": 1,
            "status": "ok",
            "pass": True,
            "score": score,
            "complexity": int(getattr(mod, "COMPLEXITY", 1)),
            "metrics": {"toy_score": score},
            "detail": "heldout" if heldout else "train",
        }
    with open(result_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
