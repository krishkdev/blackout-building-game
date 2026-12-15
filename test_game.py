import unittest
from unittest.mock import Mock, patch
import blackout_game as game


class Mechanics(unittest.TestCase):
    def setUp(self):
        self.g = game.Game()
        self.g.audio = Mock()
        self.g.begin_round(game.time.monotonic())

    def test_sneak_and_cooldown(self):
        g = self.g
        target = game.bfs_step(g.player, game.EXIT)
        direction = next(k for k, (r, c) in game.DIRECTIONS.items()
                         if (g.player[0]+r, g.player[1]+c) == target)
        self.assertTrue(g.move(direction, True))
        self.assertEqual(g.noise, 0.22)
        self.assertFalse(g.move(direction))
        self.assertEqual(g.player, target)

    def test_terminal_states(self):
        for pos, elapsed, outcome in [(game.EXIT, 1, "won"), (self.g.hunter, 1, "caught"),
                                      (game.START, game.ROUND_SECONDS, "timeout")]:
            self.g.begin_round(10)
            self.g.player = pos
            self.g.check_outcome(10 + elapsed)
            self.assertEqual(self.g.phase, outcome)
            self.assertFalse(self.g.move("up"))

    def test_delivery(self):
        with patch.object(game.time, "monotonic", return_value=1.25):
            self.g.record_delivery(1, None)
            self.g.record_delivery(1, 204)
        metrics = self.g.snapshot()["metrics"]
        self.assertEqual((metrics["failed"], metrics["acknowledged"], metrics["post_ms"]), (1, 1, 250))


def new_game(round_start=100.0):
    """A Game with audio stubbed out and a round started at a fixed clock."""
    g = game.Game()
    g.audio = Mock()
    g.begin_round(round_start)
    return g


def step_toward(g, target):
    return next(k for k, (r, c) in game.DIRECTIONS.items()
                if (g.player[0] + r, g.player[1] + c) == target)


