#!/usr/bin/env python3
"""ios-mcp phone agent — runs on the jailbroken iPhone (NewTerm).

Polls the Cloudflare Worker relay over HTTPS (the phone can only do
HTTPS; raw SSH/TCP is blocked by its proxy), forwards each MCP
JSON-RPC request to the local ios-mcp server (127.0.0.1:8090), and
posts the response back to the relay.

Relay calls go through the phone's `curl` (not Python urllib):
the proxy MITMs TLS for workers.dev and returns 421/cert errors to
urllib, while curl negotiates it correctly. Local ios-mcp calls stay
on urllib (plain HTTP, no TLS).

Usage (in NewTerm on the phone):
    python3 phone_agent.py

Keep this running in a NewTerm tab; leave the phone unlocked with
the iOS MCP service ON. Stop with Ctrl-C.
"""
import base64
import json
import os
import queue
import select
import socket
import ssl
import struct
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import urllib.error

WORKER = "https://ios-mcp-relay.torque0502.workers.dev"
RELAY_KEY = "L4tNts3OEZBTJXGAQ6fsUNPSW0dAEyIk"
LOCAL_MCP = "http://127.0.0.1:8090/mcp"
PROTOCOL_VERSION = "2025-11-25"
POLL_INTERVAL = 0.3
WS_RETRY_SECONDS = 60
SSE_STALL_SECONDS = 30  # restart the curl stream if no bytes for this long
SSE_HEALTHY_SECONDS = 40  # stream counts as healthy if data arrived recently
SSE_SAFETY_POLL_SECONDS = 60  # periodic /poll even when SSE is healthy
UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"

session_id = None
# SSE push channel state (filled by the reader thread).
sse_queue = queue.Queue()
_last_sse_data = 0.0
_sse_lock = threading.Lock()


def _note_sse_data():
    global _last_sse_data
    with _sse_lock:
        _last_sse_data = time.time()


def sse_healthy():
    """True if the SSE stream delivered bytes recently (heartbeats arrive
    every 15s, so 40s without data means the stream is stalled/dead)."""
    with _sse_lock:
        return _last_sse_data > 0 and (time.time() - _last_sse_data) < SSE_HEALTHY_SECONDS


def _sse_reader():
    """Keep a `curl -N` stream on /events open forever; parse `data:`
    events and enqueue commands. Plain HTTP streaming, so it passes the
    phone's MITM proxy where the WebSocket upgrade 421s. Restarts the
    curl subprocess automatically if the stream stalls or dies."""
    backoff = 2.0
    while True:
        proc = None
        try:
            proc = subprocess.Popen(
                ["curl", "-N", "-s", "-k", "-f", "-m", "0",
                 "-H", f"X-Relay-Key: {RELAY_KEY}",
                 "-H", "Accept: text/event-stream",
                 "-H", f"User-Agent: {UA}",
                 WORKER + "/events"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=0)
            print("[sse] connected", flush=True)
            buf = b""
            while True:
                r, _, _ = select.select([proc.stdout.fileno()], [], [],
                                        SSE_STALL_SECONDS)
                if not r:
                    print("[sse] stalled, restarting", flush=True)
                    break
                # os.read (not buffered .read): returns what is available
                # without blocking to fill the buffer.
                chunk = os.read(proc.stdout.fileno(), 4096)
                if not chunk:
                    print("[sse] stream closed, restarting", flush=True)
                    break
                _note_sse_data()
                backoff = 2.0
                buf += chunk
                while b"\n\n" in buf:
                    event, buf = buf.split(b"\n\n", 1)
                    for line in event.decode("utf-8", "replace").splitlines():
                        if line.startswith("data:"):
                            try:
                                msg = json.loads(line[5:].strip())
                            except Exception:
                                continue
                            if (isinstance(msg, dict) and msg.get("type") == "cmd"
                                    and msg.get("cmd")):
                                sse_queue.put(msg["cmd"])
        except Exception as e:
            print(f"[sse] {e}", flush=True)
        finally:
            if proc is not None:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
        time.sleep(backoff)
        backoff = min(30.0, backoff * 2)


def _curl(method, url, payload=None):
    """One HTTPS call to the relay via the phone's curl. Returns body str."""
    cmd = ["curl", "-s", "-k", "-m", "30",
           "-H", f"X-Relay-Key: {RELAY_KEY}",
           "-H", f"User-Agent: {UA}"]
    if payload is not None:
        cmd += ["-X", "POST", "-H", "Content-Type: application/json",
                "-d", json.dumps(payload, ensure_ascii=False)]
    elif method != "GET":
        cmd += ["-X", method]
    cmd.append(url)
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=40)
    return out.stdout


