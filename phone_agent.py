#!/usr/bin/env python3
"""ios-mcp phone agent — runs on the jailbroken iPhone (NewTerm).

Polls the Cloudflare Worker relay over HTTPS (the phone can only do
HTTPS; raw SSH/TCP is blocked by its proxy), forwards each MCP
JSON-RPC request to the local ios-mcp server (127.0.0.1:8090), and
posts the response back to the relay.

Usage (in NewTerm on the phone):
    python3 phone_agent.py

Requires: python3 + curl not needed (uses urllib). Keep this running
in a NewTerm tab; leave the phone unlocked with the iOS MCP service ON.
Stop with Ctrl-C.
"""
import json
import ssl
import time
import urllib.request
import urllib.error

# The phone sits behind a proxy that MITMs TLS for workers.dev (the cert
# it presents does not match the hostname), so verification must be off
# for the relay calls. Auth still comes from the RELAY_KEY header.
_SSL_CTX = ssl.create_default_context()
_SSL_CTX.check_hostname = False
_SSL_CTX.verify_mode = ssl.CERT_NONE

WORKER = "https://ios-mcp-relay.torque0502.workers.dev"
RELAY_KEY = "L4tNts3OEZBTJXGAQ6fsUNPSW0dAEyIk"
LOCAL_MCP = "http://127.0.0.1:8090/mcp"
PROTOCOL_VERSION = "2025-11-25"
POLL_INTERVAL = 1.0

session_id = None


def _http(method, url, payload=None, headers=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    # Browser UA: Cloudflare blocks bare Python-urllib clients on workers.dev.
    hdrs = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"}
    hdrs.update(headers or {})
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=30, context=_SSL_CTX) as resp:
        return resp.status, dict(resp.headers), resp.read()


def _parse_sse(body: bytes):
    msgs = []
    text = body.decode("utf-8", "replace")
    cur = []
    for line in text.splitlines():
        if line.startswith("data:"):
            cur.append(line[5:].strip())
        elif line.strip() == "" and cur:
            try:
                msgs.append(json.loads("\n".join(cur)))
            except json.JSONDecodeError:
                pass
            cur = []
    if cur:
        try:
            msgs.append(json.loads("\n".join(cur)))
        except json.JSONDecodeError:
            pass
    return msgs


def poll():
    try:
        status, _, body = _http("GET", WORKER + "/poll",
                                headers={"X-Relay-Key": RELAY_KEY})
        data = json.loads(body.decode("utf-8"))
        return data.get("cmd")
    except Exception as e:
        print(f"[poll] {e}", flush=True)
        return None


def post_result(cmd_id, result):
    try:
        _http("POST", WORKER + "/result",
              payload={"id": cmd_id, "result": result},
              headers={"X-Relay-Key": RELAY_KEY})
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
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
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
    # Decode: plain JSON or SSE stream.
    if "text/event-stream" in ctype:
        msgs = _parse_sse(raw)
        for m in msgs:
            if "result" in m or "error" in m:
                return m
        return {"jsonrpc": "2.0", "id": body.get("id"),
                "error": {"code": -32000, "message": f"no result in SSE: {raw[:300]!r}"}}
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return {"jsonrpc": "2.0", "id": body.get("id"),
                "error": {"code": -32000, "message": f"bad response: {raw[:300]!r}"}}


def main():
    print("ios-mcp phone agent running.", flush=True)
    print(f"relay: {WORKER}", flush=True)
    print("polling for commands... (Ctrl-C to stop)", flush=True)
    while True:
        cmd = poll()
        if cmd:
            cid = cmd.get("id")
            body = cmd.get("body") or {}
            method = body.get("method", "?")
            print(f"-> {method} (id {cid})", flush=True)
            result = call_local_mcp(body)
            post_result(cid, result)
            print(f"<- done (id {cid})", flush=True)
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
