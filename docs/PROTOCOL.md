# Microsoft 365 Copilot desktop app — backend protocol (captured 2026-11-23)

## 1. What the desktop app is
- Package: `Microsoft.MicrosoftOfficeHub` 158.0.4370.33 ("Microsoft 365 Copilot").
- Native shell (`copilotapp_proxy.exe`, `undocked_copilot\copilotapphost.exe`) hosting **WebView2**
  (`LocalState\EBWebView`). The only web origin it stores data for is `https://www.microsoft365.com`,
  which redirects to `m365.cloud.microsoft/chat` → `copilot.cloud.microsoft/chat` for a personal (MSA) account.
- So the desktop app talks to the backend exactly like the web page. Traffic below was captured in Chrome.

## 2. Auth (MSAL.js, in the page's localStorage)
| | value |
|---|---|
| Authority | `login.windows.net` / `login.microsoftonline.com` |
| Tenant | `9188040d-6c67-4c5b-b112-36a304b66dad` (MSA consumers) |
| Client ID | `c0ab8ce9-e9a0-42e7-b064-33d422df41f1` |
| Chat scope | `https://substrate.office.com/sydney/v2/.default` |

The token is passed as the `access_token` **query parameter** on the WebSocket URL.

## 3. Chat transport: SignalR JSON over WebSocket
```
wss://substrate.office.com/m365Copilot/Chathub/<userOid>@<tenantId>
   ?chatsessionid&XRoutingParameterSessionKey&clientrequestid&X-SessionId
   &ConversationId&access_token&variants&source&product&agentHost
   &licenseType&isEdu&agent&scenario
```
A new socket is opened for each turn. The conversation is selected by the `ConversationId` URL param, not by the payload.
Every frame ends with `\x1e`.

Client → server, in order:
1. `{"protocol":"json","version":1}`  → server replies `{}`
2. `{"type":6}` (ping)
3. **First turn of a new conversation only:**
   `{"type":1,"target":"send","arguments":[{"type":"ChallengeProof","method":"CloudflareTurnstile","token":"<730 chars>"}]}`
   (follow-up turns in the same conversation did **not** send this)
4. The chat invocation:
```json
{"type":4,"target":"chat","invocationId":"0","arguments":[{
  "source":"officeweb", "requestId":"<uuid>", "traceId":"<uuid>", "clientCorrelationId":"<uuid>",
  "sessionId":"<uuid>", "isStartOfSession":false,
  "optionsSets":[ /* 35 feature flags */ ], "allowedMessageTypes":[ /* 34 */ ], "sliceIds":[],
  "streamingMode":"ConciseWithPadding", "tone":"Magic", "plugins":[ /* 1 */ ],
  "options":{}, "extraExtensionParameters":{}, "threadLevelGptId":{},
  "isSbsSupported":true, "renderReferencesBehindEOS":true, "disconnectBehavior":"continue",
  "adsPreferences":{...},
  "clientInfo":{"clientPlatform":"ccmcopilot-web","clientAppName":"Office",
                "clientEntrypoint":"ccmcopilot-officeweb","ProductCategory":"Chat","clientAppType":"Web",
                "productEntryPoint":"ChatPanel","deviceOS":"Windows","deviceType":"Desktop", ...},
  "message":{"author":"user","text":"<prompt>","messageType":"Chat","inputMethod":"Keyboard",
             "locale":"en-us","experienceType":"Default","requestId":"<uuid>",
             "locationInfo":{"timeZone":"Asia/Calcutta","timeZoneOffset":5.5}, ...}
}]}
```
5. `{"type":1,"target":"Metrics",...}` telemetry (optional).

Server → client:
- `type:1 target:"update"` messages, streamed. `arguments[0].messages[0].text` holds the **cumulative** answer text so far.
  Some messages carry `messageType` = `NetworkInfo` / `Progress` / `ReferencesListComplete` (skip these).
  Others carry `throttling` (e.g. `maxNumUserMessagesInConversation: 600`) or `references`.
- `type:2 invocationId:"0"` gives the final `item` with: `messages, conversationId, defaultChatName, turnState,
  conversationExpiryTime, throttling, result{value:"Success", ...}`.
- `type:3` means the invocation is complete, so close the socket.

Other REST calls seen (not needed for basic chat): `POST copilot.cloud.microsoft/chat/conversation/...`,
`POST substrate.office.com/search/api/v1/suggestions`, telemetry (`/events`, `logclient`), config (`ecs.office.com`).

## 4. Blockers / risks
- **Cloudflare Turnstile proof on new conversations.** This is a bot-detection check. We will **not** generate,
  solve, or forge it. If the server rejects turns without it, the script route stops there.
- Client `c0ab8ce9-…` is a first-party SPA registration bound to the Copilot origin. Requesting tokens for it
  from Python (device-code flow) may be refused. A token copied from the browser expires in about 1 hour.
- This is an undocumented internal API. It can change without notice, and automating it may break Microsoft's terms.
- The supported alternative, the Graph Copilot Chat API (`/beta/copilot/conversations`), needs a **work account with an
  M365 Copilot license**. It is not available for a personal MSA account.

## 5. Plan
1. **Auth:** read the token from the `COPILOT_TOKEN` env var (pasted from browser DevTools). Then try `msal`
   device-code flow with the client ID and scope above. If Microsoft refuses it, stay with the pasted token.
2. **Conversation:** start the conversation in the browser (it sends the Turnstile proof itself), then copy its
   `ConversationId` from the page URL (`/chat/conversation/<id>`) into the script.
3. **Feasibility check:** send one turn from Python on that conversation without a challenge proof, just like the
   browser does on follow-up turns. Accepted → continue. Rejected or challenge demanded → stop; the script route is not viable.
4. **Client:** about 80 lines using `websockets` + stdlib: build the URL, handshake, send the invocation (copy the
   captured `optionsSets` / `allowedMessageTypes` once), print streamed text deltas, stop on `type:3`.
5. **REPL:** loop on `input()`, reusing the same `ConversationId`.
6. **Check:** an assert test that feeds recorded frames through the frame parser.

## 6. Status (verified 2026-11-23)
- Follow-up turns from Python are accepted **without** a Turnstile proof; the conversation must be started in the browser.
- VS Code Copilot Chat (Copilot CLI agent host) → `copilot365 serve` → ChatHub works end to end.

### VS Code integration notes
- The Copilot CLI agent host only uses models with `toolCalling: true`, and refuses models whose context is smaller than
  its system prompt + tool definitions (`maxInputTokens` 32000 was too small → "No response was returned").
- `apiKey` in chatLanguageModels.json is treated as a secret reference; a literal value resolves to nothing,
  which is harmless here (the provider falls back to an empty key, and the shim ignores it).
- Attached files: VS Code sends only their paths (`<tagged_files>`); the shim reads them and inlines the text
  (40k chars per file, binary files skipped). The open editor is attached automatically.
- System prompt: Copilot 365 has no system role, so on a chat's **first turn** the shim prepends VS Code's full
  system prompt (~31k chars: working dir, git status, OS, coding rules, tool docs) as `<system_instructions>` in the
  user message. Copilot accepts that size and keeps it in its conversation, so later turns send only the new message.
- Tools are still not forwarded: the model knows the workspace but cannot list, read or edit files itself; it only
  sees files you attach (plus the open editor). It does not fake tool calls; it answers from what it can see.

