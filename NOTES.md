# Notes

## 1. Live state confirmed before building

- Local `zeroclaw` was not on `PATH`; `ps -ef` showed no ZeroClaw process.
  The pre-pulled Docker image was
  `ghcr.io/zeroclaw-labs/zeroclaw:v0.9.0-debian` (290 MB, image ID
  `6f8b96c081fc`). No newer image was pulled.
- `zeroclaw --version` inside that image reports `zeroclaw 0.9.0 (6c78ba5)`.
- Because no instance was running, ZeroClaw was started from that image with
  an isolated config directory in this project:
  `zeroclaw-home/.zeroclaw/config.toml`.
- Gateway listener: `127.0.0.1:42617`.
- Configured agent alias: `default` (`zeroclaw agents list` -> `default`).
- A2A card:
  `GET http://127.0.0.1:42617/a2a/default/.well-known/agent-card.json`
  returned HTTP 200 with `name: "default"`, `version: "0.9.0"`,
  `protocolVersion: "1.0"`, interface URL
  `http://127.0.0.1:42617/a2a/default`.
- There is no native OpenAI endpoint on ZeroClaw 0.9.0:
  `GET /v1/models` returned the dashboard HTML, and
  `POST /v1/chat/completions` returned HTTP 405.
- Open WebUI was not running at the start: `docker ps` had only
  `postgres:17`, and nothing was listening on 3000 or 8080. It was then started
  from `ghcr.io/open-webui/open-webui:main` (v0.14.0, commit `f8e9e6cef585`)
  on `127.0.0.1:8080` for the live test.

## 2. LiteLLM route (timeboxed, blocked)

The LiteLLM route was stopped early after confirming hard blockers:

