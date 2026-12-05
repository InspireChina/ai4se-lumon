# Lumon Auto Test

在 Dashboard 的 **配置 → 自动测试** 管理计划。计划默认关闭，默认间隔为五分钟。每轮测试使用 **Agent** 中的模型和推理强度。

在 **自动化 → 自动测试** 可立即执行并查看测试记录。打开一笔记录可查看用例统计、Excel、录屏及 Jira 发布状态，也可停止运行或重测。运行详情显示来源、覆盖缺口、测试用例和对应证据。

开始执行前，Lumon 通过 TWG 将 Jira 卡片移至工作区设置的 **测试中状态**，并回读确认状态。无法完成或确认流转时，本轮测试会阻塞。

## 测试平台设置

在 **配置 → 自动测试** 添加 Web 或 iOS 应用，并选择已登记的仓库。新平台使用 DEV。平台卡显示默认环境的启动命令和登录配置。从 **管理配置** 编辑默认环境的登录配置。在登录配置中直接输入账号和密码。密码保存在当前用户的私有配置文件中。再次编辑时，密码留空可保留已保存的密码。原有环境变量配置可在输入账号和密码后更新。

Dashboard 将平台设置保存到当前 Workspace 的本机配置。执行器继续使用构建目标、服务地址和登录步骤配置。保存平台卡本身不会运行启动命令或登录应用。

## Jira 触发条件

在 **配置 → Jira** 中填写 Jira 站点和项目键，再用 **测试连接** 检查 TWG 能否读取该项目。在 **配置 → 自动测试** 保存本工作区的触发 JQL。工作区的站点、项目键、查询和服务地址应保存在本机配置中。

在同一区块填写 Jira 工作流中的 **测试中状态** 和 **阻塞状态**，默认分别为 `IN QA` 和 `Block`。填写目标状态名称。对于默认值，Lumon 也接受 Jira 加上 ` (migrated)` 的状态名称。

手动运行和定时任务使用同一查询。每次按排序领取一张尚未执行的卡片。**重测**会检查原卡资格，符合条件时建立一轮新记录。对于 Lumon 已移至测试中或阻塞的卡片，重测允许该状态，并保留触发 JQL 中的其他条件。

## 配置本机工具

1. 在运行 Lumon 的账号下登录 TWG，确认可以查询 Jira、读取卡片与评论、添加附件及创建和编辑自己的评论。
2. 启动 Docker，提前拉取与 Lumon 的 Playwright 主版本和次版本匹配的 `mcr.microsoft.com/playwright:v<主版本>.<次版本>.0-noble` 镜像。测试启动时读取本机镜像。
3. 安装 Codex CLI。Auto Test 使用 Agent 已登录的 Codex 配置。如需登录，在本机运行 `lumon agent codex-login`。
4. 测试 iOS 时，准备 Xcode、可用的 iPhone 模拟器、Node.js 和 npx。Lumon 使用 XcodeBuildMCP 的 iOS 电脑操作工具，首次运行可能需要通过 npx 下载固定版本。

## 确认环境后运行

Agent 根据 Jira 验收条件、评论及可读取的 HTML 和 Excel 参考附件设计用例。Lumon 在首次读取仓库时固定登记分支的提交。Agent 查阅该版本的 README、构建脚本、配置和锁文件，先识别 `test`、`staging`、`development` 或 `uat`，再选构建目标。环境为生产、证据不足或配置冲突时，该平台的用例标为阻塞。

- Web 在临时副本中离线构建，需要预先缓存工具链和依赖。macOS 使用系统沙盒，Linux 需要支持独立网络命名空间。现有静态页面可以作为本机测试或开发目标。
- Chromium 在禁用网络的容器中运行。Lumon 只转发到本轮静态页面和所选环境已核准 origin 的 HTTP 请求。请求或重定向超出范围时会阻塞该用例。需要 WebSocket 的用例也会阻塞。
- iOS 使用 Xcode 构建应用。Agent 使用 iOS 电脑操作工具控制新建的 iPhone 模拟器。iOS 构建步骤和模拟器使用本机网络。

维护者在本机配置的 `[auto_test.qa_environments]` 下按环境核准外部服务的 HTTPS origin。填写前须确认服务属于该非生产环境。同一 origin 只属于一个环境。旧版 `qa_origins` 需移到对应环境后才会生效。缺少核准地址时，`staging` 和 `uat` 会阻塞，`test` 和 `development` 可运行纯本机用例。

```toml
[auto_test.qa_environments]
staging = ["https://staging.example.test"]
```

在 Dashboard 中为同一测试环境保存多个登录账号。用备注记录各账号的角色、权限或关联测试数据。Agent 根据备注为每个需要登录的 Web 或 iOS 用例选择账号。

本机配置可通过 `[auto_test.web]` 指定构建，使用 `environment` 明确指定非生产环境。要使用保存的账号，请在对应的 Web 或 iOS 目标中配置 `setup` 登录步骤。Lumon 在录屏前填入所选账号的凭据。新配置使用 `LUMON_QA_USERNAME` 和 `LUMON_QA_PASSWORD`，从环境变量转换的配置保留原变量名称。

iOS 登录步骤通过模拟器键盘输入账号，当前支持美式键盘字符。凭据通过标准输入传给输入工具，不使用系统剪贴板。

需要核对后端提交的用例通过 `backends` 查询部署版本。版本查询必须在所选环境核准的 HTTPS origin 内，并返回与固定提交一致的完整 Git SHA。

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
lumon test poll --workspace-id <workspace-id> --manual
lumon test poll --workspace-id <workspace-id> --issue-key <issue-key>
lumon test poll --workspace-id <workspace-id> --retest <run-id>
lumon test stop --workspace-id <workspace-id> <run-id>
lumon test publish --workspace-id <workspace-id> <run-id>
```

`--issue-key` 试跑已配置 Jira 项目内的一张卡。试跑前也会将卡片移至设置的测试中状态。普通结果保存在本机，阻塞结果会发布到 Jira。

启用排程前，在已核准的环境完成一轮手动测试。对照构建 SHA，并从原 Jira 卡打开 Excel 和录屏，确认 QA 可以复核结果。
