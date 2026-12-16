# TODO / Next steps

Prioritized work list. Keep items testable and update this file with issues or
pull requests once the repository is public.

## Attachments and multimodal input (high priority)

- [ ] Forward OpenAI image content parts (`image_url` with data URLs and
  remote URLs) to ZeroClaw. Decide between ZeroClaw's upload/multimodal paths
  and saving files into the agent workspace with a path reference.
- [ ] Test the supported vision model inputs end to end: JPEG, PNG, GIF, WebP,
  plus size and dimension limits and clear 4xx errors for oversize or invalid
  images.
- [ ] Support non-image file attachments from Open WebUI (PDF, text, office
  formats) by mapping them to ZeroClaw workspace files or an upload endpoint,
  with temporary-file cleanup and path isolation.
- [ ] Add bridge tests with a mock ZeroClaw server for image and file parts,
  including the text-only fallback when a model has no vision support.
- [ ] Investigate attachment output in the other direction: return generated or
  workspace files as downloadable links/attachments in Open WebUI.
- [ ] Optionally expose OpenAI `/v1/files` and `/v1/embeddings` endpoints, or
  document an Open WebUI RAG setup that works with ZeroClaw.

## Upstream ZeroClaw

- [ ] Re-test when ZeroClaw PR #8486 (`POST /v1/chat/completions`) lands or
  changes; document whether the bridge is still needed and any behavior
  differences such as strict rejection of `temperature`/`max_tokens`.
- [ ] Test newer ZeroClaw A2A builds for `contextId` continuation support and
  adjust the automatic A2A-first probe if needed.
- [ ] Re-verify `/webhook` request fields and streaming SSE frame format on each
  ZeroClaw release; version-gate compatibility in the README.

## OpenAI compatibility

- [ ] Decide whether to forward or handle OpenAI `tools`, `tool_choice`, and
  `functions` fields, and document how ZeroClaw's own tools interact with them.
- [ ] Optionally forward system messages instead of using them only in the
  session fingerprint.
- [ ] Add usage accounting or real token counts if ZeroClaw exposes them.
- [ ] Add `/v1/models/{id}` and validate model aliases against the ZeroClaw A2A
  catalog as an alternative to `ZEROCLAW_AGENT_ALIASES`.

## Operations and packaging

- [ ] Build and publish multi-architecture images (`linux/amd64`,
  `linux/arm64`) to GHCR on tagged releases.
- [ ] Add a Docker `HEALTHCHECK` and a sample non-host-network Compose profile.
- [ ] Add tests for timeout handling, upstream auth failures, and bridge SSE
  error frames.
- [ ] Add a release checklist and changelog once versioned releases start.

## Documentation

- [ ] Add a short demo/screenshot of Open WebUI connected to the bridge.
- [ ] Document how to enable ZeroClaw pairing and pass
  `ZEROCLAW_GATEWAY_TOKEN` / `ZEROCLAW_WEBHOOK_SECRET` for non-loopback
  deployments.
- [ ] Document upgrade and rollback steps for the ZeroClaw container and the
  bridge.
