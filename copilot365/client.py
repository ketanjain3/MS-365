"""Microsoft 365 Copilot ChatHub client (SignalR JSON protocol over WebSocket). See docs/PROTOCOL.md."""
import json
import uuid
from urllib.parse import urlencode

from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

RS = "\x1e"  # SignalR record separator: ends every frame
HOST = "wss://substrate.office.com"
ORIGIN = "https://copilot.cloud.microsoft"
SKIP_TYPES = {"NetworkInfo", "Progress", "ReferencesListComplete", "InternalSearchQuery", "InternalLoaderMessage"}


class CopilotError(RuntimeError):
    pass


def build_url(tpl, token, sid, conversation=None):
    params = dict(tpl["params"], chatsessionid=sid.hex, clientrequestid=sid.hex,
                  **{"X-SessionId": str(sid), "access_token": token})
    if conversation:
        params["ConversationId"] = conversation
    return f"{HOST}{tpl['path']}?{urlencode(params)}"


def build_chat(tpl, text, sid):
    rid = str(uuid.uuid4())
    args = json.loads(json.dumps(tpl["chatArgs"]))  # deep copy
    args.update(requestId=rid, traceId=rid, clientCorrelationId=rid, sessionId=str(sid), isStartOfSession=False)
    args.setdefault("clientInfo", {})["clientSessionId"] = str(sid)
    msg = args["message"]
    msg.update(text=text, requestId=rid)
    if "clientInfo" in msg:
        msg["clientInfo"]["clientSessionId"] = str(sid)
    return {"type": 4, "target": "chat", "invocationId": "0", "arguments": [args]}


def handle(frame, state):
    """Process one SignalR frame. Returns new answer text; sets state['done'] / state['error']."""
    t = frame.get("type")
    if t == 1 and frame.get("target") == "update":
        for m in frame["arguments"][0].get("messages") or []:
            if m.get("author") != "bot" or m.get("messageType") in SKIP_TYPES or "text" not in m:
                continue
            if m.get("messageType") == "GeneratedCode":
                # code-interpreter run: the code itself is noise, but its stdout may carry <ask> requests
                try:
                    stdout = json.loads(m["text"]).get("stdout") or ""
                except (ValueError, AttributeError):
                    continue
                seen = state.setdefault("code_runs", set())
                if stdout and m.get("messageId") not in seen:
                    seen.add(m.get("messageId"))
                    return f"\n{stdout.strip()}\n"
                continue
            text, prev = m["text"], state.get("text", "")
            state["text"] = text  # server sends the cumulative answer; emit only the new part
            return text[len(prev):] if text.startswith(prev) else "\n" + text
    elif t == 2:
        result = (frame.get("item") or {}).get("result") or {}
        if result.get("value") != "Success":
            state["error"] = f"{result.get('value')}: {result.get('message', '')}"
    elif t == 3:
        state["done"] = True
        if frame.get("error"):
            state["error"] = frame["error"]
    elif t == 7:  # server close
        state["done"] = True
        state["error"] = frame.get("error") or "server closed the connection"
    return ""


def ask(tpl, token, text, conversation=None):
    """Yield answer text deltas for one turn. Raises CopilotError on failure.
    conversation: Copilot ConversationId to continue (default: the template's shared one)."""
    sid = uuid.uuid4()
    try:
        ws = connect(build_url(tpl, token, sid, conversation), origin=ORIGIN, max_size=None, open_timeout=30)
    except InvalidStatus as e:
        code = e.response.status_code
        if code in (401, 403):
            raise CopilotError(f"token rejected (HTTP {code}), it has probably expired; re-run the capture step") from e
        raise CopilotError(f"connection refused (HTTP {code})") from e
    with ws:
        ws.send(json.dumps({"protocol": "json", "version": 1}) + RS)
        ws.recv()  # handshake ack "{}"
        ws.send(json.dumps(build_chat(tpl, text, sid)) + RS)
        state = {}
        while not state.get("done"):
            for raw in ws.recv(timeout=600).split(RS):
                if not raw:
                    continue
                frame = json.loads(raw)
                if frame.get("type") == 6:  # ping -> pong
                    ws.send(json.dumps({"type": 6}) + RS)
                if delta := handle(frame, state):
                    yield delta
        if state.get("error"):
            raise CopilotError(state["error"])
