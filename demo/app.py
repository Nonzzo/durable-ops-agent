"""Demo checkout service. The broken release passes its health check but fails real requests."""

import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = os.environ["VERSION"]
BROKEN = os.environ["BROKEN"] == "true"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        failed = BROKEN and self.path == "/checkout"
        self.send_response(500 if failed else 200)
        self.end_headers()
        self.wfile.write(f"version={VERSION}\n".encode())

    def log_message(self, *args):
        pass


ThreadingHTTPServer(("", 8080), Handler).serve_forever()
