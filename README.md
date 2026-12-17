# zeroclaw-bridge

[![CI](https://github.com/surfer190/zeroclaw-openwebui-bridge/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/surfer190/zeroclaw-openwebui-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A small FastAPI bridge that lets **Open WebUI** (or any OpenAI-compatible
client) talk to a local **ZeroClaw** agent through:

- `GET /v1/models`
- `POST /v1/chat/completions` — JSON and streaming SSE
- `GET /health`

ZeroClaw 0.9.0 does not expose a native OpenAI chat completions endpoint, and
its A2A endpoint starts a fresh session for every request. This bridge adds the
OpenAI-compatible surface Open WebUI needs and keeps multi-turn sessions
stable by sending ZeroClaw's `/webhook` endpoint a deterministic
`X-Session-Id`.

## Typical deployment

Most users run all three services on one VM or Docker host: Open WebUI, this
bridge, and ZeroClaw. The browser talks to Open WebUI on loopback; Open WebUI
calls the bridge's OpenAI API; the bridge calls ZeroClaw; and only ZeroClaw
makes outbound HTTPS calls to the model provider.

![Typical setup: Open WebUI, zeroclaw-bridge and ZeroClaw on one VM, all loopback-bound](docs/architecture.svg)

## Simple use case: Open WebUI for a running ZeroClaw agent

If ZeroClaw is already running locally at `http://127.0.0.1:42617` with an
agent alias (the default alias is `default`) and you just want an Open WebUI
chat window for it:

```bash
# 0. Clone the repo
git clone https://github.com/surfer190/zeroclaw-openwebui-bridge.git
cd zeroclaw-openwebui-bridge

# 1. From the repository root, start the bridge (listens on 127.0.0.1:8000)
cd zeroclaw-bridge
uv sync --frozen
uv run --frozen python app.py

# 2. In a second terminal, start Open WebUI (listens on 127.0.0.1:8080)
docker run -d --name open-webui --network host \
  -e HOST=127.0.0.1 -e PORT=8080 \
  -e ENABLE_OLLAMA_API=false \
  -e EMBEDDING_ENGINE=openai \
  -e OFFLINE_MODE=True \
  -v open-webui:/app/backend/data \
  ghcr.io/open-webui/open-webui:main

# 3. Open http://127.0.0.1:8080, create the first admin account, then go to
#    Admin Settings -> Connections -> OpenAI API and add:
#      Base URL:  http://127.0.0.1:8000/v1
#      API Key:   sk-local-dummy   (any non-empty value unless BRIDGE_API_KEY is set)
#      Model:     default
```

Select `default` in the model picker and chat. If you already run Open WebUI,
only add the OpenAI connection above. The bridge discovers `default` through
`/v1/models`, keeps multi-turn context through ZeroClaw's session store, and
streams replies over SSE.

`EMBEDDING_ENGINE=openai` and `OFFLINE_MODE=True` skip Open WebUI's local
embedding-model download for basic chat; remove them if you want Open WebUI RAG
features and have the embedding model available.

The full setup below includes starting ZeroClaw itself, Docker bridge options,
and configuration details.

## Features

- Lists one model per configured ZeroClaw agent alias.
- Non-streaming JSON and streaming SSE chat completions.
- Tries ZeroClaw A2A first (`SendMessage` with the session key as `contextId`)
  and falls back to `/webhook` when A2A cannot preserve session context.
- Stable session keys derived from the conversation, or explicit
  `X-Session-Id` / `X-Conversation-Id` / `X-Chat-Id` headers.
- Accepts and ignores harmless OpenAI fields such as `temperature`,
  `max_tokens`, `stream_options`, and `user`.
- OpenAI-shaped errors for bad requests, unknown models, upstream failures,
  timeouts, and optional bridge auth failures.
- Optional `BRIDGE_API_KEY` bearer auth and environment-based secrets; no
  provider keys in config files.

## How it works

```text
Open WebUI / OpenAI SDK
  -> POST /v1/chat/completions
  -> zeroclaw-bridge
     -> A2A /a2a/<alias> (probe; falls back when context continuation is unsupported)
     -> ZeroClaw gateway POST /webhook?agent=<alias> with X-Session-Id
  -> ZeroClaw agent + tools
  -> configured model provider
```

On ZeroClaw 0.9.0 the A2A endpoint returns JSON-RPC `-32004` for `contextId`
continuation, so the bridge caches A2A as unusable for multi-turn sessions and
uses `/webhook` for the request and later turns.

## Full setup from scratch

### 1. Start ZeroClaw locally

Requirements: Docker and a ZeroClaw 0.9.x image. The example config uses the
OpenCode Go provider; change `examples/zeroclaw/config.toml` if you use another
ZeroClaw provider.

```bash
mkdir -p zeroclaw-home/.zeroclaw
cp examples/zeroclaw/config.toml zeroclaw-home/.zeroclaw/config.toml

docker rm -f zeroclaw-local 2>/dev/null || true
docker run -d --name zeroclaw-local --network host \
  --user "$(id -u):$(id -g)" \
  -v "$PWD/zeroclaw-home:/zeroclaw-data" \
  -e HOME=/zeroclaw-data \
  -e ZEROCLAW_DATA_DIR=/zeroclaw-data/data \
  -e ZEROCLAW_providers__models__opencode__go__api_key="$OPENCODE_API_KEY" \
  ghcr.io/zeroclaw-labs/zeroclaw:v0.9.0-debian \
  --config-dir /zeroclaw-data/.zeroclaw daemon
```

Check it:

```bash
curl -sS http://127.0.0.1:42617/health
curl -sS http://127.0.0.1:42617/a2a/default/.well-known/agent-card.json
```

`zeroclaw-home/` holds runtime state and is ignored by git. The provider key is
passed in through the environment and is not written to `config.toml`.

### 2. Run the bridge with uv

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
cd zeroclaw-bridge
uv sync --frozen
uv run --frozen python app.py
```

The bridge listens on `127.0.0.1:8000` by default. To use an environment file:

```bash
cp ../.env.example ../.env
# edit ../.env
set -a
. ../.env
set +a
uv run --frozen python app.py
```

### 3. Or run the bridge as a container

The image is a multi-stage Alpine build (about 67 MB) using `uv` to install the
locked runtime environment into a final image without build tools.

Release tags (`v*`) publish a multi-architecture image
(`linux/amd64`, `linux/arm64`) to GHCR after the test suite passes:

```bash
cp .env.example .env
# edit .env as needed

docker run -d --name zeroclaw-bridge --network host \
  --env-file .env \
  -e BRIDGE_HOST=127.0.0.1 \
  ghcr.io/surfer190/zeroclaw-openwebui-bridge:v1.0.0
```

Use `:latest` to track the newest release. To build locally instead:

```bash
docker build -t zeroclaw-bridge:local ./zeroclaw-bridge

docker run -d --name zeroclaw-bridge --network host \
  --env-file .env \
  -e BRIDGE_HOST=127.0.0.1 \
  zeroclaw-bridge:local
```

Host networking lets the bridge reach a host-loopback ZeroClaw gateway at
`127.0.0.1:42617` while the bridge itself still binds loopback through
`BRIDGE_HOST=127.0.0.1`.

If host networking is unavailable, set `BRIDGE_HOST=0.0.0.0`, publish the port
only on host loopback with `-p 127.0.0.1:8000:8000`, point
`ZEROCLAW_GATEWAY_URL` at a ZeroClaw gateway reachable from the container, and
set `BRIDGE_API_KEY`.

Docker Compose example:

```bash
cp .env.example .env
cp docker-compose.example.yml docker-compose.yml
docker compose up -d --build
```

## Releasing

Publishing is driven by git tags. From the repository root:

```bash
make versions                   # show the latest release tag
make release VERSION=v1.0.0     # run tests, create an annotated tag, push it
```

`make release` refuses to tag a dirty working tree or an existing tag, runs
the bridge tests locally, then pushes the tag. The `Release` GitHub Actions
workflow runs the tests again and, only if they pass, builds and pushes
`ghcr.io/surfer190/zeroclaw-openwebui-bridge` for `linux/amd64` and
`linux/arm64` with the version tag and `latest`.

## Connect Open WebUI

Point an OpenAI connection at the bridge:

- **Base URL**: `http://127.0.0.1:8000/v1`
- **API Key**: any non-empty dummy value, unless you set `BRIDGE_API_KEY` — then
  use that value.
- **Model**: `default` appears automatically through `/v1/models` after a
  refresh. Add model IDs manually only if your client does not call `/v1/models`.
- **Streaming**: enabled.

The bridge binds loopback by default. If Open WebUI runs in Docker, run both
with host networking or put them on a private network and publish only on
`127.0.0.1`.

A local Open WebUI test setup (auth disabled for loopback use only):

```bash
docker run -d --name open-webui --network host \
  -e HOST=127.0.0.1 -e PORT=8080 \
  -e WEBUI_AUTH=false \
  -e ENABLE_OPENAI_API=true \
  -e OPENAI_API_BASE_URL=http://127.0.0.1:8000/v1 \
  -e OPENAI_API_KEY=sk-local-dummy \
  -e ENABLE_OLLAMA_API=false \
  -e EMBEDDING_ENGINE=openai \
  -e OFFLINE_MODE=True \
  -v open-webui:/app/backend/data \
  ghcr.io/open-webui/open-webui:main
```

Open `http://127.0.0.1:8080`. If prompted, sign in as `admin@localhost` /
`admin`. Do not disable auth on a machine reachable by other users.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `ZEROCLAW_GATEWAY_URL` | `http://127.0.0.1:42617` | ZeroClaw gateway origin |
| `ZEROCLAW_AGENT_ALIASES` | `default` | Comma-separated ZeroClaw agent aliases exposed by `/v1/models` |
| `ZEROCLAW_GATEWAY_TOKEN` | unset | Bearer token sent to ZeroClaw A2A and `/webhook` when pairing is enabled |
| `ZEROCLAW_WEBHOOK_SECRET` | unset | Sent as `X-Webhook-Secret` when `gateway.webhook_secret` is configured |
| `ZEROCLAW_TRANSPORT` | `auto` | `auto` tries A2A then `/webhook`; also `a2a` or `webhook` |
| `ZEROCLAW_TIMEOUT_SECS` | `300` | Upstream timeout in seconds |
| `BRIDGE_API_KEY` | unset | If set, `/v1/*` requires `Authorization: Bearer <value>` |
| `BRIDGE_HOST` | `127.0.0.1` | Listen host when launched with `python app.py` |
| `BRIDGE_PORT` | `8000` | Listen port when launched with `python app.py` |
| `BRIDGE_LOG_LEVEL` | `INFO` | Log level |

## Session mapping

- An explicit `X-Session-Id`, `X-Conversation-Id`, or `X-Chat-Id` header is used
  when it matches `[A-Za-z0-9._-]{1,128}`.
- Otherwise the key is derived from the agent alias, model, optional `user`
  field, system prompt, and first user message. It stays stable while the
  client resends a growing transcript.
- Only the latest user message is forwarded to ZeroClaw; the earlier turns live
  in ZeroClaw's persistent session store.
- Two conversations from the same `user` with the same system prompt and first
  user message share a session key. Send an explicit session header if that
  matters.

## Testing

Unit and integration tests use a mock ZeroClaw transport and need no API keys:

```bash
cd zeroclaw-bridge
uv sync --frozen
uv run --frozen pytest
```

Live smoke test against a running ZeroClaw gateway and bridge:

```bash
cd zeroclaw-bridge
uv run --frozen python smoke_test.py
```

The smoke test lists models, sends a non-streaming turn with a random codeword,
sends a streaming follow-up asking for the codeword back, and checks the 404
error shape for an unknown model.

## Security

- Default bindings are loopback only: ZeroClaw on `127.0.0.1:42617` and the
  bridge on `127.0.0.1:8000`. Keep them there unless you add authentication and
  TLS in front.
- `BRIDGE_API_KEY` is unset by default so local tools can use a dummy key. Set
  it whenever anything other than a trusted local process can reach the bridge.
- The bridge forwards no OpenAI `tools` definitions, and it accepts and ignores
  extra OpenAI fields. ZeroClaw still runs the agent with its own configured
  tools; the example config enables all optional tools, so local access to the
  bridge means access to those tools.
- Provider credentials stay in environment variables. Never commit `.env`,
  `zeroclaw-home/`, or ZeroClaw's generated `.secret_key`.
- ZeroClaw pairing is disabled in the example config only because the gateway
  is bound to loopback. Re-enable pairing and set `ZEROCLAW_GATEWAY_TOKEN` for
  any non-loopback deployment.

## Current limitations and TODO

- **Images and file attachments are not forwarded.** The bridge sends text
  from OpenAI message content parts; `image_url` and other non-text parts are
  ignored. ZeroClaw 0.9's `/webhook` accepts text only. Supporting uploads
  needs a bridge change plus a ZeroClaw multimodal or workspace path.
- No `/v1/embeddings`, `/v1/audio/*`, `/v1/images/generations`, or `/v1/files`
  endpoints.
- Uses zeroed token usage counts in responses.
- System prompts are part of the session fingerprint but are not forwarded as a
  separate message.
- A2A on ZeroClaw 0.9.0 cannot continue sessions; auto mode always falls back
  to `/webhook` after the first probe.
- The test Open WebUI setup uses `EMBEDDING_ENGINE=openai` and
  `OFFLINE_MODE=True` to skip the local embedding model download; RAG and
  attachment indexing are not configured.

See [TODO.md](TODO.md) for the pending work list, including attachments and
multimodal input.

## Related work

- [`IdoloJuvenil/zeroclaw-openai-adapter`](https://github.com/IdoloJuvenil/zeroclaw-openai-adapter)
  — an earlier MIT FastAPI adapter for ZeroClaw's `/webhook`, focused on voice
  clients. This project adds `/v1/models`, stable session headers, streamed
  ZeroClaw events, A2A probing, aliases, and bridge auth.
- [ZeroClaw PR #8486](https://github.com/zeroclaw-labs/zeroclaw/pull/8486) —
  upstream draft adding a native `POST /v1/chat/completions` endpoint. If it
  lands, a bridge may still be useful for permissive OpenAI client compatibility
  and Open WebUI session mapping.
- [`LiteLLM` A2A agents](https://docs.litellm.ai/docs/a2a) — an alternative
  proxy, but blocked against ZeroClaw 0.9.0 by the A2A method and session
  continuation differences described above.

## License

MIT — see [LICENSE](LICENSE).
