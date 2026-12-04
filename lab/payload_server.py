"""Serve lab/payloads/ to lab VMs over plain HTTP and log every request.

Run it on a host *inside the isolated lab network* (e.g. the Linux lab VM):

    python3 payload_server.py --bind 10.0.1.20 --port 8000

Only files in lab/payloads/ are served. Each request is logged with a UTC
timestamp, which gives an independent record of when each cradle fired.
"""

from __future__ import annotations

import argparse
import datetime as dt
import functools
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PAYLOADS = Path(__file__).resolve().parent / "payloads"


class Handler(SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        print(f"{stamp} {self.client_address[0]} {fmt % args}", flush=True)

    def list_directory(self, path):  # no directory listings
        self.send_error(404)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--bind", default="0.0.0.0", help="address on the lab network")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    handler = functools.partial(Handler, directory=str(PAYLOADS))
    print(f"serving {PAYLOADS} on http://{args.bind}:{args.port}/", flush=True)
    ThreadingHTTPServer((args.bind, args.port), handler).serve_forever()


if __name__ == "__main__":
    main()
