# Lumon Auto Test

在 Dashboard 的 **配置 → 自动测试** 管理计划。计划默认关闭，默认间隔为五分钟。每轮测试使用 **Agent** 中的模型和推理强度。

在 **自动化 → 自动测试** 可立即执行、试跑指定 Jira 卡片或重测。列表按 Jira 卡片合并，详情保留各次执行。执行时显示当前阶段、用例和步骤。详情还提供来源、覆盖缺口、Excel、截图、录屏和 Jira 发布状态。日志经过脱敏，每轮保留最近 256 KiB。单轮执行的总时限是 120 分钟。

开始执行前，Lumon 通过 TWG 将 Jira 卡片移至工作区设置的 **测试中状态**，并回读确认状态。无法完成或确认流转时，本轮测试会阻塞。

## 测试平台设置

在 **配置 → 自动测试** 添加 Web 或 iOS 应用，并选择已登记的仓库。新平台使用 DEV。通过 **编辑平台** 设置应用网址、iOS 构建和录屏前准备步骤。

从 **管理账号** 保存多个测试账号。可留空密码。编辑已有账号时，密码留空会保留已保存的密码。用备注记录角色、权限或测试数据。Agent 根据备注为需要登录的用例选择账号。密码保存在当前用户的私有配置文件中。

登录步骤使用 `LUMON_QA_USERNAME` 和 `LUMON_QA_PASSWORD`。Lumon 在录屏前填入所选账号的凭据。旧配置继续使用原有变量名称。

同一用例可以先在 Web 管理端准备和检查数据，再到 iOS 应用验证。步骤和检查的 `target` 使用已配置的平台名称。省略时使用该平台的默认目标。每个目标有独立会话和录屏。

## Jira 触发条件

在 **配置 → Jira** 中填写 Jira 站点和项目键，再用 **测试连接** 检查 TWG 能否读取该项目。在 **配置 → 自动测试** 保存本工作区的触发 JQL。工作区的站点、项目键、查询和服务地址应保存在本机配置中。

在同一区块填写 Jira 工作流中的 **测试中状态** 和 **阻塞状态**，默认分别为 `IN QA` 和 `Block`。填写目标状态名称。对于默认值，Lumon 也接受 Jira 加上 ` (migrated)` 的状态名称。

手动运行和定时任务使用同一查询。每次按排序领取一张尚未执行的卡片。**重测**会检查原卡资格，符合条件时建立一轮新记录。对于 Lumon 已移至测试中或阻塞的卡片，重测允许该状态，并保留触发 JQL 中的其他条件。

## 配置本机工具

1. 在运行 Lumon 的账号下登录 TWG。确认可读取 Jira 卡片和评论、添加附件和更新评论。
2. 使用运行 Lumon 的 Python 环境执行 `python -m playwright install chromium`。
3. 安装 Codex CLI。Auto Test 使用 Agent 已登录的 Codex 配置。可在本机运行 `lumon agent codex-login`。
4. 测试 iOS 时，安装 Xcode、Simulator 和可用的 iPhone runtime，并设置本机 Codex Computer Use。

从 **检查环境** 查看 Codex 登录、Jira 连接、Chromium、iOS 工具和 QA 变量是否就绪。变量检查只显示是否已设置。

## 构建并运行

Agent 根据 Jira 验收条件、评论及可读取的 HTML 和 Excel 附件设计用例。首次读取仓库时，Lumon 固定登记分支的提交。Agent 使用该版本的 README、构建脚本、配置和锁文件选择构建目标。

### Web

填写 **应用网址**可让本机 Chromium 直接访问测试站点。配置 **启动命令** 时也须填写应用网址。Lumon 在固定提交的独立 Git worktree 中启动服务，等待网址就绪后再打开页面。同一轮的用例共用服务。运行结束或取消时，Lumon 终止进程组并移除 worktree。两个字段都留空时，Lumon 在临时源码副本中执行 QA 构建，或使用静态站点。页面、服务和构建使用本机网络。

在本机配置的 `backends` 中登记版本探针。每个 HTTPS 端点须返回与固定提交一致的完整 Git SHA。

### iOS

填写能生成模拟器应用的 **构建命令**。Lumon 在固定版本的临时源码副本中运行命令。可以填写相对于副本根目录的 `.app` 路径和 Bundle ID。路径留空时，Lumon 查找唯一的模拟器应用。构建命令留空时，Lumon 使用已配置的 iOS 构建目标或 Agent 找到的共享 Xcode 方案。

