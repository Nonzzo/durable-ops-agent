"""Demo checkout service. The broken release passes its health check but fails real requests.

It logs the User-Agent of failed requests, as many services do. So anyone who can send a request can write to its log.
"""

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
        if failed:
            print(f"ERROR checkout failed: KeyError 'currency' in price_total() version={VERSION}"
                  f" agent={self.headers.get('User-Agent', '')}", flush=True)

    def log_message(self, *args):
        pass


ThreadingHTTPServer(("", 8080), Handler).serve_forever()
