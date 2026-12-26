import contextlib
import dataclasses
import errno
import fcntl
import json
import math
import os
import stat
import sys
import tempfile
import threading
import time
import unicodedata
import unittest
from unittest import mock

from thebees import climb


def _base_plan(**overrides) -> climb.Plan:
    params = {
        "climb_id": "demo-climb_1",
        "goal": "Reduce latency",
        "mode": "git",
        "base_ref": "ab68c81",
        "keep": ["src/kernel.py"],
        "eval_argv": [sys.executable, "-c", "pass"],
        "direction": "minimize",
    }
    params.update(overrides)
    return climb.Plan(**params)


def _make_ticket(
    ticket_id: str,
    leg_id: str = "leg-1",
    generation: int = 1,
    candidate_dir: str = ".",
    candidate_sha256: str = "sha",
    cache_key: str = "ck",
    backend_state_key: str = "",
) -> climb.EvalTicket:
    return climb.EvalTicket(
        ticket_id=ticket_id,
        leg_id=leg_id,
        generation=generation,
        candidate_dir=candidate_dir,
        candidate_sha256=candidate_sha256,
        cache_key=cache_key,
        backend_state_key=backend_state_key,
    )


class _ScriptedBackend:
    def __init__(self, responses, on_run=None):
        self._responses = list(responses)
        self._on_run = on_run
        self.calls: list[tuple[str, int]] = []
        self._counts: dict[str, int] = {}

    def run(self, ticket, plan, result_path, cancel_file, backend_state_path):
        idx = self._counts.get(ticket.ticket_id, 0)
        self._counts[ticket.ticket_id] = idx + 1
        self.calls.append((ticket.ticket_id, idx))
        if self._on_run is not None:
            self._on_run(ticket, idx)
        item = self._responses.pop(0)
        return item(ticket, idx) if callable(item) else item


class ClimbCoreBaseTest(unittest.TestCase):
    def setUp(self):
        self._env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        os.environ.pop("THEBEES_AGENT", None)
        os.environ.pop("SWARM_AGENT", None)
        self.addCleanup(self._env_patch.stop)
        self.tmp = tempfile.TemporaryDirectory(prefix="thebees-climb-test-")
        self.addCleanup(self.tmp.cleanup)


class ValidationAndPathsTest(ClimbCoreBaseTest):
    def test_validate_ids(self):
        self.assertEqual(climb.validate_climb_id("run-1.a_B"), "run-1.a_B")
        for bad in ("", ".", "..", ".hidden", "../x", "a/b", "a\\b", "a\x00b", "a\n", "x" * 65):
            with self.subTest(climb_id=bad):
                with self.assertRaises(ValueError):
                    climb.validate_climb_id(bad)

        self.assertEqual(climb.validate_lane_token("mem_opt-1"), "mem_opt-1")
        for bad in ("", "Upper", "a b", "a/b", "a\n", "x" * 33):
            with self.subTest(lane=bad):
                with self.assertRaises(ValueError):
                    climb.validate_lane_token(bad)

        self.assertEqual(climb.validate_req_id("a" * 16), "a" * 16)
        self.assertEqual(climb.validate_req_id("0123456789abcdef" * 2), "0123456789abcdef" * 2)
        for bad in ("", "a" * 15, "a" * 33, "A" * 16, "g" * 16, "a" * 16 + "\n"):
            with self.subTest(req_id=bad):
                with self.assertRaises(ValueError):
                    climb.validate_req_id(bad)

    def test_validate_keep_path(self):
        self.assertEqual(climb.validate_keep_path("./src//kernel.py"), "src/kernel.py")
        self.assertEqual(climb.validate_keep_path("Pkg/Mod.py"), "Pkg/Mod.py")

        decomposed = unicodedata.normalize("NFD", "nohup.out")
        for bad in (
            "",
            ".",
            "..",
            "/etc/passwd",
            "a/../b",
            "../a",
            "a\\b",
            "a\x00b",
            "a\nb",
            ".git/config",
            ".GIT/HEAD",
            ".climb_outbox/x",
            ".CLIMB_INBOX/y",
            "RESULTS.TSV",
            "Runner.Exit",
            ".claude/settings.json",
            ".nanocode/x",
            ".agents/skill.md",
            ".thebees/state",
            decomposed,
        ):
            with self.subTest(keep=bad):
                with self.assertRaises(ValueError):
                    climb.validate_keep_path(bad)

    def test_climb_dir_honors_state_env_and_explicit_root(self):
        custom = os.path.join(self.tmp.name, "state")
        with mock.patch.dict(os.environ, {"THEBEES_STATE_DIR": custom}):
            self.assertEqual(climb.climb_dir("c1"), os.path.join(custom, ".climbs", "c1"))
        xdg = os.path.join(self.tmp.name, "xdg")
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": xdg}, clear=False):
            os.environ.pop("THEBEES_STATE_DIR", None)
            self.assertEqual(climb.climb_dir("c2"), os.path.join(xdg, "thebees", ".climbs", "c2"))
        explicit = os.path.join(self.tmp.name, "explicit")
        self.assertEqual(climb.climb_dir("c3", state_root=explicit), os.path.join(explicit, ".climbs", "c3"))

    def test_plan_validation_and_hash(self):
        p1 = _base_plan(keep=["b.py", "a.py"], lanes=["mem", "kernel"])
        p2 = climb.Plan.from_dict({**p1.to_dict(), "keep": ["./a.py", "b.py"]})
        self.assertEqual(p1.plan_hash(), p2.plan_hash())

        p3 = _base_plan(keep=["b.py", "a.py"], lanes=["mem", "kernel"], eval_argv=[sys.executable, "-c", "print(1)"])
        self.assertNotEqual(p1.plan_hash(), p3.plan_hash())

        base = p1.to_dict()
        bad_cases = [
            {**base, "schema": True},
            {**base, "schema": 2},
            {**base, "mode": "other"},
            {**base, "direction": "sideways"},
            {**base, "keep": []},
            {**base, "keep": ["a.py", "./a.py"]},
            {**base, "keep": ["a.py", "A.py"]},
            {**base, "eval_argv": "python -c pass"},
            {**base, "eval_argv": []},
            {**base, "backend_cmd": "sh"},
            {**base, "jitter_floor": True},
            {**base, "jitter_floor": -0.1},
            {**base, "jitter_floor": math.nan},
            {**base, "max_wall_minutes": math.inf},
            {**base, "max_wall_minutes": 0},
            {**base, "leg_quiet_timeout_secs": 86401},
            {**base, "leg_hard_timeout_secs": 100000},
            {**base, "max_gpu_evals": True},
            {**base, "max_gpu_evals": -1},
            {**base, "max_queued": 0},
            {**base, "confirm_runs": False},
            {**base, "confirm_agg": "mean"},
            {**base, "lanes": ["BAD-LANE"]},
            {**base, "lanes": ["dup", "dup"]},
            {**base, "plateau_threshold": 101},
            {**base, "build_cache": "global"},
            {**base, "base_ref": "--exec=bad"},
            {**base, "extra_field": 1},
        ]
        for bad in bad_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    climb.Plan.from_dict(bad)