Lumon 创建临时 iPhone 模拟器并安装应用。Codex Computer Use 在 Simulator 窗口执行场景并判断结果。若执行上下文含有密码，Lumon 只保存脱敏文字结果，因为 Simulator 的原始画面可能显示输入内容。其他 iOS 用例可保存终态截图和 MP4 录屏。运行结束时，Lumon 清理临时设备。

### 登录账号

在 Web 或 iOS 平台卡片打开 **管理账号**，填写用户名、选填密码，并在备注说明适用角色。已保存的密码不会显示。修改账号时留空密码可保留已保存的值。规划器只能读取用户名和备注。需要登录或切换角色时，执行器把当前测试环境的账号交给 Codex，并在日志、Jira 和 Excel 中遮盖敏感值。现有的准备步骤和 QA 变量仍可用于旧配置。

## Workspace Capabilities 和 MCP

规划器自动读取工作区已启用的 Capability 摘要和脱敏说明，并发现可用的 MCP 服务器。Web、iOS 和跨平台用例完成 UI 检查后，可使用标记为 `readOnlyHint: true` 的工具对照数据。MCP 与 `LUMON_QA_` 登录变量隔离。需对照的用例在缺少只读工具或证据时进入待复核。结果显示在运行记录和 Excel 的 Evidence 页。

## 用例生成流程

在 **自动化 → 自动测试 → 流程** 编辑 PlantUML 时序图。预览在 Dashboard 中随输入刷新。选择 **展开时序图** 可使用整个对话框查看细节。按 Esc 返回编辑器。保存后，下次 Auto Test 会读取当前工作区的 `lumon/flows/auto-test-case-generation.puml`。

内置时序图包含六个阶段：接收需求与认领 QA、提取验收标准、验证源码并设计用例、选择构建与 QA 环境、校验并修正计划、执行和发布结果。规划器收到平台仓库、默认环境、账号编号和备注。凭据留在本机。

时序图支持参与者、消息、单行和多行备注，以及 `alt`、`opt`、`loop`、`par`、`group`、`critical` 和 `break` 分组，也支持 `activate`、`deactivate` 和 `return`。选择 **恢复默认** 可恢复内置流程。Lumon 负责测试执行和 Jira 发布。

## 复核和补发

测试记录显示通过、可复现失败、待复核和阻塞。失败用例会在新浏览器会话重跑。QA 可在 Evidence 查看截图及录屏，并下载含测试环境和构建版本的 Excel。

Agent 根据 Jira 描述、评论和参考附件确定预期结果。文案还在确认或验收内容有冲突时，Excel 和结果评论会记录覆盖缺口。其余有明确依据的用例继续执行。

Jira 要求保留既有行为时，Agent 查阅固定版本的近期 Git 历史，找出带工单键的变更。它用变更前的版本、当前差异和已有测试确定需要覆盖的状态与流程。历史不足时，在报告中记录缺口。已确认预期的用例会保留在 Excel，缺少测试资料或运行环境会阻塞执行。

旧版曾因等待澄清而暂停的卡片，在重新符合触发 JQL 后可以执行新一轮测试。Agent 会使用卡片最新内容生成用例。

Lumon 在原卡写入测试结果并附上产物。测试出现阻塞时，新的错误记录追加到最近一条可识别的阻塞评论；没有记录时新建评论。当测试已认领卡片且卡片仍在测试中状态时，Lumon 会将其移至 **阻塞状态**，包括部分用例已完成的情况。附件、评论或状态流转失败时，可用 **重试 Jira 发布**。重试会先检查 Jira 上的结果。停止后的证据仍可从本机下载。

执行记录和产物保存在工作区的 `lumon/runs/tests/<run-id>/`。

```bash
lumon test check --workspace-id <workspace-id>
lumon test poll --workspace-id <workspace-id> --manual
lumon test poll --workspace-id <workspace-id> --issue-key <issue-key>
lumon test poll --workspace-id <workspace-id> --retest <run-id>
lumon test stop --workspace-id <workspace-id> <run-id>
lumon test publish --workspace-id <workspace-id> <run-id>
```

`--issue-key` 试跑已配置 Jira 项目内的一张卡。试跑前也会将卡片移至设置的测试中状态。普通结果保存在本机，阻塞结果会发布到 Jira。

启用排程前，在已核准的环境完成一轮手动测试。对照构建 SHA，并从原 Jira 卡打开 Excel 和录屏，确认 QA 可以复核结果。
