# Agent

Agent 是 Lumon 的本地 Workspace Agent。它通过飞书 WebSocket 长连接接收消息，
把当前用户选定的 Workspace 作为本地 Agent CLI 的工作目录，并把进度与最终回答
回复到原来的聊天线程。当前唯一实现是 Codex；Agent 本身只依赖通用的
`AgentRunner`、`AgentResult` 和 provider-neutral 错误码，因此未来替换 CLI 时不需要
改动消息、Workspace 或 SQLite 流程。

## 当前能力

- 私聊只接受已授权成员的请求。
- 群聊需要成员和群组都已授权，并且成员直接 @机器人。
- 使用配置的默认 Workspace；只有一个已注册 Workspace 时可以自动选择。
- 读取 Workspace 根目录的 `AGENTS.md`、`lumon/manifest.json`、
  `lumon/workspace.toml` 和 Repository metadata。
- 使用当前配置的 Agent CLI 完成用户明确提出的 Workspace 内分析、命令和文件操作；
  对话使用本机 `codex app-server`，支持执行中追加输入。
- 发送简短进度消息和最终回答。规划草稿以 Markdown 全文直接显示在会话中。
- 使用本地 SQLite 做 Session、消息去重、历史记录、运行结果和中断恢复。
- 首次调用保存完整 bootstrap Prompt；后续调用复用 Codex 原生 Session，只发送新的用户消息，减少重复上下文。
- 根据当前 Workspace 的 Flow ID 和 brief 语义选择最多一个适用流程，并在执行前读取流程文件的完整说明。

## 飞书访问权限

首次使用或从旧版本升级后，授权名单默认为空。所有人都走相同流程。

1. 配置飞书 App ID 和 App Secret，启动 Agent。
2. 给机器人发一条私信，或在群里直接 @机器人。权限不足时，机器人会在私聊或原消息的讨论串中提示联系管理员，不会启动 Codex。普通群聊和启动时恢复的历史消息不会触发提示。
3. 在本机 Dashboard 的「配置 → Agent → 飞书访问权限 → 待批准」中刷新名单。
   核对成员或群组的 ID 后点击「允许」。群聊需要分别批准成员和群组。
4. 重新发送请求。授权之前的消息不会补执行。

授权成员可使用 Agent 的完整能力，授权适用于该飞书应用连接的所有 Workspace。
群组内的其他人也能看到回复。更换 App ID 后使用独立名单，需重启 Agent 连接新应用。
忽略后可从「已忽略」恢复到待批准。撤销后，新的请求和未开始的任务不能执行。
正在运行的任务可继续完成。历史记录保留，但升级前未完成的请求须重新发送。

## Workspace Flow

每个 Workspace 的流程文件位于：

```text
<workspace>/lumon/flows/*.md
```

文件由 TOML frontmatter 和 Markdown 正文组成。frontmatter 至少需要
`id`、`name`、`brief` 和 `enabled`。Dashboard 的 **Workflows** 页面直接编辑这些文件；
新 Workspace 可以从页面提供的设计模板开始，已有 Workspace 也可以直接新增流程。

Agent 的初始 Prompt 只包含启用流程的 ID、brief 和相对路径，不会预先加载流程正文。
Agent 会根据用户意图判断是否适用并读取唯一流程的完整 Markdown；多个流程同样适用时应先向用户澄清，
没有适用流程时继续普通 Agent 行为。选中的流程可以在回复前发出内部控制标记：

```text
<lumon-flow>{"flow_id":"test-case-generation","status":"selected"}</lumon-flow>
```

Lumon 会移除这个标记后再回复飞书，并把经过 Workspace 校验的 `flow_id` 写入本地
`runs.flow_id` 和 Langfuse trace metadata。标记是兼容性辅助信息；缺失或无效时不会使
普通 Agent 回复失败。

如果目标 Workspace 安装了测试用例流程，该流程应优先使用 Workspace 本地的
`stories/<issue-key>/story.md`、`repos/` 和现有测试证据，默认只生成业务层面的手工测试用例；
技术层面的覆盖由其他 Agent 负责。
生成前若用户没有明确指定输出方式，流程会先询问直接回复，或提供既有的 Feishu Sheet
链接。Sheet 输出沿用既有模板的 A:O 欄位、Path/測試結果下拉選項與去重/追加規則；没有
可用的授权连接时不得伪造写入成功。

