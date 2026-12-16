#!/usr/bin/env python3
"""End-to-end smoke test for zeroclaw-bridge using the OpenAI Python SDK.

Sends:
  1. GET /v1/models
  2. First chat turn (non-streaming) with a random codeword.
  3. Second chat turn (streaming SSE) that asks the agent to repeat the codeword.
  4. A bad-model request to check the OpenAI-shaped error response.

Exits non-zero if any check fails.
"""

from __future__ import annotations

import os
import sys
import uuid

from openai import NotFoundError, OpenAI


def main() -> int:
    base_url = os.getenv("BRIDGE_BASE_URL", "http://127.0.0.1:8000/v1")
    api_key = os.getenv("BRIDGE_API_KEY", "sk-local-dummy")
    timeout = float(os.getenv("BRIDGE_TIMEOUT_SECS", "300"))

    client = OpenAI(
        base_url=base_url,
        api_key=api_key,
        timeout=timeout,
        max_retries=0,
    )

    models = client.models.list()
    model_ids = [model.id for model in models.data]
    print(f"models: {model_ids}")
    if not model_ids:
        print("FAIL: /v1/models returned no models", file=sys.stderr)
        return 1

    model = os.getenv("BRIDGE_TEST_MODEL", model_ids[0])
    if model not in model_ids:
        print(f"FAIL: model {model!r} not in /v1/models: {model_ids}", file=sys.stderr)
        return 1

    codeword = f"OTTER-{uuid.uuid4().hex[:8].upper()}"
    user = f"smoke-{uuid.uuid4().hex[:8]}"

    first_messages = [
        {
            "role": "user",
            "content": (
                f"Remember this codeword for later: {codeword}. "
                "Reply with exactly READY."
            ),
        }
    ]

    print("turn 1 (non-streaming)...")
    first = client.chat.completions.create(
        model=model,
        messages=first_messages,
        temperature=0.2,
        max_tokens=64,
        user=user,
    )
    first_text = first.choices[0].message.content or ""
    print(f"turn 1 reply: {first_text!r}")
    if not first_text.strip():
        print("FAIL: empty first reply", file=sys.stderr)
        return 1

    second_messages = first_messages + [
        {"role": "assistant", "content": first_text},
        {
            "role": "user",
            "content": (
                "What was the codeword I asked you to remember? "
                "Reply with just the codeword."
            ),
        },
    ]

    print("turn 2 (streaming SSE, referring back to turn 1)...")
    stream = client.chat.completions.create(
        model=model,
        messages=second_messages,
        stream=True,
        temperature=0.2,
        max_tokens=64,
        stream_options={"include_usage": True},
        user=user,
    )
    parts: list[str] = []
    for chunk in stream:
        if chunk.choices and chunk.choices[0].delta.content:
            parts.append(chunk.choices[0].delta.content)
    second_text = "".join(parts)
    print(f"turn 2 streamed reply: {second_text!r}")

    if codeword not in second_text.upper():
        print(
            f"FAIL: agent did not remember {codeword!r}; got {second_text!r}",
            file=sys.stderr,
        )
        return 1
    print(f"memory check: PASS (agent remembered {codeword})")

    try:
        client.chat.completions.create(
            model="__definitely_missing_model__",
            messages=[{"role": "user", "content": "hello"}],
        )
    except NotFoundError as exc:
        print(f"error-shape check: PASS (unknown model returned 404 via SDK: {exc.message})")
    else:
        print("FAIL: unknown model did not return 404", file=sys.stderr)
        return 1

    print("SMOKE TEST PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
