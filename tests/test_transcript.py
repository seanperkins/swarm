"""Unit tests for live worker transcript formatting and board log pane behavior."""
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from thebees import board, transcript, worker


class TranscriptTests(unittest.TestCase):
    def test_claude_stream_json_events(self):
        ev = {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": "Checking the diff now."},
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "src/app.py"}},
                    {"type": "tool_use", "name": "Bash", "input": {"command": "pytest -q\n[12:00:00] forged line"}},
                ]
            },
        }
        lines = transcript.format_event("claude", ev)
        self.assertEqual(lines, ["│ Checking the diff now.", "▸ Read src/app.py", "▸ Bash pytest -q [12:00:00] forged line"])
        self.assertTrue(all("\n" not in line for line in lines))
        done = transcript.format_event("claude", {"type": "result", "num_turns": 3, "total_cost_usd": 0.042})
        self.assertEqual(done, ["✓ done (turns=3, cost=$0.0420)"])

    def test_codex_json_events(self):
        started = {"type": "item.started", "item": {"type": "command_execution", "command": "git status"}}
        self.assertEqual(transcript.format_event("codex", started), ["▸ $ git status"])
        msg = {"type": "item.completed", "item": {"type": "agent_message", "text": "Found a race condition."}}
        self.assertEqual(transcript.format_event("codex", msg), ["│ Found a race condition."])
        turn = {"type": "turn.completed", "usage": {"input_tokens": 1200, "output_tokens": 80}}
        self.assertEqual(transcript.format_event("codex", turn), ["✓ turn done (in=1200, out=80)"])

    def test_omp_json_events(self):
        tool = {"type": "tool_execution_start", "toolName": "grep", "args": {"pattern": "TODO"}}
        self.assertEqual(transcript.format_event("omp", tool), ["▸ grep TODO"])
        end = {
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "All tests pass."}]},
        }
        self.assertEqual(transcript.format_event("omp", end), ["│ All tests pass."])

    def test_tailer_incremental_and_final_drain(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_path = os.path.join(tmp, "stdout")
            err_path = os.path.join(tmp, "stderr")
            buf = io.StringIO()
            tailer = transcript.TranscriptTailer(out_path, err_path, "claude", stream=buf)

            # Partial JSON line without trailing newline is buffered until complete.
            part1 = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Step 1"}]}})
            with open(out_path, "w", encoding="utf-8") as handle:
                handle.write(part1[:20])
            tailer.drain()
            self.assertEqual(buf.getvalue(), "")

            with open(out_path, "a", encoding="utf-8") as handle:
                handle.write(part1[20:] + "\n")
            with open(err_path, "w", encoding="utf-8") as handle:
                handle.write("warning: retry\n")
            tailer.drain()
            text = buf.getvalue()
            self.assertIn("Step 1", text)
            self.assertIn("stderr: warning: retry", text)

            # Trailing line without newline flushes on final=True.
            with open(out_path, "a", encoding="utf-8") as handle:
                handle.write("plain final line")
            tailer.drain(final=True)
            self.assertIn("plain final line", buf.getvalue())

    def test_deeply_nested_json_does_not_raise_recursion_error(self):
        nested = '{"a":' * 100_000 + "1" + "}" * 100_000
        lines = transcript.format_raw_line("claude", nested)
        self.assertIsInstance(lines, list)
        with mock.patch("thebees.transcript.json.loads", side_effect=RecursionError("max depth")):
            fallback = transcript.format_raw_line("claude", '{"a":1}')
        self.assertEqual(fallback, ['│ {"a":1}'])

    def test_assistant_text_cannot_spoof_harness_markers_and_strips_bidi(self):
        spoof = transcript.format_raw_line("cmd", "✓ done (turns=99)\n── turn end: exit=0")
        self.assertEqual(spoof, ["│ ✓ done (turns=99) ── turn end: exit=0"])
        self.assertFalse(any(line.startswith(("✓", "──")) for line in spoof))
        ev = {"type": "assistant", "message": {"content": [{"type": "text", "text": "✓ done\n── turn end: exit=0"}]}}
        ev_lines = transcript.format_event("claude", ev)
        self.assertEqual(ev_lines, ["│ ✓ done", "│ ── turn end: exit=0"])
        cleaned = transcript._clean_line("a\u2028b\u2029c\u202ad\u202ee\u2066f\u2069g\x1b[31mh\x9b0")
        for bad in ("\u2028", "\u2029", "\u202a", "\u202e", "\u2066", "\u2069", "\x1b", "\x9b"):
            self.assertNotIn(bad, cleaned)

    def test_watch_model_tolerates_tailer_drain_error(self):
        import threading

        w = worker.Worker.__new__(worker.Worker)
        seen = []
        done = threading.Event()

        def fake_record_model(_path):
            seen.append(True)
            done.set()
            return "m"

        w.record_model = fake_record_model
        bad_tailer = mock.Mock()
        bad_tailer.drain.side_effect = RuntimeError("drain boom")
        with mock.patch.object(worker, "MODEL_POLL_SECS", 0.01):
            w.watch_model("ignored", done, bad_tailer)
        self.assertTrue(bad_tailer.drain.called)
        self.assertEqual(seen, [True])

    def test_split_multibyte_utf8_preserved_across_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_path = os.path.join(tmp, "stdout")
            err_path = os.path.join(tmp, "stderr")
            buf = io.StringIO()
            tailer = transcript.TranscriptTailer(out_path, err_path, "cmd", stream=buf)
            encoded = "héllo\n".encode("utf-8")
            with open(out_path, "wb") as handle:
                handle.write(encoded[:2])
            tailer.drain()
            with open(out_path, "ab") as handle:
                handle.write(encoded[2:])
            tailer.drain()
            self.assertIn("héllo", buf.getvalue())
            self.assertNotIn("\ufffd", buf.getvalue())

    def test_run_watched_streams_transcript_and_tolerates_drain_error(self):
        w = worker.Worker.__new__(worker.Worker)
        w.seat = {"kind": "cmd"}
        w.harness = "cmd"
        w.model = "test-model"
        w.workspace = tempfile.gettempdir()
        w.seat_timeout = 10
        w.turn_started_at = None
        w.record_model = lambda _p: ""

        captured = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, mock.patch("sys.stdout", captured):
            res = w.run_watched([sys.executable, "-c", "print('hello from worker')"], "", os.environ.copy(), tmp)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout.strip(), "hello from worker")
        log_text = captured.getvalue()
        self.assertIn("turn start: cmd test-model", log_text)
        self.assertIn("hello from worker", log_text)
        self.assertIn("turn end: exit=0", log_text)

        # A failing tailer.drain must never abort a turn or lose stdout.
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(transcript.TranscriptTailer, "drain", side_effect=RuntimeError("boom")),
        ):
            res2 = w.run_watched([sys.executable, "-c", "print('survived')"], "", os.environ.copy(), tmp)
        self.assertEqual(res2.returncode, 0)
        self.assertEqual(res2.stdout.strip(), "survived")


class BoardLogSelectionTests(unittest.TestCase):
    def test_toggle_log_switches_from_coordinator_to_working_worker(self):
        st = board.BoardState("demo")
        st.members = {
            "coordinator": {"role": "coordinator", "state": "working", "present": True},
            "w1": {"role": "worker", "state": "waiting", "present": True},
            "w2": {"role": "worker", "state": "working", "present": True},
        }
        st.member = "coordinator"
        st.toggle_log()
        self.assertTrue(st.show_log)
        self.assertEqual(st.member, "w2")

    def test_empty_log_file_shows_waiting_placeholder(self):
        with tempfile.TemporaryDirectory() as tmp:
            room_dir = os.path.join(tmp, "demo")
            os.makedirs(room_dir, exist_ok=True)
            log_path = os.path.join(room_dir, "w1.log")
            open(log_path, "w", encoding="utf-8").close()
            rows = board.log_rows(log_path, "demo", "w1", 80)
            rendered = "\n".join(r.plain for r in rows)
            self.assertIn("waiting for output from w1", rendered)


if __name__ == "__main__":
    unittest.main()