def _parse_sse(body: bytes):
    msgs = []
    text = body.decode("utf-8", "replace")
    cur = []
    for line in text.splitlines():
        if line.startswith("data:"):
            cur.append(line[5:].strip())
        elif line.strip() == "" and cur:
            # A large payload (screenshot) may be split across data: lines;
            # join without a separator (the split point is arbitrary, and a
            # newline inside the JSON string would make it unparseable).
            for sep in ("", "\n"):
                try:
                    msgs.append(json.loads(sep.join(cur)))
                    break
                except json.JSONDecodeError:
                    continue
            cur = []
    if cur:
        for sep in ("", "\n"):
            try:
                msgs.append(json.loads(sep.join(cur)))
                break
            except json.JSONDecodeError:
                continue
    return msgs


def _upload_image(b64):
    """Upload a base64 JPEG to 0x0.st and return its public URL (or None)."""
    import base64 as _b64
    import os
    try:
        data = _b64.b64decode(b64)
    except Exception:
        return None
    path = "/tmp/ios_mcp_shot.jpg"
    try:
        with open(path, "wb") as f:
            f.write(data)
    except Exception:
        return None
    try:
        out = subprocess.run(
            ["curl", "-s", "-k", "-m", "60", "-F", f"file=@{path}",
             "-H", f"User-Agent: {UA}", "https://0x0.st"],
            capture_output=True, text=True, timeout=70)
        url = (out.stdout or "").strip()
        if url.startswith("https://0x0.st/"):
            return url
        return None
    except Exception:
        return None
    finally:
        try:
            os.unlink(path)
        except Exception:
            pass


def _maybe_upload_images(result):
    """Replace any image/* base64 content in an MCP result with a 0x0.st URL,
    so the large payload never goes through the KV relay."""
    try:
        res = result.get("result") or {}
        content = res.get("content") or []
        changed = False
        for item in content:
            if isinstance(item, dict) and str(item.get("mimeType", "")).startswith("image/") and item.get("data"):
                url = _upload_image(item["data"])
                if url:
                    item["data"] = ""
                    item["image_url"] = url
                    changed = True
        if changed:
            print("[shot] uploaded to image host", flush=True)
    except Exception as e:
        print(f"[shot] upload skipped: {e}", flush=True)
    return result


def poll():
    try:
        raw = _curl("GET", WORKER + "/poll")
        if not raw.strip():
            return None
        data = json.loads(raw)
        return data.get("cmd")
    except Exception as e:
        print(f"[poll] {e}", flush=True)
        return None


def post_result(cmd_id, result):
    try:
        _curl("POST", WORKER + "/result", payload={"id": cmd_id, "result": result})
    except Exception as e:
        print(f"[result] {e}", flush=True)


def call_local_mcp(body):
    """Forward one JSON-RPC request to the local ios-mcp server."""
    global session_id
    headers = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOL_VERSION,
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(LOCAL_MCP, data=data, headers=headers, method="POST")
    # Bypass any proxy env vars: localhost must go direct, otherwise the
    # request is routed out to Cloudflare and comes back as a 400.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=60) as resp:
            ctype = resp.headers.get("Content-Type", "")
            sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
            if sid:
                session_id = sid
            raw = resp.read()
    except urllib.error.HTTPError as e:
        return {"jsonrpc": "2.0", "id": body.get("id"),
                "error": {"code": -32000, "message": f"ios-mcp HTTP {e.code}: {e.read()[:300]!r}"}}
    except Exception as e:
        return {"jsonrpc": "2.0", "id": body.get("id"),
                "error": {"code": -32000, "message": f"local ios-mcp unreachable: {e}"}}
    if "text/event-stream" in ctype:
        msgs = _parse_sse(raw)
        for m in msgs:
            if "result" in m or "error" in m:
                return _maybe_upload_images(m)
        return {"jsonrpc": "2.0", "id": body.get("id"),
                "error": {"code": -32000, "message": f"no result in SSE: {raw[:300]!r}"}}
    try:
        return _maybe_upload_images(json.loads(raw.decode("utf-8")))
    except Exception:
        return {"jsonrpc": "2.0", "id": body.get("id"),
                "error": {"code": -32000, "message": f"bad response: {raw[:300]!r}"}}


