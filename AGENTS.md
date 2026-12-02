# AGENTS.md — AstrBot 插件模板

> 本文件是任何 AI 编码代理（agent）进入 **AstrBot 插件项目** 时的**必读入口**：身份、必须遵守的硬规则、细则索引。规范正文按主题外置在 `docs/`，**动手前按索引读对应页**（不在自动注入范围内，用 `read` 打开）。
> 适用项目：`astrbot_plugin_*` 命名的 AstrBot 插件（Python）。
>
> **模板版本**：v0.3.2（2026-12-03） —— 本行标记本文件对应的 `astrbot-plugin` 模板版本。回填项目内容时**不要改动本行**；只有从上游合并到新版本时才把它更新为合并到的版本。
> **来源**：本文件是 [agent-templates](https://github.com/XTsat/agent-templates) 的 `templates/astrbot-plugin/AGENTS.md` 副本，最新版见该仓库 `main` 分支。
> 用户说「更新 AGENTS」时：拉取来源模板最新版 → 跑上游 `tools/sync-check.sh <本项目路径>` 拿缺失清单（版本号一致 ≠ 正文齐全，核对同目录 `check-anchors.txt`）→ 与本地逐节比对（**含 `docs/` 各细则页**）→ 合并（保留本项目已回填的插件名、命令前缀、目录结构与项目特有约定）→ 展示 diff 与改动清单，等用户确认后落盘，并把头部「模板版本」改为合并到的版本。**`docs/` 必须整个带走**——缺页 = 那一类规则静默失效。**禁止整文件覆盖**。
>
> **本项目（已回填）**：`astrbot_plugin_t2i_service`「文转图服务」——把 [`astrbot-t2i-service`](https://github.com/AstrBotDevs/astrbot-t2i-service)（FastAPI + Playwright）移植进 AstrBot 进程，用 aiohttp 暴露与上游完全一致的 `/text2img` 契约；同一仓库保留独立服务（Docker/FastAPI）形态。与模板口径的落地差异：Python **3.11**（非 3.12）、**不用 `@register`**（版本取自 `metadata.yaml`）、分层是 `t2i_plugin/` + `t2i_core/`（非 `core/`/`utils/`/`domain/`）、数据目录用 `get_astrbot_plugin_data_path()`、Web API 方法用 `page_` 前缀。第 7–8 章的文档与提交流程原样适用。

---

## 1. 项目概览

AstrBot 插件是 `Star` 子类 + 装饰器（指令、事件监听、过滤器）。模板默认新项目优先单文件、复杂再分层；**本项目已定型为分层多文件，不再回退单文件风格**：`main.py` 只做生命周期、命令与钩子，`t2i_plugin/` 是 AstrBot 适配层，`t2i_core/` 是可独立部署的渲染核心。文件清单、目录树与新增代码落点见 [`docs/structure.md`](docs/structure.md)。

对外能力：AstrBot 主程序把 `t2i_endpoint` 指向本插件监听的地址，即可渲染 HTML/Jinja2 模板，不需要再单独部署容器；渲染、存储、指标都来自移植过来的核心层，插件层只负责 AstrBot 生命周期适配。

## 2. 目录结构与架构

两种架构风格的取舍、各层职责、新增常量与配置项的落点见 [`docs/structure.md`](docs/structure.md)。硬约束：

- 依赖方向单向：`main.py → t2i_plugin/* → t2i_core/*`；`t2i_core/` **禁止** import `astrbot`、`t2i_plugin`、`main`，`t2i_plugin/` 不 import `main.py`。
- **双形态不能坏**：插件模式（`main.py` + aiohttp）与独立服务模式（`service/main.py` + FastAPI）共用 `t2i_core`，对外 HTTP 契约以 [`docs/APIS.md`](APIS.md) 为准，**只允许存在一份**；插件层新增能力前先问「独立服务模式会不会因此坏掉」。

## 3. 技术栈与依赖

Python **3.11+**（本仓库 `.python-version`、`pyproject.toml` 的 `requires-python` 与 CI 均为 3.11；模板对 3.12 的要求不适用，升级解释器属独立任务，不在文档合并里顺带做）。依赖声明**三处同步**：`requirements.txt`（插件运行时）、`requirements-standalone.txt`（独立服务）、`pyproject.toml`（开发/工具）。复杂依赖惰性 import（`playwright` 不在模块顶层导入）；AstrBot 运行时自带的包（`aiohttp`、`jinja2`、`pydantic`）不重复声明；禁止无关依赖，禁止把日志库写进 `requirements.txt`。细则见 [`docs/code.md`](docs/code.md)。

## 4. 核心代码规范

硬规则（不可让步，细则见 [`docs/code.md`](docs/code.md)）：

- **日志唯一来源** `from astrbot.api import logger`：禁止 `import logging` / `logging.getLogger(...)`（含「SDK 缺失时退回标准库」这类降级分支），禁止 `loguru` 等第三方日志库。每条必须带 `[t2i]` 前缀（后台安装任务用 `[t2i-install]`）。`t2i_core/` 不绑定日志库：模块内取 `get_logger()`，由 `main.py` 注入 AstrBot 的 logger，未注入时落 stderr；`tests/test_logging_policy.py` 守住这条。
- **版本不手写**：不使用 `@register`（插件类自动识别），插件名/版本/描述来自 `metadata.yaml`，运行时读取，代码里不写版本常量。
- **类型**：函数签名全量注解；禁止 `Any`；禁止 `# type: ignore`。
- **并发**：禁止阻塞事件循环；渲染并发只走 `t2i_core/render.py` 的 `asyncio.Semaphore`，文件清理、磁盘扫描、子进程等重活走 `asyncio.to_thread` 或子进程。
- **视图**：页面对后端只走 bridge，禁止裸 `fetch` / `new EventSource`（沙箱 iframe 里必然 401）。
- **错误**：外部 IO 必须 try/except 并记录日志；禁止静默吞异常、禁止空 `except: pass`；降级链路（内嵌渲染 → 透传备用端点 → 明确报错）每一级都要能在 `/t2i_status` 里看到。

命名（Web API 方法 `page_` 前缀、命令方法 `cmd_` 前缀）、注释、错误处理与降级、并发写法、回复消息、权限、指令注册示例、配置读取模式：见 [`docs/code.md`](docs/code.md)；视图细则见 [`docs/views.md`](docs/views.md)；PR 描述另见 [`docs/notes.md`](docs/notes.md)。

## 5. 配置与数据文件

- `metadata.yaml` 的字段、`category` 市场分类、改动后的同步动作：见 [`docs/metadata.md`](docs/metadata.md)。
- `_conf_schema.json` 的字段格式、分组与折叠、默认值：见 [`docs/config.md`](docs/config.md)。本项目顶层八段：`server` / `render` / `browser` / `endpoint` / `output` / `storage` / `fonts` / `templates`。
- **schema 是扁平字典**：顶层 key 即配置项 key，禁止 `fields` / `schemaVersion` 之类自造外壳——套错外壳 = 一个配置项都不生成，也不报错。
- **配置只从一个入口读**：`T2IConfig.from_raw(...)` 产出嵌套 dataclass，业务代码读 `self.settings.render.concurrency`，不到处 `self.config.get(...)`；`T2IConfig` 的默认值必须与 `_conf_schema.json` 一致（`tests/test_plugin_config.py` 守）。
- **用户数据只能落插件数据目录** `get_astrbot_plugin_data_path() / PLUGIN_NAME`；**禁止写进插件自身目录**——更新/重装会覆盖插件目录，数据直接丢。
- 新增或修改配置项必须**三处同步**：`_conf_schema.json` + `t2i_plugin/config.py` + README 配置表。
- 插件配置默认只读；只有 `browser.download_chromium` / `browser.chromium_ready`、`endpoint.current_service_url`、`output.core_synced`、面板「出图清晰度」六项这四处回写，别处不要再加（清单与理由见 [`docs/config.md`](docs/config.md) 的「本项目：回写例外」）。
- 依赖新版才有的字段或能力（如 `views` 的 ChatUI target）时，必须在 `metadata.yaml` 的 `astrbot_version` 写下限——旧版对未知字段**静默忽略**，填了不生效且不报错。

## 6. 指令注册与命令清单

本项目不使用指令组，五条命令扁平注册：`/t2i_status`、`/t2i_install`（管理员）、`/t2i_test`、`/t2i_fonts`、`/t2i_restart`（管理员）；另有 `on_decorating_result` / `after_message_sent` 两个被动钩子负责「文转图回复里可复制内容的补发」。注册示例与 README 命令表格式见 [`docs/code.md`](docs/code.md)。硬约束：**管理类命令必须加** `@filter.permission_type(filter.PermissionType.ADMIN)`——新增涉及下载、重启、写配置的命令直接加；收紧存量命令属于用户可见的行为变更，先在提交说明里提出并由用户确认。

## 7. 文档维护规范（强制）

**未同步 `README.md` 与 `CHANGELOG.md` = 任务未完成。** 细则按主题外置，动手前读对应页：

| 你要做的事 | 先读 |
|---|---|
| 写 / 改 `CHANGELOG.md`（流程、写作视角、版本号时机） | [`docs/changelog.md`](docs/changelog.md) |
| CHANGELOG 分组格式、加粗、破坏性标记、老版本折叠 | [`docs/changelog-format.md`](docs/changelog-format.md) |
| 写 / 改 `README.md`（写作视角、表头与四大板块、双语） | [`docs/readme.md`](docs/readme.md) |
| 写 / 改 `metadata.yaml`（`category` 分类等） | [`docs/metadata.md`](docs/metadata.md) |
| 写 / 改 `_conf_schema.json`（字段、分组折叠） | [`docs/config.md`](docs/config.md) |
| 写 / 改 `views/`（bridge、沙箱、配色、i18n） | [`docs/views.md`](docs/views.md) |
| 写代码（命名、日志、并发、指令、配置读取、测试） | [`docs/code.md`](docs/code.md) |
| 定目录结构、分层、新文件放哪 | [`docs/structure.md`](docs/structure.md) |
| 写 PR 描述 | [`docs/notes.md`](docs/notes.md) |
| 提交信息（type / scope / subject / 正文 / 粒度）、版本号与验证 | [`docs/commit.md`](docs/commit.md) |
| 收尾自查（每次改动 / 提交前 / 按需） | [`docs/checklist.md`](docs/checklist.md) |

本项目落地补充：中文版 `README.md` 是权威源、英文版单向跟随；`CHANGELOG.md` 现存 `## 1.0.0` 段是首个版本的遗留写法（无日期、含「变更（相对上游）」这类开发者视角），**不改历史**；`docs/APIS.md`、`docs/ENV-REPORT.md`、`docs/standalone/` 是插件文档与上游原文，不属本模板细则页。

**多会话并行**：改 `CHANGELOG.md` / `README.md` 这类共享文件前必须先读取当前内容，只做定位式追加，**严禁整文件覆盖**（会盖掉他人条目）。完整协议见 [`docs/changelog.md`](docs/changelog.md) 的「多会话并行开发」节——**该文件缺失时本句只是残缺提醒，协议本身失效**（上表任一文件缺失同理，`docs/` 须整个带走）。

## 8. 提交与发布流程

- **提交前必须先向用户展示**：待提交文件清单 + `git diff --stat` + **2–3 个候选提交标题**（注明侧重并标出推荐项），用户选定后才 commit。
- **只有用户明确要求时才 commit**；**禁止自动推送**：commit 后停手汇报，不得顺势 push；推送须复述用户本轮原话、展示待推提交（hash + 标题）与目标分支/tag，取得本轮确认后才推；授权一次性，不延续（确认 commit ≠ 授权 push）。
- **版本号只在准备发布时递增**：日常提交不碰 `metadata.yaml` 的 `version`；一次发版汇总多个提交后才确认版本号，并把 README 徽章、i18n 等辅助位置同步到同一新号（发版一致性：`metadata.yaml` version = CHANGELOG 新版本段号 = `git tag vX.Y.Z`）。
- 提交信息的内容标准（各 type 用法、scope、subject 长度、正文与 footer、提交粒度、正反例）、SemVer 档位与提交前验证命令见 [`docs/commit.md`](docs/commit.md)。本项目验证命令：`python -m pytest tests -q` 与 `python -m compileall -q main.py t2i_core t2i_plugin service tests`；**没有 ruff 配置**，不要引入格式化提交。

## 9. 最终检查清单

三档清单（每次改动完成时 / 提交前 / 按需）见 [`docs/checklist.md`](docs/checklist.md)。每次收尾至少自查三条：日志来源只有 `astrbot.api`、README 与 CHANGELOG 已同步、`python -m compileall -q ...` 与 `python -m pytest tests -q` 无错。
