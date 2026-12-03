"""Local state in $COPILOT365_HOME (default ~/.copilot365):
  template.json       captured ChatHub request template
  token.txt           captured access token (~1h lifetime); $COPILOT_TOKEN overrides it
  conversations.json  pool {"free": [ids], "sessions": {session_key: id}}

New Copilot conversations need a Cloudflare Turnstile proof only the browser can make, so they are
started in the browser and imported (capture.js). Each client session claims one unused conversation.
"""
import json
import os
import time
from pathlib import Path


class NotConfigured(RuntimeError):
    pass


def home():
    return Path(os.environ.get("COPILOT365_HOME") or Path.home() / ".copilot365")


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)  # atomic: a crash never leaves a half-written file


def load():
    """Return (template, token). Re-read on every call so a fresh capture is picked up without a restart."""
    tpl_path, tok_path = home() / "template.json", home() / "token.txt"
    if not tpl_path.exists():
        raise NotConfigured(f"not set up yet: {tpl_path} missing. Run the capture step (see README).")
    token = os.environ.get("COPILOT_TOKEN") or (tok_path.read_text("utf-8").strip() if tok_path.exists() else "")
    if not token:
        raise NotConfigured("no token: set COPILOT_TOKEN or run the capture step (see README).")
    return json.loads(tpl_path.read_text("utf-8")), token


def read_pool():
    p = home() / "conversations.json"
    return json.loads(p.read_text("utf-8")) if p.exists() else {"free": [], "sessions": {}}


def _write_pool(pool):
    _write(home() / "conversations.json", json.dumps(pool, indent=1))


def claim_conversation(key):
    """Conversation for session `key`: the one it already has, else the next free one, else None.
    Not thread-safe; callers serialize (the server holds its LOCK)."""
    pool = read_pool()
    if key in pool["sessions"]:
        return pool["sessions"][key]
    if not pool["free"]:
        return None
    pool["sessions"][key] = conv = pool["free"].pop(0)
    _write_pool(pool)
    return conv


def recycle_conversation(key, last_used, idle_s):
    """Pool empty: give session `key` the conversation of the session idle longest (last_used(k) at least idle_s ago);
    that session loses it. None if every session is busy. Not thread-safe; callers serialize."""
    pool = read_pool()
    idle = [k for k in pool["sessions"] if time.time() - last_used(k) >= idle_s]
    if not idle:
        return None
    pool["sessions"][key] = conv = pool["sessions"].pop(min(idle, key=last_used))
    _write_pool(pool)
    return conv


def add_free_conversations(ids):
    """Add captured conversation ids to the pool, skipping known ones. Returns count added."""
    pool = read_pool()
    known = set(pool["free"]) | set(pool["sessions"].values())
    new = [c for c in dict.fromkeys(ids) if c and c not in known]
    pool["free"] += new
    _write_pool(pool)
    return len(new)


def import_capture(raw):
    """Save template + token and pool new conversations from the JSON capture.js puts on the clipboard."""
    try:
        data = json.loads(raw.lstrip("﻿").strip())  # PowerShell pipes add a BOM
        tpl, token = data["tpl"], data["token"]
    except (ValueError, KeyError, TypeError) as e:
        raise NotConfigured(f"not a capture.js export ({e}); run copy(__copilotCapture) in the browser first") from e
    if not tpl or not token:
        raise NotConfigured("capture is empty: send a message in the Copilot page after pasting capture.js")
    _write(home() / "template.json", json.dumps(tpl, indent=1))
    _write(home() / "token.txt", token)
    added = add_free_conversations(data.get("conversations", []))
    return f"saved token + template to {home()}; {added} new conversation(s) pooled, {len(read_pool()['free'])} free"
