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
import json
import subprocess
import time
import urllib.request
import urllib.error

WORKER = "https://ios-mcp-relay.torque0502.workers.dev"
RELAY_KEY = "L4tNts3OEZBTJXGAQ6fsUNPSW0dAEyIk"
LOCAL_MCP = "http://127.0.0.1:8090/mcp"
PROTOCOL_VERSION = "2025-11-25"
POLL_INTERVAL = 0.3
UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"

session_id = None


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
    try:
        gap = float(params.get("gap") or 0.5)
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
            if method == "batch":
                result = handle_batch(body)
            else:
                result = call_local_mcp(body)
            post_result(cid, result)
            print(f"<- done (id {cid})", flush=True)
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
