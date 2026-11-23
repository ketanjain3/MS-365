"""Run: python -m pytest tests   (or: python tests/test_copilot365.py)"""
import json
import os
import tempfile
import threading
import urllib.request
import uuid
from http.server import ThreadingHTTPServer

from copilot365 import __main__ as cli, server as srv, store
from copilot365.client import build_chat, build_url, handle


def test_frames():
    # Frame shapes as captured from copilot.cloud.microsoft on 2026-11-23.
    frames = [
        {"type": 1, "target": "update", "arguments": [{"messages": [{"author": "bot", "messageType": "NetworkInfo", "text": ""}]}]},
        {"type": 1, "target": "update", "arguments": [{"messages": [{"author": "bot", "messageType": "Progress", "text": "Give me a moment…"}]}]},
        {"type": 1, "target": "update", "arguments": [{"nonce": "x", "throttling": {}}]},
        {"type": 1, "target": "update", "arguments": [{"messages": [{"author": "bot", "text": "Good"}]}]},
        {"type": 1, "target": "update", "arguments": [{"messages": [{"author": "bot", "text": "Goodbye, take care."}]}]},
        {"type": 2, "invocationId": "0", "item": {"result": {"value": "Success"}}},
        {"type": 3, "invocationId": "0"},
    ]
    state = {}
    assert "".join(handle(f, state) for f in frames) == "Goodbye, take care."
    assert state == {"text": "Goodbye, take care.", "done": True}, state
    bad = {}
    handle({"type": 2, "item": {"result": {"value": "Throttled", "message": "slow down"}}}, bad)
    assert bad["error"] == "Throttled: slow down"


def test_request_building():
    tpl = {"path": "/m365Copilot/Chathub/a@b", "params": {"ConversationId": "c1", "source": "officeweb"},
           "chatArgs": {"clientInfo": {}, "message": {"author": "user", "text": "old"}}}
    sid = uuid.uuid4()
    url = build_url(tpl, "TOK", sid)
    assert url.startswith("wss://substrate.office.com/m365Copilot/Chathub/a@b?") and "ConversationId=c1" in url and "access_token=TOK" in url
    assert "ConversationId=c2" in build_url(tpl, "TOK", sid, "c2")
    inv = build_chat(tpl, "hi", sid)
    assert inv["target"] == "chat" and inv["arguments"][0]["message"]["text"] == "hi"
    assert tpl["chatArgs"]["message"]["text"] == "old"  # template not mutated


def test_http_bridge():
    seen = []
    orig = srv.load, srv.ask, srv.claim_conversation
    srv.load = lambda: ({}, "TOK")
    srv.ask = lambda tpl, tok, text, conv=None: (seen.append((text, conv)), iter(["Hel", "lo"]))[1]
    srv.claim_conversation = lambda key: "conv-A"
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}/v1"
    post = lambda body: urllib.request.urlopen(urllib.request.Request(
        base + "/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"})).read().decode()
    msgs = [{"role": "system", "content": "big vscode prompt"}, {"role": "user", "content": [{"type": "text", "text": "hi there"}]}]
    try:
        full = json.loads(post({"model": "copilot365", "messages": msgs}))
        assert full["choices"][0]["message"]["content"] == "Hello", full
        assert seen[-1] == ("<system_instructions>\nbig vscode prompt\n</system_instructions>\n\nhi there", "conv-A"), seen

        events = [l[6:] for l in post({"model": "copilot365", "messages": msgs, "stream": True}).splitlines() if l.startswith("data: ")]
        assert events[-1] == "[DONE]"
        assert "".join(json.loads(e)["choices"][0]["delta"].get("content", "") for e in events[:-1]) == "Hello"
        assert json.loads(events[-2])["choices"][0]["finish_reason"] == "stop"
        assert json.loads(urllib.request.urlopen(base + "/models").read())["data"][0]["id"] == "copilot365"

        # pool empty -> shared conversation (None); reply text untouched
        srv.claim_conversation = lambda key: None
        full = json.loads(post({"model": "copilot365", "messages": msgs}))
        assert full["choices"][0]["message"]["content"] == "Hello" and seen[-1][1] is None, full

        # not configured -> clear 503 instead of a crash
        def not_configured():
            raise store.NotConfigured("no token")
        srv.load = not_configured
        try:
            post({"messages": msgs})
            assert False, "expected 503"
        except urllib.error.HTTPError as e:
            assert e.code == 503 and "no token" in json.loads(e.read())["error"]["message"]
    finally:
        httpd.shutdown()
        srv.load, srv.ask, srv.claim_conversation = orig