## 在飞书中规划 Story 和技术方案

在同一私聊或群聊话题里，可以连续提出需求、修改草稿并确认写入。例如：

1. 「帮我写一个 Story，用户打开过期问卷时能看到提示并返回活动页。」
2. 「补一条验收标准，已完成的问卷仍显示完成提示。」
3. 「确认最新稿，请在 QA 项目创建这条 Jira Story。」

首次出稿和每次修改时，Agent 先简述变化和待确认事项，随后直接在会话中展示最新的
Markdown 全文，包含未改动的章节。长稿会在同一会话中分条发送，无需下载附件。
只需澄清问题或报告 Jira 写入结果时，Agent 会简短回复。

- `lumon-story-planning` 可直接用业务需求起草 Story，无需仓库或 Jira。可以说
  「这个项目不用 Jira，帮我写一条过期问卷的 Story」。后续改稿沿用这个选择。
  确认内容后，Agent 在会话中返回完整定稿。可以直接用定稿请求技术规划。
  验收标准按 `AC1`、`AC2` 顺序编号。若要求在 Scrum 项目新建 Jira Story，Agent 会随草稿列出目标项目和活跃 Sprint。若有多个候选，请选择一个。
  获批后，Agent 在该 Sprint 中创建 Story，回读核对并返回链接和 Sprint 名称。
  找不到活跃 Sprint 或无法核实时保留草稿，不在 Backlog 建单。仅在核实 Kanban 项目不用 Sprint 且用户明确批准后才可无 Sprint 建单。修订已有 Story 保留原 Sprint。
- `lumon-technical-planning` 用于根据已确认的需求编写技术方案。可以说「为 QA-123
  写技术方案，先给我看草稿」。方案含 Repository Mapping 和按验收编号列出的验证方式与预期结果。如要求发布到 Jira，批准后写入对应的
  `## Technical Plan` 评论，保留原有 Description。

如需发布，改稿后须重新批准最新正文和写入目标，Agent 写入后回读检查。
无 Jira 的项目可以只在会话内规划。规划不会自动启动 Auto Delivery。

这两个流程分别保存在工作区的 `lumon/flows/lumon-story-planning.md` 和
`lumon/flows/lumon-technical-planning.md`。在 **Workflows** 中可编辑、停用或删除，
不修改 **Skills** 或 **Capabilities**。流程通过 `planning_skill` 引用已安装的 Skill。
在飞书中使用时，流程和对应 Skill 都需要启用。每次回复按意图选择当前流程。
已有工作区首次使用时会补齐流程，保留同名文件和同 ID 的自定义流程。
保留 `lumon/flows/.planning-workflows-v1`，可避免重新生成已删除或改名的流程。
与其他流程一样，可在 **定时** 页签配置 cron。定时默认关闭，停用 Skill 也会关闭定时。
立即运行和定时运行都没有飞书对话上下文。提示要求 Agent 只为工作区说明中明确指派给
该流程的任务起草，未指定任务时停止，不写入 Jira。

## Codex 工具与输出策略

Codex 不是 Agent 的专属模块。共享的执行工具位于：

```text
lumon/tools/codex.py
```

它只负责在指定 Workspace 中启动本机 Codex、读取 JSONL 事件、返回执行状态、
安全后的文本和文件/命令事件。它不负责发送消息，也不要求必须产生最终文本。
因此 Auto Scan、Auto Delivery 等 Flow 可以只检查执行状态或消费文件变化，忽略
文本输出。

从 v1.4.14 起，流中可恢复的 `error` 不会永久把请求标记为失败：收到
`turn.completed` 且进程正常退出后，保留最终结果，聊天回答正常保存并发送到飞书。
明确的 `turn.failed` / `response.failed`、未恢复的错误、非零退出码和执行超时仍为失败，
不会把中间回答当作最终结果，也不会重新执行整个请求。

续接时，若 Codex 明确返回对话已有其他写入者，Lumon 会使用原生
`thread/fork` 复制已有历史后处理本次消息。这个恢复仅在本次 turn 开始前执行一次，
沿用当前 Workspace、模型、Skill 设置和暂停状态。错误日志保留失败的 RPC 方法和错误码

模型逾时或单轮失败时，下一条消息继续使用已绑定的会话。只有 Codex 在续接时明确
报告找不到该会话，才清除绑定，并在下一条消息带入已保存的飞书聊天记录开启新会话