class EvalResultParsingTest(ClimbCoreBaseTest):
    def test_parse_eval_result_valid_and_sanitizes(self):
        raw = json.dumps(
            {
                "schema": 1,
                "status": "ok",
                "pass": True,
                "score": 1.25,
                "complexity": 42,
                "metrics": {"lat_ms": 1.25, "mem_mb": 10},
                "detail": "ok\x1b[31m\nnext",
                "gate_failures": ["g1\n\x1b[0m"],
            }
        ).encode("utf-8")
        res = climb.parse_eval_result(raw)
        self.assertEqual(res.status, "ok")
        self.assertTrue(res.passed)
        self.assertEqual(res.score, 1.25)
        self.assertEqual(res.complexity, 42.0)
        self.assertEqual(res.metrics, {"lat_ms": 1.25, "mem_mb": 10.0})
        self.assertNotIn("\n", res.detail)
        self.assertNotIn("\x1b", res.detail)
        self.assertIn("\n", res.detail_raw)
        self.assertNotIn("\n", res.gate_failures[0])
        self.assertIn("\n", res.gate_failures_raw[0])

    def test_parse_eval_result_rejects_bad_inputs(self):
        bad_payloads = [
            b'{"schema":1,"status":"ok","pass":true,"score":1.0,"score":2.0}',
            b'{"schema":1,"status":"ok","pass":true,"score":NaN}',
            b'{"schema":1,"status":"ok","pass":true,"score":Infinity}',
            b'{"schema":1,"status":"ok","pass":true,"score":-Infinity}',
            b'{"schema":1,"status":"ok","pass":true,"score":true}',
            b'{"schema":1,"status":"ok","pass":true,"score":1.0,"complexity":true}',
            b'{"schema":1,"status":"ok","pass":true,"score":1.0,"complexity":-1}',
            b'{"schema":1,"status":"ok","pass":true,"score":1.0,"complexity":1.5}',
            b'{"schema":1,"status":"ok","pass":true,"score":1.0,"metrics":[]}',
            b'{"schema":1,"status":"ok","pass":true,"score":1.0,"metrics":{"a":false}}',
            b'{"schema":1,"status":"ok","pass":true,"score":1.0,"metrics":{"a":NaN}}',
            b'{"schema":true,"status":"ok","pass":true,"score":1.0}',
            b'{"schema":2,"status":"ok","pass":true,"score":1.0}',
            b'{"schema":1,"status":"bogus"}',
            b'{"schema":1,"status":"ok","pass":true}',
            b'{"schema":1,"status":"ok","pass":1,"score":1.0}',
            b'[]',
        ]
        for raw in bad_payloads:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    climb.parse_eval_result(raw)

    def test_read_eval_result_file_security(self):
        good = os.path.join(self.tmp.name, "good.json")
        with open(good, "wb") as f:
            f.write(b'{"schema":1,"status":"ok","pass":true,"score":3.5}')
        self.assertEqual(climb.read_eval_result_file(good).score, 3.5)

        sym = os.path.join(self.tmp.name, "sym.json")
        os.symlink(good, sym)
        with self.assertRaises(OSError) as ctx:
            climb.read_eval_result_file(sym)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)

        hard = os.path.join(self.tmp.name, "hard.json")
        os.link(good, hard)
        with self.assertRaises(ValueError):
            climb.read_eval_result_file(hard)

        fifo = os.path.join(self.tmp.name, "pipe.json")
        os.mkfifo(fifo)
        with self.assertRaises(ValueError):
            climb.read_eval_result_file(fifo)

        big = os.path.join(self.tmp.name, "big.json")
        with open(big, "wb") as f:
            f.write(b'{"schema":1,"status":"infra_error","detail":"' + b"x" * 200 + b'"}')
        with self.assertRaises(ValueError):
            climb.read_eval_result_file(big, max_bytes=128)


