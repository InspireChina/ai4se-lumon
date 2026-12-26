# Lumon Auto Test

每轮只启动一个临时 Codex CLI 会话。Lumon 领取一张 Jira 卡，把已登记仓库清单、平台配置和验收上下文交给 Agent。Agent 优先通过 GitHub MCP 读码，仅在需要本地运行或构建时按需拉取目标仓库的只读副本，自主拆分用例、准备及清理数据、操作设备、复核结果和取证。Lumon 保存进度与证据，校验最终报告，再回写 Jira。

## 开始前

在 Dashboard 的 **配置 → Auto Test** 管理计划。计划默认关闭，默认间隔为五分钟。在 **配置 → Agent** 的 **Auto Test** 行选择测试模型和推理强度。每个字段都可以独立使用全局默认值。

在运行 Lumon 的账号下登录 TWG 和 Codex CLI。可用 `lumon agent codex-login` 登录 Agent 配置。确认该账号能读取 Jira 卡片和评论、上传附件、发布评论和流转状态。确保 Agent 能调用 `lumon`。按实际测试需要配置浏览器、Computer Use、Xcode 模拟器、Android 工具链和 MCP。验证视频需要 ffmpeg。

**环境体检** 检查 Codex 登录、Jira、仓库登记、触发查询和配置引用的 QA 变量。设备可用性、应用能否启动及测试数据是否符合条件由 Agent 在执行时确认。

## Jira 触发条件

在 **配置 → Jira** 中填写 Jira 站点和项目键，再用 **测试连接** 检查 TWG 能否读取该项目。在 **配置 → 自动测试** 保存本工作区的触发 JQL。工作区的站点、项目键、查询和服务地址应保存在本机配置中。

为 **测试中状态**、**阻塞状态** 和 **完成状态** 选择三个不同的 Jira 工作流状态。默认值是 IN QA、Block 和 Done。Lumon 使用工作区已保存的 Jira 站点和项目读取看板，显示列名，保存对应的工作流状态。如果一列对应多个状态，列表会在列名旁显示状态名。切换项目后，列表自动刷新。读取失败时，已保存的设置保持不变，可检查 Jira 连接后选择 **重试**。

手动运行和定时任务使用同一查询。每次按排序领取一张尚未执行的卡片。**重测**会检查原卡资格，符合条件时建立一轮新记录。对于 Lumon 已移至测试中或阻塞的卡片，重测允许该状态，并保留触发 JQL 中的其他条件。

领取时，Lumon 回读确认卡片已进入测试中状态。每轮最长 12 小时。可从 **自动化 → Auto Test** 立即执行、查看进度、停止或重测。重测保留历史。

## 平台和凭据

在 **配置 → 自动测试** 添加 Web、iOS 或 Android 应用，并选择已登记的仓库。新平台使用 DEV。Web 平台可通过 **编辑平台** 设置应用网址、启动命令和 Agent 准备步骤。

从 **管理账号** 保存多个测试账号。可留空密码。编辑已有账号时，密码留空会保留已保存的密码。用备注记录角色、权限或测试数据。Agent 根据备注为需要登录的用例选择账号。密码保存在当前用户的私有配置文件中。

也可引用 `LUMON_QA_*` 变量。Lumon 把配置的各测试环境和账号提供给同一会话。只配置允许 Agent 使用的测试账号。账号和密码按 UTF-8 编码后转为标准 Base64。Base64 可逆，不能保护凭据。Agent 只可在内存中解码，用于对应环境的登录。不要在命令参数、报告、日志、截图或录屏中包含原值和编码值。

### 准备应用

在 **配置 → 自动测试** 选择已登记的移动仓库，在对应环境填写 **Fetch URL**。Web 沿用应用网址。要直接访问部署的 Web，请留空启动命令。

