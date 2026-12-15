"""Measure local JSON POST to HTTP 204, without contacting a display."""
import statistics
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import blackout_game as game


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    with HTTPServer(("127.0.0.1", 0), Receiver) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        durations = []
        with patch.object(game, "DISPLAY_URL", f"http://127.0.0.1:{server.server_port}/"):
            for _ in range(100):
                start = time.perf_counter()
                status, _ = game.send_display_frame(game.blank())
                if status != 204:
                    raise RuntimeError(status)
                durations.append(1000 * (time.perf_counter() - start))
        server.shutdown()
        print(f"100 loopback POSTs: median {statistics.median(durations):.3f} ms, "
              f"nearest-rank p95 {sorted(durations)[94]:.3f} ms")
