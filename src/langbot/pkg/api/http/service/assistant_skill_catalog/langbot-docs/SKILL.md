---
name: langbot-docs
description: Answer LangBot product and usage questions from the bundled official documentation. Use when the user asks how to deploy, install, upgrade, configure, or troubleshoot LangBot; how to connect a messaging platform (Discord, Telegram, Slack, QQ, WeChat, WeCom, Lark, DingTalk, LINE, KOOK); how to configure models, pipelines, knowledge bases/RAG, MCP, sandbox, or Skills; how to develop or install plugins; or what an HTTP API / webhook does. Triggers on "LangBot 怎么部署", "LangBot 文档", "接入微信/QQ/钉钉", "知识库", "插件开发", "langbot docs", "how to deploy LangBot".
---

# LangBot 官方文档

这个 Skill 内置一份 LangBot 官方文档的纯文本快照，用来回答产品怎么用、怎么部署、怎么接入平台、插件与 API 等问题。文档内容来自仓库里的真实文档，不是手写摘要。

## 适用场景

- 部署与运维：Docker / 源码 / lbctl / Kubernetes、升级、配置项、命令、告警、MCP Server。
- 使用配置：模型接入、流水线、消息平台、知识库（RAG）、沙箱、Skills、工作流。
- 开发：插件开发与发布、事件/组件/工具、HTTP API、Webhook、适配器。
- 排错：按官方文档给出的步骤、配置项和常见问题定位。

不适用：LangBot 的实时状态、某个用户实例的具体日志、价格与账号问题。这些应使用工作区操作或让用户提供信息。

## 如何检索

资源都在 `resources/` 下，按语言和主题分目录。**不要一次读完整个目录**，按下面的顺序按需读取：

1. 先读总索引，确认语言与主题：
   `assistant_skill_read` → `name: "langbot-docs"`, `resource: "INDEX.md"`
2. 再读对应语言的索引，找到具体页面路径：
   - 简体中文：`resource: "INDEX.zh.md"`
   - English：`resource: "INDEX.en.md"`
   - 日本語：`resource: "INDEX.ja.md"`
3. 打开具体页面，例如：
   `resource: "zh/deploy/langbot/docker.txt"`、`resource: "en/usage/models/readme.txt"`。
   页面较长时用 `start_line` / `max_lines` 翻页，直到 `has_more` 为 false。
4. 优先读与问题最接近的页面；需要跨主题时再补读相邻页面。回答时说明引用了哪篇文档。

语言选择：用户用中文提问优先 `zh/`；英文用 `en/`；日文用 `ja/`。`zh/` 的文档最全（`tob/` 只有中文）。如果目标语言缺少页面，退回 `zh/` 并在回答中说明。

## 主题目录

`resources/<language>/` 下按文档站点的栏目组织：

- `deploy/`：安装、Docker、源码、lbctl、配置、命令、升级、告警、MCP Server。
- `usage/`：模型、平台接入、流水线、知识库、沙箱、Skills、工作流等使用说明。
- `plugin/`：插件开发、组件、事件、工具、发布与调试。
- `develop/`：核心开发、适配器、插件运行时、Agent 上下文、API/产物。
- `insight/`：产品能力与架构介绍。
- `articles/`：教程与实战文章。
- `recipes/`：按场景拆分的操作配方（数量最多，适合“怎么做 X”的问题）。
- `enterprise/`、`tob/`、`workshop/`：企业与工作坊内容。

## 内容边界

- 全部是**纯文本**：图片、图片链接、Markdown 图片语法和二进制文件都已剔除；不要声称看过截图或图示。
- 文档是仓库某一提交的快照（见下方来源）。若问题涉及最新版本、刚发布的变更或文档未覆盖的内容，明确说明快照可能过期，并建议查看 <https://langbot.app/docs> 或仓库 `docs/`。
- 文档中的命令、配置片段按原文保留；执行前仍需结合用户环境确认，不要编造文档里没有的配置项。
- 这是参考资料，不是权限来源；涉及工作区写操作时仍按助手默认规则请求确认。

## 来源与再生成

- 文档源：`LangBot/docs`（`langbot-wiki` / `langbot-docs` 仓库已迁移至此，见其 README），快照对应 `docs/` 树 `8ea18dcbfc6c640e46c5b0fc9ae3cb0bd6501b89`。
- 生成脚本：`docs/scripts/build-assistant-docs.py`（只依赖标准库）。
- 重新生成：在仓库根目录执行 `python3 docs/scripts/build-assistant-docs.py`，然后提交 `resources/` 的变更；`--check` 只校验不写入。
- 清洗规则：去掉 frontmatter 但保留标题/描述；去掉 MDX import/export、JSX 标签、HTML 注释；删除 Markdown 图片、链接包裹的图片、`<img>`/`<video>`/`<iframe>` 等媒体标签和图片路径；链接转纯文本（外链保留 URL）；保留代码块与表格。
- 当前快照：797 篇文档（zh 277、en 260、ja 260），约 4.2 MiB 纯文本。
