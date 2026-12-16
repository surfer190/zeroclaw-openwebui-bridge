from __future__ import annotations

import json
from typing import Any

import httpx
from fastapi.testclient import TestClient

from app import Settings, create_app


def default_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "gateway_url": "http://zeroclaw.test:42617",
        "aliases": ["default", "helper"],
        "token": "gw-token",
        "api_key": None,
        "webhook_secret": "whsec",
        "transport": "auto",
        "timeout_secs": 5.0,
    }
    values.update(overrides)
    return Settings(**values)


def make_client(handler, **overrides: Any) -> tuple[TestClient, Any]:
    settings = default_settings(**overrides)
    app = create_app(settings)
    app.state.backend._new_client = lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=settings.timeout_secs,
    )
    return TestClient(app), app


def json_response(payload: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(
        status,
        headers={"content-type": "application/json"},
        content=json.dumps(payload).encode(),
    )


def a2a_unusable_response(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    return json_response(
        {
            "jsonrpc": "2.0",
            "id": body.get("id"),
            "error": {
                "code": -32004,
                "message": (
                    "contextId continuation is not supported by this server: "
                    "it has no durable A2A task store and starts a fresh session"
                ),
            },
        }
    )


def webhook_json_handler(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    if body.get("stream") is True:
        content = (
            'event: token\ndata: {"text":"Hel"}\n\n'
            'event: token\ndata: {"text":"Hello"}\n\n'
            'event: token\ndata: {"text":"Hello world"}\n\n'
            'event: done\ndata: {}\n\n'
        ).encode()
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=content,
        )
    return json_response({"model": "test-model", "response": "echo:" + body["message"]})


def test_models_lists_each_alias():
    client, _ = make_client(webhook_json_handler)
    response = client.get("/v1/models")
    assert response.status_code == 200
    payload = response.json()
    assert payload["object"] == "list"
    assert [item["id"] for item in payload["data"]] == ["default", "helper"]
    assert all(item["owned_by"] == "zeroclaw" for item in payload["data"])


def test_health_reports_state():
    client, _ = make_client(webhook_json_handler)
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["transport"] == "auto"
    assert body["auth_required"] is False


def test_a2a_failure_falls_back_and_keeps_stable_session():
    calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            {
                "method": request.method,
                "path": request.url.path,
                "query": dict(request.url.params),
                "headers": dict(request.headers),
                "body": json.loads(request.content) if request.content else None,
            }
        )
        if request.url.path.startswith("/a2a/"):
            return a2a_unusable_response(request)
        if request.url.path == "/webhook":
            return webhook_json_handler(request)
        return json_response({"error": "unexpected"}, status=500)

    client, app = make_client(handler)
    first_messages = [{"role": "user", "content": "Remember ALPHA-42. Reply READY."}]
    first = client.post(
        "/v1/chat/completions",
        json={
            "model": "default",
            "messages": first_messages,
            "temperature": 0.2,
            "max_tokens": 32,
            "user": "test-user",
        },
    )
    assert first.status_code == 200
    assert first.json()["choices"][0]["message"]["content"].startswith("echo:")
    assert app.state.backend._a2a_usable is False

    a2a_calls = [call for call in calls if call["path"].startswith("/a2a/")]
    webhook_calls = [call for call in calls if call["path"] == "/webhook"]
    assert len(a2a_calls) == 1
    assert a2a_calls[0]["path"] == "/a2a/default"
    assert a2a_calls[0]["headers"]["a2a-version"] == "1.0"
    assert a2a_calls[0]["body"]["method"] == "SendMessage"
    assert len(webhook_calls) == 1

    first_session = webhook_calls[0]["headers"]["x-session-id"]
    assert first_session.startswith("oc_")
    assert webhook_calls[0]["query"] == {"agent": "default"}
    assert webhook_calls[0]["headers"]["authorization"] == "Bearer gw-token"
    assert webhook_calls[0]["headers"]["x-webhook-secret"] == "whsec"
    assert webhook_calls[0]["body"]["message"] == "Remember ALPHA-42. Reply READY."

    second_messages = first_messages + [
        {"role": "assistant", "content": "READY"},
        {"role": "user", "content": "What was the codeword?"},
    ]
    second = client.post(
        "/v1/chat/completions",
        json={"model": "default", "messages": second_messages, "user": "test-user"},
    )
    assert second.status_code == 200
    all_a2a = [call for call in calls if call["path"].startswith("/a2a/")]
    all_webhook = [call for call in calls if call["path"] == "/webhook"]
    assert len(all_a2a) == 1  # cached unusable: no repeat A2A probe
    assert len(all_webhook) == 2
    assert all_webhook[1]["headers"]["x-session-id"] == first_session
    assert all_webhook[1]["body"]["message"] == "What was the codeword?"


def test_streaming_converts_zero_claw_sse_to_openai_chunks():
    headers_seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        headers_seen.update(request.headers)
        if request.url.path.startswith("/a2a/"):
            return a2a_unusable_response(request)
        return webhook_json_handler(request)

    client, _ = make_client(handler)
    response = client.post(
        "/v1/chat/completions",
        json={
            "model": "default",
            "messages": [{"role": "user", "content": "Say hello"}],
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": 0.7,
        },
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert headers_seen["accept"] == "text/event-stream"

    lines = [line for line in response.text.splitlines() if line.startswith("data: ")]
    assert lines[-1] == "data: [DONE]"
    chunks = [json.loads(line[6:]) for line in lines[:-1]]
    deltas = [chunk["choices"][0]["delta"].get("content", "") for chunk in chunks]
    assert "".join(deltas) == "Hello world"
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"


def test_webhook_transport_streams_without_a2a_call():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return webhook_json_handler(request)

    client, _ = make_client(handler, transport="webhook")
    response = client.post(
        "/v1/chat/completions",
        json={
            "model": "helper",
            "messages": [{"role": "user", "content": "hello"}],
            "stream": True,
        },
    )
    assert response.status_code == 200
    assert len(calls) == 1
    assert calls[0].url.path == "/webhook"
    assert calls[0].url.params["agent"] == "helper"


def test_a2a_success_preserves_context_and_streams_synthetic_chunks():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        body = json.loads(request.content)
        context_id = body["params"]["message"]["contextId"]
        return json_response(
            {
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "task": {
                        "id": "task-1",
                        "contextId": context_id,
                        "status": {"state": "TASK_STATE_COMPLETED"},
                        "artifacts": [
                            {
                                "artifactId": "art-1",
                                "parts": [{"text": "from-a2a"}],
                            }
                        ],
                    }
                },
            }
        )

    client, app = make_client(handler)
    response = client.post(
        "/v1/chat/completions",
        json={"model": "default", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "from-a2a"
    assert app.state.backend._a2a_usable is True
    assert all(request.url.path.startswith("/a2a/") for request in calls)

    streamed = client.post(
        "/v1/chat/completions",
        json={
            "model": "default",
            "messages": [{"role": "user", "content": "hi again"}],
            "stream": True,
        },
    )
    assert streamed.status_code == 200
    lines = [line for line in streamed.text.splitlines() if line.startswith("data: ")]
    chunks = [json.loads(line[6:]) for line in lines[:-1]]
    content = "".join(
        chunk["choices"][0]["delta"].get("content", "") for chunk in chunks
    )
    assert content == "from-a2a"
    assert lines[-1] == "data: [DONE]"


def test_explicit_session_header_and_content_parts():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return webhook_json_handler(request)

    client, _ = make_client(handler, transport="webhook")
    response = client.post(
        "/v1/chat/completions",
        headers={"X-Session-Id": "my-chat-123"},
        json={
            "model": "default",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "hello"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
                    ],
                }
            ],
        },
    )
    assert response.status_code == 200
    assert seen[0].headers["x-session-id"] == "my-chat-123"
    assert json.loads(seen[0].content)["message"] == "hello"


