# Workspace Assistant 内置 Skills

## 目录位置

工作区助手专用的 Skill 文件位于：

`src/langbot/pkg/api/http/service/assistant_skill_catalog/<skill-name>/SKILL.md`

该目录随 LangBot 包一同发布。它是 Workspace Assistant 的只读内置目录，与仓库顶层 `skills/skills/` 的 Agent Skills、Workspace 用户管理的 Skills 以及 Agent Skill 绑定相互独立。运行时通过助手自己的 `assistant_skill_list` / `assistant_skill_read` 工具访问打包资源，不会从仓库顶层 Skills 目录读取内容。

## 收录原则

工作区助手运行在 LangBot 产品内部，面向正在使用这个工作区的成员。这里只放**在产品里完成某类任务的操作手册**：助手能用自己的工具（工作区操作、沙箱、网页）照着做完，且这些内容不适合写在单个操作的说明里。

- 单个操作怎么调用、有哪些前提和常见错误：写在 `operation_docs.py` 该操作的说明里，不做成 Skill。
- 面向仓库开发者的技能（Core/WebUI 开发、适配器开发、本地环境、测试、部署、技能仓库维护）以及通过 MCP 从外部操作实例的技能，放在仓库顶层 `skills/skills/`，**不要**复制到这里。

当前内置：

| Skill | 用途 |
| --- | --- |
| `im-bot-setup` | 在 IM 平台上搭建或修改机器人的完整流程 |
| `knowledge-editing` | 在 LangRAG 中定位文档、核对版本、创建或精确修改 Markdown，并检查保存结果 |
| `langbot-docs` | 用随包的官方文档快照回答产品与使用问题 |
| `langbot-plugin-dev` | 在沙箱里为用户编写、构建并安装插件；`resources/sdk-pitfalls.md` 取自仓库顶层同名 Skill |

## 助手如何使用

助手可调用 `assistant_skill_list` 查看可用 Skill 的名称和简介，再调用 `assistant_skill_read` 按需读取指导。读取工具支持 `start_line` 和 `max_lines` 分页；完整内容较长时，可根据返回的 `next_line` 继续读取。Skill 是工作指导，不会替代系统默认提示词、用户确认、Workspace 权限或资源授权。

助手会根据任务自主挑选相关 Skill。新增 Skill 后，若希望模型能发现它，也必须将其加入包内目录；不需要用户在 Workspace 安装或绑定。

## 如何添加或更新

1. 在 `assistant_skill_catalog/` 下新建一个唯一名称的子目录，例如 `my-workspace-guide/`。
2. 在子目录中添加 `SKILL.md`，使用 `name`、`description` YAML frontmatter；正文写清适用场景和具体建议。
3. 需要随 Skill 提供参考资料时，在子目录下添加 `resources/`，只放纯文本文件（`.md` / `.txt`），并在 `SKILL.md` 里说明如何按主题检索。助手通过 `assistant_skill_read` 的 `resource` 参数读取，例如 `resource: "INDEX.md"`；不要放图片、二进制或可执行文件。
4. 将 Skill 加入 `pyproject.toml` 的 `langbot` package-data（当前 `assistant_skill_catalog/**` 规则已覆盖该目录）。
5. 添加/更新测试，检查 `assistant_skill_list` 可发现该 Skill，并且 `assistant_skill_read` 能分页读取其内容与 `resources/` 文件。
6. 运行相关 Assistant 单测、Ruff 检查，并用 `uv build --wheel` 确认新增 `SKILL.md` 与 `resources/` 被包含在发行包中。

`langbot-docs` 的 `resources/` 由 `docs/scripts/build-assistant-docs.py` 从 `docs/` 生成；更新文档后重新运行脚本并提交结果，不要手写或手工挑选文档内容。

顶层 `skills/skills/<name>/SKILL.md` 可以作为内容来源，但必须将需要提供给工作区助手的内容复制到本目录；禁止在助手运行时直接读取顶层仓库目录。两份内容不会自动同步，更新来源 Skill 时应明确审阅并同步需要的变更。

## `langbot-docs` 的来源与重新生成

- Source: `LangBot/docs` (the `langbot-wiki` / `langbot-docs` repositories were
  migrated there; see its README). This snapshot pins the `docs/` tree at
  `8ea18dcbfc6c640e46c5b0fc9ae3cb0bd6501b89`.
- Generator: `docs/scripts/build-assistant-docs.py` (standard library only).
- Regenerate: from the repository root run
  `python3 docs/scripts/build-assistant-docs.py`, then commit the `resources/`
  changes; `--check` validates without writing.
- Cleaning rules: drop frontmatter but keep the title/description; remove MDX
  import/export, JSX tags, HTML comments; delete Markdown images, linked images,
  `<img>`/`<video>`/`<iframe>` media tags and image paths; turn links into plain
  text (external links keep their URL); keep code blocks and tables.
- Current snapshot: 260 English pages, about 1.3 MiB of plain text.