1. ZeroClaw 0.9.0 A2A accepts only JSON-RPC method `SendMessage` with header
   `A2A-Version: 1.0` (verified against the running gateway and the `v0.9.0`
   tag's `crates/zeroclaw-gateway/src/a2a.rs`). `message/send` returns
   `-32601 Method not found`.
2. ZeroClaw 0.9.0 A2A rejects any `contextId` continuation with code `-32004`:
   `"contextId continuation is not supported by this server: it has no durable
   A2A task store and starts a fresh session per request."` Each A2A turn builds
   `a2a_<alias>_<uuid>`, so multi-turn context cannot survive over A2A.
3. LiteLLM's A2A `/chat/completions` bridge uses the legacy `message/send`
   wire method (current LiteLLM issue #32609), and the ZeroClaw card declares
   `capabilities.streaming: false`.

Even if LiteLLM were configured to register the card, every turn would start a
new ZeroClaw session. Per the task instructions, the LiteLLM route was dropped
and the FastAPI bridge was built instead. No LiteLLM config was left behind.

## 3. Bridge transport and fallback

`zeroclaw-bridge/app.py`:

- `ZEROCLAW_TRANSPORT=auto` (default) tries A2A first. For A2A it sends
  JSON-RPC `SendMessage` with `contextId` set to the bridge's stable session
  key. ZeroClaw 0.9.0 rejects that request with `-32004` before running the
  agent; the bridge records A2A as unusable for multi-turn sessions and falls
  back to the gateway's `/webhook` endpoint for that request and all later
  requests in the process.
- `/webhook` call: `POST /webhook?agent=<alias>` with
  `X-Session-Id: <session_key>` and body `{"message": "<latest user text>"}`.
  ZeroClaw returns `{"model": "...", "response": "..."}`.
- Streaming `/webhook` call: body adds `"stream": true` with
  `Accept: text/event-stream`. ZeroClaw sends `event: token` frames with
  cumulative `{"text": "..."}` payloads and a final `event: done`; the bridge
  converts cumulative text into OpenAI `delta.content` chunks and ends with
  `finish_reason: "stop"` plus `data: [DONE]`.
- A2A has no streaming method on this build (`capabilities.streaming: false`);
  if A2A is selected and the client asks for streaming, the completed task text
  is emitted as SSE delta chunks.
- A future ZeroClaw A2A build that honours `contextId` and returns the same
  context id would keep using A2A automatically. `ZEROCLAW_TRANSPORT=webhook`
  or `a2a` forces one transport.

## 4. Session mapping

- Explicit headers `X-Session-Id`, `X-Conversation-Id`, or `X-Chat-Id` are used
  directly when they match `[A-Za-z0-9._-]{1,128}` (ZeroClaw's gateway
  validation rule for `X-Session-Id`).
- Otherwise the key is
  `oc_<sha256(json([alias, model, user, system_text, first_user_text]))[:32]>`.
  OpenAI clients such as Open WebUI resend the growing history; the model,
  optional `user` field, system prompt, and first user message stay constant,
  so every follow-up turn maps to the same ZeroClaw session.
- Only the latest user message is forwarded to ZeroClaw. Earlier turns are
  kept by ZeroClaw's own session persistence (`gateway.session_persistence =
  true`, SQLite session backend), not replayed by the bridge.
- Caveat: two different conversations from the same user/model with the exact
  same system prompt and first user message produce the same session key. An
  explicit `X-Session-Id` header avoids that collision.
- System messages are not sent to ZeroClaw as a separate prompt; they are only
  part of the session fingerprint. Multi-modal content parts are reduced to
  their text parts; non-text parts are ignored.

## 5. Timeouts

- Bridge outbound timeout: `ZEROCLAW_TIMEOUT_SECS`, default `300` seconds.
- ZeroClaw gateway default `request_timeout_secs` is 30 seconds for normal
  routes, including `/webhook`. The config used here was backed up and changed
  to `request_timeout_secs = 300` so long agent turns can complete.
- ZeroClaw A2A route uses `long_running_request_timeout_secs` (default 600).
- Bridge maps upstream timeouts to HTTP 504 with an OpenAI-shaped
  `upstream_timeout` error; unreachable gateway maps to HTTP 502; unknown model
  maps to HTTP 404 `model_not_found`; malformed JSON or empty messages map to
  HTTP 400.

## 6. Tool exposure and provider auth

- ZeroClaw agent `default` uses `[tools] optional = ["*"]` (all optional
  built-ins enabled). Publishing the alias means an A2A caller could invoke the
  full toolset; the gateway is loopback-only. The bridge does not pass OpenAI
  `tools`/`functions` definitions and ignores unknown OpenAI fields such as
  `temperature`, `max_tokens`, `stream_options`, and `user`.
- The agent's model provider is `opencode.go` using
  `https://opencode.ai/inference/go/openai/v1`, model
  `deepseek-v4.1-flash`. The provider key is injected at container start from
  the host `OPENCODE_API_KEY` via
  `ZEROCLAW_providers__models__opencode__go__api_key`; `api_key` is not in
  `config.toml`. ZeroClaw generated
  `zeroclaw-home/.zeroclaw/.secret_key` for config secret storage; it is
  gitignored.
- ZeroClaw `require_pairing = false` and no `gateway.webhook_secret` are set
  because the gateway listens only on `127.0.0.1`. If pairing or a webhook
  secret is enabled later, set `ZEROCLAW_GATEWAY_TOKEN` and/or
  `ZEROCLAW_WEBHOOK_SECRET` for the bridge.
- The bridge binds `127.0.0.1` by default. `BRIDGE_API_KEY` is unset by default
  so local clients can send any dummy key; when set, `/v1/*` requires
  `Authorization: Bearer <value>` and missing/wrong keys return an OpenAI-shaped
  401 error. Open WebUI should use any non-empty dummy key when auth is off, or
  the configured `BRIDGE_API_KEY` value when auth is on.
- ZeroClaw may use its internal tools during a turn. In the smoke run, the agent
  hit its 10-iteration tool limit on one reply while still returning the
  correct remembered codeword; this is tool-loop behavior inside ZeroClaw, not
  the bridge. Narrow `[tools].optional` in ZeroClaw config if a lower-tool
  agent is wanted.

## 7. ZeroClaw config changes

Backup created before the edit:
`zeroclaw-home/.zeroclaw/config.toml.bak-pre-bridge`.

Diff:

```diff
--- zeroclaw-home/.zeroclaw/config.toml.bak-pre-bridge
+++ zeroclaw-home/.zeroclaw/config.toml
@@ -33,6 +33,7 @@
 allow_public_bind = false
 require_pairing = false
 session_persistence = true
+request_timeout_secs = 300
 check_updates = false
```

Other settings in `config.toml` (all non-secret): `schema_version = 4`,
provider `opencode.go`, agent `default` with `a2a.published = true`,
`a2a.server.enabled = true`, `public_base_url = "http://127.0.0.1:42617"`,
`gateway.host = "127.0.0.1"`, `gateway.port = 42617`,
`gateway.require_pairing = false`, `gateway.session_persistence = true`.
No ZeroClaw binary was upgraded or modified; the pre-existing `v0.9.0-debian`
image is used unchanged.

## 8. Verification evidence

- Direct session persistence test against ZeroClaw:
  same `X-Session-Id` sent twice; turn 1 stored `BLUE-OTTER-42`, turn 2
  answered `BLUE-OTTER-42`.
- A2A continuation test:
  `SendMessage` with `contextId: "stable-key-1"` returned JSON-RPC error
  `-32004` with `"contextId continuation is not supported..."`.
- Bridge health after first request: `a2a_usable` moved from `null` to
  `false`, and the bridge log recorded the A2A fallback to `/webhook`.
- `zeroclaw-bridge/smoke_test.py` output:

```text
models: ['default']
turn 1 (non-streaming)...
turn 1 reply: 'READY'
turn 2 (streaming SSE, referring back to turn 1)...
turn 2 streamed reply: 'OTTER-353DCC5D\n\n*Turn stopped: reached maximum tool iterations (10).*'
memory check: PASS (agent remembered OTTER-353DCC5D)
error-shape check: PASS (unknown model returned 404 via SDK: Error code: 404 - The model '__definitely_missing_model__' does not exist. Available models: default)
SMOKE TEST PASSED
```

- Offline bridge tests: `uv run --frozen pytest` -> 9 passed with a mock
  ZeroClaw transport covering model listing, A2A fallback, stable sessions,
  streaming conversion, explicit session headers, content parts, optional
  bridge auth, and OpenAI error shapes.
- Container verification: multi-stage Alpine image
  `zeroclaw-bridge:local` built with uv; `docker images` reports `66.9MB`.
  Running that image with `BRIDGE_HOST=127.0.0.1 BRIDGE_PORT=8001` and the live
  ZeroClaw gateway passed the smoke test (`OTTER-7A7197BA` remembered across
  non-streaming then streaming turns).

- Error-shape probes against the bridge: malformed JSON -> HTTP 400
  `{"error":{"message":"Request body must be valid JSON",...}}`; empty
  `messages` -> HTTP 400 `{"error":{...,"param":"messages",...}}`.
- Open WebUI live connection check (v0.14.0, container `open-webui`, bridge
  configured through `OPENAI_API_BASE_URL=http://127.0.0.1:8000/v1`,
  `OPENAI_API_KEY=sk-local-dummy`):
  - `GET http://127.0.0.1:8080/api/models` with the local admin token returned
    one model: `id: "default"`, `object: "model"`, `owned_by: "openai"` with
    nested upstream `owned_by: "zeroclaw"`.
  - First chat request via `POST http://127.0.0.1:8080/api/chat/completions`
    (`model: "default"`, non-streaming) returned `READY`; bridge log recorded
    `POST /v1/chat/completions` -> `POST http://127.0.0.1:42617/webhook?agent=default`.
  - Second turn through Open WebUI, with the prior turn in `messages`, returned
    `OWUI-1797424763` (the exact codeword from turn 1): memory check PASS.
  - Streaming chat request through Open WebUI (`stream: true`) returned
    OpenAI SSE chunks ending with `data: [DONE]`.

## 9. Still open / limitations

- Open WebUI UI click-through was not performed with a browser; the live test
  used Open WebUI's own authenticated HTTP API on the running container.
- Open WebUI's default local sentence-transformers download was skipped with
  `EMBEDDING_ENGINE=openai` and `OFFLINE_MODE=True`; RAG/embedding features
  were not exercised.
- A2A on ZeroClaw 0.9.0 cannot continue sessions; auto mode always falls back
  to `/webhook` after the first probe.
- The bridge does not forward OpenAI tool/function definitions and returns zero
  token usage counts.
- Image and file attachments remain a TODO; see `TODO.md` for the tracked work
  items. Content is reduced to text parts, and ZeroClaw 0.9 `/webhook` accepts
  only a text message.
- Only one ZeroClaw alias (`default`) exists in this running instance; the
  two-alias listing and routing behavior is covered by mock tests but not
  exercised against a second real ZeroClaw agent.

## 10. Publication cleanup

- Added root `LICENSE` (MIT), `.env.example`, `docker-compose.example.yml`,
  `CONTRIBUTING.md`, `.github/workflows/ci.yml`, and
  `examples/zeroclaw/config.toml`.
- Added `zeroclaw-bridge/pyproject.toml` and `uv.lock`; removed the separate
  `requirements.txt`. Runtime image installs with
  `uv sync --frozen --no-dev`.
- Added `zeroclaw-bridge/Dockerfile` multi-stage Alpine build and
  `.dockerignore`.
- Added `zeroclaw-bridge/tests/test_bridge.py` using a mock transport and no
  real credentials.
- Updated `.gitignore` to ignore the whole local `zeroclaw-home/` runtime tree,
  `.env`, local `docker-compose.yml`, and Python caches.
- Prior art check: `IdoloJuvenil/zeroclaw-openai-adapter` (MIT) is the closest
  existing adapter; ZeroClaw PR #8486 (open draft) is the upstream native
  endpoint attempt.
