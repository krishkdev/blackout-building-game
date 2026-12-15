"""Simulated input -> frame delivery latency, written as JSON.

Runs the real display loop, frame sender, serial line parser and HTTP
handler against a loopback HTTP receiver that stands in for the building
display. Nothing here touches a serial device, a Raspberry Pi or the real
display, so every number is a simulated local measurement.

Stages, per accepted move (milliseconds):
  render  input entered the process -> first frame rendered with it
  send    input -> POST of that frame started
  ack     input -> receiver answered 204

The serial path starts at the moment a complete line is fed to the parser,
as serial_loop does right after os.read; USB and Arduino time are excluded.
The HTTP path starts when the game server begins handling POST /api/move;
phone and Wi-Fi time are excluded.

To keep one round alive for the whole run, the benchmark freezes the
hunter and restarts the round timer before every input.
"""
import argparse
import json
import os
import platform
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

import blackout_game as game


def make_receiver(delay_s):
    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            if delay_s:
                time.sleep(delay_s)
            self.send_response(204)
            self.end_headers()

        def log_message(self, *_):
            pass

    return Receiver


def keep_round_alive(g):
    with g.lock:
        now = time.monotonic()
        if g.phase != "playing":
            g.reset_world()
            g.begin_round(now)
        g.round_started = now
        g.next_hunter_move = float("inf")


def run(source, inputs, interval_s, display_delay_s):
    g = game.Game()
    g.audio = Mock()
    ticks = []
    update = g.update
    g.update = lambda now: (ticks.append(now), update(now))
    receiver = ThreadingHTTPServer(("127.0.0.1", 0), make_receiver(display_delay_s))
    threading.Thread(target=receiver.serve_forever, daemon=True).start()
    api = ThreadingHTTPServer(("127.0.0.1", 0), game.Handler)
    threading.Thread(target=api.serve_forever, daemon=True).start()
    stop = threading.Event()
    accepted = rejected = 0
    with patch.object(game, "DISPLAY_URL", f"http://127.0.0.1:{receiver.server_port}/"), \
         patch.object(game, "GAME", g):
        loop = threading.Thread(target=game.display_loop, kwargs=dict(game=g, stop=stop), daemon=True)
        loop.start()
        time.sleep(0.8)  # past the initial 0.5 s clearing window
        lines = game.SerialLineBuffer()
        started = time.monotonic()
        for i in range(inputs):
            keep_round_alive(g)
            direction = "down" if i % 2 == 0 else "up"
            if source == "serial":
                # Split each line across two reads to exercise reassembly.
                lines.feed(direction[0].upper().encode())
                read_at = time.monotonic()
                ok = all(game.dispatch_serial_command(c, g, input_at=read_at) for c in lines.feed(b"\n"))
                ok = ok and g.player == ((2, 0) if direction == "down" else game.START)
            else:
                request = urllib.request.Request(
                    f"http://127.0.0.1:{api.server_port}/api/move",
                    data=json.dumps({"direction": direction}).encode(),
                    headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(request, timeout=5) as response:
                    ok = json.load(response)["ok"]
            accepted += bool(ok)
            rejected += not ok
            time.sleep(interval_s)
        time.sleep(max(1.0, 3 * display_delay_s))  # let the last frames drain
        duration = time.monotonic() - started
        stop.set()
        loop.join(3)
    receiver.shutdown()
    api.shutdown()
    snapshot = g.snapshot()["metrics"]
    tick_gaps = sorted(b - a for a, b in zip(ticks, ticks[1:]))
    return {
        "source": source,
        "simulated_display_delay_ms": round(display_delay_s * 1000, 1),
        "moves_sent": inputs,
        "moves_accepted": accepted,
        "moves_rejected": rejected,
        "duration_s": round(duration, 2),
        "latency_ms": snapshot["latency"],
        "frames": {k: snapshot[k] for k in ("acknowledged", "failed", "superseded", "duplicates")},
        "game_tick": {
            "target_hz": game.FPS,
            "observed_hz": round(len(ticks) / (ticks[-1] - ticks[0]), 2) if len(ticks) > 1 else None,
            "max_gap_ms": round(1000 * tick_gaps[-1], 1) if tick_gaps else None,
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--inputs", type=int, default=120)
    parser.add_argument("--interval-ms", type=float, default=250)
    parser.add_argument("--display-delay-ms", type=float, action="append",
                        help="simulated display response time; repeat for several scenarios (default 0)")
    parser.add_argument("--source", choices=("serial", "http", "both"), default="both")
    parser.add_argument("--out", default="latency-summary.json")
    args = parser.parse_args()
    delays = args.display_delay_ms or [0.0]
    sources = ("serial", "http") if args.source == "both" else (args.source,)
    results = [run(source, args.inputs, args.interval_ms / 1000, delay / 1000)
               for delay in delays for source in sources]
    summary = {
        "kind": "simulated-local",
        "warning": "Loopback receiver, simulated input. Not measured on the building, a Raspberry Pi or a real serial device.",
        "environment": {
            "platform": platform.platform(),
            "machine": platform.machine(),
            "python": sys.version.split()[0],
            "cpu_count": os.cpu_count(),
            "timer": "time.monotonic",
        },
        "config": {"inputs": args.inputs, "interval_ms": args.interval_ms, "fps": game.FPS,
                   "hunter_and_timer": "frozen by benchmark"},
        "runs": results,
    }
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(summary, handle, indent=2)
    for r in results:
        ack = r["latency_ms"]["ack"]
        print(f"{r['source']:6} display+{r['simulated_display_delay_ms']:>5} ms: "
              f"{ack['count']} moves, input->ack p50 {ack['p50']} ms, p95 {ack['p95']} ms, "
              f"max {ack['max']} ms; tick {r['game_tick']['observed_hz']} Hz")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
