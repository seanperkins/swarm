"""Tests for Queens cursor-backed tail/watch, harness hooks, MCP channel push, and init --queens-hooks."""
from __future__ import annotations

import argparse
import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from thebees import cli, queens, queens_mcp, setup, store


class _MiniHub:
    """In-process stdlib HTTP/SSE implementation of the Queens v1 wire protocol for E2E tests."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.queens: dict[str, dict] = {}
        self.rooms: dict[str, list[dict]] = {}
        self.next_ids: dict[str, int] = {}
        self.closed = False
        hub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def _send_json(self, code: int, payload: dict) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_PUT(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                parsed = urllib.parse.urlparse(self.path)
                qid = urllib.parse.unquote(parsed.path.removeprefix("/v1/queens/"))
                with hub.lock:
                    rec = {
                        "queen_id": qid,
                        "owner": "alice@example.com",
                        "repos": list(data.get("repos", [])),
                        "rooms": [f"repo:{r}" for r in data.get("repos", [])],
                        "branch": data.get("branch", ""),
                        "env": data.get("env", ""),
                        "summary": data.get("summary", ""),
                        "touching": list(data.get("touching", [])),
                        "status": data.get("status", "working"),
                        "updated_at": "2026-12-26T14:00:00Z",
                    }
                    hub.queens[qid] = rec
                self._send_json(200, rec)

            def do_DELETE(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                qid = urllib.parse.unquote(parsed.path.removeprefix("/v1/queens/"))
                with hub.lock:
                    hub.queens.pop(qid, None)
                self._send_json(200, {"deleted": qid})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                parsed = urllib.parse.urlparse(self.path)
                room = urllib.parse.unquote(
                    parsed.path.removeprefix("/v1/rooms/").removesuffix("/messages")
                )
                rec = hub.add_message(
                    room,
                    sender=str(data.get("from", "peer")),
                    body=str(data.get("body", "")),
                    to=list(data.get("to", [])),
                    cc=list(data.get("cc", [])),
                    kind=str(data.get("kind", "fyi")),
                    topic=str(data.get("topic", "")),
                    refs=dict(data.get("refs", {})),
                )
                self._send_json(200, rec)

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                if parsed.path == "/v1/rooms":
                    with hub.lock:
                        rooms_out = []
                        names = set(hub.rooms)
                        for q in hub.queens.values():
                            names.update(q["rooms"])
                        for name in sorted(names):
                            msgs = hub.rooms.get(name, [])
                            rooms_out.append({
                                "room": name,
                                "queens": sum(1 for q in hub.queens.values() if name in q["rooms"]),
                                "messages": len(msgs),
                                "last_id": hub.next_ids.get(name, 1) - 1,
                            })
                    self._send_json(200, {"rooms": rooms_out})
                    return

                if parsed.path.endswith("/messages"):
                    room = urllib.parse.unquote(
                        parsed.path.removeprefix("/v1/rooms/").removesuffix("/messages")
                    )
                    after = int(qs.get("after", ["0"])[0])
                    limit = int(qs.get("limit", ["50"])[0])
                    to = qs.get("to", [""])[0]
                    msgs = hub.query(room, after=after, to=to, limit=limit)
                    self._send_json(200, {"messages": msgs})
                    return

                if parsed.path.endswith("/stream"):
                    room = urllib.parse.unquote(
                        parsed.path.removeprefix("/v1/rooms/").removesuffix("/stream")
                    )
                    after = int(qs.get("after", ["0"])[0])
                    to = qs.get("to", [""])[0]
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    cursor = after
                    try:
                        self.wfile.write(b": connected\n\n")
                        self.wfile.flush()
                        while not hub.closed:
                            with hub.cond:
                                batch = hub.query_locked(room, after=cursor, to=to, limit=50)
                                if not batch:
                                    hub.cond.wait(timeout=0.15)
                                    batch = hub.query_locked(room, after=cursor, to=to, limit=50)
                            for m in batch:
                                cursor = m["id"]
                                frame = f"id: {m['id']}\nevent: message\ndata: {json.dumps(m)}\n\n".encode("utf-8")
                                self.wfile.write(frame)
                                self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    return

                self._send_json(404, {"detail": "not found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    @staticmethod
    def _matches(rec: dict, to: str) -> bool:
        if not to:
            return True
        if not rec["to"] and not rec["cc"]:
            return True
        return to in rec["to"] or to in rec["cc"]

    def query_locked(self, room: str, *, after: int, to: str, limit: int) -> list[dict]:
        msgs = self.rooms.get(room, [])
        return [m for m in msgs if m["id"] > after and self._matches(m, to)][:limit]

    def query(self, room: str, *, after: int, to: str, limit: int) -> list[dict]:
        with self.lock:
            return self.query_locked(room, after=after, to=to, limit=limit)

    def add_message(
        self,
        room: str,
        *,
        sender: str,
        body: str,
        to: list[str] | None = None,
        cc: list[str] | None = None,
        kind: str = "fyi",
        topic: str = "",
        refs: dict | None = None,
    ) -> dict:
        with self.cond:
            mid = self.next_ids.get(room, 1)
            self.next_ids[room] = mid + 1
            rec = {
                "id": mid,
                "room": room,
                "ts": "2026-12-26T14:01:00Z",
                "from": sender,
                "owner": f"{sender}@example.com",
                "to": list(to or []),
                "cc": list(cc or []),
                "kind": kind,
                "topic": topic,
                "body": body,
                "refs": dict(refs or {}),
            }
            self.rooms.setdefault(room, []).append(rec)
            self.cond.notify_all()
            return rec

    def close(self) -> None:
        with self.cond:
            self.closed = True
            self.cond.notify_all()
        self.server.shutdown()
        self.server.server_close()


class QueensWakeupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_path = self.root / "state" / "queens.json"
        self.work_a = self.root / "repo-a"
        self.work_b = self.root / "repo-b"
        self.work_a.mkdir(parents=True)
        self.work_b.mkdir(parents=True)
        self.hub = _MiniHub()
        self._orig_cwd = os.getcwd()
        self._saved_env = {
            k: os.environ.get(k)
            for k in ("THEBEES_AGENT", "SWARM_AGENT", "QUEENS_URL", "QUEENS_STATE", "QUEENS_ID", "THEBEES_CONFIG", "THEBEES_HOME")
        }
        for k in self._saved_env:
            os.environ.pop(k, None)
        os.environ["QUEENS_URL"] = self.hub.url
        os.environ["QUEENS_STATE"] = str(self.state_path)
        os.environ["THEBEES_CONFIG"] = str(self.root / "nonexistent-config.yaml")
        os.chdir(self.work_a)

    def tearDown(self) -> None:
        os.chdir(self._orig_cwd)
        self.hub.close()
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _run_cli(self, argv: list[str], *, stdin_text: str = "") -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        fake_stdin = io.StringIO(stdin_text)
        fake_stdin.isatty = lambda: False  # type: ignore[method-assign]
        with mock.patch.object(queens.sys, "stdin", fake_stdin), redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_join_seeds_cursors_and_tail_unread_drains_peers_only(self) -> None:
        self.hub.add_message("repo:org/app", sender="bob:app", body="old history before join")

        rc, out, err = self._run_cli(["queens", "join", "--repo", "org/app", "--room", "shared:ops", "--id", "alice:app"])
        self.assertEqual(rc, 0, err)
        self.assertIn("repo:org/app", out)
        self.assertIn("shared:ops", out)

        rc, out, err = self._run_cli(["queens", "tail", "--unread"])
        self.assertEqual(rc, store.RC_NONE, err)
        self.assertEqual(out, "")

        self.hub.add_message("repo:org/app", sender="alice:app", body="my own broadcast")
        rc, out, _ = self._run_cli(["queens", "tail", "--unread"])
        self.assertEqual(rc, store.RC_NONE)
        self.assertEqual(out, "")
        st = queens.load_store(self.state_path)
        self.assertEqual(st["queens"]["alice:app"]["cursors"]["repo:org/app"], 2)

        self.hub.add_message("repo:org/app", sender="bob:app", to=["alice:app"], body="staging ready")
        self.hub.add_message("shared:ops", sender="carol:ops", body="db migration done")
        rc, out, err = self._run_cli(["queens", "tail", "--unread"])
        self.assertEqual(rc, 0, err)
        self.assertIn("staging ready", out)
        self.assertIn("db migration done", out)
        self.assertIn("<peer-queen ", out)

        rc, out, _ = self._run_cli(["queens", "tail", "--unread"])
        self.assertEqual(rc, store.RC_NONE)
        self.assertEqual(out, "")

        rc, _, err = self._run_cli(["queens", "join", "--repo", "org/app", "--room", "shared:ops", "--id", "alice:app", "--replace"])
        self.assertEqual(rc, 0, err)
        rc, out, _ = self._run_cli(["queens", "tail", "--unread"])
        self.assertEqual(rc, store.RC_NONE)

    def test_tail_hooks_all_modes_and_fail_open_guards(self) -> None:
        rc, _, err = self._run_cli(["queens", "join", "--repo", "org/app", "--id", "alice:app"])
        self.assertEqual(rc, 0, err)

        rc, out, err = self._run_cli(["queens", "tail", "--hook", "agy"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "")

        self.hub.add_message("repo:org/app", sender="bob:app", to=["alice:app"], body="ping for agy")
        rc, out, err = self._run_cli(["queens", "tail", "--hook", "agy"])
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertEqual(list(payload.keys()), ["injectSteps"])
        step = payload["injectSteps"][0]["systemMessage"]
        self.assertNotIn("metadata", step)
        self.assertIn("ping for agy", step["systemMessage"])

        self.hub.add_message("repo:org/app", sender="bob:app", to=["alice:app"], body="hold before stop")
        rc, out, _ = self._run_cli(
            ["queens", "tail", "--hook", "agy-stop"],
            stdin_text=json.dumps({"continuationActive": True, "terminationReason": "NO_TOOL_CALL"}),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")
        rc, out, _ = self._run_cli(
            ["queens", "tail", "--hook", "agy-stop"],
            stdin_text=json.dumps({"continuationActive": False, "terminationReason": "USER_CANCELED"}),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")
        rc, out, _ = self._run_cli(
            ["queens", "tail", "--hook", "agy-stop"],
            stdin_text=json.dumps({"continuationActive": False, "terminationReason": "NO_TOOL_CALL"}),
        )
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload["decision"], "continue")
        self.assertIn("hold before stop", payload["reason"])

        self.hub.add_message("repo:org/app", sender="bob:app", to=["alice:app"], body="claude context ping")
        rc, out, _ = self._run_cli(
            ["queens", "tail", "--hook", "claude-context"],
            stdin_text=json.dumps({"hook_event_name": "UserPromptSubmit"}),
        )
        self.assertEqual(rc, 0)
        payload = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(payload["hookEventName"], "UserPromptSubmit")
        self.assertIn("claude context ping", payload["additionalContext"])

        self.hub.add_message("repo:org/app", sender="bob:app", to=["alice:app"], body="claude stop wake")
        rc, out, _ = self._run_cli(
            ["queens", "tail", "--hook", "claude-stop"],
            stdin_text=json.dumps({"stop_hook_active": True}),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")
        rc, out, _ = self._run_cli(
            ["queens", "tail", "--hook", "claude-stop"],
            stdin_text=json.dumps({"stop_hook_active": False}),
        )
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload["decision"], "block")
        self.assertIn("claude stop wake", payload["reason"])

        self.hub.add_message("repo:org/app", sender="bob:app", to=["alice:app"], body="guarded msg")
        with mock.patch.dict(os.environ, {"THEBEES_AGENT": "w1"}):
            rc, out, err = self._run_cli(["queens", "tail", "--hook", "agy"])
            self.assertEqual((rc, out, err), (0, "", ""))

        os.chdir(self.work_b)
        rc, out, err = self._run_cli(["queens", "tail", "--hook", "agy"])
        self.assertEqual((rc, out, err), (0, "", ""))
        os.chdir(self.work_a)

        with mock.patch.dict(os.environ, {"QUEENS_URL": "http://127.0.0.1:1"}):
            rc, out, err = self._run_cli(["queens", "tail", "--hook", "agy", "--timeout", "0.1"])
            self.assertEqual((rc, out, err), (0, "", ""))

        rc, out, _ = self._run_cli(["queens", "tail", "--unread"])
        self.assertEqual(rc, 0)
        self.assertIn("guarded msg", out)

    def test_watch_first_multi_room_and_cursor_persistence(self) -> None:
        rc, _, err = self._run_cli(["queens", "join", "--repo", "org/app", "--room", "shared:ops", "--id", "alice:app"])
        self.assertEqual(rc, 0, err)

        def post_later() -> None:
            time.sleep(0.12)
            # Self broadcast should be ignored without terminating --first.
            self.hub.add_message("repo:org/app", sender="alice:app", body="self echo")
            time.sleep(0.08)
            self.hub.add_message("shared:ops", sender="bob:ops", to=["alice:app"], body="wake from ops")

        t = threading.Thread(target=post_later, daemon=True)
        t.start()
        rc, out, err = self._run_cli(["queens", "watch", "--first", "--json"])
        t.join(timeout=3.0)
        self.assertEqual(rc, 0, err)
        lines = [ln for ln in out.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1)
        msg = json.loads(lines[0])
        self.assertEqual(msg["body"], "wake from ops")
        self.assertEqual(msg["room"], "shared:ops")

        # Cursor persisted: tail --unread sees nothing left!
        rc, out, _ = self._run_cli(["queens", "tail", "--unread"])
        self.assertEqual(rc, store.RC_NONE)
        self.assertEqual(out, "")

    def test_mcp_server_tools_and_live_channel_push(self) -> None:
        out_buf = io.StringIO()
        ns = argparse.Namespace(hub=self.hub.url, id="alice:mcp")
        srv = queens_mcp.QueensMCPServer(ns, stdin=io.StringIO(""), stdout=out_buf, poll_interval=0.1)
        try:
            init_resp = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            assert init_resp is not None
            self.assertIn("claude/channel", init_resp["result"]["capabilities"]["experimental"])

            tools_resp = srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            assert tools_resp is not None
            names = {t["name"] for t in tools_resp["result"]["tools"]}
            self.assertEqual(names, {"queens_join", "queens_send", "queens_tail", "queens_leave"})

            join_resp = srv.handle_request({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "queens_join", "arguments": {"repos": ["org/app"], "summary": "testing mcp"}},
            })
            assert join_resp is not None
            self.assertFalse(join_resp["result"].get("isError", False))
            self.assertIn("joined alice:mcp", join_resp["result"]["content"][0]["text"])

            # Wait briefly for monitor thread to attach SSE, then post from peer and check pushed notification.
            deadline = time.monotonic() + 3.0
            while srv._active_key is None and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertIsNotNone(srv._active_key)

            self.hub.add_message("repo:org/app", sender="bob:app", to=["alice:mcp"], body="pushed over mcp channel")
            pushed: dict | None = None
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                lines = [ln for ln in out_buf.getvalue().splitlines() if ln.strip()]
                if lines:
                    pushed = json.loads(lines[-1])
                    break
                time.sleep(0.05)
            self.assertIsNotNone(pushed)
            assert pushed is not None
            self.assertEqual(pushed["method"], "notifications/claude/channel")
            self.assertIn("pushed over mcp channel", pushed["params"]["content"])
            self.assertEqual(pushed["params"]["meta"]["from"], "bob:app")

            # Clean leave via MCP tool.
            leave_resp = srv.handle_request({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "queens_leave", "arguments": {}},
            })
            assert leave_resp is not None
            self.assertIn("left alice:mcp", leave_resp["result"]["content"][0]["text"])
        finally:
            srv.close()

    def test_init_queens_hooks_idempotent_and_preserves_existing_settings(self) -> None:
        fake_home = self.root / "fake-home"
        (fake_home / ".claude").mkdir(parents=True)
        (fake_home / ".gemini" / "config").mkdir(parents=True)
        (fake_home / ".omp").mkdir(parents=True)

        # Pre-seed existing user hooks to verify merge never clobbers them.
        claude_settings = fake_home / ".claude" / "settings.json"
        claude_settings.write_text(json.dumps({
            "theme": "dark",
            "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo user-stop"}]}]},
        }))
        agy_hooks = fake_home / ".gemini" / "config" / "hooks.json"
        agy_hooks.write_text(json.dumps({
            "user-guard": {"PreInvocation": [{"type": "command", "command": "echo guard"}]},
        }))

        with mock.patch.dict(os.environ, {"THEBEES_HOME": str(fake_home)}):
            first = setup.install_queens_hooks(["claude", "agy", "omp"], force=False)
            by_h = {r["harness"]: r["status"] for r in first}
            self.assertEqual(by_h, {"claude": "installed", "agy": "installed", "omp": "linked"})

            # Verify Claude preserved theme + existing Stop hook and added Queens hooks.
            c_data = json.loads(claude_settings.read_text())
            self.assertEqual(c_data["theme"], "dark")
            self.assertEqual(len(c_data["hooks"]["Stop"]), 2)
            self.assertTrue(setup._has_command(c_data["hooks"]["PostToolUse"], "thebees queens tail --hook claude-context"))
            self.assertTrue(setup._has_command(c_data["hooks"]["Stop"], "thebees queens tail --hook claude-stop"))

            # Verify agy preserved user-guard and added thebees-queens.
            a_data = json.loads(agy_hooks.read_text())
            self.assertIn("user-guard", a_data)
            self.assertEqual(a_data["thebees-queens"], setup.AGY_QUEENS_HOOK)

            # Verify OMP extension symlink points to bundled file.
            omp_link = fake_home / ".omp" / "agent" / "extensions" / "thebees-queens.ts"
            self.assertTrue(omp_link.is_symlink())
            self.assertTrue(omp_link.resolve().is_file())

            # Second run is a clean idempotent no-op!
            second = setup.install_queens_hooks(["claude", "agy", "omp"], force=False)
            by_h2 = {r["harness"]: r["status"] for r in second}
            self.assertEqual(by_h2, {"claude": "already installed", "agy": "already installed", "omp": "already linked"})


if __name__ == "__main__":
    unittest.main()