Agent 的对话适配器位于 `lumon/agents/agent/runner.py`。它调用共享的
`CodexTool` 的配置和 `codex_app_server.py` 的双向执行适配器，
把命令/文件事件转换为聊天进度，并额外要求有可回复的最终文本；
没有最终文本时，才由 Agent 转换为 `EMPTY_RESULT`。这样聊天输出策略不会反向
污染其他 Flow。

Agent 不会因为打开 Dashboard 自动启动；必须明确运行 `lumon agent start`。

启用 Auto Delivery 后，Dashboard 会在 macOS 上安装 Workspace 专属的
LaunchAgent。它按保存的 cron 表达式执行 `lumon delivery poll`，由一次独立的
Agent turn 检查配置的 Trigger Hook；没有候选事件时返回
`AUTO_DELIVERY_IDLE`，不会创建交付记录。轮询使用与交互消息相同的 Workspace
context、Flow 和 Capability 发现逻辑，并用文件锁避免同一 Workspace 的轮询重叠。

## 配置

先准备一个已安装且可用的飞书机器人应用：

1. 在飞书开发者后台创建 Bot 应用。
2. 开启事件订阅，并选择 WebSocket 事件订阅方式。
3. 订阅 `im.message.receive_v1`。
4. 授予机器人接收和发送消息所需的权限，并重新安装或更新租户内的应用。

配置 Agent：

```text
lumon agent configure
```

命令会交互式收集 App ID、App Secret 和默认 Workspace ID。也可以在本机
Dashboard 的 **Agent** 页面修改并保存这些 Agent 配置。配置写入：

```text
$LUMON_HOME/agent.toml
```

没有设置 `LUMON_HOME` 时使用 `~/.lumon/agent.toml`。App Secret 和通过 Dashboard
保存的 Langfuse 凭据会以明文保存在 owner-only 的 `600` 文件中；Lumon 不会把它们
写入 Workspace、日志、CLI 输出、Dashboard API 响应或飞书消息。运行前请确保本机
用户目录本身受到保护。

Codex CLI 默认使用 GPT-5.6 Luna 和 `max` reasoning effort。对应的配置项是：

```toml
agent_model = "gpt-5.6-luna"
agent_reasoning_effort = "max"
```

在 Dashboard 的 **配置 → Agent** 中，每个场景都可以单独选择模型和推理强度。
选择“默认”的字段会跟随全局设置。每行的重置按钮可以同时恢复两个字段。
保存后，下次执行时生效。所有工作区共用此配置。

也可以编辑 `$LUMON_HOME/agent.toml`（默认 `~/.lumon/agent.toml`）。
场景名称为 `agent`、`auto-delivery`、`auto-scan`、`auto-test` 和 `workflow`。
例如，以下设置让 Auto Scan 只指定推理强度，Auto Test 单独指定两个字段。

```toml
[scenario_overrides.auto-scan]
reasoning_effort = "medium"

[scenario_overrides.auto-test]
model = "gpt-6.1-terra"
reasoning_effort = "high"
```

请使用本机 Codex 支持的模型和推理强度。删除整个场景表即可恢复全局设置。
`lumon agent configure` 会保留场景设置。`lumon agent doctor` 显示 Agent 对话实际使用的模型和推理强度。

## Langfuse Cloud 可观测性

Agent 可以把每条已处理的飞书消息记录为一个 Langfuse trace。该能力默认关闭，
并且不会阻止 Agent 执行：凭据缺失、SDK 初始化失败或发送失败时，消息仍按
原有流程处理。

开发环境通过 uv 安装 Lumon 基础依赖：

```text
.venv/bin/uv sync --dev
```

Shell 安装会自动包含 Langfuse SDK：

```text
curl -fsSL https://raw.githubusercontent.com/InspireChina/ai4se-lumon/main/packaging/install.sh | bash
```

在 Langfuse Cloud 创建项目并生成 project API keys。可以在 Dashboard 的 **Agent** 页面填写并保存凭据，也可以把凭据放在运行 Agent 的进程环境中。环境变量
优先于 `agent.toml` 中保存的值；不要把它们写入 Workspace、日志或 commit：

```text
export LANGFUSE_PUBLIC_KEY='pk-lf-...'
export LANGFUSE_SECRET_KEY='sk-lf-...'
```

