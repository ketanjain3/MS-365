// Paste into the DevTools console on https://copilot.cloud.microsoft/chat (any conversation), then:
//   - send a message in the current chat (captures the request template + a fresh token)
//   - optional, for separate VS Code chats: click "New chat" and send any short message, repeat N times
//     (each new chat becomes one unused conversation in the pool)
// Then in the console:   copy(__copilotCapture)
// and in a terminal:     Get-Clipboard | copilot365 import      (PowerShell)
//                        pbpaste | copilot365 import            (macOS)
// Re-do this when the token expires (~1h) or the pool runs out.
(() => {
  const OW = window.__copilotOW || WebSocket;
  window.__copilotOW = OW;
  const state = window.__copilotState = { tpl: null, token: null, conversations: new Set() };
  Object.defineProperty(window, '__copilotCapture', {
    configurable: true,
    get: () => JSON.stringify({ tpl: state.tpl, token: state.token, conversations: [...state.conversations] }),
  });
  window.WebSocket = function (u, p) {
    const ws = p ? new OW(u, p) : new OW(u);
    if (String(u).includes('Chathub')) {
      const url = new URL(u);
      const token = url.searchParams.get('access_token');
      url.searchParams.delete('access_token');
      if (url.searchParams.get('ConversationId')) state.conversations.add(url.searchParams.get('ConversationId'));
      ws.addEventListener('message', e => {  // a brand-new chat may only learn its id from the final reply
        for (const f of String(e.data).split('\x1e').filter(Boolean)) {
          try { const m = JSON.parse(f); if (m.type === 2 && m.item && m.item.conversationId) state.conversations.add(m.item.conversationId); } catch {}
        }
      });
      const send = ws.send.bind(ws);
      ws.send = d => {
        for (const f of String(d).split('\x1e').filter(Boolean)) {
          const m = JSON.parse(f);
          if (m.target === 'chat') {
            state.tpl = { path: url.pathname, params: Object.fromEntries(url.searchParams), chatArgs: m.arguments[0] };
            state.token = token;
            console.log(`[capture] template + token ready; ${state.conversations.size} conversation(s) seen`);
          }
        }
        return send(d);
      };
    }
    return ws;
  };
  window.WebSocket.prototype = OW.prototype;
  Object.assign(window.WebSocket, OW);
})();
