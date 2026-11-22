"""本地 OpenAI 兼容的 Chat Completions SSE 服务，按请求里的 model 决定行为。"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API_KEY = "sk-test-secret-key"


def _chunk(content: str | None, finish: str | None = None) -> bytes:
    data = {
        "id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 0, "model": "fake",
        "choices": [{"index": 0, "delta": {"content": content} if content is not None else {},
                     "finish_reason": finish}],
    }
    return f"data: {json.dumps(data)}\n\n".encode()


class _Handler(BaseHTTPRequestHandler):
    requests: list[dict] = []

    def log_message(self, format, *args):  # noqa: A002
        pass

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _Handler.requests.append(body)
        model = body["model"]
        if self.headers.get("Authorization") != f"Bearer {API_KEY}" or model == "unauthorized":
            payload = json.dumps({"error": {"message": f"Incorrect API key provided: {API_KEY}"}}).encode()
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        last = body["messages"][-1]["content"]
        words = ["Hello", " from", " **fake**", f" ({len(body['messages'])} turns)", f" re: {last[:40]}"]
        delay = 0.3 if model == "slow" else 0.01
        for word in words:
            self.wfile.write(_chunk(word))
            self.wfile.flush()
            time.sleep(delay)
            if model == "cut":
                return
        self.wfile.write(_chunk(None, "stop"))
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


class FakeLLM:
    def __init__(self) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    @property
    def requests(self) -> list[dict]:
        return _Handler.requests

    def __enter__(self) -> "FakeLLM":
        _Handler.requests = []
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()