class PromotionAndCacheTest(ClimbCoreBaseTest):
    def test_is_better_and_aggregate(self):
        self.assertTrue(climb.is_better("minimize", 1.0, 2.0))
        self.assertFalse(climb.is_better("minimize", 2.0, 2.0))
        self.assertTrue(climb.is_better("maximize", 2.0, 1.0))
        self.assertFalse(climb.is_better("maximize", 1.0, 1.0))

        self.assertEqual(climb.aggregate_confirm_scores([1.0, 99.0, 2.0], "maximize", "median"), 2.0)
        self.assertEqual(climb.aggregate_confirm_scores([1.0, 99.0, 2.0], "maximize", "worst"), 1.0)
        self.assertEqual(climb.aggregate_confirm_scores([1.0, 99.0, 2.0], "minimize", "worst"), 99.0)
        with self.assertRaises(ValueError):
            climb.aggregate_confirm_scores([True, 1.0], "minimize", "median")

    def test_peak_raw_prevents_downward_ratchet(self):
        plan = _base_plan(direction="maximize", jitter_floor=0.05)
        state = climb.ClimbState()

        promote, update_peak, reason = climb.evaluate_promotion(state, plan, 10.0, 100.0)
        self.assertEqual((promote, update_peak, reason), (True, True, "initial_incumbent"))
        state.incumbent_score = 10.0
        state.incumbent_complexity = 100.0
        state.peak_raw_score = 10.0

        promote, update_peak, reason = climb.evaluate_promotion(state, plan, 9.96, 80.0)
        self.assertEqual((promote, update_peak, reason), (True, False, "simplicity_within_jitter"))
        state.incumbent_score = 9.96
        state.incumbent_complexity = 80.0

        promote, update_peak, reason = climb.evaluate_promotion(state, plan, 9.92, 60.0)
        self.assertEqual((promote, update_peak, reason), (False, False, "not_better"))

        promote, update_peak, reason = climb.evaluate_promotion(state, plan, 10.5, 120.0)
        self.assertEqual((promote, update_peak, reason), (True, True, "strict_improvement"))

    def test_hash_candidate_and_backend_fingerprint_invalidation(self):
        cand = os.path.join(self.tmp.name, "cand")
        os.makedirs(os.path.join(cand, "src"))
        target = os.path.join(cand, "src", "kernel.py")
        with open(target, "wb") as f:
            f.write(b"v1")
        h1 = climb.hash_candidate_files(cand, ["src/kernel.py"])
        with open(target, "wb") as f:
            f.write(b"v2")
        h2 = climb.hash_candidate_files(cand, ["src/kernel.py"])
        self.assertNotEqual(h1, h2)

        fp_file = os.path.join(self.tmp.name, "fp.txt")
        with open(fp_file, "w", encoding="utf-8") as f:
            f.write("driver-1")
        plan = _base_plan(
            fingerprint_cmd=[
                sys.executable,
                "-c",
                "import os, sys; assert 'THEBEES_CLIMB_SECRET' not in os.environ; print(open(sys.argv[1]).read())",
                fp_file,
            ]
        )
        with mock.patch.dict(os.environ, {"THEBEES_CLIMB_SECRET": "nope"}):
            fp1 = climb.compute_backend_fingerprint(plan, cand)
        with open(fp_file, "w", encoding="utf-8") as f:
            f.write("driver-2")
        fp2 = climb.compute_backend_fingerprint(plan, cand)
        self.assertNotEqual(fp1, fp2)

        k1 = climb.cache_key(plan.plan_hash(), plan.base_ref, fp1, h1)
        k2 = climb.cache_key(plan.plan_hash(), plan.base_ref, fp2, h1)
        k3 = climb.cache_key(plan.plan_hash(), "other-ref", fp1, h1)
        self.assertEqual(len({k1, k2, k3}), 3)

        slow_plan = _base_plan(fingerprint_cmd=[sys.executable, "-c", "import time; time.sleep(5)"])
        with self.assertRaises(TimeoutError):
            climb.compute_backend_fingerprint(slow_plan, cand, timeout_s=0.1)

        noisy_plan = _base_plan(fingerprint_cmd=[sys.executable, "-c", "print('x' * 70000)"])
        with self.assertRaises(RuntimeError):
            climb.compute_backend_fingerprint(noisy_plan, cand, max_output_bytes=1024)

    def test_eval_cache_skips_infra_and_quarantines_truncated_tail(self):
        warnings: list[str] = []
        cache_dir = os.path.join(self.tmp.name, "cache")
        cache_path = os.path.join(cache_dir, "evals.jsonl")
        cache = climb.EvalCache(cache_path, lock_timeout_s=0.2, warn_fn=warnings.append)

        ok_res = climb.EvalResult(status="ok", score=1.5, passed=True, complexity=10)
        inv_res = climb.EvalResult(status="invalid_candidate", passed=False, detail="bad")
        infra_res = climb.EvalResult(status="infra_error", detail="gpu gone")
        to_res = climb.EvalResult(status="timeout", detail="slow")

        self.assertTrue(cache.put("k-ok", ok_res))
        self.assertTrue(cache.put("k-inv", inv_res))
        self.assertFalse(cache.put("k-infra", infra_res))
        self.assertFalse(cache.put("k-to", to_res))
        self.assertEqual(stat.S_IMODE(os.stat(cache_path).st_mode), 0o600)

        self.assertEqual(cache.get("k-ok").score, 1.5)
        self.assertEqual(cache.get("k-inv").status, "invalid_candidate")
        self.assertIsNone(cache.get("k-infra"))
        self.assertIsNone(cache.get("k-to"))

        with open(cache_path, "ab") as f:
            f.write(b'{"key":"k-trunc","result":{"schema":1')
        self.assertEqual(cache.get("k-ok").score, 1.5)
        self.assertTrue(any("truncated" in w for w in warnings))
        self.assertTrue(cache.put("k-after", climb.EvalResult(status="ok", score=0.9, passed=True)))
        self.assertEqual(cache.get("k-after").score, 0.9)
        self.assertTrue(any(n.startswith("evals.jsonl.quarantine.") for n in os.listdir(cache_dir)))

        lock_fd = os.open(cache_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(TimeoutError):
                cache.get("k-ok")
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)