- **Fetch URL** 填写 HTTPS 下载链接。如需鉴权，可通过地址的用户名和密码部分提供；避免在命令行、聊天或仓库中粘贴完整地址。平台配置在本机加密，密钥保存在同一用户的受限目录。
- 有下载地址时，Lumon 将地址写入本轮私有临时文件，只将文件路径交给 Agent，本轮结束后清理。Agent 优先使用下载链接，按需解包。若同时配置了构建命令，可用于组装应用或在下载失败时回退。
- 没有下载地址时，Agent 按需调用 `lumon auto-test prepare-repo` 获取目标仓库的只读副本，将其复制到独立临时目录后再运行构建命令（命令为空时按仓库指南准备依赖和构建），并保持原只读副本不被修改或写入构建产物。Agent 自行选择设备、安装和启动应用，在执行时处理工具或环境问题。

Lumon 默认不预先拉取所有仓库。Agent 根据 Jira 验收条件和仓库信息按需准备目标：纯后端与仅需看代码的任务可直接通过 GitHub MCP 完成；Web 专属用例不会准备 App。同一仓库的共享功能默认分别测试已配置的 iOS 和 Android，单端需求只测对应平台。未指定环境时使用各平台的首个环境。

跨端用例按业务顺序在同一环境中追踪同一条记录。例如在 Web 创建草稿，再在 App 中检查。若两端都适用，分别记录 Web → iOS 和 Web → Android 的结果。每条路径都需要对应平台的证据。准备或安装失败时，查看用例的实际结果和运行日志，定位平台和步骤。

## 流程和上下文

在 **配置 → 自动测试 → 测试工具 → 流程** 编辑 PlantUML 时序图。预览在 Dashboard 中随输入刷新。选择 **展开时序图** 可使用整个对话框查看细节。按 Esc 返回编辑器。保存后，下次 Auto Test 会读取当前工作区的 `lumon/flows/auto-test-case-generation.puml`。

每轮使用一份[内置提示词](../src/lumon/agents/agent/templates/auto_test.md)。模板以 `${var}` 装入 Jira 正文、参考资料与已核对的回复、时序图、Flow、已登记仓库清单、平台命令、账号和本轮证据目录。`### 可用 Capabilities` 列出启用的能力及完整指南路径。Agent 按需阅读。旧版自定义图仍会加载。如图中引用了旧代理命令，请更新流程或恢复默认图。

Agent 按需拉取的仓库副本严格只读（禁止修改或在目录内遗留 `node_modules`、构建产物等文件），需构建或本地启动时在独立临时目录中执行；本轮结束后 Lumon 校验只读副本未被修改并自动清理。提交代码不能证明服务已部署。同一用例可跨平台。Agent 需在 `test_data` 中记录数据来源、核对和清理情况。只清理本轮创建的资源。中断后请检查是否有遗留资源。

## Agent 回报

`RUN` 是本轮 UUID。只在该会话运行时接收更新。控制命令使用本机私有管道，只有工作进程写入收据。

```bash
lumon auto-test prepare-repo --run-id "$RUN" --repo "<repository>"
lumon auto-test progress --run-id "$RUN" --case-id TC-001 --detail "已验证草稿弹窗关闭"
lumon auto-test attach --run-id "$RUN" --file screen.png --case-id TC-001 --ac AC-1 --platform web --target "Admin Portal" --step 1 --attempt 1 --purpose acceptance --mode real
lumon auto-test attach --run-id "$RUN" --file api-sync.json --case-id TC-002 --ac AC-2 --platform backend --target "order-service" --step 1 --attempt 1 --purpose acceptance --mode real
lumon auto-test schema
lumon auto-test schema --backend-evidence
lumon auto-test submit --run-id "$RUN" < report.json
```

