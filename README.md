# codex-proxy

A local translation proxy between **codex CLI** and a **self-hosted vLLM**.

**English** · [简体中文](README.zh-CN.md)

## Why this exists

- Since **codex 0.95.0**, `wire_api = "chat"` is gone. Codex speaks the Responses API only.
- vLLM's Responses implementation is incomplete: connecting directly fails at request validation and again in the event stream.
- So a local proxy sits on `127.0.0.1:8899`, translates the request, and fills in the missing stream events.

## Architecture

```
codex CLI (wire_api = responses)
    │  POST /v1/responses  (developer role, reasoning items, namespace tools — codex-private shapes)
    ▼
codex_proxy.py  (127.0.0.1:8899, managed by launchd)
    │  seven request transforms + SSE completion / reasoning-channel translation
    ▼
vLLM 0.18.1  http://127.0.0.1:8000  (model: qwen3.8-27b)
```

## Layout

| File | Purpose |
|---|---|
| `codex_proxy.py` | The proxy. Python standard library only, no third-party dependencies. |
| `model_catalog.json` | Model metadata for codex (primary entry plus OpenAI-name aliases). |
| `deploy/config.toml` | Reference codex config (place at `~/.codex/config.toml`). |
| `deploy/com.user.codexproxy.plist` | launchd job (RunAtLoad + KeepAlive). |
| `docs/CODEX_VLLM_兼容记录.md` | Full compatibility notes, source-level findings, maintenance log. |

## What the proxy actually does

Request translation (`transform_request`):

1. Merge `developer` messages into `instructions`, then drop them.
2. Rewrite the model slug to the backend's real model.
3. Strip `reasoning` items from history.
4. Strip `namespace` tools.
5. Normalise malformed `tool_choice` to `auto`.
6. Repair or drop broken `function_call` argument JSON.
7. Normalise message fields (`id` / `status` / `annotations`).

SSE fixing (`SSEFixer`):

- Re-emit the `response.content_part.done` and `response.output_item.done` events vLLM never sends.
- Translate vLLM's raw `reasoning_text.*` events into the `reasoning_summary_*` family codex actually renders. This includes injecting a `**Thinking**` bold header, because codex's TUI gates rendering on it.

## Configuration

Three environment variables, all optional:

| Variable | Default | Meaning |
|---|---|---|
| `CODEX_PROXY_BACKEND` | `http://127.0.0.1:8000` | vLLM's OpenAI-compatible endpoint, **without** `/v1` |
| `CODEX_PROXY_MODEL` | `qwen3.8-27b` | Model slug forced onto every request; must match the backend |
| `CODEX_PROXY_DEBUG_DUMP` | unset | Set to `1` to append per-request summaries to `~/.codex/*.jsonl` |

Under launchd, pass them via `EnvironmentVariables` — see `deploy/com.user.codexproxy.plist`.

## Deploy

```bash
# 1. place the proxy
cp codex_proxy.py ~/.codex/codex_proxy.py

# 2. configure codex (see deploy/config.toml)
cp model_catalog.json ~/.codex/model_catalog.json

# 3. register the launchd job
cp deploy/com.user.codexproxy.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.user.codexproxy.plist

# smoke test
codex exec --skip-git-repo-check "introduce yourself in one sentence" < /dev/null
```

## Maintenance

```bash
# restart (KeepAlive brings it back)
kill $(lsof -t -iTCP:8899 -sTCP:LISTEN)

# error log
cat /tmp/codex_proxy.err

# version pinning
npm install -g @openai/codex@0.147.0
codex --version
```

## Known limitations

- **Responses in, Responses out.** It does not pretend to be a Chat Completions endpoint, and it does not translate the other direction.
- **Version-sensitive.** Verified against codex CLI 0.147.0 + vLLM 0.18.1 + `qwen3.8-27b`. Either side moving can change the event vocabulary; re-check against [docs/CODEX_VLLM_兼容记录.md](docs/CODEX_VLLM_兼容记录.md).
- **No multimodal work.** Image and audio inputs pass through untouched.
- **Single-user, local only.** Listens on 127.0.0.1 with no auth and no concurrency control. Do not expose it.

## License

MIT. See [LICENSE](LICENSE).
