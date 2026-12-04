# Codex CLI × 自建 vLLM 兼容方案记录

> 记录日期：2026-08-15
> 环境：macOS (arm64) → codex CLI 0.147.0 → 本地翻译代理 (127.0.0.1:8899) → vLLM 0.18.1 (http://127.0.0.1:8000)，模型 `qwen3.8-27b`

---

## 1. 总体架构

```
codex CLI (wire_api = responses)
    │  POST /v1/responses（含 developer 角色、reasoning 项、namespace 工具等 codex 私有特性）
    ▼
本地翻译代理  ~/.codex/codex_proxy.py  (127.0.0.1:8899，launchd 托管)
    │  六层请求翻译 + SSE 事件补全，转发为 vLLM 可接受的 Responses 请求
    ▼
vLLM 0.18.1  http://127.0.0.1:8000  (模型 slug: qwen3.8-27b)
```

为什么必须有代理：
- codex 0.95.0 起只支持 Responses API（`wire_api = "chat"` 已硬移除，见 openai/codex discussion #7782、PR #10157）；
- vLLM 0.18.1 的 Responses 实现不完整，直接对接会在请求校验和流式事件两处报错。

---

## 2. 关键文件清单

| 文件 | 作用 |
|---|---|
| `~/.codex/config.toml` | codex 主配置（provider、catalog、features） |
| `~/.codex/config.toml.bak` | 改动前备份 |
| `~/.codex/model_catalog.json` | 模型元数据目录（13 个条目，防模型路由时 404） |
| `~/.codex/codex_proxy.py` | 翻译代理源码（launchd 常驻） |
| `~/Library/LaunchAgents/com.user.codexproxy.plist` | 代理的 launchd 配置（RunAtLoad + KeepAlive） |
| `/tmp/codex_proxy.err` | 代理错误日志（空 = 健康） |
| `/tmp/codex_req.json` | 临时请求抓包（调试用，稳定后删除此逻辑） |

### config.toml 要点

```toml
model_provider = "custom"
model = "qwen3.8-27b"
model_reasoning_effort = "xhigh"
disable_response_storage = true
model_catalog_json = "/Users/YOURNAME/.codex/model_catalog.json"

[model_providers.custom]
wire_api = "responses"          # "chat" 已不支持，写了直接启动报错
requires_openai_auth = true
base_url = "http://127.0.0.1:8899/v1"   # 指向本地代理，不是 vLLM 直连

[features]
code_mode_host = false          # 关键：关闭 V8 JS 沙箱执行器，换回普通函数工具

[projects."/Users/YOURNAME"]
trust_level = "trusted"
```

### model_catalog.json 说明

- 主条目 `qwen3.8-27b` + 12 个 OpenAI 模型名别名（gpt-5.x 系列等），元数据完全相同。
- 目的：codex 内部任何地方硬编码其他模型名时，都能命中目录并被代理改写为真实模型 id。
- 关键字段：`supported_reasoning_levels` 只列 low/medium/xhigh（vLLM 仅支持这三档）；`tool_mode: "direct"`；`shell_type: "shell_command"`；`context_window: 131072`。
- 目录字段格式非常严格（靠 serde 报错逐一试出来的）：reasoning effort 必须是对象 `{effort, description}`；`multi_agent_version` 等可空字段要么给合法值要么整个不写（null 也会被拒）。

### 代理的七层翻译（codex_proxy.py）

1. **developer 角色** → 合并进 `instructions` 字段后删除（vLLM 拒绝 developer 角色，且要求 system 唯一且置顶）；
2. **模型名强制改写** 为 `qwen3.8-27b`；
3. **剥离 `type: reasoning` 历史项**（多轮时 vLLM 拒绝）；
4. **剥离 `type: namespace` 工具**（MCP 命名空间工具，vLLM 不认）；
5. **异常 tool_choice 归一为 `auto`**；
6. **function_call arguments 修复**：模型偶尔吐出两个拼接的 JSON 对象，用 `raw_decode` 截取修复，修不了则连同对应 function_call_output 一起删除（否则 vLLM pydantic 校验 400）；
7. **思考通道转译**：vLLM 的原始思考事件 `reasoning_part.*` / `reasoning_text.*` 转成 codex 必然渲染的 `reasoning_summary_*` 事件族（详见下节）。

另外：
- 消息归一化：补齐 `id`/`status`/`annotations` 等缺省字段；
- **SSE 补全**：vLLM 流里不发 `response.content_part.done` 和 `response.output_item.done`，代理用 SSEFixer 累积 delta，在 `response.completed` 前补发这两个事件（否则 codex 收到 200 但界面不显示回复）；
- 流式转发（`read1` 分块），保证 TUI 实时出字；
- 响应头加 `x-reasoning-included: true`；
- HTTP/1.1 + ThreadingMixIn。

### 思考过程显示机制（2026-08-15 定稿）

现象：vLLM 明明在流里发思考内容，codex 会话记录里也有，但 TUI 什么都不显示。

源码调查结论（openai/codex main 分支）：

1. **两条通道**：`response.reasoning_text.*`（原始，受 `show_raw_agent_reasoning` 门控，`tui/src/chatwidget/protocol.rs:85`）和 `response.reasoning_summary_text.*`（摘要，无条件渲染）。vLLM 只发前者且默认被门控丢弃 → 转成后者。
2. **思考从不逐字流式渲染**（官方设计，非环境问题）：`tui/src/chatwidget/streaming.rs:229` `on_agent_reasoning_delta` 注释 "do not stream to history"——delta 只用于提取粗体标题刷状态栏；区块由 `on_agent_reasoning_final()` 在该思考段结束时一次性创建。每段思考结束出现一个区块，多工具任务中分批出现。
3. **渲染闸门**：`tui/src/history_cell/messages.rs:638` `transcript_only = header.is_empty() && !title_only`——思考内容必须以 `**粗体标题**` 行开头，否则只进 transcript 导出、主界面不渲染。这是"数据全对但看不到"的最终根因。

代理的对应措施：
- 每段思考开始先发 `**Thinking**` 头 delta（状态栏显示 "Thinking"）；
- 原始思考 delta 逐一转成摘要 delta（内容一字不少）；
- `output_item.done` / `response.completed` 的 reasoning 项注入 `summary`（display_text = `**Thinking**` + 原文）。

配置定稿：
- `model_reasoning_summary = "concise"`（合法值 none/concise/detailed/auto；只影响请求参数，vLLM 会忽略）
- `show_raw_agent_reasoning = false`——**必须 false**：live 路径它已无效（原始事件被代理剥掉），但 `/resume` 重放时（`replay.rs:132`）flag 为 true 会把 summary 和 raw content 拼接，导致思考内容重复显示两遍（已实测复现）。

---

## 3. 踩坑记录（按发现顺序）

| 现象 | 根因 | 修复 |
|---|---|---|
| 启动报 catalog 解析错误（连环） | model_catalog.json 字段格式苛刻 | 按 serde 报错逐字段修正，最终 schema 见上 |
| "Not inside a trusted directory" | 非 git 目录运行 | `--skip-git-repo-check` 或配置 trust_level |
| "Unexpected reasoning effort high" | vLLM 只认 low/medium/xhigh | 目录只列三档 + `model_reasoning_effort = "xhigh"` |
| "Unexpected message role" | developer 角色被拒 | 改 system 后又报"system 必须置顶" → 最终合并进 `instructions` |
| 200 但界面无回复 | vLLM SSE 缺 done 事件 | 代理补发 content_part.done / output_item.done |
| `-m gpt-5.6-sol` 触发 18 个工具校验错 | 模型路由到未注册名 + namespace 工具 | 目录加别名 + 代理剥离 namespace 工具 + 强制改写 model |
| 多轮对话 400 | 历史中 reasoning 项被拒 | 代理剥离 reasoning 项 |
| "codex 一直 working" | 代理早期整段缓冲 SSE | 改流式转发 |
| exec 工具 "missing field 'cmd'" | `code_mode_host` 的 V8 JS 沙箱工具，非 OpenAI 模型不会按格式输出 | `codex features disable code_mode_host`，退回 shell_command/update_plan 普通函数工具 |
| 400 "Extra data: line 1 column 56" | 历史里某条 function_call 参数是两个拼接 JSON | 代理 raw_decode 修复/剔除 |

验证命令（冒烟测试）：

```bash
codex exec --skip-git-repo-check "用一句话介绍你自己" < /dev/null
```

---

## 4. 调研结论（2026-08-15）

### 4.1 推理框架的 codex 兼容性

| 框架 | Responses API | 结论 |
|---|---|---|
| vLLM（现用） | 内置，活跃开发 | 缺口仍 open：namespace 工具 #49581、强制 tool_choice、校验错误格式等；换最新版也省不掉中间层 |
| SGLang | 内置 /v1/responses | 同阶段：streaming 事件类型不一致 #34716、input_image 转换 #34927、DP 路由 bug #34703 均 open |
| llama.cpp | Responses shim | 社区实测 codex 直连失败（#24830），官方建议 relay；且需重新部署 GGUF |
| mimo2codex | Responses↔Chat 适配器 | 社区标准方案，支持 vLLM，功能与自写代理重叠，可作为替代品 |
| LiteLLM | Responses 透传 | 有用户报告工具调用不生效（#7782 评论） |

**没有任何框架能直连 codex 0.147 且稳定。** 所有内置 Responses 实现都在赶工阶段。

### 4.2 codex 版本与降级

- chat/completions 支持移除时间：**2026-02-03**（PR #10157），首个无 chat 版本 **0.95.0**（02-04）。
- 最后一个支持 `wire_api = "chat"` 的正式版：**0.94.0**（2026-02-02）。
- 上游不会恢复 chat（re-add 请求 #31083 已关闭，仅 fork 实现）。
- 降级命令（如需尝试）：`npm install -g @openai/codex@0.94.0`
- 降级收益：chat 模式可直连 vLLM，大部分翻译层不需要；无 code_mode_host。
- 降级代价：回退 6 个月功能；chat 路径上游自认"持续退化"；vLLM 对工具参数的严格校验依旧存在；旧版二进制曾被 XProtect 删除（Remediator 已禁用但扫描仍在）。

### 4.3 决策

**维持现状**（代理方案已全链路跑通：单轮/多轮/工具调用/apply_patch 文件编辑/git 操作）。
降级仅作尝鲜；等 vLLM/SGLang 的 Responses 实现成熟后再评估去代理化。

---

## 5. 日常维护

```bash
# 重启代理（改完 codex_proxy.py 后）
kill $(lsof -t -iTCP:8899 -sTCP:LISTEN)   # launchd KeepAlive 会自动拉起新进程

# 看代理报错
cat /tmp/codex_proxy.err

# 看最近一次请求抓包（调试用）
python3 -m json.tool /tmp/codex_req.json | less

# 冒烟测试
codex exec --skip-git-repo-check "列出当前目录文件" < /dev/null

# 版本管理
npm install -g @openai/codex@0.147.0     # 升级/重装当前版本
codex --version
```

### 遗留事项

- [x] ~~移除 codex_proxy.py 中写 `/tmp/codex_req.json` 的临时抓包逻辑~~ —— 2026-08-15 已替换为观察模式日志（见混合路由条目）。
- [ ] XProtect Remediator 目前处于禁用状态（此前旧版 codex 二进制被其删除）：
  - 恢复命令：`sudo launchctl enable system/com.apple.XprotectFramework.PluginService`
  - 恢复前先确认 codex 二进制不会再被误删。
- [ ] 关注 vLLM Responses API 成熟度（issue #49581 等），成熟后评估去掉代理直连。
- [ ] **混合路由规划（已讨论未实施，观察模式已开启）**：阿里云百炼 token plan 云端模型 + 本地模型混合。结论：codex 的自动切模型只针对内部辅助任务（压缩/标题/子代理/review），主任务模型固定，因此不做"按难度自动路由"；采用代理按 model slug 查路由表分发（云端请求跳过 vLLM 翻译层直发百炼，百炼原生支持 Responses API 和 reasoning summary）。原则：默认一切走本地，云端只接显式点名的任务（省钱 + 代码不出内网）。
  - **观察模式（2026-08-15 上线）**：代理在改写 model 之前把原始 slug 追加写入 `~/.codex/slug_observations.jsonl`（ts/path/model 三字段）。观察期跑几天后用 `jq -s 'group_by(.model)|map({model:.[0].model,n:length})' ~/.codex/slug_observations.jsonl` 统计，据此定路由表。
  - **slug 分发规则（源码定稿）**：主任务 = 用户配置；auto-review = `codex-auto-review`/`gpt-5.6-luna`（可被 catalog `auto_review_model_override` 覆盖，guardian/review.rs:786）；记忆提取 = `gpt-5.6-luna`、记忆整合 = `gpt-5.6-terra`（provider.rs:103-113）；compaction 跟随当前模型；子 agent 可被角色 toml 锁定 model，否则由模型在 spawn_agent 参数里自主点名（spawn.rs:237）——这是唯一可能把重 slug 打给子任务的通道，路由表重点管控对象。
  - **多 agent 真实状态修正（2026-08-15）**：此前认为 catalog 缺 `multi_agent_version` 导致多 agent 失效，**结论有误**。版本决议链（config/mod.rs:1488）：`multi_agent_v2` 开关（默认关）→ catalog 字段 → 兜底 `multi_agent` 开关（stable=true，映射 Feature::Collab，features/src/lib.rs:1095）→ **V1 生效**。即：V1 多 agent 一直可用，模型可自行 spawn 子 agent，子 agent 全部继承 `qwen3.8-27b`（内置角色均不锁 model）。catalog 该字段只影响 V1/V2 选择，不是总开关；总开关为特性标志 + `[agents] enabled`（默认 true）。