def test_bridge_api_key_auth_when_configured():
    client, _ = make_client(webhook_json_handler, api_key="bridge-secret")
    unauthorized = client.get("/v1/models")
    assert unauthorized.status_code == 401
    assert unauthorized.json()["error"]["type"] == "authentication_error"

    wrong = client.get("/v1/models", headers={"Authorization": "Bearer wrong"})
    assert wrong.status_code == 401

    ok = client.get("/v1/models", headers={"Authorization": "Bearer bridge-secret"})
    assert ok.status_code == 200

    chat = client.post(
        "/v1/chat/completions",
        json={"model": "default", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert chat.status_code == 401
    assert client.get("/health").status_code == 200


def test_openai_error_shapes():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/webhook":
            return json_response({"error": "down"}, status=503)
        return a2a_unusable_response(request)

    client, _ = make_client(handler)

    bad_json = client.post(
        "/v1/chat/completions",
        content=b"{bad json",
        headers={"Content-Type": "application/json"},
    )
    assert bad_json.status_code == 400
    assert bad_json.json()["error"]["type"] == "invalid_request_error"

    empty = client.post(
        "/v1/chat/completions",
        json={"model": "default", "messages": []},
    )
    assert empty.status_code == 400
    assert empty.json()["error"]["param"] == "messages"

    unknown = client.post(
        "/v1/chat/completions",
        json={"model": "missing", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "model_not_found"

    upstream = client.post(
        "/v1/chat/completions",
        json={"model": "default", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert upstream.status_code == 503
    assert upstream.json()["error"]["type"] == "upstream_unavailable"
