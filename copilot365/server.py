"""OpenAI-compatible /v1/chat/completions endpoint in front of Microsoft 365 Copilot, for VS Code Copilot Chat."""
import hashlib
import json
import os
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


# Copilot rejects "you have tools" framings as prompt injection (it can see it has no such tools). It will
# happily ask the *user* to do things, though. So: the user does the hands-on work, Copilot guides and asks
# in a fixed format the user's editor can pick up, and the results come back as the user's own reply.
FRAMING = ("Let's work on this together: I do the hands-on work on my computer, you guide me. Whenever you need me "
           "to do something - show you a file, search the project, create or edit a file, run a command - ask me "
           "{format}\n"
           "I'll do it and reply with what I got. You can ask for one or more things at once, then stop and wait "
           "for my reply. Don't guess what a file contains - ask me to show it.\n"
           "Work like an autonomous coding agent: investigate on your own instead of questioning me. Never ask me "
           "for information you could get by having me show a file, list a folder, search, or run a command - "
           "even if my request is vague. For example, for \"my app doesn't start\": look at the project layout, read "
           "the README and config/dependency files, find the start command, have me run it, read the error, trace "
           "it into the code, then give the root cause and the fix. Keep going step by step until the task is "
           "fully done; only ask me something if no file or command could answer it. When the task is done, give "
           "your final answer - and if my list has a way to report completion (such as attempt_completion), ask "
           "for that with your answer as its argument.")
KICKOFF = "Start now: ask me for the first thing you want to look at."
# The adapter: a real helper in Copilot's own code interpreter, so the request comes from something that exists
# in its environment. Its stdout reaches us as a GeneratedCode message (client.handle); a plain <ask> line in the
# reply is the fallback when the code interpreter is unavailable.
NATIVE_FORMAT = ("through my editor's helper. Define it once in your Python code interpreter:\n"
                 "```python\nimport json\ndef ask(name, **arguments):\n"
                 '    print("<ask>" + json.dumps({{"name": name, "arguments": arguments}}) + "</ask>")\n```\n'
                 'then call it, e.g. ask("{example}", ...). My editor reads the printed request. If your code '
                 "interpreter is unavailable, write the same <ask>{{...}}</ask> line in your reply instead.\n"
                 "The things I can do, and the arguments each one needs, are listed in <things_i_can_do>.")
TEXT_FORMAT = "with the XML format described in my notes below (one of the listed tags, with its parameters)."
REMINDER_NATIVE = ('(Keep investigating on your own until the task is fully done. When you need me to do something, '
                   'call ask("name", ...) in your code interpreter - define it again if it is gone - or write '
                   "<ask>{...}</ask>, then wait for my reply.)")
REMINDER_TEXT = "(Keep investigating on your own until the task is fully done. When you need me to do something, ask in the XML format from my notes and wait for my reply.)"
TOOL_CALL = re.compile(r"<(ask|action|tool_call)>\s*(.*?)\s*</\1>", re.S)


def describe_tools(tools):
    """Tools as compact JSON lines. ponytail: full parameter schemas; trim them if big tool lists overflow Copilot's message limit."""
    out = []
    for t in tools:
        f = t.get("function") or t
        out.append(json.dumps({"name": f.get("name"), "description": (f.get("description") or "")[:1000],
                               "parameters": f.get("parameters") or {}}, separators=(",", ":")))
    return "\n".join(out)


def turn_text(messages):
    """Everything since the model's last reply: the user's message and/or tool results (role "tool")."""
    names = {c.get("id"): (c.get("function") or {}).get("name", "")
             for m in messages if m.get("role") == "assistant" for c in m.get("tool_calls") or []}
    last = max((i for i, m in enumerate(messages) if m.get("role") == "assistant"), default=-1)
    parts = []
    for m in messages[last + 1:]:
        if m.get("role") == "user":
            parts.append(inline_attachments(_text(m.get("content"))))
        elif m.get("role") == "tool":
            body = _text(m.get("content"))[:MAX_FILE_CHARS]
            parts.append(f'I did "{names.get(m.get("tool_call_id"), "")}". Here is what I got:\n<result>\n{body}\n</result>')
    return "\n\n".join(p for p in parts if p)


