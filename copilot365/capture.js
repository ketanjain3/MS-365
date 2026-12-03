// Paste into the DevTools console on https://copilot.cloud.microsoft/chat (any conversation), then:
//   - run  await __copilotNewChats(10)  - or click "New chat" and send any short message, once per chat / Cline task
//     (each chat becomes one conversation in the pool; the last one also gives the template + a fresh token).
//     Don't send in an existing chat: its old history would end up in a VS Code / Cline session.
// Then in the console:   copy(__copilotCapture)
// and in a terminal:     Get-Clipboard | copilot365 import      (PowerShell)
//                        pbpaste | copilot365 import            (macOS)
// Re-do this when the token expires (~1h) or the pool runs out.
(() => {
  // Hook send() on the prototype, not the constructor: that also sees sockets the page opened before the paste.
  const P = WebSocket.prototype;
  const send = window.__copilotSend || P.send;
  window.__copilotSend = send;
  const state = window.__copilotState = { tpl: null, token: null, conversations: new Set() };
  const hooked = new WeakSet();
  Object.defineProperty(window, '__copilotCapture', {
    configurable: true,
    get: () => JSON.stringify({ tpl: state.tpl, token: state.token, conversations: [...state.conversations] }),
  });
  P.send = function (d) {
    if (String(this.url).includes('Chathub')) {
      const url = new URL(this.url);
      const token = url.searchParams.get('access_token');
      url.searchParams.delete('access_token');
      if (url.searchParams.get('ConversationId')) state.conversations.add(url.searchParams.get('ConversationId'));
      if (!hooked.has(this)) {
        hooked.add(this);
        this.addEventListener('message', e => {  // a brand-new chat may only learn its id from the final reply
          for (const f of String(e.data).split('\x1e').filter(Boolean)) {
            try { const m = JSON.parse(f); if (m.type === 2 && m.item && m.item.conversationId) { state.conversations.add(m.item.conversationId); console.log(`[capture] ${state.conversations.size} chat(s) captured`); } } catch {}
          }
        });
      }
      for (const f of String(d).split('\x1e').filter(Boolean)) {
        try {
          const m = JSON.parse(f);
          if (m.target === 'chat') {
            state.tpl = { path: url.pathname, params: Object.fromEntries(url.searchParams), chatArgs: m.arguments[0] };
            state.token = token;
            console.log(`[capture] token ready; ${state.conversations.size} chat(s) captured so far`);
          }
        } catch {}
      }
    }
    return send.call(this, d);
  };
  // __copilotNewChats(n): do the "New chat + send a message" clicks n times in this (real, signed-in) page.
  // Copilot's own bot check still judges every new chat; if it rejects one we stop - no retries, no workarounds.
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const until = async (ok, ms, what) => {
    for (const end = Date.now() + ms; Date.now() < end; await sleep(250)) if (ok()) return ok();
    throw new Error(`timed out waiting for ${what}`);
  };
  window.__copilotNewChats = async (n = 10, text = 'hi') => {
    for (let i = 1; i <= n; i++) {
      const before = state.conversations.size;
      const newChat = await until(() => document.querySelector('a[aria-label="New chat"]'), 10000, '"New chat" button');
      newChat.click();
      await sleep(1500);
      const box = await until(() => document.getElementById('m365-chat-editor-target-element'), 10000, 'message box');
      box.focus();
      document.execCommand('insertText', false, text);  // rich-text composer: typed input, not .value
      await sleep(300);
      box.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true }));
      try {
        await until(() => state.conversations.size > before, 90000, `chat ${i} to be created`);
      } catch (e) {
        console.warn(`[capture] stopped after ${i - 1} new chat(s): ${e.message}. Copilot may have asked for a ` +
                     'human check - finish it by hand if so, then copy(__copilotCapture) and import what you have.');
        return i - 1;
      }
      await sleep(2000);  // let the reply finish before starting the next chat
    }
    console.log(`[capture] done: ${n} new chat(s). Now run copy(__copilotCapture) and import.`);
    return n;
  };
  console.log('[capture] ready: run  await __copilotNewChats(10)  (or click "New chat" + send a message yourself)');
})();
