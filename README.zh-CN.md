# codex-proxy

[English](README.md) · **简体中文**

Codex CLI 与自建 vLLM 之间的本地翻译代理。让只支持 Responses API 的 codex CLI 稳定对接 Responses 实现不完整的 vLLM 后端。

## 背景

- codex 0.95.0 起移除了 `wire_api = "chat"`，只支持 Responses API；
- vLLM 的 Responses 实现不完整，直连会在请求校验和流式事件两处报错；
- 因此在两者之间加一层本地代理（127.0.0.1:8899）做请求翻译 + SSE 事件补全。

## 架构

```
codex CLI (wire_api = responses)
    │  POST /v1/responses（developer 角色、reasoning 项、namespace 工具等 codex 私有特性）
    ▼
codex_proxy.py  (127.0.0.1:8899，launchd 托管)
    │  七层请求翻译 + SSE 事件补全/思考通道转译
    ▼
vLLM 0.18.1  http://127.0.0.1:8000  (模型: qwen3.8-27b)
```

## 目录结构

| 文件 | 说明 |
|---|---|
| `codex_proxy.py` | 翻译代理源码（Python 标准库实现，无第三方依赖） |
| `model_catalog.json` | codex 模型元数据目录（主条目 + OpenAI 模型名别名） |
| `deploy/config.toml` | codex 端参考配置（部署到 `~/.codex/config.toml`） |
| `deploy/com.user.codexproxy.plist` | launchd 常驻配置（RunAtLoad + KeepAlive） |
| `docs/CODEX_VLLM_兼容记录.md` | 完整踩坑记录、源码调研结论与维护手册 |

## 代理核心功能

请求翻译（`transform_request`）：

1. developer 角色合并进 `instructions` 后删除；
2. 模型名强制改写为后端真实模型；
3. 剥离历史中的 `reasoning` 项；
4. 剥离 `namespace` 工具；
5. 异常 `tool_choice` 归一为 `auto`；
6. function_call 参数 JSON 修复/剔除；
7. 消息字段归一化（补齐 `id`/`status`/`annotations`）。

SSE 补全（`SSEFixer`）：

- 补发 vLLM 缺失的 `response.content_part.done` / `response.output_item.done`；
- 将 vLLM 原始思考事件 `reasoning_text.*` 转译为 codex 必然渲染的 `reasoning_summary_*` 事件族（注入 `**Thinking**` 粗体头以满足 TUI 渲染闸门）。

## 配置

三个环境变量，都有默认值：

| 变量 | 默认 | 说明 |
|---|---|---|
| `CODEX_PROXY_BACKEND` | `http://127.0.0.1:8000` | vLLM 的 OpenAI 兼容端点，**不带** `/v1` |
| `CODEX_PROXY_MODEL` | `qwen3.8-27b` | 请求里被强制改写的模型 slug，必须与后端一致 |
| `CODEX_PROXY_DEBUG_DUMP` | 未设置 | 设为 `1` 时把每次请求摘要写入 `~/.codex/*.jsonl`，排查用 |

launchd 下通过 `EnvironmentVariables` 传入，见 `deploy/com.user.codexproxy.plist`。

## 部署

```bash
# 1. 放置代理脚本
cp codex_proxy.py ~/.codex/codex_proxy.py

# 2. 配置 codex（参考 deploy/config.toml）
cp model_catalog.json ~/.codex/model_catalog.json

# 3. 注册 launchd 常驻服务
cp deploy/com.user.codexproxy.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.user.codexproxy.plist

# 冒烟测试
codex exec --skip-git-repo-check "用一句话介绍你自己" < /dev/null
```

## 日常维护

```bash
# 重启代理（launchd KeepAlive 自动拉起）
kill $(lsof -t -iTCP:8899 -sTCP:LISTEN)

# 查看代理错误日志
cat /tmp/codex_proxy.err

# 版本管理
npm install -g @openai/codex@0.147.0
codex --version
```

## 已知限制

- **只做 Responses ↔ Responses。** 不把 Chat Completions 伪装成 Responses，也不做反向翻译。
- **版本敏感。** 验证组合是 codex CLI 0.147.0 + vLLM 0.18.1 + `qwen3.8-27b`。任一侧升级后事件族可能变化，需要重新对照 [docs/CODEX_VLLM_兼容记录.md](docs/CODEX_VLLM_兼容记录.md)。
- **不碰多模态。** 图片、音频输入原样透传，不做适配。
- **单机自用。** 监听 127.0.0.1，无鉴权、无并发控制，不要暴露到公网。

详细踩坑记录与调研结论见 [docs/CODEX_VLLM_兼容记录.md](docs/CODEX_VLLM_兼容记录.md)。
