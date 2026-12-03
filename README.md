# copilot365

Use **Microsoft 365 Copilot** as the model behind **VS Code Copilot Chat**.

`copilot365` runs a small local server that speaks the OpenAI `/v1/chat/completions` API and forwards
each turn to Microsoft 365 Copilot's chat backend. VS Code sees it as a custom model named **Copilot 365**.

```
VS Code Copilot Chat ──HTTP──▶ copilot365 serve (127.0.0.1:8765) ──WebSocket──▶ Microsoft 365 Copilot
```

## Requirements
- Python 3.10+
- VS Code with GitHub Copilot Chat (custom endpoint models enabled)
- A Microsoft account with access to https://copilot.cloud.microsoft/chat

## Install
```powershell
# Windows
powershell -ExecutionPolicy Bypass -File install.ps1
```
```sh
# macOS / Linux
sh install.sh
```
The installer creates a virtual environment in `~/.copilot365/venv`, puts `copilot365` on your PATH and
registers the **Copilot 365** model in VS Code (`chatLanguageModels.json`).

## Connect your account (repeat when the token expires, ~1 hour)
Microsoft 365 Copilot has no public API for personal accounts, so the bridge reuses the session from your browser.

1. Copy the capture script: `copilot365 capture-script | clip` (macOS: `| pbcopy`).
2. Open https://copilot.cloud.microsoft/chat, press **F12**, paste it into the **Console**.
3. In the Console run `await __copilotNewChats(10)`: it clicks **New chat** and sends "hi" 10 times, and each chat
   becomes one conversation in the pool (one per VS Code chat / Cline task). Copilot's own bot check still applies:
   if it stops early, do the rest by hand (New chat + send a message). Don't send in an existing chat, its history
   would leak into a session.
4. In the Console run `copy(__copilotCapture)`.
5. Import it: `Get-Clipboard | copilot365 import` (macOS: `pbpaste | copilot365 import`).

## Use
```sh
copilot365 serve      # keep running while you use VS Code
```
In VS Code Copilot Chat, open the model picker and choose **Copilot 365**.

| Command | What it does |
|---|---|
| `copilot365 serve [--port N]` | Run the bridge for VS Code |
| `copilot365 chat [--system FILE]` | Chat in the terminal |
| `copilot365 import [FILE]` | Import a capture (stdin if no file) |
| `copilot365 capture-script` | Print the browser capture script |
| `copilot365 setup-vscode [--port N]` | (Re)register the model in VS Code |
| `copilot365 status` | Show token age, template and conversation pool |
| `copilot365 instructions [--refresh]` | Ask Copilot (once, in its own pool conversation) to describe its hidden instructions; cached and shown in `/convo` |

Environment: `COPILOT365_HOME` (data dir, default `~/.copilot365`), `COPILOT365_PORT` (default 8765),
`COPILOT_TOKEN` (overrides the captured token), `COPILOT365_COMMAND_TIMEOUT` (seconds a client command such as
Cline's `execute_command` may run when Copilot doesn't set a `timeout` itself; default 600, `0` leaves it to the client).

Type `/convo` as a chat message to get the conversation as JSON: everything the client sent, exactly what
was sent to Copilot each turn and its raw replies (also saved in `~/.copilot365/transcripts/`), plus Copilot's
own recollection of the exchange. That last part costs one message and may be blocked by Microsoft's filter.
If you have run `copilot365 instructions`, the dump also includes `core_instructions_unverified`: Copilot's
own description of its hidden prompt, which may be incomplete or refused.

## How it works and limits
- **Conversations:** Copilot only allows new conversations from the browser (a Cloudflare Turnstile check that
  this tool does not bypass). Each new VS Code chat claims one unused conversation from the pool. When the pool is
  empty, a new chat is refused with a message asking you to capture more chats in the browser and re-import (it never
  shares another chat's history); `copilot365 status` shows how many are left. Agent clients like Cline use one
  conversation per task, so add plenty.
- **No tools:** Copilot 365 can't call VS Code tools, so it can't read or edit files itself. Files you attach
  (and the open editor) are inlined into the message (40k chars per file).
- **System prompt:** VS Code's system prompt is sent once, on a chat's first turn; Copilot keeps the history server-side.
- **Unofficial:** this uses an undocumented internal API. It can break without notice and may conflict with
  Microsoft's terms of use. See [docs/PROTOCOL.md](docs/PROTOCOL.md) for the protocol details.

## Development
```sh
pip install -e .
python tests/test_copilot365.py      # or: python -m pytest tests
```