def test_sessions_and_system_prompt():
    turn1 = [{"role": "system", "content": "s"}, {"role": "user", "content": "<current_datetime>t1</current_datetime> hi"}]
    turn2 = turn1 + [{"role": "assistant", "content": "yo"}, {"role": "user", "content": "more"}]
    other = [{"role": "user", "content": "<current_datetime>t2</current_datetime> hi"}]
    assert srv.session_key(turn1) == srv.session_key(turn2) != srv.session_key(other)
    assert srv.with_system_prompt(turn1, "hi") == "<system_instructions>\ns\n</system_instructions>\n\nhi"
    assert srv.with_system_prompt(turn2, "more") == "more"
    assert srv.with_system_prompt(other, "hi") == "hi"


def test_pool_and_import():
    with tempfile.TemporaryDirectory() as d:
        os.environ["COPILOT365_HOME"] = d
        try:
            assert store.claim_conversation("a") is None
            assert store.add_free_conversations(["c1", "c2", "c1", "shared"], exclude=["shared"]) == 2
            assert store.claim_conversation("a") == "c1" and store.claim_conversation("b") == "c2" and store.claim_conversation("a") == "c1"
            assert store.claim_conversation("c") is None
            assert store.add_free_conversations(["c1", "c3"]) == 1  # c1 already in use
            assert store.claim_conversation("c") == "c3"
            capture = {"tpl": {"path": "/p", "params": {"ConversationId": "shared"}, "chatArgs": {}}, "token": "T", "conversations": ["shared", "c4"]}
            store.import_capture("﻿" + json.dumps(capture))
            assert store.read_pool()["free"] == ["c4"] and store.load() == (capture["tpl"], "T")
            try:
                store.import_capture("not json")
                assert False
            except store.NotConfigured:
                pass
        finally:
            del os.environ["COPILOT365_HOME"]


def test_attachments():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "note.txt")
        open(p, "w", encoding="utf-8").write("codename BLUE-HERON-42\n")
        bin_p = os.path.join(d, "img.bin")
        open(bin_p, "wb").write(b"\xff\xfe\x00\x81")
        msg = (f"<current_datetime>x</current_datetime>\n\nWhat is the codename?\n\n<system_reminder>\ntool stuff\n</system_reminder>\n\n"
               f"<tagged_files>\n* {p} (2 lines)\n* {bin_p} (1 line)\n* {os.path.join(d, 'gone.txt')} (3 lines)\n</tagged_files>")
        out = srv.inline_attachments(msg)
        assert "BLUE-HERON-42" in out and "tool stuff" not in out and "<tagged_files>" not in out, out
        assert out.count("(not readable as text)") == 2, out
        assert srv.inline_attachments("plain question") == "plain question"


def test_setup_vscode():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "chatLanguageModels.json")
        json.dump([{"name": "Other", "models": []}, {"name": cli.VSCODE_GROUP, "models": []}], open(path, "w"))
        cli.setup_vscode(9000, path)
        cli.setup_vscode(9001, path)  # idempotent: replaces, never duplicates
        groups = json.load(open(path))
        assert [g["name"] for g in groups] == ["Other", cli.VSCODE_GROUP]
        assert groups[1]["models"][0]["url"] == "http://127.0.0.1:9001/v1/chat/completions"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ok")
