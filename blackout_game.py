#!/usr/bin/env python3
"""Blackout: a playable 9x17 building-scale chase game."""

from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Condition, Lock, Thread
import glob
import itertools
import json
import math
import os
import random
import select
import shutil
import signal
import subprocess
import sys
import time
import urllib.request


ROOT = Path(__file__).resolve().parent
AUDIO = ROOT / "audio"
DISPLAY_URL = os.environ.get("BLACKOUT_DISPLAY_URL", "https://sundai.willsarg.com/api/i/curious-seal/frame")
REMOTE_GAME_URL = os.environ.get("BLACKOUT_REMOTE_GAME_URL", "").rstrip("/")
HOST = os.environ.get("BLACKOUT_HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", os.environ.get("BLACKOUT_PORT", "8765")))
FPS = 8
ROUND_SECONDS = 20.0
ROWS, COLS = 17, 9
MARQUEE_STEP_SECONDS = 1.0
MARQUEE_COLUMNS = range(2, 7)

MAZE = (
    ".........",
    ".#...#...",
    ".........",
    "..#...#..",
    "....#....",
    ".#.....#.",
    ".........",
    "...#.#...",
    ".........",
    ".#..#..#.",
    ".........",
    "..#...#..",
    "....#....",
    ".#.....#.",
    "...#.#...",
    ".........",
)
WALKABLE = {(row + 1, col) for row, line in enumerate(MAZE) for col, cell in enumerate(line) if cell == "."}
START = (1, 0)
HUNTER_START = (1, 8)
EXIT = (16, 8)
DIRECTIONS = {"up": (-1, 0), "down": (1, 0), "left": (0, -1), "right": (0, 1)}
WALLS = {(row, col) for row in range(1, ROWS) for col in range(COLS) if (row, col) not in WALKABLE}
WALL_COLOR = [105, 58, 7]
COUNTDOWN_DIGITS = {
    "3": ("11111", "00001", "00001", "01111", "00001", "00001", "11111"),
    "2": ("11111", "00001", "00001", "11111", "10000", "10000", "11111"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
}
TITLE_GLYPHS = {
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "C": ("01111", "10000", "10000", "10000", "10000", "10000", "01111"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
}
TITLE = "BLACKOUT"
TITLE_STRIP = tuple(
    row
    for letter in TITLE
    for row in (*TITLE_GLYPHS[letter], "00000")
)

_occupied_rng = random.Random(2026)
OCCUPIED = {(row, col) for row in range(ROWS) for col in range(COLS) if _occupied_rng.random() < 0.23}
OCCUPIED_COLORS = {
    position: (lambda warmth: [warmth, int(warmth * 0.68), int(warmth * 0.16)])(
        (48, 58, 68, 78)[(position[0] * 7 + position[1] * 11) % 4]
    )
    for position in OCCUPIED
}


def blank():
    return [[[0, 0, 2] for _ in range(COLS)] for _ in range(ROWS)]


def glow(frame, position, color, divisor=8):
    row, col = position
    for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        rr, cc = row + dr, col + dc
        if 0 <= rr < ROWS and 0 <= cc < COLS:
            frame[rr][cc] = [max(frame[rr][cc][i], color[i] // divisor) for i in range(3)]


def bfs_step(start, goal, blocked=frozenset()):
    queue = deque([start])
    previous = {start: None}
    while queue:
        current = queue.popleft()
        if current == goal:
            break
        for dr, dc in DIRECTIONS.values():
            nxt = (current[0] + dr, current[1] + dc)
            if nxt in WALKABLE and nxt not in blocked and nxt not in previous:
                previous[nxt] = current
                queue.append(nxt)
    if goal not in previous:
        return start
    cursor = goal
    while previous[cursor] not in (None, start):
        cursor = previous[cursor]
    return cursor


class Audio:
    def __init__(self):
        self.music = None
        self.effects = []
        if sys.platform == "darwin" and Path("/usr/bin/afplay").exists():
            self.player = ["/usr/bin/afplay"]
        elif shutil.which("aplay"):
            self.player = [shutil.which("aplay"), "-q"]
        elif shutil.which("paplay"):
            self.player = [shutil.which("paplay")]
        else:
            self.player = None

    def stop(self):
        processes = ([self.music] if self.music else []) + self.effects
        for process in processes:
            if process and process.poll() is None:
                process.terminate()
        self.music = None
        self.effects = []

    def play(self, filename, music=False):
        path = AUDIO / filename
        if not path.exists() or not self.player:
            return
        if music:
            self.stop()
        self.effects = [p for p in self.effects if p.poll() is None]
        process = subprocess.Popen(self.player + [str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if music:
            self.music = process
        else:
            self.effects.append(process)


def percentile(sorted_values, fraction):
    """Nearest-rank percentile of an already sorted list."""
    if not sorted_values:
        return None
    rank = max(1, math.ceil(fraction * len(sorted_values)))
    return sorted_values[rank - 1]


class LatencyTracker:
    """Bounded per-input latency samples, in milliseconds, by pipeline stage.

    render:   input entered the process -> first frame rendered with it
    send:     input -> HTTP POST of that frame started
    ack:      input -> display answered 204 for that frame
    Inputs whose frame was superseded or failed ride along with the next
    frame, so retries and dropped frames show up as extra latency.
    """

    STAGES = ("render", "send", "ack")

    def __init__(self, limit=4096):
        self.lock = Lock()
        self.samples = {stage: deque(maxlen=limit) for stage in self.STAGES}
        self.dropped_inputs = 0

    def record(self, inputs, sent_at, acked_at):
        """inputs: (input_at, rendered_at) pairs carried by one sent frame."""
        with self.lock:
            for input_at, rendered_at in inputs:
                self.samples["render"].append(1000 * (rendered_at - input_at))
                self.samples["send"].append(1000 * (sent_at - input_at))
                self.samples["ack"].append(1000 * (acked_at - input_at))

    def summary(self):
        with self.lock:
            result = {"unit": "ms", "dropped_inputs": self.dropped_inputs}
            for stage, values in self.samples.items():
                ordered = sorted(values)
                result[stage] = {
                    "count": len(ordered),
                    "p50": None if not ordered else round(percentile(ordered, 0.50), 3),
                    "p95": None if not ordered else round(percentile(ordered, 0.95), 3),
                    "p99": None if not ordered else round(percentile(ordered, 0.99), 3),
                    "max": None if not ordered else round(ordered[-1], 3),
                    "mean": None if not ordered else round(sum(ordered) / len(ordered), 3),
                }
            return result


class Game:
    def __init__(self):
        self.lock = Lock()
        self.audio = Audio()
        self.phase = "idle"
        self.phase_started = time.monotonic()
        self.round_started = None
        self.pending_inputs = []
        self.player = START
        self.hunter = HUNTER_START
        self.previous_hunter = HUNTER_START
        self.consumed = set()
        self.noise = 0.0
        self.noise_origin = START
        self.noise_started = -99.0
        self.next_player_move = 0.0
        self.next_hunter_move = 0.0
        self.next_heartbeat = 0.0
        self.sprint_streak = 0
        self.near_miss_until = -1.0
        self.blocked_until = -1.0
        self.blocked_position = None
        self.last_frame = blank()
        self.display_status = "connecting"
        self.controller = "phone swipe"
        self.outcome = None
        self.metrics = dict(acknowledged=0, failed=0, input_to_render_ms=None, post_ms=None,
                            superseded=0, duplicates=0)
        self.latency = LatencyTracker()

    def record_delivery(self, started, status):
        with self.lock:
            self.metrics["acknowledged" if status == 204 else "failed"] += 1
            self.metrics["post_ms"] = round((time.monotonic() - started) * 1000, 3)
            self.display_status = "live" if status == 204 else "reconnecting"

    def start(self):
        with self.lock:
            if self.phase not in ("idle", "won", "caught", "timeout"):
                return False
            self.reset_world()
            self.phase = "prologue"
            self.phase_started = time.monotonic()
            self.audio.play("prologue.wav", music=True)
            return True

    def reset_world(self):
        self.pending_inputs = []
        self.player = START
        self.hunter = HUNTER_START
        self.previous_hunter = HUNTER_START
        self.consumed = set()
        self.noise = 0.0
        self.noise_origin = START
        self.noise_started = -99.0
        self.outcome = None
        self.round_started = None
        self.sprint_streak = 0
        self.next_player_move = 0.0
        self.next_hunter_move = 0.0
        self.next_heartbeat = 0.0
        self.near_miss_until = -1.0
        self.blocked_until = -1.0
        self.blocked_position = None

    def begin_round(self, now):
        self.phase = "playing"
        self.phase_started = now
        self.round_started = now
        self.next_hunter_move = now + 1.35
        self.next_heartbeat = now
        self.audio.play("chase.wav", music=True)

    def move(self, direction, sneak=False, now=None, input_at=None):
        """Apply one step. input_at is when the input entered this process
        (serial read or HTTP request start); it defaults to now."""
        now = time.monotonic() if now is None else now
        with self.lock:
            if self.phase != "playing" or direction not in DIRECTIONS or now < self.next_player_move:
                return False
            # The display loop only checks the timer once per frame, so a move
            # that arrives after the 20 seconds expired must not still win.
            if self.remaining(now) <= 0:
                self.finish("timeout", now)
                return False
            dr, dc = DIRECTIONS[direction]
            target = (self.player[0] + dr, self.player[1] + dc)
            if target not in WALKABLE:
                self.blocked_until = now + 0.32
                self.blocked_position = target if 1 <= target[0] < ROWS and 0 <= target[1] < COLS else self.player
                return False
            old_distance = self.distance()
            self.pending_inputs.append(now if input_at is None else input_at)
            self.player = target
            self.noise = 0.22 if sneak else 1.0
            self.noise_origin = target
            self.noise_started = now
            self.next_player_move = now + (0.52 if sneak else 0.16)
            if sneak:
                self.sprint_streak = 0
            else:
                self.sprint_streak += 1
                self.next_hunter_move -= 0.10
                # Five uninterrupted sprint steps give the hunter one bonus step.
                if self.sprint_streak % 5 == 0:
                    self.previous_hunter = self.hunter
                    self.hunter = bfs_step(self.hunter, self.player)
                    self.consumed.add(self.previous_hunter)
            new_distance = self.distance()
            if min(old_distance, new_distance) == 1 and new_distance > old_distance:
                self.near_miss_until = now + 0.25
                self.audio.play("near_miss.wav")
            self.check_outcome(now)
            return True

    def distance(self):
        return abs(self.player[0] - self.hunter[0]) + abs(self.player[1] - self.hunter[1])

    def remaining(self, now=None):
        now = time.monotonic() if now is None else now
        return ROUND_SECONDS if self.round_started is None else max(0.0, ROUND_SECONDS - (now - self.round_started))

    def check_outcome(self, now):
        if self.player == self.hunter:
            self.finish("caught", now)
        elif self.player == EXIT:
            self.finish("won", now)
        elif self.remaining(now) <= 0:
            self.finish("timeout", now)

    def finish(self, outcome, now):
        if self.phase != "playing":
            return
        self.phase = outcome
        self.outcome = outcome
        self.phase_started = now
        self.audio.play("win.wav" if outcome == "won" else "caught.wav", music=True)

    def update(self, now):
        with self.lock:
            if self.phase == "prologue" and now - self.phase_started >= 4.1:
                self.phase = "ready"
                self.phase_started = now
            elif self.phase == "ready" and now - self.phase_started >= 3.0:
                self.begin_round(now)
            elif self.phase == "playing":
                self.noise = max(0.0, self.noise - 0.055)
                if now >= self.next_hunter_move:
                    self.previous_hunter = self.hunter
                    self.hunter = bfs_step(self.hunter, self.player)
                    self.consumed.add(self.previous_hunter)
                    closeness = 1.0 - min(8, self.distance()) / 8
                    self.next_hunter_move = now + max(0.85, 1.45 - closeness * 0.40)
                if now >= self.next_heartbeat:
                    closeness = 1.0 - min(8, self.distance()) / 8
                    self.audio.play("heartbeat.wav")
                    self.next_heartbeat = now + max(0.30, 1.10 - closeness * 0.72)
                self.check_outcome(now)
            elif self.phase in ("won", "caught", "timeout") and now - self.phase_started >= 4.5:
                self.phase = "idle"
                self.phase_started = now
                self.audio.stop()
                self.reset_world()

    def timer(self, frame, remaining):
        segments = math.ceil((remaining / ROUND_SECONDS) * COLS)
        color = [170, 105, 0] if remaining > 10 else [235, 62, 0]
        if remaining <= 5:
            color = [255, 0, 3] if int(time.monotonic() * 8) % 2 == 0 else [62, 0, 1]
        for col in range(COLS):
            frame[0][col] = color[:] if col < segments else [3, 1, 0]

    def render_idle(self, now):
        frame = blank()
        for row, col in OCCUPIED:
            # Keep a dark, dedicated lane behind the title. Otherwise title
            # pixels repeatedly cover and reveal amber offices, which reads as
            # random flicker on the remote building renderer.
            if col not in MARQUEE_COLUMNS:
                frame[row][col] = OCCUPIED_COLORS[(row, col)][:]
        # Advance exactly one floor at a time. Maritime replaces the complete
        # facade on every request, so a fast 4 Hz scroll looks like flashing.
        offset = int((now - self.phase_started) / MARQUEE_STEP_SECONDS) % len(TITLE_STRIP)
        for facade_row in range(ROWS):
            pixels = TITLE_STRIP[(offset + facade_row) % len(TITLE_STRIP)]
            brightness = 145 + int(80 * (1 - abs(facade_row - (ROWS - 1) / 2) / ((ROWS - 1) / 2)))
            for glyph_col, lit in enumerate(pixels):
                if lit == "1":
                    frame[facade_row][2 + glyph_col] = [brightness - 22, brightness - 8, brightness]
        return frame

    def render_prologue(self, now):
        elapsed = now - self.phase_started
        if elapsed < 2.2:
            dead_rows = min(ROWS, int((elapsed / 2.2) * (ROWS + 1)))
            frame = blank()
            for row, col in OCCUPIED:
                if row >= dead_rows:
                    frame[row][col] = OCCUPIED_COLORS[(row, col)][:]
            if dead_rows < ROWS:
                frame[dead_rows] = [[85, 52, 12] for _ in range(COLS)]
            return frame
        frame = blank()
        if elapsed < 3.4:
            center = int(((elapsed - 2.2) / 1.2) * (ROWS - 1))
            for row in range(ROWS):
                strength = max(0, 245 - abs(row - center) * 100)
                if strength:
                    frame[row] = [[strength, 0, 2] for _ in range(COLS)]
        elif int(elapsed * 8) % 2 == 0:
            frame = [[[225, 0, 2] for _ in range(COLS)] for _ in range(ROWS)]
        return frame

    def render_ready(self, now):
        frame = blank()
        elapsed = now - self.phase_started
        stage = min(2, int(elapsed))
        for row, col in WALLS:
            frame[row][col] = WALL_COLOR[:]
        frame[EXIT[0]][EXIT[1]] = [0, 190, 30]
        frame[self.player[0]][self.player[1]] = [240, 250, 255]
        if stage >= 1:
            red = 120 + int(120 * (0.5 + 0.5 * math.sin(now * 8)))
            frame[self.hunter[0]][self.hunter[1]] = [red, red // 5, red // 8]
        digit = COUNTDOWN_DIGITS[str(3 - stage)]
        brightness = 195 + int(45 * (1 - elapsed % 1.0))
        for glyph_row, pixels in enumerate(digit):
            for glyph_col, lit in enumerate(pixels):
                if lit == "1":
                    frame[5 + glyph_row][2 + glyph_col] = [brightness, brightness, min(255, brightness + 10)]
        return frame

    def render_game(self, now):
        frame = blank()
        for row, col in WALLS:
            frame[row][col] = WALL_COLOR[:]
        nearest_wall = min(
            abs(row - self.player[0]) + abs(col - self.player[1])
            for row, col in WALLS
        )
        # The survivor's cool emergency light loses its color near solid walls.
        grey_amount = max(0.0, min(1.0, (3 - nearest_wall) / 2))
        for row, col in WALKABLE:
            distance = abs(row - self.player[0]) + abs(col - self.player[1])
            if distance <= 4 and (row, col) not in self.consumed:
                strength = max(3, 18 - distance * 4)
                cool = [strength // 3, strength, min(32, strength + 8)]
                grey = int(strength * 0.82)
                frame[row][col] = [
                    int(channel * (1 - grey_amount) + grey * grey_amount)
                    for channel in cool
                ]
        for row, col in self.consumed:
            frame[row][col] = [0, 0, 0]

        noise_age = now - self.noise_started
        if noise_age < 0.85:
            radius = max(1, int((noise_age / 0.85) * (6 if self.noise > 0.55 else 3)))
            brightness = int((35 + self.noise * 85) * (1 - noise_age / 0.85))
            for row, col in WALKABLE:
                if abs(row - self.noise_origin[0]) + abs(col - self.noise_origin[1]) == radius:
                    frame[row][col] = [brightness, brightness, min(255, brightness + 18)]

        remaining = self.remaining(now)
        if remaining <= 5 and (now - self.round_started) % 1.0 < 0.34:
            center = 1 + int((((now - self.round_started) % 1.0) / 0.34) * 15)
            for row in range(1, ROWS):
                warning = max(0, 70 - abs(row - center) * 30)
                for col in range(COLS):
                    frame[row][col][0] = max(frame[row][col][0], warning)

        frame[EXIT[0]][EXIT[1]] = [0, 180, 28]
        closeness = 1 - min(8, self.distance()) / 8
        beat_hz = 1 + closeness * 3.6
        red = int(90 + closeness * 90 + 75 * max(0, math.sin(now * beat_hz * math.tau)) ** 5)
        hunter_color = [min(255, red), min(54, red // 5), min(34, red // 8)]
        glow(frame, self.hunter, hunter_color, 6)
        frame[self.hunter[0]][self.hunter[1]] = hunter_color
        player_glow = [200, 230, 255] if grey_amount < 0.5 else [212, 212, 218]
        glow(frame, self.player, player_glow, 8)
        frame[self.player[0]][self.player[1]] = [240, 250, 255]

        # A rejected move briefly reveals the solid corridor wall in deep red.
        if now < self.blocked_until and self.blocked_position:
            row, col = self.blocked_position
            frame[row][col] = [210, 112, 10]

        if now < self.near_miss_until:
            amount = (self.near_miss_until - now) / 0.25
            for row in range(1, ROWS):
                for col in range(COLS):
                    frame[row][col] = [max(value, int(185 * amount)) for value in frame[row][col]]
        self.timer(frame, remaining)
        return frame

    def render_ending(self, now):
        progress = min(1.0, (now - self.phase_started) / 2.6)
        frame = blank()
        if self.phase == "won":
            lit_rows = max(1, int(progress * ROWS))
            for row in range(ROWS - lit_rows, ROWS):
                for col in range(COLS):
                    frame[row][col] = [0, 80 + int(140 * progress), 25]
            frame[EXIT[0]][EXIT[1]] = [230, 255, 235]
        elif self.phase == "caught":
            strength = 240 if int(progress * 18) % 2 == 0 else 18
            frame = [[[strength, 0, 2] for _ in range(COLS)] for _ in range(ROWS)]
        # Timeout is distinct: the timer dies, followed by absolute darkness.
        return frame

    def render(self, now):
        if self.phase == "idle":
            return self.render_idle(now)
        if self.phase == "prologue":
            return self.render_prologue(now)
        if self.phase == "ready":
            return self.render_ready(now)
        if self.phase == "playing":
            return self.render_game(now)
        return self.render_ending(now)

    def snapshot(self):
        with self.lock:
            now = time.monotonic()
            return {
                "metrics": dict(self.metrics, latency=self.latency.summary()),
                "phase": self.phase,
                "remaining": round(self.remaining(now), 1),
                "distance": self.distance(),
                "noise": round(self.noise, 2),
                "controller": self.controller,
                "display": self.display_status,
                "frame": self.last_frame,
            }


GAME = Game()


def send_display_frame(frame, timeout=3):
    payload = json.dumps(frame, separators=(",", ":")).encode()
    request = urllib.request.Request(
        DISPLAY_URL,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "blackout-demo/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status, payload


def remote_request(path, body=None, timeout=5):
    """Call the Maritime game when this process is a localhost bridge."""
    url = f"{REMOTE_GAME_URL}/{path.lstrip('/')}"
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "Cache-Control": "no-cache"},
        method="GET" if body is None else "POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


class FrameSender:
    """Deliver frames on a separate thread so a slow or unreachable display
    cannot stall the game tick (hunter moves and the round timer).

    The mailbox holds only the newest frame. A frame replaced before it was
    sent is counted as superseded and its inputs move to the newer frame.
    """

    def __init__(self, game, send=None):
        self.game = game
        self.send = send or (lambda frame: send_display_frame(frame, timeout=1))
        self.condition = Condition()
        self.slot = None
        self.carry = []
        self.last_payload = None

    def submit(self, frame, payload, inputs):
        """inputs: (input_at, rendered_at) pairs first rendered into frame."""
        with self.condition:
            if self.slot is not None:
                inputs = self.slot[2] + inputs
                with self.game.lock:
                    self.game.metrics["superseded"] += 1
            self.slot = (frame, payload, inputs)
            self.condition.notify()

    def deliver_one(self, timeout=None):
        with self.condition:
            if self.slot is None and not self.condition.wait_for(lambda: self.slot is not None, timeout):
                return False
            frame, payload, inputs = self.slot
            self.slot = None
        inputs = self.carry + inputs
        self.carry = []
        if payload == self.last_payload:
            # The display already shows exactly this frame, so any input in it
            # is visible as of the earlier acknowledgement; no new sample.
            with self.game.lock:
                self.game.metrics["duplicates"] += 1
            return True
        sent_at = time.monotonic()
        try:
            status, _ = self.send(frame)
        except Exception:
            status = None
        self.game.record_delivery(sent_at, status)
        if status == 204:
            self.last_payload = payload
            self.game.latency.record(inputs, sent_at, time.monotonic())
        else:
            # Keep at most a few seconds of unsent inputs during an outage.
            self.carry = inputs[-64:]
            with self.game.latency.lock:
                self.game.latency.dropped_inputs += len(inputs) - len(self.carry)
        return True

    def run(self, stop=None):
        while stop is None or not stop.is_set():
            self.deliver_one(timeout=0.25)


def display_loop(game=None, send=None, stop=None, fps=None):
    game = game or GAME
    period = 1 / (fps or FPS)
    sender = FrameSender(game, send)
    Thread(target=sender.run, args=(stop,), daemon=True).start()
    # Clear any frame left behind by an older run before showing attract mode.
    clear_until = time.monotonic() + 0.5
    last_payload = None
    for tick in itertools.count():
        if stop is not None and stop.is_set():
            return sender
        started = time.monotonic()
        game.update(started)
        with game.lock:
            clearing = started < clear_until
            frame = blank() if clearing else game.render(started)
            game.last_frame = frame
            rendered_at = time.monotonic()
            inputs = [] if clearing else [(at, rendered_at) for at in game.pending_inputs]
            if not clearing:
                game.pending_inputs = []
            if inputs:
                game.metrics["input_to_render_ms"] = round((rendered_at - inputs[-1][0]) * 1000, 3)
        payload = json.dumps(frame, separators=(",", ":")).encode()
        # Resend an unchanged frame only if it never reached the display.
        if payload != last_payload or inputs or sender.last_payload != payload:
            sender.submit(frame, payload, inputs)
            last_payload = payload
        time.sleep(max(0, period - (time.monotonic() - started)))


SERIAL_MAX_LINE = 512
SERIAL_MOVES = {"U": "up", "D": "down", "L": "left", "R": "right"}


def parse_serial_command(line):
    """Map one serial line to ("start",), ("move", direction, sneak) or None."""
    command = line.decode("ascii", errors="ignore").strip().upper()
    if command == "START":
        return ("start",)
    if command in SERIAL_MOVES:
        return ("move", SERIAL_MOVES[command], False)
    if len(command) == 2 and command[0] == "S" and command[1] in SERIAL_MOVES:
        return ("move", SERIAL_MOVES[command[1]], True)
    return None


class SerialLineBuffer:
    """Reassemble newline-terminated commands from arbitrary read chunks.

    Complete lines are always parsed before the leftover is bounded, so a
    long run of noise cannot cause valid commands in the same chunk to be
    dropped. An over-long partial line is discarded together with the rest
    of that line, up to the next newline.
    """

    def __init__(self, max_line=SERIAL_MAX_LINE):
        self.max_line = max_line
        self.pending = b""
        self.discarding = False
        self.malformed = 0

    def feed(self, chunk):
        commands = []
        data = self.pending + chunk
        *lines, self.pending = data.split(b"\n")
        for line in lines:
            if self.discarding:
                self.discarding = False
                continue
            command = parse_serial_command(line)
            if command is None:
                if line.strip():
                    self.malformed += 1
            else:
                commands.append(command)
        if len(self.pending) > self.max_line:
            self.pending = b""
            self.discarding = True
            self.malformed += 1
        return commands


def dispatch_serial_command(command, game=None, input_at=None):
    """Apply a parsed command locally or forward it to the remote game.

    A failed remote call is reported and dropped; it must not tear down the
    serial connection, which would also lose the following commands.
    """
    game = game or GAME
    try:
        if command[0] == "start":
            if REMOTE_GAME_URL:
                remote_request("api/start", {})
            else:
                game.start()
        else:
            _, direction, sneak = command
            if REMOTE_GAME_URL:
                remote_request("api/move", {"direction": direction, "sneak": sneak})
            else:
                game.move(direction, sneak, input_at=input_at)
    except Exception as error:
        print(f"serial command {command!r} not delivered: {error}", flush=True)
        return False
    return True


def serial_loop():
    """Read START/U/D/L/R and SU/SD/SL/SR from an Arduino without pyserial."""
    while True:
        devices = sorted(
            glob.glob("/dev/cu.usbmodem*")
            + glob.glob("/dev/cu.usbserial*")
            + glob.glob("/dev/ttyACM*")
            + glob.glob("/dev/ttyUSB*")
        )
        if not devices:
            time.sleep(2)
            continue
        descriptor = None
        device = devices[0]
        try:
            flag = "-f" if sys.platform == "darwin" else "-F"
            subprocess.run(["stty", flag, device, "115200", "raw", "-echo"], check=True, capture_output=True)
            descriptor = os.open(device, os.O_RDONLY | os.O_NONBLOCK)
            GAME.controller = Path(device).name
            print(f"serial controller connected: {device}", flush=True)
            lines = SerialLineBuffer()
            while True:
                ready, _, _ = select.select([descriptor], [], [], 0.3)
                if not ready:
                    continue
                chunk = os.read(descriptor, 256)
                read_at = time.monotonic()
                if not chunk:
                    break
                for command in lines.feed(chunk):
                    dispatch_serial_command(command, input_at=read_at)
        except Exception as error:
            print(f"serial controller {device} lost: {error}", flush=True)
        finally:
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
            GAME.controller = "phone swipe"
        time.sleep(1)


class Handler(BaseHTTPRequestHandler):
    def send_json(self, value, status=200):
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/api/state":
            if REMOTE_GAME_URL:
                try:
                    self.send_json(remote_request("api/state"))
                except Exception:
                    self.send_json({"ok": False, "error": "Maritime unavailable"}, 502)
            else:
                self.send_json(GAME.snapshot())
            return
        if self.path in ("/health", "/api/health"):
            self.send_json({
                "ok": True,
                "mode": "maritime-bridge" if REMOTE_GAME_URL else "standalone",
                "display": "remote" if REMOTE_GAME_URL else GAME.display_status,
                "audio": bool(GAME.audio.player),
            })
            return
        if self.path.startswith("/audio/"):
            filename = self.path.removeprefix("/audio/")
            allowed = {path.name for path in AUDIO.glob("*.wav")}
            if filename not in allowed:
                self.send_error(404)
                return
            data = (AUDIO / filename).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Cache-Control", "public, max-age=3600")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path in ("/", "/controller", "/controller.html"):
            data = (ROOT / "controller.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_error(404)

    def do_POST(self):
        received_at = time.monotonic()
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= 4096:
                raise ValueError
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict) or not isinstance(body.get("direction", ""), str) or type(body.get("sneak", False)) is not bool:
                raise ValueError
        except ValueError:
            self.send_json({"ok": False, "error": "invalid JSON"}, 400)
            return
        if self.path == "/api/start":
            if REMOTE_GAME_URL:
                try:
                    self.send_json(remote_request("api/start", {}))
                except Exception:
                    self.send_json({"ok": False, "error": "Maritime unavailable"}, 502)
            else:
                GAME.controller = "phone swipe"
                self.send_json({"ok": GAME.start()})
        elif self.path == "/api/move":
            if REMOTE_GAME_URL:
                try:
                    self.send_json(remote_request("api/move", body))
                except Exception:
                    self.send_json({"ok": False, "error": "Maritime unavailable"}, 502)
            else:
                GAME.controller = "phone swipe"
                self.send_json({"ok": GAME.move(body.get("direction", ""), bool(body.get("sneak")), input_at=received_at)})
        else:
            self.send_error(404)

    def log_message(self, *_):
        pass


def stop_on_sigterm(signum, frame):
    # systemd and docker stop with SIGTERM. Without this the process dies
    # before the finally block below clears the building.
    raise KeyboardInterrupt


def main():
    signal.signal(signal.SIGTERM, stop_on_sigterm)
    if not REMOTE_GAME_URL:
        Thread(target=display_loop, daemon=True).start()
    Thread(target=serial_loop, daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    mode = f"bridge to {REMOTE_GAME_URL}" if REMOTE_GAME_URL else "standalone"
    print(f"Blackout phone controller: http://{HOST}:{PORT}/controller ({mode})", flush=True)
    print("Press Ctrl-C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        GAME.audio.stop()
        server.server_close()
        if not REMOTE_GAME_URL:
            try:
                send_display_frame(blank(), timeout=2)
            except Exception:
                pass


if __name__ == "__main__":
    main()