如果使用命令行，编辑 `$LUMON_HOME/agent.toml`（默认 `~/.lumon/agent.toml`）开启
Cloud trace。Dashboard 会写入同一份 owner-only Agent 配置。`base_url` 可以换成
组织所需的 Langfuse Cloud 区域地址，默认值是 `https://cloud.langfuse.com`：

```toml
[observability]
enabled = true
provider = "langfuse"
base_url = "https://cloud.langfuse.com"
capture_content = true
sample_rate = 1.0
```

运行 `lumon agent doctor` 会显示 endpoint、content capture、sample rate、SDK
安装状态和凭据是否存在；它只输出 presence，不输出 key 的值。Dashboard 保存模型和
reasoning effort 后，下一个请求开始执行时会自动加载新设置，包括排队请求和已有对话的
后续消息；正在执行的请求仍使用原设置，不会被中断。Feishu 凭据、默认 Workspace 和
Langfuse 等其他配置仍需重启 Agent。使用环境变量时，启动前台或后台 Agent 也要确保
变量对该进程可见。

`capture_content = true` 是固定设置，Dashboard 不再提供关闭开关。Lumon 会在客户端先
遮盖已配置的 App/API secrets、Bearer token、密码、私钥和常见 key 格式，再把入站消息、
rendered Prompt 和最终回复交给 Langfuse SDK；旧配置中的 `false` 会在加载时归一化为
`true`。

每条 trace 使用 Feishu 对话的 Session ID 做多轮分组，并记录 Lumon run/event ID、
Workspace ID、Provider、实际模型、reasoning effort、版本、结果状态、安全错误码和
SDK 记录的耗时。当前 Codex 是子进程，因此 trace 表示 Codex execution boundary，
不会伪造 token usage、cost 或 Codex 内部模型调用数据。常见的子 span 包括
`workspace.resolve`、`history.load`、`prompt.build`、`codex.exec` 和
`feishu.reply`。

Pilot 验证流程：

1. 在 Cloud 项目中确认 API keys 和 endpoint。
2. 确认 redacted content capture 为 enabled，运行 `lumon agent doctor` 和 `lumon agent start`。
3. 从 Feishu 发送几条私聊或群聊测试消息。
4. 在 Langfuse UI 检查 trace tree、Session grouping、model/reasoning metadata、耗时、失败状态和 error code。
5. 确认 Langfuse 中的输入和输出已经经过客户端脱敏，并且没有未遮盖内容。

持久化状态写入：

```text
$LUMON_HOME/agent.sqlite3
```

## Session 与 Codex 原生 Session

Agent 的 Session 边界是稳定的：

- 私聊使用 Feishu `chat_id`，同一私聊不会因为消息带有不同的 thread metadata 而拆成多个 Session。
- 群聊优先使用 Feishu `thread_id`，没有时使用 `root_id`，最后使用根消息 ID；同一 Thread 内的消息会进入同一个 Session。
- Lumon Session ID、Codex 原生 Session ID、消息和 Run 都写入本地 SQLite，服务重启后仍按同一边界恢复。

每个 Lumon Session 的第一条消息会启动一个新的 Codex 原生 Session，并把完整 bootstrap Prompt 写入对应的 `runs.prompt_text`，随后才启动外部进程。bootstrap Prompt 包含：

1. 包内或用户覆盖的 `SOUL.md`。
2. Workspace 的 `AGENTS.md`、身份信息、Repository metadata 和路径信息。
3. 当前 Session 的有限历史消息。
4. 当前用户消息以及执行约束。

当同一个 Session 收到后续消息时，Lumon 用 `thread/resume` 恢复原生会话，再用
`turn/start` 发送增量输入。恢复会话或因会话被占用而调用 `thread/fork` 时，Lumon 设置
`excludeTurns: true`。Codex 保留会话上下文，响应中省略历史轮次，避免长对话超出单条 RPC 消息的大小限制。
后续轮次会载入当前 Flow 和 Capability 摘要。Repository 清单有变更时才重发。
如果该会话已有执行中的轮次，追加消息改用 `turn/steer` 注入同一个轮次。
Run 的 `prompt_text` 保存初始输入；追加输入单独保存在该 Session 的消息历史中。

