"""copilot365 command line. Run `copilot365 --help`."""
import argparse
import json
import os
import sys
import time
import uuid
from importlib.resources import files
from pathlib import Path

from . import __version__
from .client import ask
from .store import NotConfigured, claim_conversation, home, import_capture, load, read_pool

DEFAULT_PORT = int(os.environ.get("COPILOT365_PORT", "8765"))
VSCODE_GROUP = "Copilot 365 (local)"


def vscode_user_dir():
    if sys.platform == "win32":
        return Path(os.environ["APPDATA"]) / "Code" / "User"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Code" / "User"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "Code" / "User"


def setup_vscode(port, path=None):
    """Add (or update) the bridge as a custom chat model in VS Code's chatLanguageModels.json."""
    path = Path(path or vscode_user_dir() / "chatLanguageModels.json")
    groups = json.loads(path.read_text("utf-8")) if path.exists() else []
    groups = [g for g in groups if g.get("name") != VSCODE_GROUP]
    groups.append({
        "name": VSCODE_GROUP, "vendor": "customendpoint", "apiKey": "local", "apiType": "chat-completions",
        "models": [{
            "id": "copilot365", "name": "Copilot 365", "url": f"http://127.0.0.1:{port}/v1/chat/completions",
            # VS Code's agent mode only offers models with toolCalling and a context larger than its own prompt
            "toolCalling": True, "vision": False, "maxInputTokens": 200000, "maxOutputTokens": 16000,
        }],
    })
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(groups, indent=2), encoding="utf-8")
    return path


def cmd_chat(args):
    tpl, token = load()
    system = Path(args.system).read_text("utf-8").strip() if args.system else ""
    conv = claim_conversation(f"cli-{uuid.uuid4()}")  # each CLI run is its own session
    note = "" if conv else " (pool empty - using the shared conversation)"
    print(f"conversation {conv or tpl['params'].get('ConversationId')}{note} - empty line to quit")
    while text := input("> ").strip():
        # ponytail: client-side "system prompt" = prefix on every turn; Microsoft's own prompt still takes precedence
        prompt = f"<system_instructions>\n{system}\n</system_instructions>\n\n{text}" if system else text
        try:
            for delta in ask(tpl, token, prompt, conv):
                print(delta, end="", flush=True)
            print()
        except Exception as e:
            print(f"\n[error] {e}", file=sys.stderr)


def cmd_import(args):
    raw = Path(args.file).read_text("utf-8-sig") if args.file else sys.stdin.read()
    print(import_capture(raw))


def cmd_status(_args):
    h = home()
    tok = h / "token.txt"
    print(f"data dir:   {h}")
    print(f"template:   {'ok' if (h / 'template.json').exists() else 'missing - run the capture step'}")
    if os.environ.get("COPILOT_TOKEN"):
        print("token:      from $COPILOT_TOKEN")
    elif tok.exists() and tok.read_text("utf-8").strip():
        age = (time.time() - tok.stat().st_mtime) / 60
        print(f"token:      captured {age:.0f} min ago{' - probably expired (~60 min lifetime)' if age > 60 else ''}")
    else:
        print("token:      missing - run the capture step")
    pool = read_pool()
    print(f"pool:       {len(pool['free'])} free, {len(pool['sessions'])} in use")


def main(argv=None):
    p = argparse.ArgumentParser(prog="copilot365", description="Use Microsoft 365 Copilot as the model behind VS Code Copilot Chat.")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the OpenAI-compatible bridge for VS Code")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=DEFAULT_PORT)
    s = sub.add_parser("chat", help="chat with Copilot 365 in the terminal")
    s.add_argument("--system", metavar="FILE", help="instructions file prepended to every message")
    s = sub.add_parser("import", help="import a capture (from stdin or FILE), e.g. Get-Clipboard | copilot365 import")
    s.add_argument("file", nargs="?")
    sub.add_parser("capture-script", help="print the browser capture script (pipe to clip / pbcopy)")
    s = sub.add_parser("setup-vscode", help="register the Copilot 365 model in VS Code")
    s.add_argument("--port", type=int, default=DEFAULT_PORT)
    sub.add_parser("status", help="show token / template / pool state")
    s = sub.add_parser("login", help="sign in to Copilot in the app's own browser window and capture a token")
    s.add_argument("--new-chats", type=int, default=0, metavar="N", help="also create N conversations for the pool")
    s = sub.add_parser("refresh", help="capture a fresh token in the background (needs a prior login)")
    s.add_argument("--new-chats", type=int, default=0, metavar="N", help="also create N conversations for the pool")

    args = p.parse_args(argv)
    try:
        if args.cmd == "serve":
            from .server import serve
            serve(args.host, args.port)
        elif args.cmd == "chat":
            cmd_chat(args)
        elif args.cmd == "import":
            cmd_import(args)
        elif args.cmd == "capture-script":
            print(files("copilot365").joinpath("capture.js").read_text("utf-8"))
        elif args.cmd == "setup-vscode":
            print(f"registered model 'Copilot 365' in {setup_vscode(args.port)}")
        elif args.cmd == "status":
            cmd_status(args)
        elif args.cmd in ("login", "refresh"):
            from .browser import refresh
            if args.cmd == "login":
                print("A browser window will open; sign in to Copilot there if asked (5 min timeout).")
            print(refresh(headed=args.cmd == "login", new_chats=args.new_chats))
    except NotConfigured as e:
        sys.exit(f"copilot365: {e}")
    except (KeyboardInterrupt, EOFError):
        pass


if __name__ == "__main__":
    main()
