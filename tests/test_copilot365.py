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


def test_code_interpreter_frames():
    # Shapes captured 2026-11-27: the code, then its result as JSON, then the chat reply echoing the output.
    ask = '<ask>{"name": "read_file", "arguments": {"path": "README.md"}}</ask>'
    run = json.dumps({"executedCode": "ask(...)", "status": "Success", "exitCode": 0, "stdout": ask + "\n", "stderr": ""})
    upd = lambda m: {"type": 1, "target": "update", "arguments": [{"messages": [dict(m, author="bot")]}]}
    frames = [upd({"messageType": "Progress", "contentType": "Code", "text": "Coding and executing"}),
              upd({"messageId": "c1", "messageType": "GeneratedCode", "text": "```python\nask(...)\n```"}),
              upd({"messageId": "c2", "messageType": "GeneratedCode", "text": run}),
              upd({"messageId": "c2", "messageType": "GeneratedCode", "text": run}),  # resent: emitted once
              upd({"messageId": "m", "text": "The code prints:\n" + ask})]
    state = {}
    out = "".join(handle(f, state) for f in frames)
    assert out.count(ask) == 2 and "python" not in out, out
    _, calls = srv.parse_tool_calls(out)
    assert len(calls) == 1 and calls[0]["function"]["arguments"] == '{"path": "README.md"}', calls


