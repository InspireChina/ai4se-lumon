---
name: lumon-technical-planning
description: 用于技术规划：结合需求、代码和历史背景产出可审阅的 Technical Plan。
---

# 技术规划

在业务目标与验收边界明确后，基于真实代码形成可审阅的 Technical Plan。适用于 JIRA 和纯本地项目；批准前不得开始实现。

## 上下文模式

有 `AGENTS.md` 时先读。沿用已确认 Story 的无 Jira 选择，直到用户明确切换。工作区默认站点不能单独触发 Jira 访问。无人值守运行只返回草稿，不写入外部系统或文件。

### JIRA 模式

仅当用户要求读取或发布到 Jira，或当前项目明确要求基于 Jira 规划时进入。读取不授权发布。

1. 先用 TWG 读取完整工作项：

   ```text
   twg jira workitem get <JIRA-KEY> --full -o json
   ```

2. 先查 `twg --help` 与子命令帮助，再探索评论、链接、附件、关联工作项或 PR；不猜测参数。
3. JIRA 是业务与验收权威来源；本地代码是当前实现权威证据；Git 历史仅解释背景，不推导未确认需求。
4. 必需的 TWG 读取不可用时明确说明缺口；经用户同意后才可用已有资料继续。

### 独立项目模式

无上述 JIRA 证据时，不调用 TWG，不要求 JIRA Key 或创建工单。基于已确认的 Story、`AGENTS.md`、相关文档、代码与 Git 历史完成规划，草稿保留在对话中；仅在用户明确要求时写入指定位置。

## 代码调查与澄清访谈

先定位真正受影响的仓库、入口、公共接口、配置、数据结构、外部集成、现有测试、构建/验证命令及必要 Git 历史；只记录影响设计的事实，未知项明确标注，不猜测。若无可读代码仓，标注“缺少代码证据”并保持草稿。

调查后，对会改变模块边界、契约、数据行为、权限、时序、失败处理或验证方式的高影响未决问题发起澄清访谈：
- 同一轮尽量问完互不依赖的问题；有依赖时先问前置问题。
- 每题附现状证据、A/B/C 选项、对设计的影响和推荐项（允许自定义回答）。
- 代码、测试或 JIRA 已明确的事实不再询问；若问题改变了业务边界，先回到 Story Planning 澄清。

## 输出结构

首次出稿和每次修改在会话中简述变化，随后给出完整 Markdown 正文，保留未改章节。逐条沿用 Story 的验收编号，不自行重排。标明缺少的验证证据。按实际需要包含以下章节：

```markdown
## Technical Plan

### Goal
<可观察的技术结果>

### Scope and Boundaries
- In scope: ...
- Out of scope: ...

### Repository Mapping
- `<repository-name>`: <简述本次变更职责>

### Context and Evidence
<影响设计的代码、配置、测试与历史事实>

### Design Decisions
- **问题 / 备选方案 / 选择与结论**

### Modules and Interfaces
<公共接口、输入输出、不变量与错误模式；优先深模块>

### Data, Configuration, and Contracts
<API、事件、配置、命令与载荷代码块>

### Database Changes (when persistence changes)
| Repository | Table / Collection | Operation | Purpose |
| --- | --- | --- | --- |
| `<repository>` | `<name>` | Create / Alter / Reuse / Drop | <reason> |

- **字段与关系：** 类型、可空性、默认值、主/唯一键、外键/逻辑关联及级联策略。
- **索引与不变量：** 对应实际查询、并发与幂等约束。
- **兼容与迁移：** 历史回填、部署顺序、ORM 影响、回退保留方式与验证；不虚构无锁/零停机承诺。

### Architecture / Diagrams (when applicable)
- **Type / Artifact / Purpose / Source of truth / Jira presentation**

### Implementation Steps
<按依赖顺序拆分的实施步骤>

### Verification Approach
使用 `AC1`、`AC2`（不加 `-`，与 Story 保持一致）建立验证追溯表：

| AC | Verification Method | Expected Observable Result |
| --- | --- | --- |
| `AC1` | <unit / integration / UI / manual> | <可观察的预期结果> |
| `AC2` | <unit / integration / UI / manual> | <可观察的预期结果> |

### Risks and Open Questions
<关键风险、回退方式与剩余未决项>
```

## 关键规则

- **Repository Mapping**：只列本次实际修改的 repository 规范名称（可附一行职责说明）；无代码变更写 `None`。**不列**参考仓库、本地路径、分支、runtime 或自动化配置。
- **Database Changes**：先读真实 migration/schema、ORM 映射与查询再设计，区分现状与拟议变更；无持久化变更时简述依据，不填无意义 schema。
- **Architecture / Diagrams**：按复杂度按需产出（新类关系优先 UML Class Diagram，跨模块调用用 Sequence/Component，状态流转用 State），区分“现有实现”与“拟议设计”。有可用渲染工具/Skill 时生成 HTML/SVG/PNG 并检查裁切/重叠；无工具时提供 Mermaid 文本备份并标明“尚未生成 PNG”，不得声称已视觉渲染。
- **UI 与抽象**：涉及 UI 时先核对现有页面/设计系统与验证范围。新增抽象前先确认存在两个真实实现需要同一 seam。

## 审批与 JIRA 写入

Technical Plan 始终先在会话中审阅，默认确认后在会话中定稿。规划期间不得改代码、配置、测试或 `AGENTS.md`。

仅在用户要求发布并另行明确批准最新正文和写入目标后：
- **JIRA 模式**：规范位置是工作项 **Comments**（不是 Description），顶层标题固定 `## Technical Plan`，保留相同的 Repository Mapping。先运行 `twg jira workitem comment --help` 确认子命令，写入前重读工作项防覆盖人工修改；已有规范 Comment 则更新而非重复创建，写后回读核对。若含图表且 TWG/权限支持原生媒体嵌入，嵌入 PNG 并回读确认；不支持时只保留文字摘要与 Mermaid 备份，明确标注“图片未嵌入”，不贴 raw HTML、inline SVG 或本地路径。
- **独立项目模式**：仅写入用户指定的文档位置。

## 约束

- 这是规划 Skill，不是实现 Skill。
- 不把 JIRA、TWG 或外部系统变成 Lumon v1 CLI 运行时依赖。
- 不添加无价值的图表、迁移、集成、性能指标或发布步骤。
- 不在本地创建 JIRA 自动同步镜像。
