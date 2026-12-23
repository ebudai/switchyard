"""A stand-in for z.ai's Anthropic endpoint, and a proxy that records any other host asked for. Loopback only.

fake_zai.py OUT API_PORT PROXY_PORT : each request to OUT/api.jsonl and its body to OUT/req-NNN.json; anything the
proxy is asked for to OUT/other-hosts.jsonl. Words in the turn's last message choose the answer.
"""
import http.server
import json
import pathlib
import socketserver
import sys
import threading

OUT = pathlib.Path(sys.argv[1])
LOCK = threading.Lock()
COUNT = iter(range(100000))
#: docs.z.ai's error codes; every one of them is an HTTP 429 (read 2026-12-23).
ERRORS = {
    "QUOTA5H": ("1308", "Usage limit reached for 5 hour. Your limit will reset at 2026-12-23 23:10:00"),
    "QUOTAWEEK": ("1310", "Weekly/Monthly Limit Exhausted. Your limit will reset at 2026-12-28 10:00:00"),
    "BUSYONCE": ("1305", "The service may be temporarily overloaded, please try again later"),
}
FAILED_ONCE = set()


def note(name, record):
    with LOCK, open(OUT / name, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Api(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def _json(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        note("api.jsonl", {"method": self.command, "path": self.path})
        self._json(404, {})

    do_HEAD = do_GET

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        body = json.loads(raw)
        number = next(COUNT)
        (OUT / f"req-{number:03}.json").write_bytes(raw)
        content = body["messages"][-1]["content"]
        # The newest block only: prompts whose turns failed are sent again in front of it.
        last = json.dumps(content if isinstance(content, str) else content[-1])
        note("api.jsonl", {
            "method": "POST", "path": self.path, "auth": self.headers.get("authorization"),
            "x_api_key": self.headers.get("x-api-key"), "model": body.get("model"), "bytes": len(raw),
            "tools": len(body.get("tools") or []), "messages": len(body["messages"]), "file": f"req-{number:03}.json",
            "last": last[-300:]})
        main_turn = bool(body.get("tools"))
        for word, (code, message) in ERRORS.items():
            if word in last and main_turn and not (word == "BUSYONCE" and word in FAILED_ONCE):
                FAILED_ONCE.add(word)
                return self._json(429, {"error": {"code": code, "message": message}})
        used = 400000 if "USED400K" in last else 990000 if "USED990K" in last else 5000
        if "tool_result" in last:
            return self._stream(body, {"type": "text", "text": f"TOOLDONE-{number}"}, used)
        for word, tool, field in (("RUNCMD:", "Bash", "command"), ("READFILE:", "Read", "file_path"),
                                  ("FETCHURL:", "WebFetch", "url")):
            if word in last and main_turn:
                value = last.split(word, 1)[1].split(":END", 1)[0]
                more = {"prompt": "what is it"} if tool == "WebFetch" else {}
                return self._stream(body, {"type": "tool_use", "id": f"toolu_{number}", "name": tool,
                                           "input": {field: json.loads(f'"{value}"'), **more}}, used)
        return self._stream(body, {"type": "text", "text": f"REPLY-{number}"}, used)

    def _stream(self, body, block, used):
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("connection", "close")
        self.end_headers()

        def event(kind, **fields):
            self.wfile.write(f"event: {kind}\ndata: {json.dumps({'type': kind, **fields})}\n\n".encode())
            self.wfile.flush()

        event("message_start", message={
            "id": f"msg_{block.get('id') or block.get('text')}", "type": "message", "role": "assistant",
            "model": body.get("model"), "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 100, "cache_read_input_tokens": used, "cache_creation_input_tokens": 0,
                      "output_tokens": 1}})
        if block["type"] == "text":
            event("content_block_start", index=0, content_block={"type": "text", "text": ""})
            event("content_block_delta", index=0, delta={"type": "text_delta", "text": block["text"]})
        else:
            event("content_block_start", index=0, content_block={**block, "input": {}})
            event("content_block_delta", index=0, delta={"type": "input_json_delta", "partial_json": json.dumps(block["input"])})
        event("content_block_stop", index=0)
        event("message_delta", delta={"stop_reason": "tool_use" if block["type"] == "tool_use" else "end_turn",
                                      "stop_sequence": None}, usage={"output_tokens": 7})
        event("message_stop")


class Elsewhere(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def _record(self):
        note("other-hosts.jsonl", {"method": self.command, "path": self.path})
        self.send_response(502)
        self.send_header("content-length", "0")
        self.end_headers()

    do_CONNECT = do_GET = do_POST = do_HEAD = _record


if __name__ == "__main__":
    threading.Thread(target=Server(("127.0.0.1", int(sys.argv[3])), Elsewhere).serve_forever, daemon=True).start()
    Server(("127.0.0.1", int(sys.argv[2])), Api).serve_forever()