def handle_batch(body):
    """Execute a list of tools/call sequentially against local ios-mcp
    (reusing the session) and return one combined result. A per-call
    failure is captured in that call's entry, not fatal to the batch."""
    params = body.get("params") or {}
    calls = params.get("calls") or []
    gap = params.get("gap", 0.5)
    try:
        gap = float(gap)
    except Exception:
        gap = 0.5
    results = []
    for i, c in enumerate(calls):
        req = {"jsonrpc": "2.0", "id": f"batch-{i}", "method": "tools/call",
               "params": {"name": c.get("tool"), "arguments": c.get("args") or {}}}
        try:
            resp = call_local_mcp(req)
        except Exception as e:
            resp = {"error": {"code": -32000, "message": str(e)}}
        if isinstance(resp, dict) and "result" in resp:
            results.append(resp["result"])
        elif isinstance(resp, dict) and "error" in resp:
            results.append({"error": resp["error"]})
        else:
            results.append({"error": {"code": -32000, "message": str(resp)}})
        if gap and i < len(calls) - 1:
            time.sleep(gap)
    return {"jsonrpc": "2.0", "id": body.get("id"),
            "result": {"results": results}}


class WSClient:
    """Minimal WebSocket client (pure stdlib) for the relay push channel.

    The phone's proxy MITMs TLS for workers.dev, so the SSL context is
    unverified (same as curl -k). If the connection fails, the agent
    falls back to polling /poll. Server frames are unmasked; client
    frames are masked, per RFC 6455.
    """

    def __init__(self, url):
        p = urllib.parse.urlparse(url)
        self.host = p.hostname
        self.port = p.port or 443
        self.path = p.path or "/ws"
        self._buf = b""
        # Force IPv4: the phone's DNS may return an IPv6 address that routes
        # to a Cloudflare edge which 421s the WebSocket upgrade, while the
        # IPv4 path (the one curl uses) reaches the Worker fine.
        infos = socket.getaddrinfo(self.host, self.port,
                                   socket.AF_INET, socket.SOCK_STREAM)
        ip = infos[0][4][0]
        raw = socket.create_connection((ip, self.port), timeout=15)
        ctx = ssl._create_unverified_context()
        self.sock = ctx.wrap_socket(raw, server_hostname=self.host)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET {self.path} HTTP/1.1\r\nHost: {self.host}\r\n"
            f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
            f"Origin: https://{self.host}\r\n"
            f"User-Agent: {UA}\r\nX-Relay-Key: {RELAY_KEY}\r\n\r\n"
        )
        self.sock.sendall(req.encode())
        resp = self._read_until(b"\r\n\r\n", timeout=15)
        if b"101" not in resp.split(b"\r\n")[0]:
            raise RuntimeError(f"ws handshake failed: {resp[:200]!r}")

    def _read_exact(self, n, timeout):
        self.sock.settimeout(timeout)
        while len(self._buf) < n:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("ws closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _read_until(self, marker, timeout):
        self.sock.settimeout(timeout)
        while marker not in self._buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("ws closed")
            self._buf += chunk
        idx = self._buf.index(marker) + len(marker)
        out, self._buf = self._buf[:idx], self._buf[idx:]
        return out

    def _send_frame(self, opcode, payload=b""):
        data = payload if isinstance(payload, bytes) else payload.encode("utf-8")
        header = bytearray([0x80 | opcode])
        mask = os.urandom(4)
        n = len(data)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(header) + masked)

    def send(self, text):
        self._send_frame(0x1, text)

    def recv(self, timeout=25):
        """Return one complete text message (str), None if the server
        closed, or raise socket.timeout on timeout."""
        parts = []
        while True:
            hdr = self._read_exact(2, timeout)
            fin = hdr[0] & 0x80
            opcode = hdr[0] & 0x0F
            ln = hdr[1] & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read_exact(2, timeout))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read_exact(8, timeout))[0]
            mask = self._read_exact(4, timeout) if (hdr[1] & 0x80) else None
            payload = self._read_exact(ln, timeout) if ln else b""
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 9:  # ping -> pong
                self._send_frame(0xA, payload)
                continue
            if opcode == 8:  # close
                return None
            if opcode in (0, 1, 2):  # continuation / text / binary
                parts.append(payload)
                if fin:
                    return b"".join(parts).decode("utf-8", "replace")
                continue
            # Unknown opcode: ignore the frame.

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