- 进度可省略 `--case-id`。挂载前，把文件放在提示词指定的临时目录。只传文件名，禁止路径、符号链接和硬链接。可重复 `--ac`。平台可选 `web`、`ios`、`android` 或 `backend`（纯后端与混合用例的后端步骤无需在设置页单独配置平台）。模式可选 `real` 或 `mock`。
- UI 步骤的 `--target` 使用平台配置名；`backend` 步骤的 `--target` 可填服务或任务名或省略。`--step` 是用例步骤序号，从 1 开始。仅在目标和步骤能唯一确定时可省略。重跑同一用例时递增 `--attempt`，同次跨端执行共用一个序号。
- Web 截取完整页面，长页面可分屏保留完整可视区。iOS 和 Android 截取设备整屏。在截图副本上用细红框标出本步的实际结果，保留上下文，不遮挡文字；保持画面原貌，不进行模糊、马赛克或人工遮盖，避开密码输入与有效凭据画面。对照原图检查后只挂载标注图。
- 挂载前检查截图、录屏关键帧或后端 JSON 证据。画面或数据须能说明该步骤的结果。无关画面应重新采集。启动或登录受阻时，用 `--purpose diagnostic` 附上诊断证据。单色或全透明截图会被拒绝。同一文件不能在本轮内重复用于不同用例或步骤。
- 每轮最多 240 个文件，共 1 GiB。静态 PNG 最大 16 MiB、3200 万像素。MP4 和 WebM 最大 100 MiB。后端 JSON 证据最大 1 MiB（验收用途须含 `environment`、`source`、`action`、`observed`）。Lumon 解码图片/视频首帧或校验后端 JSON，检查已知凭据字节并保存 SHA-256。文件校验无法判定画面内容和操作真实性。
- 最终 JSON 由标准输入提交，最多 1 MiB。字段以 `schema` 为准；`preconditions` 须填写具体前置条件，不得留孤立短横线占位。校验失败可在同一会话修正。成功后拒绝后续更新。Agent 退出前未成功提交则阻塞。

以下示例要求 Jira 原文包含对应 AC 原文，且已经挂载对应的真实证据。

```json
{
  "criteria": [{"id": "AC-1", "quote": "取消送审时关闭确认弹窗后应保留已填写表单内容且不提交审批"}],
  "cases": [{
    "case_id": "TC-001", "ac_refs": ["AC-1"],
    "title": "取消送审时点击返回修改关闭弹窗应保留表单内容且不提交审批",
    "path": "Happy", "primary_platform": "web",
    "preconditions": "已使用 DEV 管理员账号登录 Admin Portal，并打开送审确认弹窗。",
    "steps": [{"platform": "web", "target": "Admin Portal", "action": "点击确认弹窗中的「返回修改」"}],
    "expected": "弹窗关闭，表单内容保持不变，未提交审批。",
    "actual": "点击「返回修改」后弹窗关闭，表单内容与操作前一致，未新增送审记录。",
    "mode": "real", "status": "passed"
  }],
  "summary": {"language": "zh-Hans", "finding": "取消送审弹窗关闭行为在 DEV 环境实测通过。"}
}
```

从 TC-001 连续编号，最多 80 条用例。每条 AC 需有 Jira 原文或已核对的回复，并关联用例、人工检查或明确缺口。通过和失败都要由最后一次执行的验收证据覆盖各目标和 AC。之前尝试、阻塞和未执行用例的附件只供诊断。Mock 只供界面复核，不能通过真实验收。无法执行时记录 `blocked` 或 `not_run`。待复核时用 `review`。

邮件、短信和推播先验证发送前的步骤。仅在隔离的测试接收端验证实收。没有隔离接收端时，Agent 将实收列入 Jira 评论的人工检查项，卡片统一转至阻塞待人工核验（不触发自动回复重测）。

## 回复 Jira 问题后自动重测

如果补测仍缺少验收规则、测试数据编号或隔离环境信息，Auto Test 会在阻塞评论中列出最多 3 个问题。Dashboard 显示 **等待回答** 时，打开报告，选择 **前往 Jira 回复**。直接用自然语言回复最新的阻塞评论即可，无需编号或一次答完。不要提供密码、令牌或个人信息。

启用 Auto Test 后，Lumon 定期检查最新一轮阻塞评论下的人工回复。每轮最多读取最近 10 条回复，每条最多 6000 个字符。同一批回复只触发一次，自动重测不设轮次上限。

