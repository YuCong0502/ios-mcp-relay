#!/usr/bin/env python3
"""ios-mcp HTTP relay — runs in the Cloady container on port 3000.

Same store-and-forward protocol as the Cloudflare Worker relay, but
over plain HTTP behind Cloady's TLS terminator (the phone can reach
Cloady:443 reliably; workers.dev is mangled by the phone's proxy).

Endpoints (all require header X-Relay-Key: <RELAY_KEY>):
  POST /cmd        body = MCP JSON-RPC request object -> {ok, id}
  GET  /poll       phone picks up pending command -> {cmd} or {cmd:null}
  POST /result     body = {id, result} -> {ok}
  GET  /result?id= Muse fetches result -> {ready, result} or {ready:false}
  GET  /           -> {ok, service}
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RELAY_KEY = "L4tNts3OEZBTJXGAQ6fsUNPSW0dAEyIk"
PORT = 3000
TTL = 300  # seconds

_lock = threading.Lock()
_pending = None          # {"id": str, "body": dict, "ts": float} or None
_results = {}            # id -> {"result": ..., "ts": float}


def _sweep():
    now = time.time()
    global _pending
    with _lock:
        if _pending and now - _pending["ts"] > TTL:
            _pending = None
        for k in [k for k, v in _results.items() if now - v["ts"] > TTL]:
            del _results[k]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, obj, status=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        return self.headers.get("X-Relay-Key") == RELAY_KEY

    def _read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        return json.loads(raw.decode("utf-8")) if raw else {}

    def do_GET(self):
        _sweep()
        if self.path == "/":
            return self._send({"ok": True, "service": "ios-mcp-relay"})
        if not self._authed():
            return self._send({"ok": False, "error": "unauthorized"}, 401)
        if self.path == "/poll":
            global _pending
            with _lock:
                cmd = _pending
                _pending = None
            return self._send({"cmd": cmd})
        if self.path.startswith("/result"):
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            cid = (q.get("id") or [None])[0]
            if not cid:
                return self._send({"ok": False, "error": "missing id"}, 400)
            with _lock:
                ent = _results.pop(cid, None)
            if ent is None:
                return self._send({"ready": False})
            return self._send({"ready": True, "result": ent["result"]})
        return self._send({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        _sweep()
        if not self._authed():
            return self._send({"ok": False, "error": "unauthorized"}, 401)
        try:
            payload = self._read_json()
        except Exception:
            return self._send({"ok": False, "error": "bad json"}, 400)
        if self.path == "/cmd":
            cid = ("%x" % int(time.time() * 1000)) + str(time.time_ns() % 100000)
            global _pending
            with _lock:
                _pending = {"id": cid, "body": payload, "ts": time.time()}
            return self._send({"ok": True, "id": cid})
        if self.path == "/result":
            cid = payload.get("id") if isinstance(payload, dict) else None
            if not cid:
                return self._send({"ok": False, "error": "missing id"}, 400)
            with _lock:
                _results[cid] = {"result": payload.get("result"), "ts": time.time()}
            return self._send({"ok": True})
        return self._send({"ok": False, "error": "not found"}, 404)


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"ios-mcp relay listening on :{PORT}", flush=True)
    srv.serve_forever()