class DeterministicMechanics(unittest.TestCase):
    """Drive the game with an injected clock so no test depends on wall time."""

    def test_wall_rejects_move_and_marks_blocked_cell(self):
        g = new_game()
        g.player = (3, 1)  # (2, 1) is a wall
        self.assertIn((2, 1), game.WALLS)
        self.assertFalse(g.move("up", now=100.5))
        self.assertEqual(g.player, (3, 1))
        self.assertEqual(g.blocked_position, (2, 1))

    def test_off_board_move_is_rejected(self):
        g = new_game()
        self.assertFalse(g.move("left", now=100.5))  # START is column 0
        self.assertFalse(g.move("up", now=100.5))    # row 0 is the timer row
        self.assertEqual(g.player, game.START)

    def test_unknown_direction_is_rejected(self):
        g = new_game()
        self.assertFalse(g.move("diagonal", now=100.5))
        self.assertFalse(g.move("", now=100.5))

    def test_cooldowns_for_sprint_and_sneak(self):
        g = new_game()
        self.assertTrue(g.move("down", now=100.0))
        self.assertFalse(g.move("down", now=100.15))   # sprint cooldown 0.16 s
        self.assertTrue(g.move("down", sneak=True, now=100.16))
        self.assertFalse(g.move("down", now=100.67))   # sneak cooldown 0.52 s
        self.assertTrue(g.move("up", now=100.68))

    def test_sprint_pulls_hunter_forward_and_sneak_resets_streak(self):
        g = new_game()
        before = g.next_hunter_move
        t = 100.0
        path = [("down", False), ("up", False)] * 2  # four sprints, no streak bonus yet
        for direction, sneak in path:
            self.assertTrue(g.move(direction, sneak, now=t))
            t += 0.2
        self.assertAlmostEqual(g.next_hunter_move, before - 0.4)
        self.assertEqual(g.hunter, game.HUNTER_START)
        self.assertTrue(g.move("down", True, now=t))
        self.assertEqual(g.sprint_streak, 0)

    def test_fifth_sprint_gives_hunter_a_bonus_step(self):
        g = new_game()
        t = 100.0
        for direction in ("down", "up", "down", "up", "down"):
            self.assertTrue(g.move(direction, now=t))
            t += 0.2
        self.assertNotEqual(g.hunter, game.HUNTER_START)
        self.assertIn(game.HUNTER_START, g.consumed)

    def test_move_after_round_expiry_cannot_win(self):
        # Regression: before the fix a move up to one frame (125 ms) after the
        # timer expired was accepted and could reach the exit for a win.
        g = new_game()
        g.player = (15, 8)
        self.assertFalse(g.move("down", now=100.0 + game.ROUND_SECONDS + 0.05))
        self.assertEqual(g.phase, "timeout")
        self.assertEqual(g.player, (15, 8))

    def test_move_just_before_expiry_can_still_win(self):
        g = new_game()
        g.player = (15, 8)
        self.assertTrue(g.move("down", now=100.0 + game.ROUND_SECONDS - 0.01))
        self.assertEqual(g.phase, "won")

    def test_remaining_with_zero_clock(self):
        g = new_game(round_start=0.0)
        self.assertEqual(g.remaining(0.0), game.ROUND_SECONDS)
        self.assertEqual(g.remaining(5.0), game.ROUND_SECONDS - 5.0)

    def test_full_phase_cycle(self):
        g = game.Game()
        g.audio = Mock()
        with patch.object(game.time, "monotonic", return_value=0.0):
            self.assertTrue(g.start())
        self.assertEqual(g.phase, "prologue")
        self.assertFalse(g.start())  # cannot restart mid-sequence
        g.update(4.0)
        self.assertEqual(g.phase, "prologue")
        g.update(4.1)
        self.assertEqual(g.phase, "ready")
        g.update(7.1)
        self.assertEqual(g.phase, "playing")
        self.assertEqual(g.round_started, 7.1)
        g.hunter = (10, 4)  # far away so the hunter cannot catch the player in time
        g.next_hunter_move = float("inf")
        g.update(7.1 + game.ROUND_SECONDS)
        self.assertEqual(g.phase, "timeout")
        g.update(7.1 + game.ROUND_SECONDS + 4.4)
        self.assertEqual(g.phase, "timeout")
        g.update(7.1 + game.ROUND_SECONDS + 4.5)
        self.assertEqual(g.phase, "idle")
        self.assertEqual(g.player, game.START)
        self.assertIsNone(g.outcome)

    def test_hunter_catches_idle_player(self):
        g = new_game()
        t = 100.0
        while g.phase == "playing" and t < 100.0 + game.ROUND_SECONDS:
            t += 1 / game.FPS
            g.update(t)
        self.assertEqual(g.phase, "caught")
        self.assertEqual(g.hunter, game.START)

    def test_same_inputs_give_same_states(self):
        def play():
            g = new_game()
            t, trace = 100.0, []
            for i in range(160):
                t += 1 / game.FPS
                if i % 3 == 0:
                    g.move(("down", "right", "up", "left")[i % 4], sneak=i % 7 == 0, now=t)
                g.update(t)
                trace.append((g.phase, g.player, g.hunter, round(g.noise, 6)))
            return trace
        self.assertEqual(play(), play())

    def test_render_shapes_in_every_phase(self):
        g = new_game()
        for phase in ("idle", "prologue", "ready", "playing", "won", "caught", "timeout"):
            g.phase = phase
            g.phase_started = 100.0
            frame = g.render(101.0)
            self.assertEqual(len(frame), game.ROWS)
            for row in frame:
                self.assertEqual(len(row), game.COLS)
                for pixel in row:
                    self.assertEqual(len(pixel), 3)
                    self.assertTrue(all(0 <= v <= 255 and isinstance(v, int) for v in pixel), (phase, pixel))