启动前，Lumon 再次确认回复未变、卡片仍在配置的阻塞状态且符合触发 JQL 的其他条件，然后将卡片移回测试中。Agent 结合 Jira 卡片、历次提问和脱敏回复，在同一会话中判断并执行。信息足够时重新验收整张卡片。如果只回复“收到”“稍后看”或信息仍不足，Agent 会保留阻塞，说明缺口并列出待补问题。

回复只能补充测试信息，不能授权对外发送或代替真实验收。Mock 仍单独记录。普通评论、没有可核对提问的旧记录及指定卡片试跑不会触发自动重测。

## 报告和历史

Jira 评论完整展示每个有效用例的标题、状态、前置条件、测试数据、操作步骤、预期与实际结果、后端证据摘要，以及最后一次执行的验收截图与录屏（按用例和步骤嵌入）。诊断图不混入验收截图；极端超长时截断尾部用例并指引在 Dashboard 查看完整报告。其余证据和历史 Excel 报告仍可在 Dashboard 查看和下载。

在卡片详情选择 **重置** 并确认。Lumon 会将这张卡片的所有本地执行记录、日志和证据移到工作区的 `lumon/runs/test-archive/<卡片编号>/`。重置不会修改 Jira 或启动测试。原有定时计划仍然有效，符合条件的卡片可再次被领取。

Lumon 在原卡写入测试结果并附上产物。整轮或任一未被替代的用例阻塞时，Lumon 在最近一条可识别的阻塞评论下使用 Jira 原生 **回复**。首次没有阻塞评论时新建主题。后续阻塞记录和更新的阻塞证据各自新增一条回复，保留原文。同一结果重试时，Lumon 核对执行编号、结果版本和父评论编号。无法确认回复位置时保留待核对状态，避免重复发帖。

Lumon 只为最新一轮已确认认领、仍处于测试中状态的 Jira 卡片执行流转。流转后会再次读取状态确认结果。

- **完成**。正式测试中全部验收标准均经真实自动化测试（UI、后端或混合）通过，无人工核验项、无缺口、无待回答问题，且附件和评论均已确认发布。
- **阻塞**。存在待人工核验项（含部分自动通过+人工项）、结果需复核（`review`）、缺少必要证据、覆盖缺口、仅 Mock 结果、真实测试失败，或整轮/任一未被替代的用例阻塞。仅有人工核验项且无提问时，不触发自动回复重测。
- **保留测试中状态**。仅当已全部通过但发布/流转本身尚未确认完成时先保留原状态，待重试发布后流转。

附件、评论或状态流转失败时，可用 **重试 Jira 发布**。重试会先检查 Jira 上的结果。停止后的证据仍可从本机下载。

内嵌预览需要评论作者的 Jira API 令牌。Dashboard 和排程优先读取 `JIRA_TOKEN`。如果未设置，macOS 会从登录钥匙串读取通用密码。服务名为 `com.lumon.jira-media.<Jira 站点域名>`，账户为该站点 TWG 登录邮箱。令牌轮换时请同步更新钥匙串，勿将令牌写入排程文件。

如果截图已上传但无法确认内嵌图片，发布状态显示为 **部分发布**。修复授权后，选择 **重试 Jira 发布**。Lumon 会复用原附件和评论，并核对图片的媒体 ID。

执行记录和产物保存在工作区的 `lumon/runs/tests/<run-id>/`。

```bash
lumon auto-test check --workspace-id <workspace-id>
lumon auto-test poll --workspace-id <workspace-id> --manual
lumon auto-test poll --workspace-id <workspace-id> --issue-key <issue-key>
lumon auto-test poll --workspace-id <workspace-id> --retest <run-id>
lumon auto-test stop --workspace-id <workspace-id> <run-id>
lumon auto-test publish --workspace-id <workspace-id> <run-id>
```

`--issue-key` 试跑已配置 Jira 项目内的一张卡。试跑前也会将卡片移至设置的测试中状态。普通结果保存在本机，阻塞结果会发布到 Jira。

启用排程前，在已核准的环境完成一轮手动测试。对照构建 SHA，并从原 Jira 卡查看文字结果和录屏，确认 QA 可以复核结果。