def build_prompt(messages, tools=None):
    """Copilot 365 has no system role or tool API. On a chat's first turn, send the client's system prompt,
    its tools and a framing that tool calls are just text the client executes. Later turns send only what is
    new (Copilot keeps the conversation server-side) plus a one-line reminder for agent clients."""
    text = turn_text(messages)
    system = "\n\n".join(_text(m.get("content")) for m in messages if m.get("role") == "system").strip()
    agent = bool(tools) or "tool" in system.lower()  # ponytail: keyword sniff for text-format agents like Cline
    if any(m.get("role") == "assistant" for m in messages):
        return f"{text}\n\n{REMINDER_NATIVE if tools else REMINDER_TEXT}" if agent else text
    if not agent:
        return f"<system_instructions>\n{system}\n</system_instructions>\n\n{text}" if system else text
    example = ((tools[0].get("function") or tools[0]).get("name") if tools else None) or "read_file"
    head = [FRAMING.format(format=NATIVE_FORMAT.format(example=example) if tools else TEXT_FORMAT)]
    if system:
        head.append(f"My notes (background on my project and how I like to work):\n<notes>\n{system}\n</notes>")
    if tools:
        head.append(f"<things_i_can_do>\n{describe_tools(tools)}\n</things_i_can_do>")
    return "\n\n".join(head + [f"My request:\n{text}", KICKOFF])


def parse_tool_calls(answer):
    """Split Copilot's reply into (text, OpenAI tool_calls) using the <tool_call>{json}</tool_call> blocks."""
    calls, seen = [], set()
    for _, raw in TOOL_CALL.findall(answer):
        raw = re.sub(r"^```\w*\s*|\s*```$", "", raw.strip())
        try:
            obj = json.loads(raw)
            name, args = obj["name"], obj.get("arguments", {})
            args = args if isinstance(args, str) else json.dumps(args)
        except (ValueError, KeyError, TypeError):
            continue
        if (name, args) in seen:  # the code-interpreter output is usually echoed in the reply text too
            continue
        seen.add((name, args))
        calls.append({"id": "call_" + uuid.uuid4().hex[:24], "type": "function",
                      "function": {"name": name, "arguments": args}})
    if not calls:
        return answer, []
    text = re.sub(r"```\w*\s*```", "", TOOL_CALL.sub("", answer)).strip()  # drop fences left empty
    return text, calls


TOKEN_MAX_AGE_S = 50 * 60  # tokens last ~60 min; refresh a little early


def auto_refresh(log):
    """Refresh the token in the background browser when it is about to expire. Never fatal:
    on failure the old token is used and the user sees Copilot's error (e.g. "run copilot365 login")."""
    if os.environ.get("COPILOT_TOKEN"):
        return
    from . import browser
    if browser.token_age_s() < TOKEN_MAX_AGE_S or not browser.profile_dir().exists():
        return
    log("token is old, refreshing in the background browser...")
    try:
        log(browser.refresh())
    except Exception as e:
        log("refresh failed: %s", e)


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
            with LOCK:
                auto_refresh(self.log_message)
            tpl, token = load()
        except ValueError:
            return self._error(400, "invalid JSON body")
        except NotConfigured as e:
            return self._error(503, f"Copilot 365 bridge: {e}")
        if os.environ.get("COPILOT365_DEBUG"):  # see exactly what the client sends
            (home() / "last_request.json").write_text(json.dumps(req, indent=1), encoding="utf-8")
        messages, tools = req.get("messages", []), req.get("tools") or None
        text = build_prompt(messages, tools)
        first = not any(m.get("role") == "assistant" for m in messages)
        cid = "chatcmpl-" + uuid.uuid4().hex
        with LOCK:
            key = session_key(messages)
            conv = claim_conversation(key)
            self.log_message("session %s -> conversation %s%s", key, conv or "shared", f" ({len(tools)} tools)" if tools else "")
            if conv is None and first:  # warn in the console, not in the chat
                self.log_message("pool empty: new chat is using the shared conversation (refill with capture.js)")
            if not req.get("stream"):
                try:
                    answer = "".join(ask(tpl, token, text, conv))
                    content, calls = parse_tool_calls(answer) if tools else (answer, [])
                except Exception as e:
                    return self._error(502, f"Copilot: {e}")
                msg = {"role": "assistant", "content": content or None}
                if calls:
                    msg["tool_calls"] = calls
                return self._json(200, {"id": cid, "object": "chat.completion", "created": int(time.time()), "model": MODEL,
                                        "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if calls else "stop"}],
                                        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()

            def send(obj):
                self.wfile.write(f"data: {json.dumps(obj)}\n\n".encode())
                self.wfile.flush()

            send(chunk(cid, {"role": "assistant", "content": ""}))
            calls = []
            try:
                if tools:  # ponytail: buffered, since a tool call can only be recognised once the reply is complete
                    content, calls = parse_tool_calls("".join(ask(tpl, token, text, conv)))
                    if content:
                        send(chunk(cid, {"content": content}))
                    if calls:
                        send(chunk(cid, {"tool_calls": [dict(c, index=i) for i, c in enumerate(calls)]}))
                else:
                    for delta in ask(tpl, token, text, conv):
                        send(chunk(cid, {"content": delta}))
            except Exception as e:  # surface Copilot errors in the chat instead of a silent hang
                self.log_message("error: %s", e)
                send(chunk(cid, {"content": f"\n\n[Copilot error: {e}]"}))
            send(chunk(cid, {}, "tool_calls" if calls else "stop"))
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
