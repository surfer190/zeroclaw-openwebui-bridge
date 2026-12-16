"""OpenAI-compatible bridge from Open WebUI to a local ZeroClaw gateway.

Endpoints:
    GET  /v1/models
    POST /v1/chat/completions   (JSON or SSE)
    GET  /health

Transport selection:
    ZEROCLAW_TRANSPORT=auto      try A2A first, fall back to /webhook when A2A
                                 cannot preserve the conversation session
    ZEROCLAW_TRANSPORT=webhook   always use the gateway's /webhook endpoint
    ZEROCLAW_TRANSPORT=a2a       always use A2A (single-turn only on ZeroClaw 0.9)

Only loopback binding is supported; see README.md.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any, AsyncIterator

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

logger = logging.getLogger("zeroclaw_bridge")
logging.basicConfig(
    level=os.getenv("BRIDGE_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)

A2A_VERSION = "1.0"
SESSION_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


@dataclass(frozen=True)
class Settings:
    gateway_url: str
    aliases: list[str]
    token: str | None
    api_key: str | None
    webhook_secret: str | None
    transport: str
    timeout_secs: float


def load_settings() -> Settings:
    gateway_url = os.getenv("ZEROCLAW_GATEWAY_URL", "http://127.0.0.1:42617").rstrip("/")
    raw_aliases = (
        os.getenv("ZEROCLAW_AGENT_ALIASES")
        or os.getenv("ZEROCLAW_AGENT_ALIAS")
        or "default"
    )
    aliases = [alias.strip() for alias in raw_aliases.split(",") if alias.strip()]
    if not aliases:
        aliases = ["default"]

    transport = os.getenv("ZEROCLAW_TRANSPORT", "auto").strip().lower()
    if transport not in {"auto", "a2a", "webhook"}:
        raise ValueError(
            "ZEROCLAW_TRANSPORT must be one of: auto, a2a, webhook "
            f"(got {transport!r})"
        )

    timeout_raw = os.getenv("ZEROCLAW_TIMEOUT_SECS", "300")
    try:
        timeout_secs = float(timeout_raw)
    except ValueError as exc:
        raise ValueError(f"ZEROCLAW_TIMEOUT_SECS must be a number (got {timeout_raw!r})") from exc

    return Settings(
        gateway_url=gateway_url,
        aliases=aliases,
        token=os.getenv("ZEROCLAW_GATEWAY_TOKEN") or None,
        api_key=os.getenv("BRIDGE_API_KEY") or None,
        webhook_secret=os.getenv("ZEROCLAW_WEBHOOK_SECRET") or None,
        transport=transport,
        timeout_secs=timeout_secs,
    )


class BridgeError(Exception):
    """An error that should be returned as an OpenAI-shaped error body."""

    def __init__(
        self,
        status_code: int,
        message: str,
        error_type: str = "upstream_error",
        code: str | None = None,
        param: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.error_type = error_type
        self.code = code
        self.param = param


class A2AUnusable(Exception):
    """A2A is reachable but cannot provide a stable multi-turn session."""


def openai_error(
    status_code: int,
    message: str,
    error_type: str = "invalid_request_error",
    code: str | None = None,
    param: str | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "message": message,
                "type": error_type,
                "param": param,
                "code": code,
            }
        },
    )


def extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


def last_user_text(messages: list[Any]) -> str:
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            return extract_text(message.get("content"))
    return ""


def derive_session_key(
    headers: Any,
    alias: str,
    model: str,
    body: dict[str, Any],
    messages: list[Any],
) -> str:
    """Return a stable ZeroClaw session key for an OpenAI conversation.

    Explicit X-Session-Id / X-Conversation-Id / X-Chat-Id headers win when
    valid. Otherwise the key is derived from the model, optional user field,
    system prompt, and the first user message; those stay constant as the
    transcript grows turn by turn.
    """
    for header_name in ("x-session-id", "x-conversation-id", "x-chat-id"):
        raw = headers.get(header_name) if headers is not None else None
        if isinstance(raw, str):
            value = raw.strip()
            if value and SESSION_KEY_RE.fullmatch(value):
                return value

    user_value = body.get("user") if isinstance(body.get("user"), str) else ""
    first_user = next(
        (
            extract_text(message.get("content"))
            for message in messages
            if isinstance(message, dict) and message.get("role") == "user"
        ),
        "",
    )
    system_text = "\n".join(
        extract_text(message.get("content"))
        for message in messages
        if isinstance(message, dict) and message.get("role") == "system"
    )
    seed = json.dumps(
        [alias, model, user_value, system_text, first_user],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]
    return f"oc_{digest}"


def completion_response(model: str, text: str) -> dict[str, Any]:
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def sse_frame(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n"


def sse_chunk(
    completion_id: str,
    created: int,
    model: str,
    delta: dict[str, Any],
    finish_reason: str | None = None,
) -> str:
    return sse_frame(
        {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "delta": delta,
                    "finish_reason": finish_reason,
                }
            ],
        }
    )


class ZeroClawBackend:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        # None = not probed yet, True = usable, False = A2A session context unavailable.
        self._a2a_usable: bool | None = (
            True if settings.transport == "a2a" else False if settings.transport == "webhook" else None
        )
        self._a2a_fallback_logged = False

    def _new_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=self.settings.timeout_secs)

    def _headers(self, extra: dict[str, str]) -> dict[str, str]:
        headers = dict(extra)
        if self.settings.token:
            headers["Authorization"] = f"Bearer {self.settings.token}"
        return headers

    def _mark_a2a_unusable(self, reason: str) -> None:
        self._a2a_usable = False
        if not self._a2a_fallback_logged:
            logger.info("A2A unusable for multi-turn sessions (%s); using /webhook", reason)
            self._a2a_fallback_logged = True

    async def _post_json(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        try:
            async with self._new_client() as client:
                return await client.post(url, headers=headers, json=payload, params=params)
        except httpx.TimeoutException as exc:
            raise BridgeError(
                504,
                f"ZeroClaw request timed out after {self.settings.timeout_secs:g}s",
                error_type="upstream_timeout",
                code="upstream_timeout",
            ) from exc
        except httpx.HTTPError as exc:
            raise BridgeError(
                502,
                f"Could not reach ZeroClaw gateway: {exc.__class__.__name__}",
                error_type="upstream_unavailable",
                code="upstream_unavailable",
            ) from exc

    async def a2a_chat(self, alias: str, prompt: str, session_key: str) -> str:
        url = f"{self.settings.gateway_url}/a2a/{alias}"
        headers = self._headers(
            {
                "Content-Type": "application/json",
                "A2A-Version": A2A_VERSION,
            }
        )
        payload = {
            "jsonrpc": "2.0",
            "id": uuid.uuid4().hex,
            "method": "SendMessage",
            "params": {
                "message": {
                    "messageId": uuid.uuid4().hex,
                    "role": "ROLE_USER",
                    "contextId": session_key,
                    "parts": [{"text": prompt}],
                }
            },
        }
        response = await self._post_json(url, headers, payload)

        if response.status_code in (401, 403):
            raise BridgeError(
                502,
                "ZeroClaw gateway rejected the bridge credentials",
                error_type="upstream_auth_error",
                code="upstream_auth_error",
            )
        if response.status_code == 404:
            raise A2AUnusable(f"A2A alias '{alias}' is not published (HTTP 404)")
        if response.status_code != 200:
            raise BridgeError(
                502,
                f"ZeroClaw A2A returned HTTP {response.status_code}",
                error_type="upstream_error",
                code="upstream_error",
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise BridgeError(
                502,
                "ZeroClaw A2A returned non-JSON response",
                error_type="upstream_error",
                code="upstream_error",
            ) from exc
        if not isinstance(data, dict):
            raise A2AUnusable("Unexpected A2A response shape")

        if data.get("error"):
            err = data["error"] if isinstance(data["error"], dict) else {}
            code = err.get("code")
            message = str(err.get("message") or "A2A error")
            if code in (-32004, -32601, -32602, -32009) or "contextId" in message or "not supported" in message:
                raise A2AUnusable(message)
            raise BridgeError(
                502,
                f"ZeroClaw A2A error: {message}",
                error_type="upstream_error",
                code="a2a_error",
            )

        result = data.get("result")
        task = result.get("task") if isinstance(result, dict) else None
        if not isinstance(task, dict):
            raise A2AUnusable("A2A response did not contain a task")

        context_id = task.get("contextId")
        if context_id != session_key:
            raise A2AUnusable(
                "A2A returned a fresh contextId instead of preserving the session key"
            )

        texts: list[str] = []
        for artifact in task.get("artifacts") or []:
            if not isinstance(artifact, dict):
                continue
            for part in artifact.get("parts") or []:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    texts.append(part["text"])
        if not texts:
            raise A2AUnusable("A2A task returned no text artifact")
        return "\n".join(texts)

    def _webhook_http_error(self, status_code: int, body_text: str) -> BridgeError:
        detail = body_text.strip().replace("\n", " ")[:300]
        if status_code in (401, 403):
            return BridgeError(
                502,
                "ZeroClaw gateway rejected the bridge credentials or webhook secret",
                error_type="upstream_auth_error",
                code="upstream_auth_error",
            )
        if status_code == 400:
            return BridgeError(
                400,
                f"ZeroClaw rejected the request: {detail}",
                error_type="invalid_request_error",
                code="upstream_bad_request",
            )
        if status_code == 429:
            return BridgeError(
                429,
                "ZeroClaw gateway rate limit exceeded",
                error_type="rate_limit_error",
                code="rate_limit_exceeded",
            )
        if status_code == 503:
            return BridgeError(
                503,
                "ZeroClaw agent has no model configured or is unavailable",
                error_type="upstream_unavailable",
                code="upstream_unavailable",
            )
        if status_code in (408, 504):
            return BridgeError(
                504,
                "ZeroClaw gateway timed out handling the turn",
                error_type="upstream_timeout",
                code="upstream_timeout",
            )
        return BridgeError(
            502,
            f"ZeroClaw /webhook returned HTTP {status_code}: {detail}",
            error_type="upstream_error",
            code="upstream_error",
        )

    async def webhook_chat(self, alias: str, prompt: str, session_key: str) -> str:
        headers = self._headers(
            {
                "Content-Type": "application/json",
                "X-Session-Id": session_key,
            }
        )
        if self.settings.webhook_secret:
            headers["X-Webhook-Secret"] = self.settings.webhook_secret

        response = await self._post_json(
            f"{self.settings.gateway_url}/webhook",
            headers,
            {"message": prompt},
            params={"agent": alias},
        )
        if response.status_code != 200:
            raise self._webhook_http_error(response.status_code, response.text)
        try:
            data = response.json()
        except ValueError as exc:
            raise BridgeError(
                502,
                "ZeroClaw /webhook returned non-JSON response",
                error_type="upstream_error",
                code="upstream_error",
            ) from exc
        if not isinstance(data, dict) or not isinstance(data.get("response"), str):
            raise BridgeError(
                502,
                "ZeroClaw /webhook response did not contain a text response",
                error_type="upstream_error",
                code="upstream_error",
            )
        return data["response"]

    async def open_webhook_stream(
        self, alias: str, prompt: str, session_key: str
    ) -> tuple[httpx.AsyncClient, httpx.Response]:
        headers = self._headers(
            {
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "X-Session-Id": session_key,
            }
        )
        if self.settings.webhook_secret:
            headers["X-Webhook-Secret"] = self.settings.webhook_secret

        client = self._new_client()
        request = client.build_request(
            "POST",
            f"{self.settings.gateway_url}/webhook",
            headers=headers,
            json={"message": prompt, "stream": True},
            params={"agent": alias},
        )
        try:
            response = await client.send(request, stream=True)
        except httpx.TimeoutException as exc:
            await client.aclose()
            raise BridgeError(
                504,
                f"ZeroClaw request timed out after {self.settings.timeout_secs:g}s",
                error_type="upstream_timeout",
                code="upstream_timeout",
            ) from exc
        except httpx.HTTPError as exc:
            await client.aclose()
            raise BridgeError(
                502,
                f"Could not reach ZeroClaw gateway: {exc.__class__.__name__}",
                error_type="upstream_unavailable",
                code="upstream_unavailable",
            ) from exc

        if response.status_code != 200:
            body = (await response.aread()).decode("utf-8", errors="replace")
            status_code = response.status_code
            await response.aclose()
            await client.aclose()
            raise self._webhook_http_error(status_code, body)
        return client, response

    async def stream_webhook_deltas(
        self, client: httpx.AsyncClient, response: httpx.Response
    ) -> AsyncIterator[str]:
        previous = ""
        event_name: str | None = None
        data_lines: list[str] = []
        try:
            async for raw_line in response.aiter_lines():
                line = raw_line.rstrip("\r")
                if line == "":
                    if event_name == "token":
                        raw = "\n".join(data_lines)
                        try:
                            payload = json.loads(raw)
                            cumulative = payload.get("text")
                        except (ValueError, AttributeError):
                            cumulative = None
                        if isinstance(cumulative, str):
                            if cumulative.startswith(previous):
                                delta = cumulative[len(previous) :]
                            else:
                                delta = cumulative
                            previous = cumulative
                            if delta:
                                yield delta
                    elif event_name == "error":
                        detail = "\n".join(data_lines).strip()[:500]
                        raise BridgeError(
                            502,
                            f"ZeroClaw stream error: {detail}",
                            error_type="upstream_error",
                            code="upstream_stream_error",
                        )
                    elif event_name == "done":
                        break
                    event_name = None
                    data_lines = []
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
        finally:
            await response.aclose()
            await client.aclose()

    async def resolve_non_stream(
        self, alias: str, prompt: str, session_key: str
    ) -> str:
        if self.settings.transport == "webhook":
            return await self.webhook_chat(alias, prompt, session_key)
        if self.settings.transport == "a2a":
            return await self.a2a_chat(alias, prompt, session_key)

        # auto: try A2A first, fall back to /webhook if A2A cannot hold a session.
        if self._a2a_usable is not False:
            try:
                text = await self.a2a_chat(alias, prompt, session_key)
                self._a2a_usable = True
                return text
            except A2AUnusable as exc:
                self._mark_a2a_unusable(str(exc))
        return await self.webhook_chat(alias, prompt, session_key)


async def synthetic_deltas(text: str) -> AsyncIterator[str]:
    if text:
        # Yield a few pieces so SSE clients always see multiple chunks on A2A.
        step = max(1, min(64, len(text)))
        for index in range(0, len(text), step):
            yield text[index : index + step]


def _check_bridge_auth(request: Request, settings: Settings) -> JSONResponse | None:
    if not settings.api_key:
        return None
    authorization = request.headers.get("authorization", "")
    supplied = authorization[7:] if authorization.startswith("Bearer ") else ""
    if not supplied or not hmac.compare_digest(supplied, settings.api_key):
        return openai_error(
            401,
            "Invalid or missing bridge API key",
            error_type="authentication_error",
            code="invalid_api_key",
        )
    return None


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    backend = ZeroClawBackend(settings)
    app = FastAPI(title="zeroclaw-bridge", version="0.1.0")
    app.state.settings = settings
    app.state.backend = backend

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "gateway_url": settings.gateway_url,
            "aliases": settings.aliases,
            "transport": settings.transport,
            "a2a_usable": backend._a2a_usable,
            "auth_required": bool(settings.api_key),
        }

    @app.get("/v1/models")
    async def list_models(request: Request):
        if (auth_error := _check_bridge_auth(request, settings)) is not None:
            return auth_error
        created = int(time.time())
        return {
            "object": "list",
            "data": [
                {
                    "id": alias,
                    "object": "model",
                    "created": created,
                    "owned_by": "zeroclaw",
                }
                for alias in settings.aliases
            ],
        }

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        if (auth_error := _check_bridge_auth(request, settings)) is not None:
            return auth_error
        try:
            body = await request.json()
        except Exception:
            return openai_error(400, "Request body must be valid JSON", param=None)

        if not isinstance(body, dict):
            return openai_error(400, "Request body must be a JSON object", param=None)

        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            return openai_error(
                400, "messages must be a non-empty array", param="messages"
            )

        prompt = last_user_text(messages)
        if not prompt.strip():
            return openai_error(
                400,
                "messages must include a non-empty user message with text content",
                param="messages",
            )

        raw_model = body.get("model")
        model = raw_model if isinstance(raw_model, str) and raw_model.strip() else settings.aliases[0]
        model = model.strip()
        if model not in settings.aliases:
            return openai_error(
                404,
                f"The model '{model}' does not exist. Available models: {', '.join(settings.aliases)}",
                error_type="invalid_request_error",
                code="model_not_found",
                param="model",
            )

        session_key = derive_session_key(request.headers, model, model, body, messages)
        stream = body.get("stream") is True
        prompt_for_agent = prompt

        if not stream:
            try:
                text = await backend.resolve_non_stream(
                    model, prompt_for_agent, session_key
                )
            except BridgeError as exc:
                return openai_error(
                    exc.status_code,
                    exc.message,
                    error_type=exc.error_type,
                    code=exc.code,
                    param=exc.param,
                )
            except Exception:
                logger.exception("Unexpected bridge failure")
                return openai_error(
                    500,
                    "Internal bridge error",
                    error_type="server_error",
                    code="internal_error",
                )
            return JSONResponse(content=completion_response(model, text))

        # Streaming path. Try A2A first in auto mode; A2A has no streaming
        # method, so its completed task is converted into SSE chunks.
        client: httpx.AsyncClient | None = None
        upstream_response: httpx.Response | None = None
        a2a_text: str | None = None

        try:
            use_a2a = settings.transport == "a2a" or (
                settings.transport == "auto" and backend._a2a_usable is not False
            )
            if use_a2a:
                try:
                    a2a_text = await backend.a2a_chat(
                        model, prompt_for_agent, session_key
                    )
                    backend._a2a_usable = True
                except A2AUnusable as exc:
                    if settings.transport == "a2a":
                        raise BridgeError(
                            502,
                            f"A2A failed: {exc}",
                            error_type="upstream_error",
                            code="a2a_unusable",
                        ) from exc
                    backend._mark_a2a_unusable(str(exc))
                    use_a2a = False

            if not use_a2a:
                client, upstream_response = await backend.open_webhook_stream(
                    model, prompt_for_agent, session_key
                )
        except BridgeError as exc:
            if client is not None:
                await client.aclose()
            return openai_error(
                exc.status_code,
                exc.message,
                error_type=exc.error_type,
                code=exc.code,
                param=exc.param,
            )
        except Exception:
            if client is not None:
                await client.aclose()
            logger.exception("Unexpected bridge failure")
            return openai_error(
                500,
                "Internal bridge error",
                error_type="server_error",
                code="internal_error",
            )

        completion_id = f"chatcmpl-{uuid.uuid4().hex}"
        created = int(time.time())

        async def event_stream() -> AsyncIterator[str]:
            try:
                yield sse_chunk(
                    completion_id,
                    created,
                    model,
                    {"role": "assistant", "content": ""},
                )
                if a2a_text is not None:
                    async for delta in synthetic_deltas(a2a_text):
                        yield sse_chunk(
                            completion_id,
                            created,
                            model,
                            {"content": delta},
                        )
                else:
                    assert client is not None and upstream_response is not None
                    async for delta in backend.stream_webhook_deltas(
                        client, upstream_response
                    ):
                        yield sse_chunk(
                            completion_id,
                            created,
                            model,
                            {"content": delta},
                        )
                yield sse_chunk(
                    completion_id,
                    created,
                    model,
                    {},
                    finish_reason="stop",
                )
                yield "data: [DONE]\n\n"
            except BridgeError as exc:
                error_payload = {
                    "error": {
                        "message": exc.message,
                        "type": exc.error_type,
                        "param": exc.param,
                        "code": exc.code,
                    }
                }
                yield sse_frame(error_payload)
                yield "data: [DONE]\n\n"
            except Exception:
                logger.exception("Unexpected streaming failure")
                yield sse_frame(
                    {
                        "error": {
                            "message": "Internal bridge error",
                            "type": "server_error",
                            "param": None,
                            "code": "internal_error",
                        }
                    }
                )
                yield "data: [DONE]\n\n"
            finally:
                if upstream_response is not None:
                    await upstream_response.aclose()
                if client is not None:
                    await client.aclose()

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    host = os.getenv("BRIDGE_HOST", "127.0.0.1")
    port = int(os.getenv("BRIDGE_PORT", "8000"))
    uvicorn.run(app, host=host, port=port, log_level="info")
