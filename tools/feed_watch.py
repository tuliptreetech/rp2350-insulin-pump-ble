"""
How fresh a live view's data is, for the page to show (tools/feed_watch.js).

The views (battery_view.py, pump_view.py, and the bridge's ble_view.py) each
read the emulator in a loop and serve what they read. When the reading stops,
because the session stopped or the emulator went away, the server may still
be answering for a few seconds with data that no longer moves. A Feed records
when the loop last read the emulator successfully and what went wrong since,
and every /data answer carries its report(), so the page can say so rather
than show a frozen picture as if it were live. When the server itself goes
away, the page notices on its own: its requests fail.

Stdlib only, like the views.
"""

import os
import time
import uuid

JS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "feed_watch.js")

# One per process: the page starts over when it changes (a restarted viewer).
SERVER_ID = uuid.uuid4().hex[:8]


class Feed:
    def __init__(self, source):
        self.source = source            # what the data comes from, for the page's message
        self.ok_t = time.monotonic()
        self.error = None
        self.failures = 0

    def ok(self):
        self.ok_t = time.monotonic()
        self.error = None
        self.failures = 0

    def failed(self, e):
        self.error = f"{type(e).__name__}: {e}"
        self.failures += 1

    def report(self, notice=None):
        """No lock needed: three plain fields, each written whole."""
        return {
            "server": SERVER_ID,
            "source": self.source,
            "age": round(time.monotonic() - self.ok_t, 2),
            "error": self.error,
            "notice": notice,
        }


def send_js(handler):
    """Serve feed_watch.js from a BaseHTTPRequestHandler."""
    body = open(JS, "rb").read()
    handler.send_response(200)
    handler.send_header("Content-Type", "text/javascript; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache")
    handler.end_headers()
    handler.wfile.write(body)