单独发送图片、文件、邮件卡片或飞书文档链接时，Lumon 会保存这些消息，等待同一发送者在
同一私聊或群聊 Thread 中发来文字请求。等待期间不会启动 Codex。下一条文字请求会带上
这些资料。带说明文字的图片或文件可以在同一条消息中提交。群聊仍须 @Agent。

引用邮件卡片或飞书文档时，Agent 在回答前读取原始来源。对于邮件，Lumon 用卡片的主题、
发件人和发送时间确认唯一邮件，再按时间顺序读取所在会话的全部已发送和已收取邮件正文。
邮件附件会列出名称、类型和标识符。Agent 可在有授权时按需读取附件。
对于 Docx 或 Wiki 链接，Lumon 读取整篇文档正文。卡片中的摘要和来源正文都作为参考资料。

完整内容读取使用本机 `lark-cli` 的用户登录。请求者的飞书身份必须与该登录匹配。
Lark CLI 是选用依赖。Dashboard 的 Agent 设置和 `lumon agent doctor` 会显示本机安装与用户登录状态。
缺少 CLI 或用户登录时，一般飞书对话仍可使用。实际取件时会核对请求者身份与读取权限。
找不到唯一邮件、无读取权限或来源超出上下文上限时，Agent 会说明读取缺口。
正文和附件内容作为参考资料交给 Codex。Lumon 不会把获取的邮件和文档正文追加到本地提示审计
或请求遥测中。若一项附件无法下载，Agent 可以继续使用其他资料。Lumon 在本轮结束时移除
临时图片和文件。

一个 Lumon Session 只绑定一个 Codex 原生 Session：私聊按 `chat_id` 绑定，群聊按 Thread 绑定，互不共享。如果 Workspace 发生变化，或原生 Session resume 失败，Lumon 会清除绑定；当前失败请求不会自动重试，下一条消息会重新发送 bootstrap Prompt，避免重复执行用户动作。

这是为分析 Agent 视角保留的本机审计数据，不会出现在日志、CLI 输出、诊断结果或飞书回复中。由于 Prompt 可能包含工作区中的敏感上下文，完整记录只保存在 `$LUMON_HOME/agent.sqlite3`，文件和父目录分别限制为当前用户可读写（`600` / `700`）。不要把该数据库同步到外部系统。

## 即時 steering 與暫停

- 同一私聊／群聊 Thread 的追加訊息使用 `turn/steer`，帶入精確的
  `threadId` 與 `expectedTurnId`；其他會話仍可獨立執行。
  既有接收規則不變：群組訊息仍須明確 @Agent。
- 只有 Codex 確認接受後，才回覆「已送入目前任務」，並把追加事件標為
  `merged`，避免同一訊息再啟動一次執行。這代表輸入已送達，不代表模型已完成新要求。
- 若追加訊息到達時該輪已結束，未被接受的訊息會改為下一輪，不丟棄、不誤報已介入。
- `先不要 commit／push`、`不要提交和推送`、`don't push` 等明確的發布限制，
  以及 `/pause` 或單獨的「停止」，會先呼叫 `turn/interrupt`，等待舊輪次停止，
  再用唯讀、禁止本機 shell 網路存取的 sandbox 接續。任意自然語言無法完整辨識；
  不確定時請使用 `/pause`。安全指令的文字優先於附件下載。
- 暫停狀態記錄在 SQLite，重啟、恢復原生會話或重新建立上下文都不會自動解除。
  只有明確的 `/resume` 能恢復原有執行能力；較早的 resume 不能覆蓋較新的停止指令。
- 若協定失敗、逾時或無法確認中斷，終止本次 app-server 與其工具程序群組，
  不回退到仍在背景繼續執行的舊命令。
- 這不是外部交易回滾：接收訊息前已完成的 commit／push、已送達遠端的操作，
  或脫離程序群組的工作無法保證撤回。唯讀 sandbox 是本機工具限制，
  不是對遠端 MCP 服務權限的撤銷。請勿把 steering 當成絕對的外部交易取消機制。
- 對話 steering 不會控制獨立的定時 Auto Scan、Auto Delivery 或其他會話。
  更新此功能後需重啟 Agent 接收新實作；不需要重建 Workspace。