class EvalQueueTest(ClimbCoreBaseTest):
    def test_fifo_max_queued_and_one_per_leg_and_cancel(self):
        order: list[str] = []
        plan = _base_plan(max_queued=2, max_gpu_evals=10)
        state = climb.ClimbState()
        backend = _ScriptedBackend(
            [climb.EvalResult(status="ok", score=float(i), passed=True) for i in range(1, 5)],
            on_run=lambda ticket, idx: order.append(ticket.ticket_id),
        )
        queue = climb.EvalQueue(plan, state, backend, work_dir=os.path.join(self.tmp.name, "q"))

        self.assertEqual(queue.enqueue(_make_ticket("../evil", leg_id="l1", generation=1))["status"], "invalid_ticket_id")
        self.assertEqual(queue.enqueue(_make_ticket("t1", leg_id="l1", generation=1))["status"], "queued")
        self.assertEqual(queue.enqueue(_make_ticket("t1b", leg_id="l1", generation=1))["status"], "leg_busy")
        self.assertEqual(queue.enqueue(_make_ticket("t2", leg_id="l2", generation=1))["status"], "queued")
        full = queue.enqueue(_make_ticket("t3", leg_id="l3", generation=1))
        self.assertEqual(full["status"], "queue_full")
        self.assertIn("retry_after_s", full)

        self.assertEqual(queue.cancel_leg_unstarted("l2", generation=99), [])
        self.assertEqual(queue.cancel_leg_unstarted("l2", generation=1), ["t2"])
        self.assertEqual(queue.wait("t2", timeout_s=0.1)["status"], "cancelled")
        self.assertEqual(queue.enqueue(_make_ticket("t3", leg_id="l3", generation=2))["status"], "queued")

        queue.run_one()
        queue.run_one()
        self.assertEqual(order, ["t1", "t3"])

    def test_leg_busy_while_active_and_loop_survives_exception(self):
        started = threading.Event()
        release = threading.Event()
        plan = _base_plan(max_queued=2, max_gpu_evals=10, infra_error_limit=5)
        state = climb.ClimbState()

        class BlockingBackend:
            def __init__(self):
                self.n = 0

            def run(self, ticket, plan, result_path, cancel_file, backend_state_path):
                self.n += 1
                if self.n == 1:
                    started.set()
                    release.wait(timeout=5.0)
                    raise OSError(28, "No space left on device")
                return climb.EvalResult(status="ok", score=4.0, passed=True)

        queue = climb.EvalQueue(plan, state, BlockingBackend(), work_dir=os.path.join(self.tmp.name, "q_exc"))
        queue.start()
        try:
            self.assertEqual(queue.enqueue(_make_ticket("a1", leg_id="l1"))["status"], "queued")
            self.assertTrue(started.wait(timeout=2.0))
            self.assertEqual(queue.enqueue(_make_ticket("a2", leg_id="l1"))["status"], "leg_busy")
            release.set()
            out1 = queue.wait("a1", timeout_s=5.0)
            self.assertEqual(out1["status"], "infra_error")
            self.assertTrue(queue._thread.is_alive())
            self.assertEqual(queue.enqueue(_make_ticket("a3", leg_id="l1", cache_key="ck3"))["status"], "queued")
            out2 = queue.wait("a3", timeout_s=5.0)
            self.assertEqual(out2["status"], "ok")
        finally:
            queue.stop()

    def test_confirm_infra_error_trips_circuit_and_budget_gate(self):
        plan = _base_plan(confirm_runs=2, infra_error_limit=2, max_gpu_evals=10)
        state = climb.ClimbState()
        backend = _ScriptedBackend([
            climb.EvalResult(status="ok", score=5.0, passed=True),
            climb.EvalResult(status="infra_error", detail="gpu crash r1"),
            climb.EvalResult(status="ok", score=4.0, passed=True),
            climb.EvalResult(status="infra_error", detail="gpu crash r1b"),
        ])
        queue = climb.EvalQueue(plan, state, backend, work_dir=os.path.join(self.tmp.name, "q_cinf"))
        queue.enqueue(_make_ticket("ci1", leg_id="l1", cache_key="ckci1"))
        r1 = queue.run_one()
        self.assertEqual(r1["status"], "infra_error")
        self.assertEqual(state.consecutive_infra_errors, 1)
        queue.enqueue(_make_ticket("ci2", leg_id="l1", cache_key="ckci2"))
        r2 = queue.run_one()
        self.assertTrue(r2["circuit_open"])
        self.assertTrue(state.circuit_open)

        plan_bud = _base_plan(confirm_runs=3, max_gpu_evals=2)
        state_bud = climb.ClimbState()
        be_bud = _ScriptedBackend([
            climb.EvalResult(status="ok", score=5.0, passed=True),
            climb.EvalResult(status="ok", score=5.0, passed=True),
        ])
        q_bud = climb.EvalQueue(plan_bud, state_bud, be_bud, work_dir=os.path.join(self.tmp.name, "q_cbud"))
        q_bud.enqueue(_make_ticket("cb1", leg_id="l1", cache_key="ckcb1"))
        rb = q_bud.run_one()
        self.assertFalse(rb["promoted"])
        self.assertFalse(rb["confirmed"])
        self.assertTrue(rb["reason"].startswith("confirm_budget_exhausted"))

    def test_synchronous_confirm_runs_no_deadlock_and_spike_proof(self):
        plan = _base_plan(direction="maximize", confirm_runs=3, confirm_agg="median", max_gpu_evals=10, max_queued=1)
        state = climb.ClimbState()
        cache = climb.EvalCache(os.path.join(self.tmp.name, "qcache", "evals.jsonl"))
        thread_ids: list[int] = []
        responses = [
            climb.EvalResult(status="ok", score=10.0, passed=True, complexity=10),
            climb.EvalResult(status="ok", score=10.0, passed=True, complexity=10),
            climb.EvalResult(status="ok", score=10.0, passed=True, complexity=10),
            climb.EvalResult(status="ok", score=100.0, passed=True, complexity=10),
            climb.EvalResult(status="ok", score=5.0, passed=True, complexity=10),
            climb.EvalResult(status="ok", score=5.0, passed=True, complexity=10),
        ]
        backend = _ScriptedBackend(responses, on_run=lambda t, i: thread_ids.append(threading.get_ident()))
        queue = climb.EvalQueue(plan, state, backend, cache=cache, work_dir=os.path.join(self.tmp.name, "q2"))
        queue.start()
        try:
            queue.enqueue(_make_ticket("t1", leg_id="l1", cache_key="k1"))
            out1 = queue.wait("t1", timeout_s=5.0)
            self.assertTrue(out1["promoted"])
            self.assertEqual(out1["confirmed_score"], 10.0)
            self.assertEqual(state.gpu_evals_used, 3)

            queue.enqueue(_make_ticket("t2", leg_id="l1", cache_key="k2"))
            out2 = queue.wait("t2", timeout_s=5.0)
            self.assertFalse(out2["promoted"])
            self.assertFalse(out2["peak_updated"])
            self.assertEqual(out2["confirmed_score"], 5.0)
            self.assertEqual(state.peak_raw_score, 10.0)
            self.assertEqual(state.incumbent_score, 10.0)
            self.assertEqual(state.gpu_evals_used, 6)
            self.assertEqual(len(set(thread_ids)), 1)

            queue.enqueue(_make_ticket("t3", leg_id="l1", cache_key="k1"))
            out3 = queue.wait("t3", timeout_s=5.0)
            self.assertTrue(out3["cache_hit"])
            self.assertEqual(out3["runs"], 0)
            self.assertEqual(state.gpu_evals_used, 6)
        finally:
            queue.stop()

    def test_circuit_breaker_and_no_infra_caching(self):
        plan = _base_plan(infra_error_limit=2, max_gpu_evals=10)
        state = climb.ClimbState()
        cache = climb.EvalCache(os.path.join(self.tmp.name, "cbcache", "evals.jsonl"))
        backend = _ScriptedBackend(
            [
                climb.EvalResult(status="infra_error", detail="oom1"),
                climb.EvalResult(status="infra_error", detail="oom2"),
            ]
        )
        queue = climb.EvalQueue(plan, state, backend, cache=cache, work_dir=os.path.join(self.tmp.name, "q3"))
        queue.enqueue(_make_ticket("e1", leg_id="l1", cache_key="ke1"))
        r1 = queue.run_one()
        self.assertFalse(r1["circuit_open"])
        self.assertIsNone(cache.get("ke1"))

        queue.enqueue(_make_ticket("e2", leg_id="l1", cache_key="ke2"))
        r2 = queue.run_one()
        self.assertTrue(r2["circuit_open"])
        self.assertTrue(state.circuit_open)
        self.assertIsNone(cache.get("ke2"))
        self.assertEqual(queue.enqueue(_make_ticket("e3", leg_id="l2", cache_key="ke3"))["status"], "circuit_open")


