"""OpenAI-compatible /v1/chat/completions endpoint in front of Microsoft 365 Copilot, for VS Code Copilot Chat."""
import hashlib
import json
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .client import ask
from .store import NotConfigured, claim_conversation, home, load

MODEL = "copilot365"
MAX_FILE_CHARS = 40_000  # ponytail: per-file cap; Copilot rejects very long messages - raise if yours accept more
LOCK = threading.Lock()  # ponytail: one turn at a time across all sessions; per-conversation locks if you chat in parallel


def _text(content):
    """OpenAI content may be a string or a list of parts."""
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if p.get("type") in ("text", "input_text"))
    return content or ""


def user_texts(messages):
    return [_text(m.get("content")) for m in messages if m.get("role") == "user"]


def session_key(messages):
    """VS Code resends the whole chat each turn, so its first user message (which carries a unique
    <current_datetime>) identifies the chat. Same first message -> same Copilot conversation."""
    texts = user_texts(messages)
    return "vscode-" + hashlib.sha256((texts[0] if texts else "").encode()).hexdigest()[:16]


def inline_attachments(text):
    """VS Code sends attachments as paths (<tagged_files>) for the model to read with tools.
    Copilot 365 has no tools here, so paste the file contents in instead. Also drop tool-only <system_reminder>s."""
    text = re.sub(r"<system_reminder>.*?</system_reminder>\s*", "", text, flags=re.S)

    def files(m):
        out = []
        for path in re.findall(r"^\* (.+?)(?: \(\d+ lines?\))?$", m.group(1), flags=re.M):
            try:
                with open(path, encoding="utf-8") as f:
                    body = f.read(MAX_FILE_CHARS + 1)
            except (OSError, UnicodeDecodeError):  # missing, folder, or binary: leave the name only
                out.append(f'<file path="{path}">(not readable as text)</file>')
                continue
            cut = "\n... (truncated)" if len(body) > MAX_FILE_CHARS else ""
            out.append(f'<file path="{path}">\n{body[:MAX_FILE_CHARS]}{cut}\n</file>')
        return "<attached_files>\n" + "\n".join(out) + "\n</attached_files>"

    return re.sub(r"<tagged_files>\n(.*?)</tagged_files>", files, text, flags=re.S).strip()


def with_system_prompt(messages, text):
    """Copilot 365 has no system role, so on a chat's first turn prepend VS Code's system prompt to the
    user message. Later turns skip it: Copilot keeps the conversation server-side."""
    if len(user_texts(messages)) != 1:
        return text
    system = "\n\n".join(_text(m.get("content")) for m in messages if m.get("role") == "system").strip()
    return f"<system_instructions>\n{system}\n</system_instructions>\n\n{text}" if system else text


def chunk(cid, delta, finish=None):
    return {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": MODEL,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


class Handler(BaseHTTPRequestHandler):
    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, code, message):
        self.log_message("error: %s", message)
        self._json(code, {"error": {"message": message}})

    def do_GET(self):
        if self.path.rstrip("/").endswith("/models"):
            return self._json(200, {"object": "list", "data": [{"id": MODEL, "object": "model", "owned_by": "local"}]})
        self._error(404, "not found")

    def do_POST(self):
        if not self.path.rstrip("/").endswith("/chat/completions"):
            return self._error(404, "not found")
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            tpl, token = load()
        except ValueError:
            return self._error(400, "invalid JSON body")
        except NotConfigured as e:
            return self._error(503, f"Copilot 365 bridge: {e}")
        messages = req.get("messages", [])
        texts = user_texts(messages)
        text = with_system_prompt(messages, inline_attachments(texts[-1] if texts else ""))
        cid = "chatcmpl-" + uuid.uuid4().hex
        with LOCK:
            key = session_key(messages)
            conv = claim_conversation(key)
            self.log_message("session %s -> conversation %s", key, conv or "shared")
            if conv is None and len(texts) == 1:  # warn in the console, not in the chat
                self.log_message("pool empty: new chat is using the shared conversation (refill with capture.js)")
            if not req.get("stream"):
                try:
                    answer = "".join(ask(tpl, token, text, conv))
                except Exception as e:
                    return self._error(502, f"Copilot: {e}")
                return self._json(200, {"id": cid, "object": "chat.completion", "created": int(time.time()), "model": MODEL,
                                        "choices": [{"index": 0, "message": {"role": "assistant", "content": answer}, "finish_reason": "stop"}],
                                        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()

            def send(obj):
                self.wfile.write(f"data: {json.dumps(obj)}\n\n".encode())
                self.wfile.flush()

            send(chunk(cid, {"role": "assistant", "content": ""}))
            try:
                for delta in ask(tpl, token, text, conv):
                    send(chunk(cid, {"content": delta}))
            except Exception as e:  # surface Copilot errors in the chat instead of a silent hang
                self.log_message("error: %s", e)
                send(chunk(cid, {"content": f"\n\n[Copilot error: {e}]"}))
            send(chunk(cid, {}, "stop"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    def log_message(self, fmt, *args):
        print(f"[{time.strftime('%H:%M:%S')}] {fmt % args}", flush=True)


def serve(host="127.0.0.1", port=8765):
    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"copilot365 bridge on http://{host}:{port}/v1  (data: {home()})  Ctrl+C to stop", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