class SerialParsing(unittest.TestCase):
    def test_commands(self):
        p = game.parse_serial_command
        self.assertEqual(p(b"START"), ("start",))
        self.assertEqual(p(b" u\r"), ("move", "up", False))
        self.assertEqual(p(b"SL"), ("move", "left", True))
        for bad in (b"", b"S", b"X", b"UU", b"SX", b"STAR", b"\xff\xfeU?", b"SSU"):
            self.assertIsNone(p(bad), bad)

    def test_partial_reads_are_reassembled(self):
        buf = game.SerialLineBuffer()
        out = []
        for chunk in (b"ST", b"AR", b"T\r\n", b"S", b"D\r", b"\nR", b"\n"):
            out += buf.feed(chunk)
        self.assertEqual(out, [("start",), ("move", "down", True), ("move", "right", False)])
        self.assertEqual(buf.pending, b"")

    def test_malformed_lines_are_counted_and_skipped(self):
        buf = game.SerialLineBuffer()
        out = buf.feed(b"garbage\n\nU\n\x00\x01\nL\n")
        self.assertEqual(out, [("move", "up", False), ("move", "left", False)])
        self.assertEqual(buf.malformed, 2)

    def test_noise_does_not_drop_valid_lines_in_same_chunk(self):
        # PR #2 cleared the whole buffer once it exceeded 512 bytes, which
        # also threw away complete commands that arrived in the same chunk.
        buf = game.SerialLineBuffer(max_line=512)
        self.assertEqual(buf.feed(b"x" * 400), [])
        self.assertEqual(buf.feed(b"\nU\nD\n" + b"y" * 10), [("move", "up", False), ("move", "down", False)])

    def test_overlong_line_is_discarded_up_to_next_newline(self):
        buf = game.SerialLineBuffer(max_line=16)
        self.assertEqual(buf.feed(b"z" * 20), [])
        self.assertEqual(buf.pending, b"")
        # The tail of the over-long line ends in "U"; it must not become a move.
        self.assertEqual(buf.feed(b"zzzU\nR\n"), [("move", "right", False)])
        self.assertEqual(buf.malformed, 1)

    def test_buffer_stays_bounded(self):
        buf = game.SerialLineBuffer(max_line=64)
        for _ in range(1000):
            buf.feed(b"q" * 256)
            self.assertLessEqual(len(buf.pending), 64 + 256)


class SerialDispatch(unittest.TestCase):
    def test_local_dispatch_moves_player(self):
        g = new_game(round_start=game.time.monotonic())
        self.assertTrue(game.dispatch_serial_command(("move", "down", False), g))
        self.assertEqual(g.player, (2, 0))

    def test_remote_failure_is_contained(self):
        with patch.object(game, "REMOTE_GAME_URL", "http://127.0.0.1:9"), \
             patch.object(game, "remote_request", side_effect=OSError("unreachable")) as remote, \
             patch("builtins.print"):
            self.assertFalse(game.dispatch_serial_command(("move", "up", True)))
            self.assertFalse(game.dispatch_serial_command(("start",)))
        remote.assert_any_call("api/move", {"direction": "up", "sneak": True})
        remote.assert_any_call("api/start", {})


class _Stop(Exception):
    pass


class FakeSerialPort:
    """Scripted stand-in for glob/stty/open/select/read used by serial_loop."""

    def __init__(self, sessions):
        self.sessions = [list(s) for s in sessions]  # chunks per connection
        self.opened = 0
        self.closed = []
        self.sleeps = 0

    def glob(self, pattern):
        return ["/dev/ttyACM0"] if pattern == "/dev/ttyACM*" else []

    def open(self, path, flags):
        self.opened += 1
        self.current = self.sessions.pop(0)
        return 100 + self.opened

    def read(self, fd, size):
        item = self.current.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def sleep(self, seconds):
        self.sleeps += 1
        if not self.sessions or self.sleeps > 20:  # safety net against a busy retry loop
            raise _Stop()

    def run(self, fake):
        with patch.object(game.glob, "glob", self.glob), \
             patch.object(game.subprocess, "run"), \
             patch.object(game.os, "open", self.open), \
             patch.object(game.os, "O_NONBLOCK", 0o4000, create=True), \
             patch.object(game.os, "read", self.read), \
             patch.object(game.os, "close", self.closed.append), \
             patch.object(game.select, "select", lambda r, w, x, t: (r, [], [])), \
             patch.object(game.time, "sleep", self.sleep), \
             patch.object(game, "GAME", fake), \
             patch("builtins.print"):
            with self.assertRaisesStop():
                game.serial_loop()

    @staticmethod
    def assertRaisesStop():
        return unittest.TestCase().assertRaises(_Stop)