原生協定參考：[Codex App Server](https://developers.openai.com/codex/app-server/)。

Langfuse telemetry 与本机审计是两条边界：telemetry 默认关闭；开启后会发送上述
metadata 以及客户端脱敏后的输入、rendered Prompt 和最终回复。每个新 Workspace 都
继承这个固定的内容捕获策略。

当前 SQLite 主要表：

| 表 | 用途 |
| --- | --- |
| `agent_access` | 按飞书 App ID、成员或群组 ID 保存授权状态和最近联系时间 |
| `sessions` | 保存私聊或群组 Thread 的稳定 Session 身份、Workspace 绑定、Codex 原生 Session ID 和最近活动时间 |
| `events` | 保存飞书事件去重、入队和恢复状态，并关联 Session |
| `messages` | 保存用于上下文连续性的入站与出站消息 |
| `runs` | 保存一次实际 Agent 调用的状态、Provider、实际发送的 Prompt（首轮为完整 bootstrap，后续为增量输入）、安全后的最终结果，以及异常阶段/类型/源码位置（不保存异常文本） |

`runs` 的一行对应一次 Agent CLI 调用，不对应 Agent 内部执行的每一条命令；命令和文件操作事件不会各自产生新的 Run。

Agent 的默认模板集中位于安装包中：

```text
lumon/agents/agent/templates/
├── SOUL.md
└── workspace_prompt.md
```

用户可以创建覆盖文件来加入本机规则：

```text
$LUMON_HOME/agents/agent/templates/SOUL.md
```

Lumon 只读取现有覆盖文件，不会自动覆盖或升级它。为兼容旧版本，旧路径
`$LUMON_HOME/agents/agent/SOUL.md` 仍会作为回退路径读取，但新配置应使用
`templates/SOUL.md`。

## 运行与检查

飞书 Agent 使用 `$LUMON_HOME/codex-agent` 保存 Codex 登录状态、对话和索引，
默认位置为 `~/.lumon/codex-agent`。首次启动前登录该环境：

```text
lumon agent codex-login
```

旧对话第一次续聊时，从 Lumon 已保存的近期飞书消息恢复上下文，并在专用环境中建立新对话。
桌面端仍可查看原先保存在桌面端的记录。新对话可以在飞书中继续。

工作区 GitHub MCP、工作区 Skills 开关和 `~/.agents/skills` 仍适用。飞书 Agent
专用的 MCP 和 Codex 用户设置存放在该环境的 `config.toml`。将需要的用户级 Skills
放在专用目录的 `skills/` 下，并保留默认的 SQLite 位置。

建议先检查：

```text
lumon agent doctor
lumon agent doctor --json
```

doctor 会检查配置权限、Channel SDK、Agent CLI、Agent 登录状态、默认 Workspace、
运行目录和 SQLite 权限；当前检查的具体 CLI 是 Codex，不会输出 App Secret。

前台运行：

```text
lumon agent start
```

后台运行：

```text
lumon agent start --background
lumon agent status
lumon agent stop
```

启动时，Lumon 会尝试补收当前授权期间已知的飞书私聊在最近 24 小时内漏掉的消息，再处理该私聊的实时消息。
已入库的消息和已撤回的消息会跳过。首次私聊和群聊依赖飞书的实时事件投递。
补收需要机器人有[获取会话历史消息](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/list)的权限。
如果读取失败或超过 15 秒，Agent 会记录警告并继续接收实时消息。下次启动会在时间窗口内重试。

Agent 当前使用 `full_access` 的 Agent 执行模式，具体由 Codex runner 实现。它允许
用户通过飞书明确要求的 Workspace 内命令和文件操作直接执行；因此不要把密码、Token、Webhook、私钥等
敏感信息放进 Workspace，也不要在不清楚影响时要求 Agent 执行删除、重置、发布或
推送等高影响动作。

## 测试边界

自动化测试使用 fake Channel 和 provider-neutral fake Agent runner，不访问真实飞书或
执行真实 Workspace 动作。真实验收需要在已配置飞书 Bot、已登录 Codex 的本机运行：

```text
lumon agent configure
lumon agent codex-login
lumon agent doctor
lumon agent start
```

随后私聊 Agent，或在群里提及 Agent，提出一个读取当前 Workspace README/Repository
结构的问题，检查进度、Workspace 选择、最终回答和重复消息去重。

官方 Channel SDK 参考：

- https://github.com/larksuite/channel-sdk-python
- https://github.com/larksuite/channel-sdk-python/blob/main/docs/quickstart.md