def test_request_building():
    tpl = {"path": "/m365Copilot/Chathub/a@b", "params": {"ConversationId": "c1", "source": "officeweb"},
           "chatArgs": {"clientInfo": {}, "message": {"author": "user", "text": "old"}}}
    sid = uuid.uuid4()
    url = build_url(tpl, "TOK", sid, "c2")  # the pool conversation replaces the template's
    assert url.startswith("wss://substrate.office.com/m365Copilot/Chathub/a@b?") and "ConversationId=c2" in url and "access_token=TOK" in url
    assert "c1" not in url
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
    tmp = tempfile.TemporaryDirectory()
    os.environ["COPILOT365_HOME"] = tmp.name  # transcripts are written per turn
    store._write_pool({"free": [], "sessions": {srv.session_key(msgs): "conv-A"}})  # later turns look it up
    try:
        full = json.loads(post({"model": "copilot365", "messages": msgs}))
        assert full["choices"][0]["message"]["content"] == "Hello", full
        assert seen[-1] == ("<system_instructions>\nbig vscode prompt\n</system_instructions>\n\nhi there", "conv-A"), seen

        events = [l[6:] for l in post({"model": "copilot365", "messages": msgs, "stream": True}).splitlines() if l.startswith("data: ")]
        assert events[-1] == "[DONE]"
        assert "".join(json.loads(e)["choices"][0]["delta"].get("content", "") for e in events[:-1]) == "Hello"
        assert json.loads(events[-2])["choices"][0]["finish_reason"] == "stop"
        assert json.loads(urllib.request.urlopen(base + "/models").read())["data"][0]["id"] == "copilot365"

        # tool calls: Copilot's <tool_call> text comes back as OpenAI tool_calls, streamed and not
        tools = [{"type": "function", "function": {"name": "read_file", "parameters": {}}}]
        srv.ask = lambda tpl, tok, text, conv=None: iter(['<tool_call>{"name": "read_file", ', '"arguments": {"path": "a"}}</tool_call>'])
        full = json.loads(post({"messages": msgs, "tools": tools}))["choices"][0]
        assert full["finish_reason"] == "tool_calls" and full["message"]["tool_calls"][0]["function"]["name"] == "read_file", full
        events = [json.loads(l[6:]) for l in post({"messages": msgs, "tools": tools, "stream": True}).splitlines()
                  if l.startswith("data: {")]
        tc = [e["choices"][0]["delta"]["tool_calls"] for e in events if "tool_calls" in e["choices"][0]["delta"]]
        assert tc[0][0]["index"] == 0 and tc[0][0]["function"]["arguments"] == '{"path": "a"}', events
        assert events[-1]["choices"][0]["finish_reason"] == "tool_calls"
        srv.ask = lambda tpl, tok, text, conv=None: (seen.append((text, conv)), iter(["Hel", "lo"]))[1]

        # /convo (as Cline wraps it): exact record + Copilot's recollection, returned via attempt_completion
        key = srv.session_key(msgs)
        turns_before = len(srv.read_transcript(key))
        assert turns_before >= 4 and srv.read_transcript(key)[0]["sent"].endswith("hi there")
        cline_tools = tools + [{"type": "function", "function": {"name": "attempt_completion", "parameters": {}}}]
        srv.ask = lambda tpl, tok, text, conv=None: (seen.append((text, conv)), iter(["be helpful"]))[1]
        assert srv.probe_instructions({}, "TOK") == "be helpful" and seen[-1] == (srv.INSTRUCTIONS_PROMPT, "conv-A")
        srv.ask = lambda tpl, tok, text, conv=None: (seen.append((text, conv)), iter(['<convo>[{"role": "user", "content": "hi there"}]</convo>']))[1]
        convo_msgs = msgs + [{"role": "assistant", "content": "Hello"},
                             {"role": "user", "content": "<feedback>\n/convo\n</feedback>\n<environment_details>x</environment_details>"}]
        full = json.loads(post({"messages": convo_msgs, "tools": cline_tools}))["choices"][0]
        call = full["message"]["tool_calls"][0]["function"]
        assert call["name"] == "attempt_completion", full
        dump = json.loads(json.loads(call["arguments"])["result"].split("```json\n", 1)[1].rsplit("\n```", 1)[0])
        assert dump["client_messages"] == msgs + [{"role": "assistant", "content": "Hello"}], dump
        assert len(dump["copilot_turns"]) == turns_before and dump["copilot_turns"][0]["reply"] == "Hello"
        assert dump["copilot_recollection"] == {"messages": [{"role": "user", "content": "hi there"}]}
        assert dump["core_instructions_unverified"] == "be helpful"  # cached probe, not re-asked
        assert seen[-1][0] == srv.CONVO_PROMPT and len(srv.read_transcript(key)) == turns_before  # /convo not recorded
        assert os.path.exists(srv.transcript_path(key).with_suffix(".convo.json"))
        srv.ask = lambda tpl, tok, text, conv=None: (seen.append((text, conv)), iter(["Hel", "lo"]))[1]

        srv.claim_conversation = lambda key: None
        try:  # ...but the instructions probe refuses rather than pollute the shared conversation
            srv.probe_instructions({}, "TOK")
            assert False, "expected NotConfigured"
        except store.NotConfigured:
            pass
        # pool empty: a NEW chat is refused, never piled into the shared conversation (Cline tasks shared history)
        asked = len(seen)
        try:
            post({"model": "copilot365", "messages": msgs})
            assert False, "expected 503"
        except urllib.error.HTTPError as e:
            assert e.code == 503 and "New chat" in json.loads(e.read())["error"]["message"]
        events = post({"messages": msgs, "stream": True})
        assert "no free conversation" in events and "[DONE]" in events and len(seen) == asked, events
        # a later turn of a chat that has no conversation (started before this fix) is refused too, not sent anywhere
        other = [{"role": "user", "content": "old chat"}, {"role": "assistant", "content": "Hi"}, {"role": "user", "content": "more"}]
        assert "start a new chat" in post({"messages": other, "stream": True}) and len(seen) == asked
        # ...while a chat that has one carries on
        full = json.loads(post({"messages": msgs + [{"role": "assistant", "content": "Hello"}, {"role": "user", "content": "more"}]}))
        assert full["choices"][0]["message"]["content"] == "Hello" and seen[-1] == ("more", "conv-A"), full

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
        del os.environ["COPILOT365_HOME"]
        tmp.cleanup()


def test_is_convo():
    assert srv.is_convo([{"role": "user", "content": "/convo"}])
    assert srv.is_convo([{"role": "user", "content": "<task>\n/convo\n</task>\n<environment_details>files</environment_details>"}])
    assert not srv.is_convo([{"role": "user", "content": "what does /convo do?"}])
    assert not srv.is_convo([{"role": "user", "content": "/convo"}, {"role": "assistant", "content": "x"}, {"role": "user", "content": "go on"}])
    assert not srv.is_convo([{"role": "user", "content": "x <environment_details>\n/convo\n</environment_details>"}])


def test_sessions_and_system_prompt():
    turn1 = [{"role": "system", "content": "s"}, {"role": "user", "content": "<current_datetime>t1</current_datetime> hi"}]
    turn2 = turn1 + [{"role": "assistant", "content": "yo"}, {"role": "user", "content": "more"}]
    other = [{"role": "user", "content": "<current_datetime>t2</current_datetime> hi"}]
    assert srv.session_key(turn1) == srv.session_key(turn2) != srv.session_key(other)
    assert srv.build_prompt(turn1) == "<system_instructions>\ns\n</system_instructions>\n\n<current_datetime>t1</current_datetime> hi"
    assert srv.build_prompt(turn2) == "more"
    assert srv.build_prompt(other) == other[0]["content"]


