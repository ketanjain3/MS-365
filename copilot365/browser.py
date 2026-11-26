"""Token capture with Playwright, in the app's own browser profile ($COPILOT365_HOME/browser-profile).
Your everyday browser is never touched. Sign-in happens once in a visible window (`copilot365 login`);
later refreshes run headless with the saved session."""
import json
import re
import time
from urllib.parse import parse_qsl, urlparse

from .client import RS
from .store import NotConfigured, home, import_capture, load

COPILOT_HOST = "copilot.cloud.microsoft"
CHAT_URL = f"https://{COPILOT_HOST}/chat"
PING = "ok"  # follow-up sent by the background refresh to make the page open a chat socket (costs one message)
PAGE_ERROR = re.compile(r"request couldn.t be completed|reached your daily limit", re.I)


def profile_dir():
    return home() / "browser-profile"


class Capture:
    """Collects token, request template and conversation ids from the page's ChatHub WebSockets."""

    def __init__(self):
        self.tpl = self.token = self.error = None
        self.conversations = []
        self.turns_done = 0

    def on_websocket(self, ws):
        if "Chathub" not in ws.url:
            return
        u = urlparse(ws.url)
        params = dict(parse_qsl(u.query, keep_blank_values=True))
        token = params.pop("access_token", None)
        if params.get("ConversationId"):
            self.conversations.append(params["ConversationId"])

        def sent(payload):
            for f in str(payload).split(RS):
                m = json.loads(f) if f.startswith("{") else {}
                if m.get("target") == "chat":
                    if self.tpl is None:  # first turn = shared conversation; later ones are new pool chats
                        self.tpl = {"path": u.path, "params": params, "chatArgs": m["arguments"][0]}
                    self.token = token

        def received(payload):  # a brand-new chat may only learn its id from the final reply
            for f in str(payload).split(RS):
                m = json.loads(f) if f.startswith("{") else {}
                if m.get("type") == 2 and (m.get("item") or {}).get("conversationId"):
                    self.conversations.append(m["item"]["conversationId"])
                    if self.tpl and not self.tpl["params"].get("ConversationId"):  # template from a new chat
                        self.tpl["params"]["ConversationId"] = m["item"]["conversationId"]
                result = (m.get("item") or {}).get("result") or {}
                if m.get("type") == 2 and result.get("value") not in (None, "Success"):
                    self.error = f"{result.get('value')}: {result.get('message', '')}"
                if m.get("type") in (3, 7):
                    self.error = self.error or m.get("error")
                    self.turns_done += 1

        ws.on("framesent", sent)
        ws.on("framereceived", received)

    def export(self):
        return json.dumps({"tpl": self.tpl, "token": self.token, "conversations": self.conversations})


def _chat_box(page, timeout_s):
    """The chat input, once the page is on Copilot's own host and loaded; None on timeout.
    Checking the host first means fields on Microsoft's sign-in pages can never match."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if urlparse(page.url).hostname == COPILOT_HOST:
            box = page.get_by_role("textbox").last  # the composer sits at the bottom of the page
            if box.count() and box.is_visible() and box.is_editable():
                return box
        page.wait_for_timeout(500)
    return None


def _send(page, cap, text, timeout_s=120):
    done = cap.turns_done
    box = _chat_box(page, 30)
    if box is None:
        raise NotConfigured(f"Copilot chat input not found on {page.url}")
    mine = page.get_by_text(text, exact=True)
    before = mine.count()
    box.click()
    box.press_sequentially(text)  # the rich-text composer ignores fill()
    box.press("Enter")
    deadline = time.time() + timeout_s
    while mine.count() <= before:  # our message shows up in the chat once it is really sent
        if time.time() > deadline:
            raise NotConfigured("the message could not be sent in the Copilot page")
        page.wait_for_timeout(300)
    while cap.turns_done == done:
        # only errors rendered after our message count; the conversation may hold old ones
        new_errors = [e for e in page.get_by_text(PAGE_ERROR).element_handles() if mine.last.evaluate(
            "(m, e) => !!(m.compareDocumentPosition(e) & Node.DOCUMENT_POSITION_FOLLOWING)", e)]
        if new_errors:
            raise NotConfigured(f"Copilot page says: {new_errors[-1].inner_text().strip()}")
        if time.time() > deadline:
            raise NotConfigured("Copilot did not answer in the browser")
        page.wait_for_timeout(500)
    if cap.error:
        raise NotConfigured(f"Copilot refused the message: {cap.error}")


def refresh(headed=False, new_chats=0, login_timeout_s=300):
    """Capture a fresh token (+ template, + `new_chats` new pool conversations) and import it.
    headed=False: fail if not signed in. headed=True: show a window and wait for the user to sign in."""
    from playwright.sync_api import Error as PlaywrightError, sync_playwright

    try:
        shared = load()[0]["params"].get("ConversationId")
    except NotConfigured:
        shared = None
    cap = Capture()
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(profile_dir()), headless=not headed)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.on("websocket", cap.on_websocket)
            page.goto(f"{CHAT_URL}/conversation/{shared}" if shared and not headed else CHAT_URL)
            if _chat_box(page, login_timeout_s if headed else 30) is None:
                raise NotConfigured("not signed in to Copilot: run `copilot365 login`" if not headed
                                    else f"sign-in not completed within {login_timeout_s}s")
            if headed:
                # New chats need Copilot's bot check, which rejects automated input, so the user starts them.
                # The first becomes the shared conversation, the rest go to the pool.
                n = new_chats + 1
                print(f"Signed in. In the window, click 'New chat' and send any message - {n} chat(s), "
                      "one message each. The window closes when done.", flush=True)
                deadline = time.time() + login_timeout_s * 2
                while cap.turns_done < n:
                    if time.time() > deadline:
                        raise NotConfigured(f"only {cap.turns_done} of {n} chats were sent in time")
                    page.wait_for_timeout(500)
                if cap.error:
                    raise NotConfigured(f"Copilot refused a message: {cap.error}")
            else:
                if new_chats:
                    raise NotConfigured("new chats need a person: use `copilot365 login --new-chats N`")
                # follow-up in the shared conversation: no bot check involved
                try:
                    _send(page, cap, PING)
                except NotConfigured as e:
                    raise NotConfigured(f"{e} - run `copilot365 login` to start a fresh shared conversation") from None
        except PlaywrightError as e:
            if "closed" in str(e):
                raise NotConfigured("the browser window was closed before the capture finished") from None
            raise
        finally:
            ctx.close()
    if not cap.token:
        raise NotConfigured("the page sent no chat request; Copilot's page may have changed")
    return import_capture(cap.export())


def token_age_s():
    tok = home() / "token.txt"
    return time.time() - tok.stat().st_mtime if tok.exists() else float("inf")