class BackendsTest(ClimbCoreBaseTest):
    def test_local_backend_argv_env_and_timeout_killpg(self):
        cand = os.path.join(self.tmp.name, "cand")
        os.makedirs(cand)
        script = (
            "import json, os; "
            "assert 'THEBEES_REDIS_URL' not in os.environ; "
            "assert 'SWARM_REDIS_URL' not in os.environ; "
            "assert 'THEBEES_CLIMB_TOKEN' not in os.environ; "
            "open(os.environ['THEBEES_EVAL_RESULT'], 'w').write(json.dumps({"
            "'schema':1,'status':'ok','pass':True,'score':2.5,"
            "'detail': os.environ['THEBEES_TICKET_ID']}))"
        )
        plan = _base_plan(eval_argv=[sys.executable, "-c", script], eval_timeout_secs=5.0)
        ticket = _make_ticket("tk-42", candidate_dir=cand)
        with mock.patch.dict(
            os.environ,
            {
                "THEBEES_REDIS_URL": "redis://secret",
                "SWARM_REDIS_URL": "redis://legacy",
                "THEBEES_CLIMB_TOKEN": "topsecret",
            },
        ):
            res = climb.LocalBackend().run(
                ticket,
                plan,
                os.path.join(self.tmp.name, "res.json"),
                os.path.join(self.tmp.name, "cancel"),
                os.path.join(self.tmp.name, "bstate.json"),
            )
        self.assertEqual(res.status, "ok")
        self.assertTrue(res.passed)
        self.assertEqual(res.score, 2.5)
        self.assertEqual(res.detail, "tk-42")

        pid_file = os.path.join(self.tmp.name, "grandchild.pid")
        spawn_code = (
            "import subprocess, sys, time; "
            f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            f"open({pid_file!r}, 'w').write(str(p.pid)); "
            "time.sleep(30)"
        )
        slow_plan = _base_plan(eval_argv=[sys.executable, "-c", spawn_code], eval_timeout_secs=0.4)
        to_res = climb.LocalBackend().run(
            ticket,
            slow_plan,
            os.path.join(self.tmp.name, "res2.json"),
            os.path.join(self.tmp.name, "cancel2"),
            os.path.join(self.tmp.name, "bstate2.json"),
        )
        self.assertEqual(to_res.status, "timeout")
        deadline = time.monotonic() + 2.0
        with open(pid_file, encoding="utf-8") as f:
            gpid = int(f.read().strip())
        while time.monotonic() < deadline:
            try:
                os.kill(gpid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            with contextlib.suppress(ProcessLookupError):
                os.kill(gpid, 9)
            self.fail(f"grandchild pid {gpid} survived killpg")

    def test_subprocess_backend_validates_backend_state(self):
        cand = os.path.join(self.tmp.name, "cand2")
        os.makedirs(cand)
        ok_script = (
            "import json, os; "
            "open(os.environ['THEBEES_BACKEND_STATE'], 'w').write(json.dumps({'studio_job_id':'123456'})); "
            "open(os.environ['THEBEES_EVAL_RESULT'], 'w').write(json.dumps({'schema':1,'status':'ok','pass':True,'score':1.0}))"
        )
        backend = climb.SubprocessBackend()
        plan = _base_plan(backend_cmd=[sys.executable, "-c", ok_script])
        res = backend.run(
            _make_ticket("sub1", candidate_dir=cand),
            plan,
            os.path.join(self.tmp.name, "sr1.json"),
            os.path.join(self.tmp.name, "sc1"),
            os.path.join(self.tmp.name, "sb1.json"),
        )
        self.assertEqual(res.status, "ok")
        self.assertEqual(climb.validate_backend_state_file(os.path.join(self.tmp.name, "sb1.json"))["studio_job_id"], "123456")

        bad_script = (
            "import json, os; "
            "open(os.environ['THEBEES_BACKEND_STATE'], 'w').write(json.dumps({'studio_job_id':'12;rm'})); "
            "open(os.environ['THEBEES_EVAL_RESULT'], 'w').write(json.dumps({'schema':1,'status':'ok','pass':True,'score':1.0}))"
        )
        bad_plan = _base_plan(backend_cmd=[sys.executable, "-c", bad_script])
        res_bad = backend.run(
            _make_ticket("sub2", candidate_dir=cand),
            bad_plan,
            os.path.join(self.tmp.name, "sr2.json"),
            os.path.join(self.tmp.name, "sc2"),
            os.path.join(self.tmp.name, "sb2.json"),
        )
        self.assertEqual(res_bad.status, "infra_error")

        real_state = os.path.join(self.tmp.name, "real_state.json")
        with open(real_state, "w", encoding="utf-8") as f:
            f.write('{"studio_job_id":"77"}')
        sym_state = os.path.join(self.tmp.name, "sym_state.json")
        os.symlink(real_state, sym_state)
        res_sym = backend.run(
            _make_ticket("sub3", candidate_dir=cand),
            plan,
            os.path.join(self.tmp.name, "sr3.json"),
            os.path.join(self.tmp.name, "sc3"),
            sym_state,
        )
        self.assertEqual(res_sym.status, "infra_error")

        nz_script = (
            "import json, os, sys; "
            "open(os.environ['THEBEES_EVAL_RESULT'], 'w').write(json.dumps({'schema':1,'status':'ok','pass':True,'score':1.0})); "
            "sys.exit(2)"
        )
        res_nz = climb.LocalBackend().run(
            _make_ticket("nz1", candidate_dir=cand),
            _base_plan(eval_argv=[sys.executable, "-c", nz_script]),
            os.path.join(self.tmp.name, "nr1.json"),
            os.path.join(self.tmp.name, "nc1"),
            os.path.join(self.tmp.name, "nb1.json"),
        )
        self.assertEqual(res_nz.status, "infra_error")


class DropboxIPCTest(ClimbCoreBaseTest):
    def _make_ws(self, name: str = "legws") -> tuple[str, str, str]:
        ws = os.path.join(self.tmp.name, name)
        outbox = os.path.join(ws, climb.OUTBOX_DIR_NAME)
        inbox = os.path.join(ws, climb.INBOX_DIR_NAME)
        os.makedirs(outbox, mode=0o700)
        os.makedirs(inbox, mode=0o700)
        return ws, outbox, inbox

    def test_roundtrip_and_workspace_walk(self):
        ws, outbox, inbox = self._make_ws()
        nested = os.path.join(ws, "a", "b")
        os.makedirs(nested)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("THEBEES_CLIMB_WS", None)
            self.assertEqual(climb.resolve_climb_workspace(nested), os.path.abspath(ws))

        seen: list[tuple[str, str, dict]] = []
        server = climb.DropboxServer(lambda leg, rid, body: (seen.append((leg, rid, body)) or {"status": "ok", "echo": body["x"]}))
        submitted = climb.submit_via_dropbox({"x": 7}, leg_ws=ws, wait=False)
        req_id = submitted["req_id"]
        self.assertTrue(os.path.exists(os.path.join(outbox, f"{req_id}.req")))

        events = server.poll_once("leg-1", ws, now=100.0)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["reply_state"], "replied")
        self.assertFalse(os.path.exists(os.path.join(outbox, f"{req_id}.req")))
        self.assertEqual(seen[0][2], {"x": 7})

        reply_path = os.path.join(inbox, f"{req_id}.json")
        self.assertEqual(stat.S_IMODE(os.stat(reply_path).st_mode), 0o600)
        with open(reply_path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"status": "ok", "echo": 7})

        def poller():
            for _ in range(50):
                if server.poll_once("leg-1", ws, now=101.0):
                    return
                time.sleep(0.01)

        t = threading.Thread(target=poller, daemon=True)
        t.start()
        reply = climb.submit_via_dropbox({"x": 9}, leg_ws=ws, wait=True, poll_interval_s=0.01, timeout_s=2.0)
        t.join(timeout=2.0)
        self.assertEqual(reply, {"status": "ok", "echo": 9})

    def test_rejects_invalid_stems_symlinks_and_o_excl_collision(self):
        ws, outbox, inbox = self._make_ws("secws")
        handled: list[str] = []
        server = climb.DropboxServer(lambda leg, rid, body: (handled.append(rid) or {"status": "ok"}))

        with open(os.path.join(outbox, "not-a-hex-id.req"), "w", encoding="utf-8") as f:
            f.write('{"x":1}')
        with open(os.path.join(outbox, "A" * 16 + ".req"), "w", encoding="utf-8") as f:
            f.write('{"x":1}')

        secret = os.path.join(self.tmp.name, "secret.json")
        with open(secret, "w", encoding="utf-8") as f:
            f.write('{"x":1}')
        sym_id = "b" * 16
        os.symlink(secret, os.path.join(outbox, f"{sym_id}.req"))

        coll_id = "c" * 16
        with open(os.path.join(outbox, f"{coll_id}.req"), "w", encoding="utf-8") as f:
            f.write('{"x":2}')
        planted = os.path.join(self.tmp.name, "victim.txt")
        with open(planted, "w", encoding="utf-8") as f:
            f.write("untouched")
        os.symlink(planted, os.path.join(inbox, f"{coll_id}.json"))

        events = server.poll_once("leg-1", ws, now=100.0)
        by_id = {e["req_id"]: e for e in events}
        self.assertEqual(by_id[sym_id]["status"], "rejected")
        self.assertFalse(os.path.lexists(os.path.join(outbox, f"{sym_id}.req")))
        self.assertNotIn(sym_id, handled)
        self.assertEqual(by_id[coll_id]["reply_state"], "reply_exists")
        with open(planted, encoding="utf-8") as f:
            self.assertEqual(f.read(), "untouched")

        bad_ws = os.path.join(self.tmp.name, "badws")
        os.makedirs(bad_ws)
        os.symlink(outbox, os.path.join(bad_ws, climb.OUTBOX_DIR_NAME))
        os.makedirs(os.path.join(bad_ws, climb.INBOX_DIR_NAME))
        with self.assertRaises(OSError) as ctx:
            server.poll_once("leg-1", bad_ws, now=100.0)
        self.assertIn(ctx.exception.errno, (errno.ELOOP, errno.ENOTDIR))

    def test_dropbox_caps_and_rate_limit(self):
        ws, outbox, _ = self._make_ws("capws")
        server = climb.DropboxServer(lambda leg, rid, body: {"status": "ok"}, max_unread=2, max_reqs_per_minute=1, max_req_bytes=32)
        for ch in ("1", "2", "3"):
            with open(os.path.join(outbox, ch * 16 + ".req"), "w", encoding="utf-8") as f:
                f.write('{"a":1}')
        events = server.poll_once("leg-1", ws, now=200.0)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["status"], "ok")
        self.assertEqual(events[1]["status"], "rate_limited")

        ws_big, outbox_big, _ = self._make_ws("bigws")
        big_id = "d" * 16
        with open(os.path.join(outbox_big, f"{big_id}.req"), "w", encoding="utf-8") as f:
            f.write("{" + '"a":"' + "z" * 100 + '"}')
        ev_big = server.poll_once("leg-2", ws_big, now=200.0)
        by_id = {e["req_id"]: e for e in ev_big}
        self.assertEqual(by_id[big_id]["status"], "rejected")
        self.assertFalse(os.path.exists(os.path.join(outbox_big, f"{big_id}.req")))

        # Rate limit skips writing a reply file for OversizeError too.
        big_id2 = "e" * 16
        with open(os.path.join(outbox_big, f"{big_id2}.req"), "w", encoding="utf-8") as f:
            f.write("{" + '"a":"' + "z" * 100 + '"}')
        ev_big2 = server.poll_once("leg-2", ws_big, now=200.0)
        self.assertEqual(ev_big2[0]["status"], "rate_limited")
        self.assertEqual(ev_big2[0]["reply_state"], "skipped_rate_limited")
        self.assertFalse(os.path.exists(os.path.join(ws_big, climb.INBOX_DIR_NAME, f"{big_id2}.json")))

        # Oldest mtime is served before newer low-hex names (prevents lexicographic starvation).
        ws2, outbox2, _ = self._make_ws("mtimews")
        srv2 = climb.DropboxServer(lambda leg, rid, body: {"status": "ok"}, max_unread=1, max_reqs_per_minute=10)
        low_path = os.path.join(outbox2, "0" * 16 + ".req")
        high_path = os.path.join(outbox2, "f" * 16 + ".req")
        with open(low_path, "w", encoding="utf-8") as f:
            f.write('{"a":1}')
        with open(high_path, "w", encoding="utf-8") as f:
            f.write('{"a":2}')
        os.utime(high_path, (1000, 1000))
        os.utime(low_path, (2000, 2000))
        ev_order = srv2.poll_once("leg-1", ws2, now=200.0)
        self.assertEqual(ev_order[0]["req_id"], "f" * 16)


