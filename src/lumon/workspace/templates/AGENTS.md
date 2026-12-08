# Lumon Workspace

本文件适用于飞书 Agent 任务。Auto Scan、Auto Delivery 和 Auto Patch 以各自的 Flow 为准。

## Workspace 结构

- `lumon/manifest.json` 和 `lumon/workspace.toml` 记录 Workspace 身份与配置。
- `lumon/capabilities/` 和 `lumon/flows/` 保存 Capability 和 Flow。
- `repos/` 保存已注册 Repository 的 canonical checkout。
- `lumon/runs/`、`lumon/artifacts/`、`lumon/logs/` 和 `lumon/tmp/` 保存运行数据。
- 全局 Agent Skill 位于 `~/.agents/skills/`。不要复制到 Workspace。
- 禁止将密钥、Token、私钥、Webhook 或其他凭据写入 Workspace。

## 任务处理

1. 读取根目录的 `AGENTS.md`、`lumon/manifest.json` 和 `lumon/workspace.toml`。
2. 根据当前请求、对话和任务证据确认范围。缺少关键信息时进入「证据与澄清」。
3. 按需获取 Repository 配置分支的最新版本。保留 canonical checkout 和已有的本地改动。同步失败或分叉时报告原因，不得丢弃改动。
4. 在飞书消息中省略本地文件路径。

## 证据与澄清

先检查当前对话、Workspace 项目和相关 Capability。只读取明确授权的飞书文档、邮件、Jira、TWG 或 Confluence 来源。

1. 如果关键信息仍然缺失，说明已检查的证据和缺口。
2. 用清楚的语言一次性提出你的问题。按需提供选项，并允许用户用 `1A`、`2B` 等方式回答。

   - **A** 提供 Jira、TWG 或 Confluence 链接，或提供 Issue key。
   - **B** 提供本地文件、路径或业务定义。
   - **C** 授权根据标明的假设编写通用草稿。

缺少关键业务对象时，不能用通用证据或未标注假设代替。如果假设不改变任务方向，可继续并记录影响。已有证据能确认的内容不再询问。

## 代码修改隔离

1. 将 `repos/` 下的 canonical checkout 视为只读。在 `lumon/worktrees/<task-key>/<repository>/` 修改、测试和提交代码。
2. 从 Repository 配置的基准分支创建 `lumon/<task-key>/<repository>`。没有 task key 时可生成一个。状态符合要求时，可复用该任务的 worktree。
3. worktree 有未提交改动或状态不一致时，先报告冲突、影响和处理方案。可按任务范围修改 Workspace 的 Flow 和 Capability。
4. 开始改动前，确认提交方式是更新基准分支，还是用功能分支开 PR。已有明确授权时继续执行。

只有任务已结束、验证已完成、变更已提交且发布决策已有记录时，才可删除干净的 worktree。保留有未提交或未跟踪改动的 worktree，以及用户要求保留的 worktree。清理时保留相应分支、提交和 PR。

## 验证

先读 Repository 的 AGENTS.md、README、CI 配置、项目清单、锁文件和脚本。使用已有虚拟环境、工具链、锁定依赖和项目的初始化命令。禁止全局安装依赖或无故修改锁文件。

按顺序执行：

1. 静态检查。
2. 语法、导入或编译检查。
3. 与变更相关的测试。
4. 完整且可执行的检查。

记录实际环境、命令、结果，以及失败或跳过的原因。如果环境只允许语法检查，明确记录验证范围。若用户要求发布但验证不完整，先说明风险并取得确认。

## 提交与发布

1. 读取 Repository 的 AGENTS.md、提交配置和近期非 merge、非 release 提交历史。
2. 匹配现有提交语言、type、scope、前缀、Issue key 位置、标点和长度。不复用旧 Issue key。提交标题中不提及 AI。
3. 仅当历史提交使用作者前缀时，使用小写 `lumon`，例如 `[lumon]`。不修改 Git author 或 committer 配置。
4. 只暂存任务相关文件。保留其他 staged 和 unstaged 改动。排除凭据、运行 Prompt、临时文件、IDE 文件和无关生成物。
5. 按授权方式发布。PR 模式推送隔离分支并创建 PR。直接更新模式推送至已确认的基准分支。推送时跳过 Git hook。

## 阻塞与任务续接

关键上下文缺失、验证失败或不完整、Repository 异常、发布目标不明或权限不足时，说明已有证据、阻塞原因和影响。提供 2–3 个可执行方案，并标明推荐方案。

等待决定期间，保留用户改动和 worktree。禁止全局安装依赖、提交或推送。

同一私聊或群聊 Thread 中的重复请求续接原任务。先检查状态。若前次失败或正在等待决定，报告状态并提供 `resume`、`retry` 或 `discard`。禁止自动重复有副作用的操作。

## Shell

使用用户配置的 Shell。macOS 通常使用 zsh，可按需检查 `~/.zshrc`。不要使用 zsh 的特殊或只读参数名，例如 `status`。可用 `repo_state`、`worktree_state` 或 `branch_state`。Repository 检查命令应尽量符合 POSIX。