def test_tools():
    tools = [{"type": "function", "function": {"name": "read_file", "description": "Read a file",
              "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}]
    turn1 = [{"role": "system", "content": "be helpful"}, {"role": "user", "content": "fix bug"}]
    p = srv.build_prompt(turn1, tools)
    assert '"name":"read_file"' in p and 'ask("read_file", ...)' in p and "def ask(name, **arguments)" in p, p
    assert "I do the hands-on work" in p and '{"name": name, "arguments": arguments}' in p, p
    assert "be helpful" in p and p.endswith("My request:\nfix bug\n\n" + srv.KICKOFF) and "{" + "format}" not in p, p

    call = {"id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"a.py"}'}}
    turn2 = turn1 + [{"role": "assistant", "content": None, "tool_calls": [call]},
                     {"role": "tool", "tool_call_id": "call_1", "content": "print(1)"}]
    p = srv.build_prompt(turn2, tools)
    assert p.startswith('I did "read_file". Here is what I got:\n<result>\nprint(1)\n</result>') and p.endswith(srv.REMINDER_NATIVE), p
    assert "be helpful" not in p  # system prompt only on the first turn

    # text-format agents (Cline XML tools): framing on turn 1, reminder later, no native tool list
    cline = [{"role": "system", "content": "TOOL USE: <read_file><path>x</path></read_file>"}, {"role": "user", "content": "go"}]
    p = srv.build_prompt(cline)
    assert srv.TEXT_FORMAT in p and "<tools>" not in p
    assert srv.build_prompt(cline + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "result"}]).endswith(srv.REMINDER_TEXT)

    text, calls = srv.parse_tool_calls('Reading it.\n```\n<tool_call>{"name": "read_file", "arguments": {"path": "a.py"}}</tool_call>\n```')
    assert text == "Reading it." and calls[0]["function"] == {"name": "read_file", "arguments": '{"path": "a.py"}'}, (text, calls)
    assert srv.parse_tool_calls('<ask>{"name": "x", "arguments": {}}</ask>')[1][0]["function"]["name"] == "x"
    assert srv.parse_tool_calls("plain answer") == ("plain answer", [])
    assert srv.parse_tool_calls("<tool_call>not json</tool_call>") == ("<tool_call>not json</tool_call>", [])

    # Cline's execute_command dies at 30s without `timeout`: fill it in, keep one Copilot set, skip tools without it
    ec = [{"type": "function", "function": {"name": "execute_command", "parameters": {"properties": {"command": {}, "timeout": {}}}}}]
    fill = lambda a: srv.add_command_timeouts(srv.parse_tool_calls(f'<ask>{{"name": "execute_command", "arguments": {a}}}</ask>')[1], ec)
    assert json.loads(fill('{"command": "make"}')[0]["function"]["arguments"]) == {"command": "make", "timeout": 600}
    assert json.loads(fill('{"command": "make", "timeout": 30}')[0]["function"]["arguments"])["timeout"] == 30
    assert "timeout" not in srv.add_command_timeouts([dict(c) for c in calls], ec)[0]["function"]["arguments"]


def test_pool_and_import():
    with tempfile.TemporaryDirectory() as d:
        os.environ["COPILOT365_HOME"] = d
        try:
            assert store.claim_conversation("a") is None
            assert store.add_free_conversations(["c1", "c2", "c1"]) == 2
            assert store.claim_conversation("a") == "c1" and store.claim_conversation("b") == "c2" and store.claim_conversation("a") == "c1"
            assert store.claim_conversation("c") is None
            assert store.add_free_conversations(["c1", "c3"]) == 1  # c1 already in use
            assert store.claim_conversation("c") == "c3"
            capture = {"tpl": {"path": "/p", "params": {"ConversationId": "shared"}, "chatArgs": {}}, "token": "T", "conversations": ["shared", "c4"]}
            store.import_capture("﻿" + json.dumps(capture))
            # every captured chat is pooled, incl. the one the template came from (no shared conversation any more)
            assert store.read_pool()["free"] == ["shared", "c4"] and store.load() == (capture["tpl"], "T")
            store.import_capture(json.dumps(dict(capture, token="T2")))  # token refresh; re-capture in a known chat adds nothing
            assert store.read_pool()["free"] == ["shared", "c4"] and store.load()[1] == "T2"
            # sessions survive the refresh: every chat keeps its own conversation
            assert store.read_pool()["sessions"] == {"a": "c1", "b": "c2", "c": "c3"}
            assert store.claim_conversation("a") == "c1"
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