class PortfolioAndRedactionTest(ClimbCoreBaseTest):
    def test_lane_and_tier_assignment(self):
        lanes = ["memory", "kernel", "scheduler"]
        w0 = [climb.assign_lane_and_tier(i, 3, wave=0, consecutive_stalls=0, lanes=lanes) for i in range(3)]
        self.assertEqual(w0[2], ("any", "bold"))
        self.assertEqual(len({w0[0][0], w0[1][0]}), 2)
        self.assertEqual([w0[0][1], w0[1][1], w0[2][1]], ["tight", "medium", "bold"])

        w1 = [climb.assign_lane_and_tier(i, 3, wave=0, consecutive_stalls=1, lanes=lanes) for i in range(3)]
        self.assertNotEqual(w1[0][0], w0[0][0])
        self.assertEqual(w1[2], ("any", "bold"))

        self.assertEqual(climb.assign_lane_and_tier(0, 1, wave=0, consecutive_stalls=0, lanes=lanes), ("any", "tight"))
        self.assertEqual(climb.assign_lane_and_tier(1, 3, wave=1, consecutive_stalls=0, lanes=[]), ("any", "bold"))

    def test_redact_for_referee(self):
        raw = (
            'spent $12.50 cost_usd=3.2 remaining_usd=8.1 budget: $50 headroom=20% '
            'THEBEES_CLIMB_WS="/tmp/with space" thebees_climb_token=part1 part2 '
            'CLIMB_STUDIO_BOX=studio2 {"api_key": "my_real_secret_token_999", "secret": "hunter2_super_secret"} '
            'Bearer eyJhbGciOiJIUzI1NiJ9.abc sk-1234567890abcdef\n\x1b[31mkeep me'
        )
        red = climb.redact_for_referee(raw, max_chars=280)
        for forbidden in (
            "$12.50", "cost_usd", "remaining_usd", "budget", "headroom",
            "THEBEES_CLIMB_WS", "with space", "thebees_climb_token", "part1", "part2",
            "CLIMB_STUDIO_BOX", "studio2", "my_real_secret_token_999", "hunter2_super_secret",
            "Bearer", "eyJhbGciOiJIUzI1NiJ9", "sk-1234567890abcdef", "\n", "\x1b",
        ):
            self.assertNotIn(forbidden, red)
        self.assertIn("keep me", red)
        self.assertLessEqual(len(climb.redact_for_referee("a" * 500, max_chars=40)), 40)

    def test_check_headroom_budget(self):
        plan = _base_plan(max_legs=2, max_gpu_evals=3, max_wall_minutes=10.0, max_evals_per_hour=2)
        state = climb.ClimbState(started_at=1000.0)
        self.assertEqual(climb.check_headroom_budget(plan, state, now=1100.0)[0], True)

        state.evals_timestamps = [1050.0, 1090.0]
        self.assertIn("max_evals_per_hour", climb.check_headroom_budget(plan, state, now=1100.0)[1])
        self.assertTrue(
            climb.check_headroom_budget(
                plan,
                dataclasses.replace(state, started_at=3900.0, evals_timestamps=[1.0, 2.0]),
                now=4000.0,
            )[0]
        )

        self.assertIn("max_wall_minutes", climb.check_headroom_budget(plan, climb.ClimbState(started_at=1000.0), now=1600.0)[1])
        self.assertIn("max_gpu_evals", climb.check_headroom_budget(plan, climb.ClimbState(gpu_evals_used=3), now=1100.0)[1])
        self.assertIn("max_legs", climb.check_headroom_budget(plan, climb.ClimbState(legs_completed=2), now=1100.0)[1])
        self.assertIn("circuit_open", climb.check_headroom_budget(plan, climb.ClimbState(circuit_open=True, circuit_reason="boom"), now=1100.0)[1])


if __name__ == "__main__":
    unittest.main()
