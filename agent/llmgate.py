#!/usr/bin/env python3
"""Lantern LLM priority gate.

Sits in front of llama-server (127.0.0.1:8080) on 127.0.0.1:8081 and lets one
generation run at a time. Requests carrying the header
    X-Prepper-Priority: admin
jump ahead of every waiting Ask request. A request that is already generating
is never interrupted. Health and metadata requests pass straight through.
"""
import heapq
import http.client
import itertools
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LISTEN = ("127.0.0.1", 8081)
UPSTREAM = ("127.0.0.1", 8080)
GATED = ("/v1/chat/completions", "/v1/completions", "/completion", "/chat/completions", "/infill", "/v1/embeddings", "/embedding")
HOP = {"connection", "keep-alive", "proxy-connection", "transfer-encoding", "te", "trailer", "upgrade", "content-length"}


class Gate:
    def __init__(self):
        self.cv = threading.Condition()
        self.busy = False
        self.heap = []
        self.seq = itertools.count()
        self.stats = {"admin_waiting": 0, "ask_waiting": 0}

    def acquire(self, prio):
        with self.cv:
            ticket = (prio, next(self.seq))
            heapq.heappush(self.heap, ticket)
            key = "admin_waiting" if prio == 0 else "ask_waiting"
            self.stats[key] += 1
            try:
                while self.busy or self.heap[0] != ticket:
                    self.cv.wait()
                heapq.heappop(self.heap)
                self.busy = True
            finally:
                self.stats[key] -= 1

    def release(self):
        with self.cv:
            self.busy = False
            self.cv.notify_all()


GATE = Gate()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # close-delimited replies stream cleanly to any client

    def log_message(self, fmt, *args):
        return

    def _proxy(self):
        if self.path == "/gate/status":
            body = (f'{{"busy": {str(GATE.busy).lower()}, "admin_waiting": {GATE.stats["admin_waiting"]}, '
                    f'"ask_waiting": {GATE.stats["ask_waiting"]}}}').encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else None
        gated = self.command == "POST" and self.path.split("?", 1)[0] in GATED
        prio = 0 if (self.headers.get("X-Prepper-Priority", "").lower() == "admin") else 1
        if gated:
            GATE.acquire(prio)
        try:
            conn = http.client.HTTPConnection(*UPSTREAM, timeout=900)
            headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP and k.lower() != "host" and not k.lower().startswith("x-prepper")}
            headers["Host"] = f"{UPSTREAM[0]}:{UPSTREAM[1]}"
            if body is not None:
                headers["Content-Length"] = str(len(body))
            try:
                conn.request(self.command, self.path, body=body, headers=headers)
                resp = conn.getresponse()
            except OSError as ex:
                msg = f'{{"error": "model server unreachable: {type(ex).__name__}"}}'.encode()
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(msg)))
                self.end_headers()
                self.wfile.write(msg)
                return
            self.send_response(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() not in HOP:
                    self.send_header(k, v)
            self.end_headers()
            try:
                while True:
                    chunk = resp.read1(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass  # client went away; closing upstream makes llama-server stop generating
            finally:
                conn.close()
        finally:
            if gated:
                GATE.release()

    do_GET = do_POST = do_PUT = do_DELETE = do_OPTIONS = _proxy


def main():
    ThreadingHTTPServer.daemon_threads = True
    httpd = ThreadingHTTPServer(LISTEN, Handler)
    print(f"llmgate on {LISTEN[0]}:{LISTEN[1]} -> {UPSTREAM[0]}:{UPSTREAM[1]}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