def execute_cmd(cmd, seen):
    """Execute one relay command ({id, body}) against local ios-mcp.
    Returns (cmd_id, result) or (None, None) if already executed."""
    cid = cmd.get("id")
    if not cid or cid in seen:
        return None, None
    seen.add(cid)
    if len(seen) > 50:
        # Trim in place (reassigning would not propagate to the caller).
        for old in list(seen)[:-20]:
            seen.discard(old)
    body = cmd.get("body") or {}
    method = body.get("method", "?")
    print(f"-> {method} (id {cid})", flush=True)
    if method == "batch":
        result = handle_batch(body)
    else:
        result = call_local_mcp(body)
    print(f"<- done (id {cid})", flush=True)
    return cid, result


def main():
    print("ios-mcp phone agent running.", flush=True)
    print(f"relay: {WORKER}", flush=True)
    print("SSE push preferred; WebSocket next; /poll fallback. (Ctrl-C to stop)", flush=True)
    threading.Thread(target=_sse_reader, daemon=True).start()
    ws = None
    last_ws_try = 0.0
    last_safety_poll = 0.0
    seen = set()
    while True:
        # 1. SSE queue first (instant push, no poll delay).
        try:
            cmd = sse_queue.get_nowait()
        except queue.Empty:
            cmd = None
        if cmd is not None:
            cid, result = execute_cmd(cmd, seen)
            if cid:
                post_result(cid, result)
            continue
        # 2. SSE stream healthy: wait for the next push instead of polling.
        if sse_healthy():
            # Periodic safety poll in case an SSE event was missed.
            if time.time() - last_safety_poll >= SSE_SAFETY_POLL_SECONDS:
                last_safety_poll = time.time()
                cmd = poll()
                if cmd:
                    cid, result = execute_cmd(cmd, seen)
                    if cid:
                        post_result(cid, result)
                    continue
            try:
                cmd = sse_queue.get(timeout=1.0)
            except queue.Empty:
                cmd = None
            if cmd is not None:
                cid, result = execute_cmd(cmd, seen)
                if cid:
                    post_result(cid, result)
            continue
        # 3. SSE down: WebSocket (secondary push channel).
        if ws is None and time.time() - last_ws_try >= WS_RETRY_SECONDS:
            last_ws_try = time.time()
            try:
                ws = WSClient(WORKER + "/ws")
                print("[ws] connected", flush=True)
            except Exception as e:
                print(f"[ws] unavailable ({e}); polling", flush=True)
                ws = False
        if ws:
            try:
                msg = ws.recv(timeout=25)
            except socket.timeout:
                # No push for a while; safety poll in case one was missed.
                cmd = poll()
                if cmd:
                    cid, result = execute_cmd(cmd, seen)
                    if cid:
                        post_result(cid, result)
                continue
            except Exception as e:
                print(f"[ws] recv error: {e}; reconnecting", flush=True)
                ws.close()
                ws = None
                continue
            if msg is None:
                print("[ws] closed by server; reconnecting", flush=True)
                ws = None
                continue
            try:
                data = json.loads(msg)
            except Exception:
                continue
            if data.get("type") == "cmd" and data.get("cmd"):
                cid, result = execute_cmd(data["cmd"], seen)
                if cid:
                    try:
                        ws.send(json.dumps(
                            {"type": "result", "id": cid, "result": result},
                            ensure_ascii=False))
                    except Exception as e:
                        print(f"[ws] send failed ({e}); POST /result", flush=True)
                        post_result(cid, result)
            continue
        # 4. Neither SSE nor WS: polling fallback.
        cmd = poll()
        if cmd:
            cid, result = execute_cmd(cmd, seen)
            if cid:
                post_result(cid, result)
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