class RecordingGame:
    """Plain stand-in for GAME (a Mock misbehaves while os/time are patched)."""

    def __init__(self):
        self.calls = []
        self.controller = "phone swipe"

    def start(self):
        self.calls.append(("start",))

    def move(self, direction, sneak=False, input_at=None):
        self.calls.append(("move", direction, sneak))
        self.input_at = input_at


class SerialLoop(unittest.TestCase):
    def test_reconnects_after_unplug_and_keeps_partial_lines_per_session(self):
        fake = RecordingGame()
        port = FakeSerialPort([
            [b"STA", b"RT\nU", OSError(5, "Input/output error")],  # unplugged mid-line
            [b"\nSR\n", b""],                                         # replugged; EOF
        ])
        port.run(fake)
        self.assertEqual(port.opened, 2)
        self.assertEqual(port.closed, [101, 102])
        # The half-received "U" from the first session is discarded on reconnect;
        # the empty line that completes it is ignored.
        self.assertEqual(fake.calls, [("start",), ("move", "right", True)])
        self.assertEqual(fake.controller, "phone swipe")

    def test_remote_outage_does_not_drop_serial_connection(self):
        fake = RecordingGame()
        port = FakeSerialPort([[b"U\nD\n", b""]])
        with patch.object(game, "REMOTE_GAME_URL", "http://127.0.0.1:9"), \
             patch.object(game, "remote_request", side_effect=[OSError("down"), {"ok": True}]) as remote:
            port.run(fake)
        self.assertEqual(port.opened, 1)
        self.assertEqual(remote.call_count, 2)


