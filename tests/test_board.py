"""Pilot tests for `thebees board` (ThebeesBoard) against an in-memory fakeredis."""
import copy
import os
import random
import tempfile
import time
import unittest
from unittest import mock

try:
    import fakeredis
    import redis
    from textual import events
    from textual.visual import Visual, visualize
except ImportError:  # pragma: no cover
    fakeredis = None

from thebees import board, store
from thebees.pixels import QUADRANTS
from thebees.settings import Settings

try:
    from tests.fast_textual import install as _install_fast_textual
except ModuleNotFoundError:
    from fast_textual import install as _install_fast_textual
_install_fast_textual()

ROOM = "thebees-test"
SIZE = (120, 50)
BASE_MS = int(time.time() * 1000) - 600_000

POSTS = [
    ("coordinator", "all", "Plan for @w1 and @verifier\n- first step\n- second step"),
    ("w1", "coordinator", "Working on `src/thebees/board.py` now, **bold** claim"),
    ("verifier", "all", "Waiting for [bold red]markup[/] and \x1b[31mescapes"),
    ("w1", "all", "Done: " + "word " * 60),
]


def text_of(widget):
    return widget.content.plain


async def settle(pilot, predicate, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        await pilot.pause(0.005)
    raise AssertionError("timed out waiting")


class BoardCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.r = fakeredis.FakeStrictRedis(decode_responses=True)
        self.r.hset(store.k_meta(ROOM), "title", "Epic 62")
        self.member("coordinator", role="coordinator", model="claude-opus", state="waiting")
        self.member(
            "w1", role="worker", model="claude-sonnet-5-5", state="working",
            workspace="/tmp/does-not-exist", conversation="sess-1",
        )
        self.member("verifier", role="verifier", model="gpt-5", state="waiting")
        for i, (sender, to, body) in enumerate(POSTS):
            self.post(i, sender, to, body)

    def member(self, name, **fields):
        self.r.hset(store.k_member(ROOM, name), mapping=fields)
        self.r.set(store.k_presence(ROOM, name), "now", ex=90)

    def post(self, index, sender, to, body, kind="msg"):
        self.r.xadd(
            store.k_stream(ROOM),
            {"from": sender, "to": to, "body": body, "kind": kind},
            id=f"{BASE_MS + index * 60_000}-0",
        )

    def tick(self, app, times):
        for _ in range(times):
            app.board.tick_animation()

    def make_app(self, interval=0, opener=None):
        return board.ThebeesBoard(self.r, ROOM, interval=interval, opener=opener)

    async def load(self, app, pilot):
        app.apply(board.fetch(self.r, ROOM, app.state.last_id, len(app.state.posts)))
        await pilot.pause()

    def stream(self):
        return [fields for _, fields in self.r.xrange(store.k_stream(ROOM))]

    def assert_panes_above_footer(self, app):
        footer = app.query_one("#bottom").region
        self.assertEqual(footer.bottom, app.size.height)
        self.assertGreaterEqual(footer.y, 0)
        last = 0
        for name in ("top", "posts-sec", "msg-sec"):
            widget = app.query_one(f"#{name}")
            if widget.display:
                self.assertGreaterEqual(widget.region.y, last, name)
                self.assertLessEqual(widget.region.bottom, footer.y, name)
                last = widget.region.bottom
                end = widget.region.y
                for child in widget.children:
                    if child.display:
                        self.assertGreaterEqual(child.region.y, end, child.id)
                        self.assertLessEqual(child.region.bottom, last, child.id)
                        end = child.region.bottom

    def assert_pane_rows(self, app, now):
        st = copy.copy(app.state)
        screen = app.board._compositor.render_strips()
        for name, section in zip(board.PANES, ("top", "posts-sec", "msg-sec")):
            pane = app.query_one(f"#{name}")
            if not (pane.display and app.query_one(f"#{section}").display):
                continue
            width, height = pane.size
            if name == "roster" and st.hive_shown:
                scene = board.hive.build(st, width, height)
                self.assertIsNotNone(scene)
                expected = [board.Strip(row) for row in scene.frame(st, now)]
            else:
                if name == "roster":
                    content = board.roster_view(st, width, now)
                elif name == "posts":
                    content = board.posts_view(st, width, height, now)
                elif st.show_log:
                    _, content = board.log_view(st, width, height)
                elif st.show_graph:
                    _, content = board.graph_view(st, width, height, now)
                else:
                    _, content = board.message_view(st, width, height, now)
                expected = Visual.to_strips(pane, visualize(pane, content), width, height, pane.visual_style)
            content_region = pane.content_region
            drawn = screen[content_region.y:content_region.bottom]
            self.assertEqual(len(drawn), height, name)
            actual = [row.crop(content_region.x, content_region.right).text for row in drawn]
            wanted = [row.adjust_cell_length(width).text for row in expected[:height]]
            self.assertEqual(actual, wanted + [" " * width] * (height - len(wanted)), name)


@unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
class ThebeesBoardTests(BoardCase):
    async def test_header_roster_and_posts(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            self.assertEqual(
                text_of(app.query_one("#header")),
                'thebees board "thebees-test" · Epic 62 · 4 posts · 3 members',
            )
            self.assertEqual(text_of(app.query_one("#roster-label")), "Roster · 3 members, 2 waiting")
            roster = text_of(app.query_one("#roster"))
            self.assertIn("● working", roster)
            self.assertEqual(roster.count("○ waiting"), 2)
            self.assertIn("♛", roster)
            rows = text_of(app.query_one("#posts")).split("\n")
            self.assertEqual(len(rows), 4)
            self.assertTrue(rows[3].startswith("> #4"))

    async def test_an_estimated_cost_is_marked_on_the_card_and_the_total(self):
        self.r.hset(store.k_member(ROOM, "w1"), mapping={"tokens_in": 1000, "cost_usd": 1.5, "cost_estimated": "1"})
        self.r.hset(store.k_member(ROOM, "verifier"), mapping={"tokens_in": 1000, "cost_usd": 2})
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            roster = text_of(app.query_one("#roster"))
            self.assertIn("~$1.50", roster)
            self.assertIn(" $2.00", roster)
            self.assertIn("~$3.50", text_of(app.query_one("#header")))

    async def test_partial_cost_with_unknown_tokens_is_marked(self):
        self.r.hset(
            store.k_member(ROOM, "w1"),
            mapping={"tokens_in": 1000, "cost_usd": 1.25, "cost_estimated": "1", "cost_unknown_tokens": "500"},
        )
        detail = board.usage_detail(self.r.hgetall(store.k_member(ROOM, "w1")))
        self.assertIn("~$1.25+ (500 unpriced)", detail)
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            self.assertIn("~$1.25+", text_of(app.query_one("#roster")))
            self.assertIn("~$1.25+", text_of(app.query_one("#header")))

    async def test_header_totals_and_card_usage(self):
        self.r.hset(
            store.k_member(ROOM, "w1"),
            mapping={"tokens_in": 1_000_000, "tokens_out": 234_567, "cost_usd": 1.5, "tokens_cached": 9_000_000},
        )
        self.r.hset(
            store.k_member(ROOM, "coordinator"),
            mapping={"tokens_in": 100_000, "tokens_out": 28_000, "cost_usd": 0.42},
        )
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            self.assertEqual(
                text_of(app.query_one("#header")),
                'thebees board "thebees-test" · Epic 62 · 4 posts · 3 members · 1.4M tok · +9M cached · $1.92',
            )

    async def test_retired_members_and_finished_header(self):
        self.r.hset(store.k_member(ROOM, "w1"), "state", "retired")
        self.post(5, "coordinator", "all", "ship it", kind="done")
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            self.assertIn("Retired (1): w1", text_of(app.query_one("#roster")).split("\n")[-1])
            self.assertIn("✓ finished", text_of(app.query_one("#header")))

    async def test_untrusted_text_is_shown_literally(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("k")
            body = text_of(app.query_one("#message"))
            self.assertIn("[bold red]markup[/]", body)
            self.assertIn("\\x1b[31m", body)
            self.assertNotIn("\x1b", body)

    async def test_roster_grid_arrows_and_active_pane_indicator(self):
        for name in ("w2", "w3"):
            self.member(name, role="worker", model="claude-sonnet-5-5", state="working")
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            self.assertTrue(app.query_one("#posts").has_class("active-pane"))
            self.assertFalse(app.query_one("#roster").has_class("active-pane"))
            await pilot.press("tab", "tab")
            self.assertEqual(app.state.focus, "roster")
            self.assertTrue(app.query_one("#roster").has_class("active-pane"))
            self.assertFalse(app.query_one("#posts").has_class("active-pane"))
            self.assertEqual(app.state.active(), ["coordinator", "verifier", "w1", "w2", "w3"])
            app.state.member = "coordinator"
            await pilot.press("right")
            self.assertEqual(app.state.member_name(), "verifier")
            await pilot.press("down")
            self.assertEqual(app.state.member_name(), "w3")
            await pilot.press("left")
            self.assertEqual(app.state.member_name(), "w2")
            await pilot.press("up")
            self.assertEqual(app.state.member_name(), "coordinator")
            await pilot.press("right", "right", "down")
            self.assertEqual(app.state.member_name(), "w3")

    async def test_filter_expand_zoom_and_open(self):
        opened = []
        app = self.make_app(opener=opened.append)
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("p")
            self.assertEqual(app.state.filter, "coordinator")
            await pilot.press("escape")
            self.assertIsNone(app.state.filter)
            await pilot.press("k", "k", "k", "space")
            self.assertIn("      - first step", text_of(app.query_one("#posts")).split("\n"))
            await pilot.press("z")
            self.assertFalse(app.query_one("#top").display)
            await pilot.press("escape")
            self.assertTrue(app.query_one("#top").display)
            self.r.hset(store.k_member(ROOM, "w1"), "workspace", os.path.realpath(os.path.dirname(__file__)))
            await self.load(app, pilot)
            app.state.member = "w1"
            await pilot.press("o")
            self.assertEqual(opened, [os.path.realpath(os.path.dirname(__file__))])


async def type_text(pilot, text):
    await pilot.press(*text)
    await pilot.pause()


def status_of(app):
    return text_of(app.query_one("#status"))


@unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
class RedrawTests(BoardCase):
    def redraws(self, widget):
        return mock.patch.object(widget, "refresh", wraps=widget.refresh)

    async def test_an_idle_signal_strip_moves_once_per_logo_frame(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            app.state.recent_posts.clear()
            app.state.recent_speakers.clear()
            app.state.last_beam = None
            self.tick(app, 3)
            await pilot.pause()
            frame = app.state.frame
            with self.redraws(app.query_one("#comms-bus")) as strip, self.redraws(app.query_one("#roster")) as roster:
                for _ in range(6):
                    self.tick(app, 1)
                    await pilot.pause(0.1)
            self.assertEqual(app.state.frame, frame + 2)
            self.assertLessEqual(strip.call_count, 2)
            self.assertEqual(roster.call_count, 2)
            for call in strip.call_args_list + roster.call_args_list:
                self.assertFalse(call.kwargs.get("layout"))

    async def test_a_panel_lays_out_only_when_its_row_count_changes(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            roster = app.query_one("#roster")
            with self.redraws(roster) as drawn:
                for text in ("a\nb", "a\nc", "a\nc", "a\nc\nd"):
                    roster.update(board.Text(text))
            self.assertEqual([call.kwargs["layout"] for call in drawn.call_args_list], [True, False, True])

    async def test_an_idle_poll_redraws_nothing_that_did_not_change(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await self.load(app, pilot)
            self.tick(app, 3)
            await pilot.pause()
            with mock.patch.object(board.time, "time", return_value=time.time()):
                app.render_all()
                await pilot.pause()
                with self.redraws(app.query_one("#posts")) as posts, \
                        mock.patch.object(app.board, "_refresh_layout", wraps=app.board._refresh_layout) as layouts:
                    await self.load(app, pilot)
                    await pilot.pause(0.1)
            self.assertEqual((posts.call_count, layouts.call_count), (0, 0))

    async def test_row_by_row_redraws_show_what_a_full_redraw_shows(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            for step in range(12):
                if step % 3 == 0:
                    self.post(20 + step, "w1", "coordinator", f"post {step}")
                    await self.load(app, pilot)
                if step == 5:
                    await pilot.press("k", "space")
                if step == 8:
                    self.member("w2", role="worker", model="gpt-5", state="working")
                    await self.load(app, pilot)
                self.tick(app, 3)
                await pilot.pause()
                shown = app.export_screenshot()
                for widget in app.board.walk_children():
                    widget.refresh(layout=True)
                await pilot.pause()
                self.assertEqual(shown, app.export_screenshot(), step)

    async def shows_what_a_full_redraw_shows(self, app, pilot, label):
        await pilot.pause()
        shown = app.export_screenshot()
        for widget in app.board.walk_children():
            widget.refresh(layout=True)
        await pilot.pause()
        self.assertEqual(shown, app.export_screenshot(), label)

    async def test_zoom_resize_and_rows_that_wrap_leave_nothing_stale(self):
        self.member("漢字漢字漢字漢字漢字漢字漢字漢字", role="worker", state="retired")
        for run, width in enumerate((120, 60, 24)):
            app = self.make_app()
            async with app.run_test(size=(width, 40)) as pilot:
                await self.load(app, pilot)
                for step, keys in enumerate((("z", "z"), ("z",), ("z", "k"), ("z", "z", "j"))):
                    self.post(100 + run * 10 + step, "w1", "coordinator", f"post {step} " + "wide " * 40)
                    await pilot.press(*keys)
                    await self.load(app, pilot)
                    for tick in range(3):
                        self.tick(app, 3)
                        await self.shows_what_a_full_redraw_shows(app, pilot, (width, keys, tick))
                for new_width in (width + 9, width - 2, width):
                    await pilot.resize_terminal(new_width, 36)
                    await self.load(app, pilot)
                    self.tick(app, 3)
                    await self.shows_what_a_full_redraw_shows(app, pilot, (width, new_width))

    async def test_shrinking_a_pane_leaves_no_ghost_of_rows_that_wrapped_before_the_resize_render(self):
        app = self.make_app()
        async with app.run_test(size=(120, 40)) as pilot:
            await self.load(app, pilot)
            posts = app.query_one("#posts")
            posts.update(board.Text("a" * posts.size.width))
            await pilot.pause()
            with mock.patch.object(app.board, "render_all"):
                await pilot.resize_terminal(80, 40)
                await pilot.pause(0.1)
                posts.update(board.Text("b" * posts.size.width))
                await self.shows_what_a_full_redraw_shows(app, pilot, "shrunk")

    async def test_only_the_posts_on_screen_are_built(self):
        for i in range(10, 200):
            self.post(i, "w1", "all", f"post {i}")
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            height = app.query_one("#posts").size.height
            with mock.patch.object(board, "post_row", wraps=board.post_row) as built:
                app.render_all()
            self.assertLessEqual(built.call_count, height)

    async def test_focus_returns_to_the_pane_the_state_names(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            app.set_focus(None)
            await self.load(app, pilot)
            await pilot.pause()
            self.assertEqual(app.focused.id, "posts")

    async def test_a_new_post_still_animates_on_every_tick(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            self.post(9, "w1", "coordinator", "fresh")
            await self.load(app, pilot)
            with mock.patch.object(board, "comms_bus_view", wraps=board.comms_bus_view) as strip:
                self.tick(app, 3)
            self.assertEqual(strip.call_count, 3)

    async def test_unchanged_content_is_not_redrawn_and_changed_content_is(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            header = app.query_one("#header")
            with self.redraws(header) as drawn:
                await self.load(app, pilot)
                self.assertEqual(drawn.call_count, 0)
                self.post(9, "w1", "all", "newer")
                await self.load(app, pilot)
                self.assertGreater(drawn.call_count, 0)
            self.assertIn("5 posts", text_of(header))


def every_post_view(state, width, height, now):
    visible = state.visible()
    stamp_w = max(len(board.fmt_when(p.ms, now)) for p in state.posts)
    cell_w = min(max(board.natural_cell_width(p) for p in state.posts), board.SENDER_CELL_WIDTH)
    widths = (len(str(len(state.posts))), cell_w, stamp_w, width, now)
    lines, starts, seqs = [], [], []
    for index, post in enumerate(visible):
        starts.append(len(lines))
        lines.append(board.post_row(post, state, widths, index == state.sel, state.focus == "posts"))
        if post.seq in state.expanded:
            lines.extend(board.expanded_lines(post, state, width))
        seqs.extend([post.seq] * (len(lines) - starts[-1]))
    last = (starts[state.sel + 1] if state.sel + 1 < len(starts) else len(lines)) - 1
    top = min(board.keep_visible(state.post_top, starts[state.sel], last, height), max(len(lines) - height, 0))
    shown = [i + 1 for i, start in enumerate(starts) if top <= start < top + height]
    rows = (shown[0], shown[-1], len(visible)) if len(shown) < len(visible) else None
    return board.Text("\n").join(lines[top:top + height]), top, rows, seqs


@unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
class PostsWindowTests(BoardCase):
    async def test_the_window_matches_a_view_that_builds_every_post(self):
        rng = random.Random(7)
        self.r.delete(store.k_stream(ROOM))
        self.post(-60 * 24 * 3, "w1", "all", "days ago")
        for i in range(10, 60):
            body = "\n".join(f"line {n} of {i}" for n in range(rng.choice((1, 1, 4, 30))))
            self.post(i, rng.choice(("w1", "verifier")), rng.choice(("all", "w1,verifier")), body)
        state = board.BoardState(ROOM)
        state.ingest(board.fetch(self.r, ROOM, "-", 0))
        for _ in range(400):
            state.filter = rng.choice((None, None, "w1", "verifier"))
            count = len(state.visible())
            state.sel = rng.randrange(count)
            state.post_top = rng.randrange(count * 2)
            state.expanded = {p.seq for p in rng.sample(state.posts, rng.randrange(6))}
            width, height, now = rng.randrange(40, 130), rng.randrange(1, 40), time.time()
            want, top, rows, seqs = every_post_view(state, width, height, now)
            got = board.posts_view(state, width, height, now)
            self.assertEqual((got.plain, got.spans), (want.plain, want.spans))
            self.assertEqual((state.post_top, state.post_rows, state.line_seqs), (top, rows, seqs))


@unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
class ComposeTests(BoardCase):
    async def send(self, pilot, line):
        await pilot.press("m")
        await type_text(pilot, line)
        await pilot.press("enter")
        await pilot.pause()

    async def test_m_types_into_input_and_enter_posts_as_operator(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            self.assertFalse(app.query_one("#compose").display)
            self.assertEqual(app.focused.id, "posts")
            await pilot.press("m")
            await pilot.pause()
            self.assertTrue(app.query_one("#compose").display)
            self.assertEqual(app.focused.id, "compose-input")
            self.assertIn("@w1", text_of(app.query_one("#compose-to")))
            await type_text(pilot, "jqkbmdlzpf o")
            self.assertTrue(app.is_running)
            self.assertEqual(app.query_one("#compose-input").value, "jqkbmdlzpf o")
            self.assertEqual((app.state.sel, app.state.filter, app.state.zoom, app.state.follow), (3, None, False, True))
            self.assertEqual(len(self.stream()), len(POSTS))
            await pilot.press("enter")
            await pilot.pause()
            sent = self.stream()[-1]
            self.assertEqual(
                (sent["from"], sent["to"], sent["body"], sent["kind"]), ("operator", "@w1", "jqkbmdlzpf o", "msg")
            )
            self.assertEqual(len(self.stream()), len(POSTS) + 1)
            self.assertFalse(app.query_one("#compose").display)
            self.assertEqual(app.query_one("#compose-input").value, "")
            self.assertEqual(app.focused.id, "posts")
            self.assertTrue(app.state.show_message)
            self.assertIn("sent to @w1", status_of(app))
            self.assertEqual(self.r.exists(store.k_presence(ROOM, "operator")), 1)
            await settle(pilot, lambda: len(app.state.posts) == len(POSTS) + 1)

    async def test_default_recipient_follows_focus(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("k", "m")
            self.assertEqual(app.state.compose_to, "@verifier")
            await pilot.press("escape", "tab")
            self.assertEqual(app.state.focus, "message")
            await pilot.press("m")
            self.assertEqual(app.state.compose_to, "@verifier")
            await pilot.press("escape", "tab")
            self.assertEqual(app.state.focus, "roster")
            app.state.member = "coordinator"
            await pilot.press("m")
            self.assertEqual(app.state.compose_to, "@coordinator")
            await pilot.press("escape")
            self.assertEqual(app.focused.id, "roster")

    async def test_empty_room_defaults_to_all_and_tab_stays(self):
        self.r.flushall()
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("m", "tab")
            self.assertEqual(app.state.compose_to, "all")
            await type_text(pilot, "hi")
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(self.stream()[-1]["to"], "all")

    async def test_tab_toggles_between_default_and_all(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("m", "tab")
            self.assertEqual(app.state.compose_to, "all")
            self.assertIn("all", text_of(app.query_one("#compose-to")))
            await pilot.press("tab")
            self.assertEqual(app.state.compose_to, "@w1")
            await pilot.press("shift+tab")
            self.assertEqual(app.state.compose_to, "all")
            self.assertEqual((app.focused.id, app.state.focus), ("compose-input", "posts"))
            await type_text(pilot, "everyone")
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual((self.stream()[-1]["to"], self.stream()[-1]["body"]), ("all", "everyone"))

    async def test_typed_recipient_overrides(self):
        app = self.make_app()
        cases = [
            ("@verifier please  check", "@verifier", "please  check"),
            ("/to w1,verifier  two  spaces", "w1,verifier", "two  spaces"),
            ("@all stand down", "all", "stand down"),
            ("/to @w1,all hi", "all", "hi"),
            ("/tomorrow works", "@w1", "/tomorrow works"),
        ]
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            for line, to, body in cases:
                with self.subTest(line=line):
                    app.state.sel = 3
                    app.state.follow = False
                    await self.send(pilot, line)
                    self.assertEqual((self.stream()[-1]["to"], self.stream()[-1]["body"]), (to, body))

    async def test_bad_recipient_or_missing_body_keeps_input(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            for line, complaint in (
                ("@bad! hi", "recipient"),
                ("/to w1, hi", "recipient"),
                ("/to w1", "message"),
                ("@verifier", "message"),
                ("/to", "message"),
            ):
                with self.subTest(line=line):
                    await self.send(pilot, line)
                    self.assertTrue(app.query_one("#compose").display)
                    self.assertEqual(app.query_one("#compose-input").value, line)
                    self.assertIn(complaint, status_of(app))
                    await pilot.press("escape")
            self.assertEqual(len(self.stream()), len(POSTS))

    async def test_unknown_mention_is_sent_with_a_warning(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await self.send(pilot, "@nobody hello")
            self.assertEqual(self.stream()[-1]["to"], "@nobody")
            self.assertIn("no member or group named nobody", status_of(app))

    async def test_escape_and_blank_enter_post_nothing(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("p")
            await pilot.press("m")
            await type_text(pilot, "draft")
            await pilot.press("escape")
            await pilot.pause()
            self.assertFalse(app.query_one("#compose").display)
            self.assertEqual(app.focused.id, "posts")
            self.assertEqual(app.state.filter, "coordinator")
            await self.send(pilot, "  ")
            self.assertFalse(app.query_one("#compose").display)
            await pilot.press("m")
            self.assertEqual(app.query_one("#compose-input").value, "")
            self.assertEqual(len(self.stream()), len(POSTS))

    async def test_input_survives_polls_clicks_and_navigation_keys(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("m")
            await type_text(pilot, "he")
            self.post(10, "verifier", "all", "arrived while typing")
            await self.load(app, pilot)
            await type_text(pilot, "l")
            await pilot.press("up", "down", "pageup", "pagedown")
            await type_text(pilot, "l")
            self.assertTrue(await pilot.click("#posts", offset=(5, 0)))
            await pilot.pause()
            await type_text(pilot, "o")
            self.assertTrue(await pilot.click("#header", offset=(1, 0)))
            await pilot.pause()
            await type_text(pilot, "q")
            self.assertTrue(app.is_running)
            self.assertEqual(app.focused.id, "compose-input")
            self.assertEqual(app.query_one("#compose-input").value, "helloq")
            self.assertEqual(app.state.compose_to, "@w1")

    async def test_compose_row_does_not_overlap_the_footer(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("m")
            await pilot.pause()
            compose, foot = app.query_one("#compose").region, app.query_one("#foot").region
            self.assertEqual(compose.height, 1)
            self.assertEqual(compose.bottom, foot.y)
            self.assertEqual(foot.bottom, SIZE[1])
            self.assertEqual(app.query_one("#compose-input").region.height, 1)
            self.assertGreater(app.query_one("#compose-input").region.width, 60)

    async def test_redis_error_keeps_the_draft(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            with mock.patch.object(self.r, "xadd", side_effect=redis.ConnectionError("down [bold]")):
                await self.send(pilot, "keep me")
            self.assertIn("redis: down [bold]", status_of(app))
            self.assertEqual(app.query_one("#compose-input").value, "keep me")
            await self.load(app, pilot)
            self.assertIn("redis: down", status_of(app))
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(self.stream()[-1]["body"], "keep me")
            self.assertFalse(app.query_one("#compose").display)

    async def test_status_confirmation_gives_way_to_the_next_key(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await self.send(pilot, "hi")
            self.assertIn("sent to", status_of(app))
            await pilot.press("k")
            self.assertTrue(status_of(app).startswith("Post "))


@unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
class FinishTests(BoardCase):
    PROMPT = f'Finish hive "{ROOM}" (thebees done)? press y to confirm, esc cancels'

    async def test_d_then_y_posts_done_from_coordinator(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("d")
            self.assertTrue(app.state.pending_finish)
            self.assertEqual(status_of(app), self.PROMPT)
            await self.load(app, pilot)
            self.assertEqual(status_of(app), self.PROMPT)
            self.assertEqual(len(self.stream()), len(POSTS))
            await pilot.press("y")
            self.assertFalse(app.state.pending_finish)
            done = self.stream()[-1]
            self.assertEqual(
                (done["from"], done["to"], done["kind"], done["body"]),
                ("coordinator", "all", "done", "Finished from board."),
            )
            await settle(pilot, lambda: "✓ finished" in text_of(app.query_one("#header")))
            await pilot.press("y")
            self.assertEqual(len(self.stream()), len(POSTS) + 1)

    async def test_sender_is_the_member_holding_the_coordinator_role(self):
        self.r.hset(store.k_member(ROOM, "coordinator"), "role", "worker")
        self.member("zed", role="coordinator", state="waiting")
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("d", "y")
            self.assertEqual(self.stream()[-1]["from"], "zed")

    async def test_sender_falls_back_to_coordinator(self):
        self.r.flushall()
        self.member("w1", role="worker", state="waiting")
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("d", "y")
            self.assertEqual(self.stream()[-1]["from"], "coordinator")

    async def test_any_other_key_cancels_without_acting(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            for key in ("q", "j", "k", "tab", "escape", "b", "m", "l", "d", "p", "z", "f", "enter", "space", "n"):
                with self.subTest(key=key):
                    await pilot.press("d")
                    self.assertTrue(app.state.pending_finish)
                    await pilot.press(key)
                    await pilot.pause()
                    st = app.state
                    self.assertTrue(app.is_running)
                    self.assertFalse(st.pending_finish)
                    self.assertEqual(status_of(app), "cancelled")
                    self.assertEqual(
                        (st.sel, st.focus, st.filter, st.zoom, st.follow, st.show_message, st.show_log, st.expanded),
                        (3, "posts", None, False, True, True, False, set()),
                    )
                    self.assertFalse(app.query_one("#compose").display)
            await pilot.press("y")
            self.assertEqual(len(self.stream()), len(POSTS))

    async def test_click_cancels_the_prompt(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("d")
            await pilot.click("#header", offset=(1, 0))
            await pilot.pause()
            self.assertFalse(app.state.pending_finish)
            await pilot.press("y")
            self.assertEqual(len(self.stream()), len(POSTS))

    async def test_redis_error_is_shown(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            with mock.patch.object(self.r, "xadd", side_effect=redis.ConnectionError("down")):
                await pilot.press("d", "y")
            self.assertFalse(app.state.pending_finish)
            self.assertIn("redis: down", status_of(app))


@unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
class LogPeekTests(BoardCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        patch = mock.patch.dict(os.environ, {"THEBEES_STATE_DIR": self.root})
        patch.start()
        self.addCleanup(patch.stop)
        os.makedirs(os.path.join(self.root, ROOM))
        self.log = os.path.join(self.root, ROOM, "w1.log")

    def write_log(self, text, mode="w"):
        with open(self.log, mode, encoding="utf-8") as handle:
            handle.write(text)

    def numbered(self, count):
        self.write_log("".join(f"line-{i:03}\n" for i in range(1, count + 1)))

    def body(self, app):
        return text_of(app.query_one("#message")).split("\n")

    def label(self, app):
        return text_of(app.query_one("#message-label"))

    async def open_log(self, app, pilot, member="w1"):
        await self.load(app, pilot)
        app.state.member = member
        await pilot.press("l")
        await pilot.pause()

    async def test_l_shows_the_tail_and_scrolls(self):
        self.numbered(250)
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.open_log(app, pilot)
            height = app.query_one("#message").size.height
            self.assertEqual(app.focused.id, "message")
            self.assertTrue(self.label(app).startswith(f"Log · w1 · {self.log} · lines "))
            self.assertTrue(self.label(app).endswith(f"lines {201 - height}-200 of 200"))
            self.assertEqual(self.body(app)[-1], "line-250")
            await pilot.press("k")
            self.assertEqual(self.body(app)[-1], "line-249")
            await pilot.press("up")
            self.assertEqual(self.body(app)[-1], "line-248")
            await pilot.press("j", "down")
            self.assertEqual(self.body(app)[-1], "line-250")
            await pilot.press("pageup")
            self.assertEqual(self.body(app)[-1], f"line-{250 - height:03}")
            await pilot.press(*["pageup"] * 40)
            self.assertEqual(self.body(app)[0], "line-051")
            await pilot.press("pagedown")
            self.assertEqual(self.body(app)[0], f"line-{51 + height:03}")

    async def test_tail_follows_new_lines_only_at_the_bottom(self):
        self.numbered(300)
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.open_log(app, pilot)
            self.write_log("fresh-1\n", "a")
            await self.load(app, pilot)
            self.assertEqual(self.body(app)[-1], "fresh-1")
            await pilot.press("k", "k")
            held = self.body(app)
            self.write_log("fresh-2\n", "a")
            await self.load(app, pilot)
            self.assertEqual(self.body(app), held)
            await pilot.press("j", "j", "j")
            self.assertEqual(self.body(app)[-1], "fresh-2")
            self.write_log("fresh-3\n", "a")
            await self.load(app, pilot)
            self.assertEqual(self.body(app)[-1], "fresh-3")

    async def test_log_text_is_literal_and_long_lines_wrap(self):
        self.write_log("[bold red]markup[/]\n\x1b[31mred\x1b[0m\ttab\r\n" + "x" * 300 + "END\n")
        with open(self.log, "ab") as handle:
            handle.write(b"bad\xffbyte\n")
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.open_log(app, pilot)
            lines = self.body(app)
            width = app.query_one("#message").size.width
            self.assertEqual(lines[0], "[bold red]markup[/]")
            self.assertEqual(lines[1], "\\x1b[31mred\\x1b[0m    tab")
            self.assertTrue(all(len(line) <= width for line in lines))
            self.assertEqual("".join(lines[2:-1]), "x" * 300 + "END")
            self.assertEqual(lines[-1], "bad\ufffdbyte")

    async def test_huge_log_reads_only_the_tail(self):
        self.write_log(("y" * 100 + "\n") * 5000 + "last\n")
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.open_log(app, pilot)
            self.assertEqual(self.body(app)[-1], "last")
            self.assertTrue(self.label(app).endswith("of 200"))

    async def test_missing_log_and_l_or_escape_close(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.open_log(app, pilot)
            shown = "".join(self.body(app))
            self.assertEqual(shown, f"(no log file at {self.log})")
            await pilot.press("l")
            await pilot.pause()
            self.assertFalse(app.state.show_log)
            self.assertTrue(self.label(app).startswith("Message · #4"))
            self.assertEqual(app.focused.id, "posts")
            await pilot.press("p", "l")
            await pilot.press("escape")
            await pilot.pause()
            self.assertFalse(app.state.show_log)
            self.assertEqual(app.state.filter, "coordinator")
            self.assertTrue(self.label(app).startswith("Message · "))
            self.assertEqual(app.focused.id, "posts")

    async def test_a_taller_pane_re_pins_a_scrolled_log_to_the_tail(self):
        self.numbered(60)
        app = self.make_app()
        async with app.run_test(size=(120, 40)) as pilot:
            await self.open_log(app, pilot)
            await pilot.press("k", "k")
            await pilot.resize_terminal(120, 220)
            await pilot.pause()
            self.write_log("after-resize\n", "a")
            await self.load(app, pilot)
            self.assertEqual(self.body(app)[-1], "after-resize")

    async def test_unreadable_log_says_so(self):
        self.numbered(3)
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            with mock.patch.object(board, "read_log_tail", side_effect=PermissionError(13, "Permission denied")):
                await self.open_log(app, pilot)
                self.assertIn("(cannot read log file at", "".join(self.body(app)))

    async def test_log_opens_over_a_hidden_message_pane_and_enter_closes_it(self):
        self.numbered(5)
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("enter")
            self.assertFalse(app.query_one("#msg-sec").display)
            app.state.member = "w1"
            await pilot.press("l")
            await pilot.pause()
            self.assertTrue(app.query_one("#msg-sec").display)
            self.assertEqual(self.body(app)[-1], "line-005")
            await pilot.press("tab", "tab", "tab")
            self.assertEqual(app.state.focus, "message")
            await pilot.press("enter")
            await pilot.pause()
            self.assertFalse(app.state.show_log)
            self.assertFalse(app.query_one("#msg-sec").display)
            self.assertEqual(app.focused.id, "posts")

    async def test_log_follows_the_selected_member_and_survives_zoom(self):
        self.numbered(5)
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.open_log(app, pilot)
            await pilot.press("z")
            await pilot.pause()
            self.assertEqual(self.body(app)[-1], "line-005")
            await pilot.press("escape")
            self.assertFalse(app.state.show_log)
            self.assertEqual(app.focused.id, "message" if app.state.zoom else "posts")
            await pilot.press("escape", "l")
            app.state.member = "verifier"
            app.render_all()
            self.assertTrue(self.label(app).startswith("Log · verifier · "))

    async def test_member_name_cannot_escape_the_room_directory(self):
        with open(os.path.join(self.root, "secret.log"), "w", encoding="utf-8") as handle:
            handle.write("TOPSECRET\n")
        self.post(8, "../secret", "all", "hi")
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.open_log(app, pilot, member="../secret")
            self.assertNotIn("TOPSECRET", "".join(self.body(app)))
            self.assertIn("(no log file at", "".join(self.body(app)))

    async def test_legacy_room_name_cannot_escape_the_state_directory(self):
        state_dir = os.path.join(self.root, "state")
        os.makedirs(os.path.join(state_dir, "a"))
        for room, outside in ((".", state_dir), ("..", self.root), ("a/..", state_dir)):
            with self.subTest(room=room), mock.patch.dict(os.environ, {"THEBEES_STATE_DIR": state_dir}):
                with open(os.path.join(outside, "w1.log"), "w", encoding="utf-8") as handle:
                    handle.write("TOPSECRET\n")
                self.r.xadd(store.k_stream(room), store.make_fields("w1", "all", "hi"))
                app = board.ThebeesBoard(self.r, room, interval=0)
                async with app.run_test(size=SIZE) as pilot:
                    await settle(pilot, lambda: app.state.posts)
                    await pilot.press("l")
                    await pilot.pause()
                    self.assertEqual(app.state.member_name(), "w1")
                    self.assertNotIn("TOPSECRET", "".join(self.body(app)))
                    self.assertIn("(no log file at", "".join(self.body(app)))


@unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
class MouseTests(BoardCase):
    def add_workers(self, *names):
        for name in names:
            self.member(name, role="worker", model="claude-sonnet-5-5", state="working")

    async def load(self, app, pilot):
        """The panes take several layouts to find their places, and a click sent before then lands on another one."""
        await super().load(app, pilot)
        regions, unchanged, deadline = None, 0, time.time() + 5
        while unchanged < 5:
            self.assertLess(time.time(), deadline, "the panes never settled")
            await pilot.pause(0.02)
            before, regions = regions, [app.query_one(f"#{name}").region for name in board.PANES]
            unchanged = unchanged + 1 if regions == before else 0

    async def click(self, pilot, selector, x, y):
        self.assertTrue(await pilot.click(selector, offset=(x + 1, y)))
        await pilot.pause()

    async def wheel(self, pilot, selector, direction):
        kind = events.MouseScrollUp if direction < 0 else events.MouseScrollDown
        self.assertTrue(await pilot._post_mouse_events([kind], selector, offset=(3, 0)))
        await pilot.pause()

    async def test_clicking_a_roster_card_selects_it(self):
        self.add_workers("w2", "w3")
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            colw = board.card_width(app.query_one("#roster").size.width)
            stride, row = colw + 2, board.CARD_LINES + 1
            await self.click(pilot, "#roster", stride, 0)
            self.assertEqual((app.state.member_name(), app.state.focus), ("verifier", "roster"))
            self.assertEqual(app.focused.id, "roster")
            await self.click(pilot, "#roster", 2 * stride + colw - 1, board.CARD_LINES - 1)
            self.assertEqual(app.state.member_name(), "w1")
            await self.click(pilot, "#roster", colw - 1, row)
            self.assertEqual(app.state.member_name(), "w2")
            await self.click(pilot, "#roster", stride, row + 2)
            self.assertEqual(app.state.member_name(), "w3")
            for x, y in ((2 * stride, row), (colw, 0), (0, board.CARD_LINES)):
                await self.click(pilot, "#roster", x, y)
                self.assertEqual(app.state.member_name(), "w3", (x, y))

    async def test_clicking_a_scrolled_roster_and_the_retired_line(self):
        self.add_workers("w2", "w3", "w4", "w5", "w6")
        self.member("zz", role="worker", state="retired")
        app = self.make_app()
        async with app.run_test(size=(120, 36)) as pilot:
            await self.load(app, pilot)
            await pilot.press("tab", "tab", "down", "down")
            self.assertEqual(app.state.roster_top, 1)
            await self.click(pilot, "#roster", 0, 0)
            self.assertEqual(app.state.member_name(), app.state.active()[3])
            retired_row = app.query_one("#roster").size.height - 1
            await self.click(pilot, "#roster", 0, retired_row)
            self.assertEqual(app.state.member_name(), app.state.active()[3])

    async def settle(self, pilot):
        await pilot.pause()

    async def test_tall_screen_shows_every_member_and_sizes_the_message_to_its_text(self):
        self.add_workers("w2", "w3", "w4", "w5")
        for i in range(10, 40):
            self.post(i, "w1", "all", "short")
        app = self.make_app()
        async with app.run_test(size=(102, 64)) as pilot:
            await self.load(app, pilot)
            await self.settle(pilot)
            roster = text_of(app.query_one("#roster"))
            for name in app.state.active():
                self.assertIn(name, roster)
            self.assertEqual(app.query_one("#message").size.height, board.MIN_MESSAGE_ROWS)
            self.assertGreater(app.query_one("#posts").size.height, 15)
            self.post(50, "w1", "all", "\n".join(f"line {n}" for n in range(16)))
            await self.load(app, pilot)
            await self.settle(pilot)
            self.assertEqual(app.query_one("#message").size.height, 16)
            self.assertIn("line 15", text_of(app.query_one("#message")))

    async def test_panes_never_run_under_the_footer(self):
        for i in range(10, 20):
            self.post(i, "w1", "all", "\n".join(f"line {n}" for n in range(20)))
        for members, heights in ((3, (26, 30, 36, 50)), (10, (24, 28, 30))):
            self.add_workers(*(f"w{i}" for i in range(2, members - 1)))
            with self.subTest(members=members):
                app = self.make_app()
                async with app.run_test(size=(80, heights[0])) as pilot:
                    await self.load(app, pilot)
                    for height in heights:
                        await pilot.resize_terminal(80, height)
                        await self.settle(pilot)
                        with self.subTest(height=height):
                            self.assert_panes_above_footer(app)
                    if members == 10:
                        for key, panel in (("z", "message"), ("l", "message"), ("g", "message"),
                                           ("m", "compose"), ("slash", "search")):
                            await pilot.resize_terminal(80, 24)
                            await pilot.press(key)
                            await self.settle(pilot)
                            with self.subTest(mode=key):
                                self.assert_panes_above_footer(app)
                                self.assertGreater(app.query_one(f"#{panel}").region.height, 0)
                            await pilot.press(key if key in ("z", "l", "g") else "escape")

    async def test_compact_layout_keeps_posts_and_restores_panes_as_space_returns(self):
        self.add_workers(*(f"w{i}" for i in range(2, 9)))
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            for height, detail, roster_rows, message in ((50, True, 4, True), (30, False, 2, True),
                                                          (24, False, 1, True), (20, False, 1, False)):
                with self.subTest(height=height):
                    await pilot.resize_terminal(120 if height == 50 else 80, height)
                    await self.settle(pilot)
                    self.assertEqual(app.query_one("#detail").display, detail)
                    self.assertEqual(app.query_one("#roster").size.height, roster_rows * 5 - 1)
                    self.assertEqual(app.query_one("#msg-sec").display, message)
            await pilot.press("m")
            await pilot.resize_terminal(40, 12)
            await self.settle(pilot)
            self.assert_panes_above_footer(app)
            self.assertEqual(app.query_one("#posts").size.height, 3)
            await pilot.press("escape")
            await pilot.resize_terminal(*SIZE)
            await self.settle(pilot)
            self.assertTrue(app.query_one("#detail").display)
            self.assertTrue(app.query_one("#msg-sec").display)

    async def test_tiny_terminals_keep_the_board_running(self):
        self.add_workers(*(f"w{i}" for i in range(2, 9)))
        for view in ("cards", "hive"):
            app = board.ThebeesBoard(self.r, ROOM, interval=0, settings=Settings(view=view))
            async with app.run_test(size=SIZE) as pilot:
                await self.load(app, pilot)
                for key, reset in ((None, None), ("m", "escape"), ("l", "l"), ("z", "z")):
                    if key:
                        await pilot.press(key)
                    for size in ((300, 8), (80, 7), (40, 6), (80, 4), (20, 3)):
                        with self.subTest(view=view, key=key, size=size):
                            await pilot.resize_terminal(*size)
                            await pilot.pause()
                            self.assertEqual(app.size, size)
                    await pilot.resize_terminal(*SIZE)
                    await pilot.pause()
                    self.assert_panes_above_footer(app)
                    if reset:
                        await pilot.press(reset)

    async def test_seeded_resizes_keep_every_drawn_pane_in_sync(self):
        now = time.time()
        for seed in (2, 5, 31):
            rng = random.Random(seed)
            self.r.flushall()
            count = rng.randrange(31)
            self.add_workers(*(f"w{i}" for i in range(count)))
            for i in range(13 if count else 0):
                self.post(i, f"w{i % count}", "all", "first line\n" + "漢字 wide " * (i + 1))
            app = board.ThebeesBoard(self.r, ROOM, interval=0, settings=Settings(view=rng.choice(("cards", "hive"))))
            clock = mock.Mock(wraps=time)
            clock.time.return_value = now
            with mock.patch.object(board, "time", clock):
                async with app.run_test(size=SIZE) as pilot:
                    await self.load(app, pilot)
                    for step in range(6):
                        size = (rng.randint(40, 200), rng.randint(12, 60))
                        key = rng.choice(("z", "l", "g", "m", "slash", "v", "enter", "space"))
                        keys = ("escape", key) if app.state.typing else (key,)
                        await pilot.press(*keys)
                        await pilot.resize_terminal(*size)
                        await self.settle(pilot)
                        with self.subTest(seed=seed, step=step, members=count, size=size, key=key):
                            self.assert_panes_above_footer(app)
                            self.assert_pane_rows(app, now)

    async def test_scrolling_back_through_posts_keeps_every_pane_in_place(self):
        self.add_workers("w2", "w3")
        self.r.hset(store.k_member(ROOM, "w2"), mapping={"doing": "long " * 60, "workspace": "/tmp/" + "deep/" * 40})
        for i in range(10, 60):
            sender = ("w1", "w2", "verifier")[i % 3]
            self.post(i, sender, "all", "\n".join(f"line {n}" for n in range((1, 3, 25, 70)[i % 4])))
        app = self.make_app()
        async with app.run_test(size=(102, 64)) as pilot:
            await self.load(app, pilot)
            await self.wheel(pilot, "#posts", -1)
            self.assertFalse(app.state.follow)
            await self.load(app, pilot)
            where = [app.query_one(f"#{name}").region for name in board.PANES]
            for _ in range(20):
                await self.wheel(pilot, "#posts", -1)
                await pilot.pause(0.05)
                await self.settle(pilot)
                self.assertEqual([app.query_one(f"#{name}").region for name in board.PANES], where, app.state.sel)
            self.assertGreater(app.query_one("#message").size.height, 10)
            self.assertGreater(app.query_one("#posts").size.height, board.MIN_POST_ROWS)

    async def test_one_long_status_does_not_squeeze_out_the_posts_while_reading_back(self):
        self.add_workers(*(f"w{i}" for i in range(2, 11)))
        self.r.hset(store.k_member(ROOM, "w2"), "doing", "long " * 300)
        for i in range(10, 40):
            self.post(i, ("w1", "w2")[i % 2], "all", "short")
        for size in ((80, 30), (120, 50)):
            app = self.make_app()
            async with app.run_test(size=size) as pilot:
                await self.load(app, pilot)
                await pilot.press("k")
                await self.load(app, pilot)
                for _ in range(2):
                    self.assertLessEqual(app.query_one("#detail").size.height, board.DETAIL_ROWS + 1)
                    self.assertLess(app.query_one("#posts").region.y, app.query_one("#bottom").region.y)
                    await pilot.press("k")
                    await self.load(app, pilot)

    async def test_very_long_message_leaves_room_for_posts(self):
        for i in range(10, 40):
            self.post(i, "w1", "all", "short")
        self.post(50, "w1", "all", "\n".join(f"line {n}" for n in range(200)))
        app = self.make_app()
        async with app.run_test(size=(102, 64)) as pilot:
            await self.load(app, pilot)
            await self.settle(pilot)
            self.assertEqual(app.query_one("#posts").size.height, board.MIN_POST_ROWS)
            self.assertEqual(app.query_one("#foot").region.bottom, 64)

    async def test_clicking_a_post_selects_it_and_stops_following(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("tab")
            await self.click(pilot, "#posts", 10, 1)
            st = app.state
            self.assertEqual((st.sel, st.member, st.follow, st.focus), (1, "w1", False, "posts"))
            self.assertEqual(app.focused.id, "posts")
            self.post(9, "verifier", "all", "newer")
            await self.load(app, pilot)
            self.assertEqual(st.sel, 1)
            blank_row = app.query_one("#posts").size.height - 1
            self.assertGreater(blank_row, len(st.posts))
            await self.click(pilot, "#posts", 10, blank_row)
            self.assertEqual(st.sel, 1)

    async def test_clicking_around_an_expanded_post(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("k", "k", "k", "space")
            await pilot.pause()
            rows = text_of(app.query_one("#posts")).split("\n")
            second = next(i for i, row in enumerate(rows) if "#2 " in row)
            self.assertGreater(second, 1)
            await self.click(pilot, "#posts", 10, second)
            self.assertEqual((app.state.sel, app.state.member), (1, "w1"))
            await self.click(pilot, "#posts", 10, second - 1)
            self.assertEqual((app.state.sel, app.state.member), (0, "coordinator"))

    async def test_a_long_code_fence_line_does_not_shift_clicks(self):
        self.r.flushall()
        self.post(0, "w1", "all", "```" + "y" * 300 + "\ncode\n```")
        self.post(1, "verifier", "all", "after")
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("k", "space")
            await pilot.pause()
            width = app.query_one("#posts").size.width
            rows = text_of(app.query_one("#posts")).split("\n")
            self.assertTrue(all(len(row) <= width for row in rows), rows)

    async def test_clicking_a_scrolled_posts_pane(self):
        for i in range(10, 50):
            self.post(i, "w1" if i % 2 else "verifier", "all", f"post {i}")
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            self.assertGreater(app.state.post_top, 0)
            top = app.state.post_top
            await self.click(pilot, "#posts", 10, 0)
            self.assertEqual((app.state.sel, app.state.post_top), (top, top))
            self.assertTrue(text_of(app.query_one("#posts")).startswith("> "))
            await self.click(pilot, "#posts", 10, 2)
            self.assertEqual(app.state.sel, top + 2)

    async def test_post_tail_fills_the_pane_after_open_resize_and_zoom(self):
        for i in range(10, 40):
            self.post(i, "w1", "all", f"tail row {i}\nsecond line")
        for start_height in (24, 36, 50):
            app = self.make_app()
            async with app.run_test(size=(80, start_height)) as pilot:
                await self.load(app, pilot)
                for action in (None, "space", 50, 24, "z", "escape", 40):
                    if isinstance(action, int):
                        await pilot.resize_terminal(80, action)
                    elif action:
                        await pilot.press(action)
                    await self.settle(pilot)
                    pane = app.query_one("#posts")
                    if app.query_one("#posts-sec").display:
                        rows = text_of(pane).splitlines()
                        self.assertEqual(len(rows), pane.size.height, (start_height, action))
                        self.assertIn("second line" if action else "tail row 39", rows[-1])
                first = app.state.line_seqs[app.state.post_top]
                await self.click(pilot, "#posts", 10, 0)
                self.assertEqual(app.state.selected_post().seq, first)

    async def test_search_keeps_the_middle_in_place_and_thread_tail_backfills(self):
        for i in range(10, 50):
            self.r.xadd(
                store.k_stream(ROOM),
                {"from": "w1", "to": "all", "body": f"tail row {i}", "reply_to": f"{BASE_MS}-0" if i % 2 else ""},
                id=f"{BASE_MS + i * 60_000}-0",
            )
        app = self.make_app()
        async with app.run_test(size=(80, 24)) as pilot:
            await self.load(app, pilot)
            await pilot.press("/")
            await type_text(pilot, "tail row 13")
            await pilot.press("enter")
            pane = app.query_one("#posts")
            first_row = text_of(pane).splitlines()[0]
            await pilot.resize_terminal(80, 36)
            await self.settle(pilot)
            self.assertEqual(text_of(pane).splitlines()[0], first_row)
            self.assertFalse(app.state.follow)
            await pilot.resize_terminal(80, 24)
            await pilot.press("escape", "t", *("j" for _ in range(18)))
            self.assertIn("thread (21)", text_of(app.query_one("#posts-label")))
            await pilot.resize_terminal(80, 50)
            await self.settle(pilot)
            rows = text_of(pane).splitlines()
            self.assertEqual(len(rows), min(pane.size.height, 21))
            self.assertIn("tail row 49", rows[-1])
            self.assertNotIn("tail row 48", text_of(pane))

    async def test_moving_down_past_the_last_post_follows_again(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            st = app.state
            await pilot.press("k", "j")
            self.assertEqual((st.sel, st.follow), (3, False))
            self.assertIn("[follow: off]", text_of(app.query_one("#posts-label")))
            await pilot.press("j")
            self.assertEqual((st.sel, st.follow), (3, True))
            self.assertIn("[follow: on]", text_of(app.query_one("#posts-label")))
            self.post(9, "verifier", "all", "newer")
            await self.load(app, pilot)
            self.assertEqual(st.sel, 4)
            await pilot.press("k")
            self.assertFalse(st.follow)
            await self.wheel(pilot, "#posts", 1)
            await self.wheel(pilot, "#posts", 1)
            self.assertTrue(st.follow)
            self.post(10, "verifier", "all", "newest")
            await self.load(app, pilot)
            self.assertEqual(st.sel, 5)

    async def test_moving_past_the_end_of_an_archived_or_empty_list_does_not_follow(self):
        self.assertFalse(board.BoardState(ROOM, archive_id=f"{ROOM}:1").follow)
        state = board.BoardState(ROOM, archive_id=f"{ROOM}:1")
        state.ingest(board.fetch(self.r, ROOM, "-", 0))
        state.move_post(99)
        self.assertEqual((state.sel, state.follow), (3, False))
        empty = board.BoardState(ROOM)
        empty.follow = False
        empty.move_post(1)
        self.assertEqual((empty.sel, empty.follow), (0, False))

    async def test_a_burst_of_wheel_events_renders_a_few_times_and_ends_on_the_right_row(self):
        for i in range(10, 80):
            self.post(i, "w1", "all", f"post {i}")
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            app.board.wheel_pane("posts", -1)
            await self.load(app, pilot)
            with mock.patch.object(app.board, "render_panes", wraps=app.board.render_panes) as drawn:
                for _ in range(39):
                    app.board.wheel_pane("posts", -1)
                await pilot.pause(0.2)
                self.assertLessEqual(drawn.call_count, 3)
            self.assertEqual(app.state.sel, 33)
            selected = next(row for row in text_of(app.query_one("#posts")).split("\n") if row.startswith("> "))
            self.assertIn("#34 ", selected)

    async def test_scrolling_a_message_wraps_it_once(self):
        self.post(9, "w1", "all", "\n".join(f"row {i}" for i in range(80)))
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            with mock.patch.object(board, "body_lines", wraps=board.body_lines) as wrapped:
                for _ in range(5):
                    app.state.scroll_message(3)
                    app.render_all()
                self.assertEqual(wrapped.call_count, 0)
                self.assertTrue(text_of(app.query_one("#message")).startswith("row 15\n"))
                await pilot.resize_terminal(70, 50)
                await pilot.pause(0.1)
                self.assertGreater(wrapped.call_count, 0)

    async def test_the_wrapped_message_follows_members_search_and_selection(self):
        self.post(9, "w1", "all", "ask @newcomer about the needle")
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            before = app.query_one("#message").content
            self.member("newcomer", role="worker", state="working")
            await self.load(app, pilot)
            self.assertNotEqual(app.query_one("#message").content.spans, before.spans)
            plain = app.query_one("#message").content.spans
            app.state.search_query = "needle"
            app.render_all()
            self.assertNotEqual(app.query_one("#message").content.spans, plain)
            app.state.search_query = ""
            app.render_all()
            self.assertEqual(app.query_one("#message").content.spans, plain)
            app.state.select_post(1)
            app.render_all()
            self.assertIn("Working on", text_of(app.query_one("#message")))

    async def test_moving_past_the_end_of_an_isolated_thread_does_not_follow(self):
        self.r.xadd(
            store.k_stream(ROOM),
            {"from": "w1", "to": "all", "body": "reply", "kind": "msg", "reply_to": f"{BASE_MS}-0"},
            id=f"{BASE_MS + 9 * 60_000}-0",
        )
        self.post(10, "w1", "all", "outside the thread")
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            st = app.state
            await pilot.press("k", "t")
            self.assertEqual(len(st.visible()), 2)
            await pilot.press(*"jjjj")
            self.assertFalse(st.follow)
            await pilot.press("t")
            await self.load(app, pilot)
            self.assertEqual(st.sel, 4)

    async def test_wheel_moves_posts_roster_and_message(self):
        self.add_workers("w2", "w3")
        self.post(9, "w1", "all", "\n".join(f"row {i}" for i in range(80)))
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            st = app.state
            await self.wheel(pilot, "#message", 1)
            self.assertEqual(st.msg_top, 3)
            self.assertTrue(text_of(app.query_one("#message")).startswith("row 3\n"))
            await self.wheel(pilot, "#message", -1)
            await self.wheel(pilot, "#message", -1)
            self.assertEqual(st.msg_top, 0)
            await self.wheel(pilot, "#posts", -1)
            self.assertEqual((st.sel, st.follow), (3, False))
            await self.wheel(pilot, "#posts", 1)
            self.assertEqual(st.sel, 4)
            st.member = "coordinator"
            await self.wheel(pilot, "#roster", 1)
            self.assertEqual(st.member_name(), "w2")
            await self.wheel(pilot, "#roster", -1)
            self.assertEqual(st.member_name(), "coordinator")
            self.assertEqual(st.focus, "posts")

    async def test_wheel_scrolls_the_log(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"THEBEES_STATE_DIR": root}):
            os.makedirs(os.path.join(root, ROOM))
            with open(os.path.join(root, ROOM, "coordinator.log"), "w", encoding="utf-8") as handle:
                handle.write("".join(f"l{i}\n" for i in range(100)))
            app = self.make_app()
            async with app.run_test(size=SIZE) as pilot:
                await self.load(app, pilot)
                await pilot.press("l")
                await pilot.pause()
                await self.wheel(pilot, "#message", -1)
                self.assertTrue(text_of(app.query_one("#message")).endswith("l96"))
                await self.wheel(pilot, "#message", 1)
                self.assertTrue(text_of(app.query_one("#message")).endswith("l99"))

    async def test_hints_name_the_new_keys(self):
        for hint in ("esc back", "m msg", "l log", "d done", "? help"):
            self.assertIn(hint, board.HINTS)
        self.assertLessEqual(len(board.HINTS), 102)
        self.assertTrue(board.HINTS.startswith("esc back"))
        self.assertTrue(board.ARCHIVE_HINTS.startswith("esc back"))


@unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
class HelpAndArchiveBoardTests(BoardCase):
    def seed_archive(self, room="old-thebees", stamp=1_795_902_722_066):
        aid = f"{room}:{stamp}"
        self.r.hset(store.archive_meta(aid), "title", "Archived epic")
        self.r.hset(store.archive_member(aid, "coordinator"), mapping={"role": "coordinator", "state": "retired"})
        self.r.hset(store.archive_member(aid, "w1"), mapping={"role": "worker", "model": "claude-sonnet-5-5", "state": "retired"})
        self.r.sadd(store.archive_groups(aid, "w1"), "workers")
        self.r.xadd(
            store.archive_stream(aid),
            {"from": "coordinator", "to": "all", "body": "Initial brief", "kind": "msg"},
            id=f"{BASE_MS}-0",
        )
        self.r.xadd(
            store.archive_stream(aid),
            {"from": "coordinator", "to": "all", "body": "Shipped", "kind": "done"},
            id=f"{BASE_MS + 60_000}-0",
        )
        return aid

    async def test_question_mark_opens_and_closes_help_modal(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("?")
            await pilot.pause()
            self.assertIsInstance(app.screen, board.HelpModal)
            self.assertIn("thebees board · help", text_of(app.screen.query_one("#help-box")))
            await pilot.press("?")
            await pilot.pause()
            self.assertNotIsInstance(app.screen, board.HelpModal)
            await pilot.press("?")
            await pilot.pause()
            self.assertIsInstance(app.screen, board.HelpModal)
            await pilot.press("q")
            await pilot.pause()
            self.assertTrue(app.is_running)
            self.assertNotIsInstance(app.screen, board.HelpModal)

    async def test_question_mark_types_literally_while_composing_and_cancels_finish(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("m")
            await type_text(pilot, "ready?")
            self.assertNotIsInstance(app.screen, board.HelpModal)
            self.assertEqual(app.query_one("#compose-input").value, "ready?")
            await pilot.press("escape")
            await pilot.press("d", "?")
            await pilot.pause()
            self.assertFalse(app.state.pending_finish)
            self.assertNotIsInstance(app.screen, board.HelpModal)
            self.assertEqual(status_of(app), "cancelled")

    async def test_archived_board_loads_read_only_and_blocks_writes(self):
        aid = self.seed_archive()
        app = board.ThebeesBoard(self.r, "old-thebees", interval=0, archive_id=aid)
        async with app.run_test(size=SIZE) as pilot:
            await settle(pilot, lambda: len(app.state.posts) == 2)
            header = text_of(app.query_one("#header"))
            self.assertIn('thebees archive "old-thebees" · Archived epic', header)
            self.assertIn("2 posts", header)
            self.assertIn("✓ finished", header)
            self.assertIn("[read-only]", header)
            await pilot.press("m")
            await pilot.pause()
            self.assertFalse(app.query_one("#compose").display)
            self.assertIn("read-only", status_of(app))
            await pilot.press("d")
            await pilot.pause()
            self.assertFalse(app.state.pending_finish)
            self.assertIn("read-only", status_of(app))
            await pilot.press("?")
            await pilot.pause()
            self.assertIn("thebees archive · help", text_of(app.screen.query_one("#help-box")))
            await pilot.press("escape")
            await pilot.press("escape")
        self.assertEqual(app.return_value, board.PICKER_ARCHIVED)

    async def test_archive_tail_fills_the_pane_when_it_grows(self):
        aid = self.seed_archive()
        for i in range(2, 40):
            self.r.xadd(
                store.archive_stream(aid),
                {"from": "w1", "to": "all", "body": f"archive row {i}", "kind": "msg"},
                id=f"{BASE_MS + i * 60_000}-0",
            )
        app = board.ThebeesBoard(self.r, "old-thebees", interval=0, archive_id=aid)
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot, lambda: app.state.loaded)
            await pilot.press("/")
            await type_text(pilot, "archive row 39")
            await pilot.press("enter")
            await pilot.resize_terminal(80, 50)
            await pilot.pause()
            pane = app.query_one("#posts")
            rows = text_of(pane).splitlines()
            self.assertEqual(len(rows), pane.size.height)
            self.assertIn("archive row 39", rows[-1])
            self.assertFalse(app.state.follow)

    async def test_finished_archive_keeps_panes_above_the_footer(self):
        aid = self.seed_archive()
        for i in range(2, 10):
            self.r.hset(store.archive_member(aid, f"w{i}"), mapping={"role": "worker", "state": "waiting"})
        app = board.ThebeesBoard(self.r, "old-thebees", interval=0, archive_id=aid)
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot, lambda: len(app.state.posts) == 2)
            await pilot.pause()
            self.assertTrue(app.query_one("#banner").display)
            self.assert_panes_above_footer(app)
            self.assertGreaterEqual(app.query_one("#posts").size.height, 3)

    async def test_escape_unwinds_overlays_then_returns_to_picker(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("p")
            self.assertIsNotNone(app.state.filter)
            await pilot.press("escape")
            self.assertTrue(app.is_running)
            self.assertIsNone(app.state.filter)
            await pilot.press("escape")
        self.assertEqual(app.return_value, board.PICKER)


@unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
class HudAndControlsTests(BoardCase):
    async def test_unit_hotkeys_1_to_9_select_member_and_switch_log(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"THEBEES_STATE_DIR": root}):
            os.makedirs(os.path.join(root, ROOM))
            for name in ("coordinator", "verifier", "w1"):
                with open(os.path.join(root, ROOM, f"{name}.log"), "w", encoding="utf-8") as handle:
                    handle.write(f"log-of-{name}\n")
            app = self.make_app()
            async with app.run_test(size=SIZE) as pilot:
                await self.load(app, pilot)
                self.assertEqual(app.state.active(), ["coordinator", "verifier", "w1"])
                await pilot.press("3")
                self.assertEqual((app.state.member_name(), app.state.focus), ("w1", "roster"))
                await pilot.press("l")
                self.assertIn("log-of-w1", text_of(app.query_one("#message")))
                await pilot.press("2")
                self.assertEqual(app.state.member_name(), "verifier")
                self.assertIn("log-of-verifier", text_of(app.query_one("#message")))
                await pilot.press("9")
                self.assertEqual(app.state.member_name(), "verifier")

    async def test_speaking_pulse_budget_bar_sparkline_and_victory_banner(self):
        self.r.hset(store.k_member(ROOM, "w1"), mapping={"tokens_in": 800, "tokens_out": 200, "cost_usd": 0.80})
        self.r.hset(store.k_member(ROOM, "verifier"), mapping={"tokens_in": 200, "tokens_out": 50, "cost_usd": 0.20})
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            self.assertFalse(app.query_one("#banner").display)
            self.assertIn("━", text_of(app.query_one("#roster")))
            self.assertIn("3m 00s", text_of(app.query_one("#posts-label")))
            self.post(5, "verifier", "all", "Found one issue")
            await self.load(app, pilot)
            self.assertIn("▸ posted", text_of(app.query_one("#roster")))
            self.post(6, "coordinator", "all", "All merged", kind="done")
            await self.load(app, pilot)
            self.assertTrue(app.query_one("#banner").display)
            self.assertIn("MISSION COMPLETE", text_of(app.query_one("#banner")))

    async def test_slash_search_highlights_and_jumps_with_n_and_N(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("/")
            await pilot.pause()
            self.assertTrue(app.query_one("#search").display)
            await type_text(pilot, "w1")
            await pilot.press("enter")
            await pilot.pause()
            self.assertFalse(app.query_one("#search").display)
            self.assertEqual(app.state.search_query, "w1")
            self.assertIn("/w1", text_of(app.query_one("#posts-label")))
            first_sel = app.state.sel
            await pilot.press("n")
            self.assertNotEqual(app.state.sel, first_sel)
            await pilot.press("N")
            self.assertEqual(app.state.sel, first_sel)
            await pilot.press("escape")
            self.assertTrue(app.is_running)
            self.assertEqual(app.state.search_query, "")

    async def test_stop_worker_copy_thread_and_alert_bell(self):
        copied = []
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"THEBEES_STATE_DIR": root}):
            first_id = self.r.xrange(store.k_stream(ROOM))[0][0]
            self.r.xadd(
                store.k_stream(ROOM),
                {"from": "w1", "to": "coordinator", "body": "Replying to plan", "kind": "msg", "reply_to": first_id},
                id=f"{BASE_MS + 300_000}-0",
            )
            app = board.ThebeesBoard(self.r, ROOM, interval=0, copier=lambda text: (copied.append(text), (True, None))[1])
            async with app.run_test(size=SIZE) as pilot:
                await self.load(app, pilot)
                # Copy post body
                await pilot.press("c")
                self.assertEqual(copied[-1], "Replying to plan")
                self.assertIn("copied post #5", status_of(app))
                # Thread isolation (`t`)
                await pilot.press("t")
                self.assertEqual(len(app.state.visible()), 2)
                self.assertIn("thread (2)", text_of(app.query_one("#posts-label")))
                await pilot.press("t")
                self.assertEqual(len(app.state.visible()), 5)
                # Copy workspace when focused on roster
                await pilot.press("3", "c")
                self.assertEqual(copied[-1], "/tmp/does-not-exist")
                # Stop worker `s` then `y`
                await pilot.press("s")
                self.assertEqual(app.state.pending_stop, "w1")
                await pilot.press("y")
                await pilot.pause()
                self.assertEqual(self.stream()[-1]["body"], store.SHUTDOWN)
                self.assertEqual(self.stream()[-1]["to"], "w1")
                self.assertTrue(os.path.exists(os.path.join(root, ROOM, "stop-w1")))
                # Coordinator cannot be stopped with `s`
                await pilot.press("1", "s")
                self.assertIsNone(app.state.pending_stop)
                self.assertIn("cannot stop coordinator", status_of(app))
                # Alert bell (`a`) rings only on question/system/done
                with mock.patch.object(app, "bell") as bell:
                    await pilot.press("a")
                    self.assertTrue(app.state.bell)
                    self.assertIn("[bell]", text_of(app.query_one("#posts-label")))
                    self.r.xadd(store.k_stream(ROOM), store.make_fields("verifier", "all", "normal update", kind="msg"))
                    await self.load(app, pilot)
                    bell.assert_not_called()
                    self.r.xadd(store.k_stream(ROOM), store.make_fields("verifier", "all", "need input?", kind="question"))
                    await self.load(app, pilot)
                    bell.assert_called_once()

    async def test_comms_beam_spinner_and_tactical_comms_map_g(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            # Working card shows braille spinner alongside ● working
            roster_text = text_of(app.query_one("#roster"))
            self.assertIn("● working", roster_text)
            self.assertTrue(any(ch in roster_text for ch in board.SPINNER_FRAMES))
            # Incoming post triggers animated comms beam on #comms-bus
            self.r.xadd(store.k_stream(ROOM), store.make_fields("w1", "@verifier", "check this fix"))
            await self.load(app, pilot)
            bus_text = text_of(app.query_one("#comms-bus"))
            self.assertIn("w1 ▸ @verifier", bus_text)
            self.assertIn("●", bus_text)
            # Pressing `g` opens Tactical Comms Map in #message, `esc` closes it
            await pilot.press("g")
            await pilot.pause()
            self.assertTrue(app.state.show_graph)
            self.assertIn("Comms Map", text_of(app.query_one("#message-label")))
            graph_body = text_of(app.query_one("#message"))
            self.assertIn("Top routes", graph_body)
            self.assertIn("Unit activity", graph_body)
            self.assertIn("@verifier", graph_body)
            await pilot.press("escape")
            await pilot.pause()
            self.assertFalse(app.state.show_graph)
            self.assertTrue(app.is_running)
            self.assertTrue(text_of(app.query_one("#message-label")).startswith("Message · "))


def bits(rows):
    """The bitmap behind quadrant block rows, as `#` and `.` strings."""
    out = []
    for row in rows:
        cells = [QUADRANTS.index(ch) for ch in row]
        for top in (1, 4):
            out.append("".join("#" if cell & bit else "." for cell in cells for bit in (top, top * 2)))
    return out


class PureHelperTests(unittest.TestCase):
    @unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
    def test_codex_outline_and_claude_body_stay_in_place_while_they_animate(self):
        def dots(rows):
            return [[ord(ch) - 0x2800 if ch != " " else 0 for ch in row] for row in rows]

        outline = dots(board.AVATARS["codex"]["dim"][1:])
        for frame in board.AVATARS["codex"]["working"] + board.AVATARS["codex"]["waiting"]:
            for row, kept in zip(dots(frame[1:]), outline):
                self.assertEqual([cell & keep for cell, keep in zip(row, kept)], kept)
        for frame in board.AVATARS["claude"]["working"]:
            bitmap = bits(frame[1:])
            self.assertEqual([row[1:9] for row in (bitmap[0], bitmap[2], bitmap[3])], ["#" * 8] * 3)

    @unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
    def test_claude_is_filled_moves_while_working_and_looks_different_in_each_state(self):
        clawd = board.AVATARS["claude"]
        self.assertGreaterEqual(len(set(clawd["working"])), 6)
        for rows in zip(*(bits(frame[1:]) for frame in clawd["working"])):
            self.assertLessEqual(len(set(rows)), 4)
        filled = {
            state: "".join(bits(rows[1:])).count("#")
            for state, rows in (("working", clawd["working"][0]), ("waiting", clawd["waiting"][0]), ("dim", clawd["dim"]))
        }
        self.assertGreater(filled["working"], 1.4 * filled["dim"])
        self.assertGreater(filled["waiting"], 1.2 * filled["dim"])
        st = board.BoardState("r")
        st.members = {
            name: {"model": "claude-opus-5-5", "state": state, "present": present}
            for name, state, present in (("w", "working", True), ("z", "waiting", True), ("g", "working", False))
        }
        st.colors = {"w": 0, "z": 0, "g": 0}
        tints = {name: {str(t.style) for t in board.avatar_lines(st, name, 0)[1:]} for name in ("z", "g")}
        self.assertEqual(tints["g"], {board.GHOST})
        self.assertNotIn(clawd["colors"][0], tints["z"])

    @unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
    def test_a_gone_card_has_a_gray_name_and_a_red_cross(self):
        st = board.BoardState("r")
        st.members = {
            "here": {"model": "claude-opus-5-5", "state": "working", "present": True},
            "away": {"model": "claude-opus-5-5", "state": "working", "present": False},
        }
        st.assign_colors()
        status = board.status_text(st, "away", 100)
        self.assertEqual((status.plain, str(status.style)), ("✕ gone", board.GONE_STYLE))
        names = {n: {str(span.style) for span in board.name_line(st, n, 30).spans} for n in ("here", "away")}
        self.assertTrue(any(board.DIM in style for style in names["away"]))
        self.assertFalse(any(st.color("away") in style for style in names["away"]))
        self.assertTrue(any(st.color("here") in style for style in names["here"]))

    @unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
    def test_sprite_colors_drift_in_small_steps_and_loop(self):
        for vendor in ("codex", "claude"):
            spec = board.AVATARS[vendor]
            for row in (1, 2, 3):
                for col in range(board.AVATAR_WIDTH):
                    shades = [
                        board.hex_to_rgb(board.copper(spec["colors"][0], spec["glow"], row, col, frame))
                        for frame in range(board.AVATAR_LOOP)
                    ]
                    steps = [max(abs(a - b) for a, b in zip(shades[i - 1], shades[i])) for i in range(len(shades))]
                    self.assertLess(max(steps), 45, (vendor, row, col))
                    self.assertGreater(len(set(shades)), 10)

    @unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
    def test_vendor_detection_and_avatar_cell_widths(self):
        from rich.cells import cell_len
        cases = [
            ({"model": "gemini-4-neon-high", "harness": "agy"}, "gemini"),
            ({"model": "gemini-helium-high", "harness": "agy"}, "gemini"),
            ({"model": "helium-high", "harness": "cmd"}, "gemini"),
            ({"model": "claude-sonnet-5-5", "harness": "claude"}, "claude"),
            ({"model": "gpt-6.2-sol", "harness": "codex"}, "codex"),
            ({"model": "deepseek/deepseek-flash", "harness": "omp"}, "deepseek"),
            ({"model": "glm-5.3-flash", "harness": "omp"}, "omp"),
            ({"model": "unknown-model", "harness": "cmd"}, "generic"),
        ]
        for info, expected in cases:
            with self.subTest(info=info):
                self.assertEqual(board.vendor_of(info), expected)
        for vendor, spec in board.AVATARS.items():
            for frame in (*spec["working"], *spec["waiting"], spec["dim"]):
                self.assertEqual(len(frame), board.CARD_LINES, f"{vendor} frame height")
                for row in frame:
                    self.assertEqual(cell_len(row), board.AVATAR_WIDTH, f"{vendor} row {row!r} width")

    def test_card_shows_model_first_and_account_when_it_fits(self):
        opus = {"model": "claude-opus-5-5", "harness": "claude-sigint"}
        codex = {"model": "gpt-6.2-terra", "harness": "codex"}
        omp = {"model": "anthropic-sigint/claude-sonnet-5-5", "harness": "omp"}
        cases = [
            (opus, 40, "opus-5-5 (claude-sigint)"),
            (opus, 24, "opus-5-5 (claude-sigint)"),
            (opus, 23, "opus-5-5"),
            (opus, 5, "opus…"),
            (codex, 21, "gpt-6.2-terra (codex)"),
            (codex, 20, "gpt-6.2-terra"),
            (omp, 30, "sonnet-5-5 (omp)"),
            (omp, 12, "sonnet-5-5"),
            ({"model": "gpt-6.2-terra"}, 40, "gpt-6.2-terra"),
            ({"harness": "codex"}, 40, "codex"),
            ({}, 40, "-"),
        ]
        for info, width, expected in cases:
            with self.subTest(info=info, width=width):
                self.assertEqual(board.runtime_text(info, width), expected)

    def test_a_member_without_presence_is_gone_whatever_state_it_left(self):
        st = board.BoardState("r")
        st.members = {
            "idle": {"state": "waiting", "present": True},
            "died-idle": {"state": "waiting", "present": False},
            "died-busy": {"state": "working", "present": False},
            "done": {"state": "retired", "present": False},
        }
        self.assertEqual(
            {name: st.status(name) for name in st.members},
            {"idle": "waiting", "died-idle": "gone", "died-busy": "gone", "done": "retired"},
        )
        self.assertEqual(st.waiting_count(), 1)

    @unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
    def test_avatar_animation_and_distinct_member_tints(self):
        st = board.BoardState("r")
        st.members = {
            "bee": {"model": "gemini-4-hydrogen-high", "harness": "agy", "state": "working", "present": True},
            "clawd-1": {"model": "claude-sonnet-5-5", "harness": "claude", "state": "waiting", "present": True},
            "clawd-2": {"model": "claude-sonnet-5-5", "harness": "claude", "state": "working", "present": True},
            "whale": {"model": "deepseek/deepseek-flash", "harness": "omp", "state": "working", "present": True},
            "codex": {"model": "gpt-6.2-sol", "harness": "codex", "state": "working", "present": True},
            "gone-w": {"model": "claude-opus-5-5", "harness": "claude", "state": "working", "present": False},
        }
        st.assign_colors()
        self.assertGreaterEqual(len({tuple(t.plain for t in board.avatar_lines(st, "bee", f)) for f in range(4)}), 3)
        self.assertGreaterEqual(len({tuple(t.plain for t in board.avatar_lines(st, "whale", f)) for f in range(4)}), 3)
        self.assertGreaterEqual(len({tuple(t.plain for t in board.avatar_lines(st, "codex", f)) for f in range(4)}), 3)
        self.assertGreaterEqual(len({tuple(t.plain for t in board.avatar_lines(st, "clawd-1", f)) for f in range(8)}), 3)
        self.assertEqual(len({tuple(t.plain for t in board.avatar_lines(st, "gone-w", f)) for f in range(8)}), 1)
        self.assertNotEqual(
            board.avatar_color(st, "clawd-1", board.AVATARS["claude"]),
            board.avatar_color(st, "clawd-2", board.AVATARS["claude"]),
        )

    @unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
    def test_destination_agents_are_colored_in_sender_cell(self):
        st = board.BoardState("r")
        st.members = {
            "coordinator": {"role": "coordinator"},
            "w1": {"role": "worker"},
            "verifier": {"role": "verifier"},
        }
        st.assign_colors()
        post = board.Post(1, "1-0", 1000, "w1", "@coordinator,@verifier,@unknown", "hi")
        cell = board.sender_cell(post, st, 40)
        spans = {(cell.plain[s.start:s.end], s.style) for s in cell.spans}
        self.assertIn(("@coordinator", st.color("coordinator")), spans)
        self.assertIn(("@verifier", st.color("verifier")), spans)
        self.assertIn(("@unknown", board.DIM), spans)

    @unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
    def test_rgb_easing_heat_sparkline_and_victory_shimmer(self):
        self.assertEqual(board.lerp_hex("#000000", "#ffffff", 0.0), "#000000")
        self.assertEqual(board.lerp_hex("#000000", "#ffffff", 1.0), "#ffffff")
        self.assertGreater(board.ease_out(0.5), 0.5)
        posts = [board.Post(i + 1, f"{1000 + i * 1000}-0", 1000 + i * 1000, "w1", "all", "x") for i in range(6)]
        spark = board.sparkline_text(posts)
        self.assertTrue(spark.plain.strip())
        self.assertTrue(spark.spans)
        st = board.BoardState("r")
        st.members = {"coordinator": {"role": "coordinator"}}
        st.posts = [board.Post(1, "1000-0", 1000, "coordinator", "all", "done", kind="done")]
        st.finished_at = 100.0
        banner = board.mission_banner(st, now=100.4)
        self.assertIn("MISSION COMPLETE", banner.plain)
        self.assertTrue(any(s.style and getattr(s.style, "bold", False) for s in banner.spans))


if __name__ == "__main__":
    unittest.main()