class HttpApi(unittest.TestCase):
    """Exercise the real request handler on an ephemeral loopback port."""

    def setUp(self):
        import threading
        self.g = new_game(round_start=game.time.monotonic())
        self.patch = patch.object(game, "GAME", self.g)
        self.patch.start()
        self.server = game.ThreadingHTTPServer(("127.0.0.1", 0), game.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.patch.stop()

    def request(self, path, body=None, raw=None, headers=None):
        import json
        import urllib.error
        import urllib.request
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        req = urllib.request.Request(self.base + path, data=data, headers=headers or {},
                                     method="GET" if data is None else "POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, None

    def test_move_and_state(self):
        self.assertEqual(self.request("/api/move", {"direction": "down"}), (200, {"ok": True}))
        status, state = self.request("/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(state["phase"], "playing")
        self.assertEqual(len(state["frame"]), game.ROWS)
        self.assertIn("metrics", state)

    def test_invalid_bodies_are_rejected(self):
        for raw in (b"not json", b"[1,2]", b'{"direction": 5}', b'{"direction":"up","sneak":"yes"}'):
            self.assertEqual(self.request("/api/move", raw=raw)[0], 400, raw)
        self.assertEqual(self.g.player, game.START)

    def test_oversized_body_is_rejected(self):
        self.assertEqual(self.request("/api/move", raw=b"{}" + b" " * 5000)[0], 400)

    def test_health_and_unknown_paths(self):
        status, health = self.request("/health")
        self.assertEqual((status, health["ok"], health["mode"]), (200, True, "standalone"))
        self.assertEqual(self.request("/nope")[0], 404)
        self.assertEqual(self.request("/audio/../blackout_game.py")[0], 404)


class Latency(unittest.TestCase):
    def test_percentile_nearest_rank(self):
        values = list(range(1, 101))
        self.assertEqual(game.percentile(values, 0.5), 50)
        self.assertEqual(game.percentile(values, 0.95), 95)
        self.assertEqual(game.percentile(values, 1.0), 100)
        self.assertIsNone(game.percentile([], 0.5))

    def test_summary_shape(self):
        t = game.LatencyTracker()
        t.record([(1.000, 1.010), (1.050, 1.060)], sent_at=1.070, acked_at=1.100)
        s = t.summary()
        self.assertEqual(s["render"]["count"], 2)
        self.assertAlmostEqual(s["render"]["p50"], 10.0, places=3)
        self.assertAlmostEqual(s["ack"]["max"], 100.0, places=3)
        self.assertAlmostEqual(s["send"]["mean"], 45.0, places=3)

    def test_accepted_move_records_input_time(self):
        g = new_game()
        self.assertTrue(g.move("down", now=100.2, input_at=100.1))
        self.assertFalse(g.move("down", now=100.25, input_at=100.24))  # cooldown: not recorded
        self.assertEqual(g.pending_inputs, [100.1])


class FrameDelivery(unittest.TestCase):
    def setUp(self):
        self.g = new_game()
        self.statuses = []

    def send(self, frame):
        status = self.statuses.pop(0)
        if isinstance(status, Exception):
            raise status
        return status, None

    def test_superseded_frame_passes_inputs_to_newer_frame(self):
        sender = game.FrameSender(self.g, self.send)
        now = game.time.monotonic()
        sender.submit("f1", b"1", [(now - 0.02, now - 0.01)])
        sender.submit("f2", b"2", [(now - 0.005, now)])
        self.statuses = [204]
        self.assertTrue(sender.deliver_one(timeout=0))
        self.assertEqual(self.g.metrics["superseded"], 1)
        self.assertEqual(self.g.latency.summary()["ack"]["count"], 2)
        self.assertFalse(sender.deliver_one(timeout=0))  # mailbox empty

    def test_failed_frame_inputs_are_counted_on_the_retry(self):
        sender = game.FrameSender(self.g, self.send)
        now = game.time.monotonic()
        self.statuses = [OSError("down"), 204]
        sender.submit("f1", b"1", [(now, now)])
        sender.deliver_one(timeout=0)
        self.assertEqual(self.g.latency.summary()["ack"]["count"], 0)
        self.assertEqual(self.g.display_status, "reconnecting")
        sender.submit("f2", b"2", [])
        sender.deliver_one(timeout=0)
        self.assertEqual(self.g.latency.summary()["ack"]["count"], 1)
        self.assertEqual((self.g.metrics["failed"], self.g.metrics["acknowledged"]), (1, 1))
        self.assertEqual(self.g.display_status, "live")

    def test_duplicate_payload_is_not_resent(self):
        sender = game.FrameSender(self.g, self.send)
        self.statuses = [204]
        sender.submit("f", b"same", [])
        sender.deliver_one(timeout=0)
        sender.submit("f", b"same", [])
        sender.deliver_one(timeout=0)  # would IndexError on a second send
        self.assertEqual(self.g.metrics["duplicates"], 1)

    def test_slow_display_does_not_stall_game_ticks(self):
        # Before the sender thread, each POST ran inside the game tick, so a
        # display hanging for its 1 s timeout cut updates to about 1 Hz.
        import threading
        ticks = []
        original = self.g.update
        self.g.update = lambda now: (ticks.append(now), original(now))
        stop = threading.Event()

        def hung_display(frame):
            game.time.sleep(1.0)
            raise TimeoutError()

        loop = threading.Thread(target=game.display_loop,
                                kwargs=dict(game=self.g, send=hung_display, stop=stop), daemon=True)
        loop.start()
        game.time.sleep(1.5)
        stop.set()
        loop.join(2)
        self.assertGreaterEqual(len(ticks), 8, f"only {len(ticks)} ticks in 1.5 s")
