# 代码规范

> 本文件是 [`../AGENTS.md`](../AGENTS.md) 的细则页：技术栈与依赖、插件骨架、命名、类型、注释、日志、错误处理、并发、回复与权限，以及指令注册与配置读取的写法。
> 不在自动注入范围内，需要时用 `read` 打开。

---

## 技术栈与依赖

- **Python 3.11+**（本仓库 `.python-version`、`pyproject.toml` 的 `requires-python` 与 CI 均为 3.11。模板正文要求 3.12，那是 AstrBot ≥ v4.14.7 的运行环境口径；本项目已在 3.11 上跑通全部测试，升级解释器是独立任务，不要顺带改）
- **AstrBot API**：`astrbot.api.star`（`Context`、`Star`）、`astrbot.api.event`（`filter`、`AstrMessageEvent`）、`astrbot.api`（`AstrBotConfig`、`logger`）、`astrbot.api.web`（`json_response`、`error_response` 等）、`astrbot.core.utils.astrbot_path.get_astrbot_plugin_data_path`
- **依赖管理**：声明**三处同步**——`requirements.txt`（插件运行时）、`requirements-standalone.txt`（独立服务）、`pyproject.toml`（开发/工具）；复杂依赖优先**惰性 import**（在方法内 import，未安装时插件仍能加载并给出提示）
- **浏览器**：`playwright==1.64.1` 固定版本——Playwright 的版本与浏览器构建目录（`chromium-1248`）绑定，改动前先看 [`ENV-REPORT.md`](../docs/ENV-REPORT.md) 的实测数据
- **插件层可依赖 AstrBot 运行时自带的包**：`aiohttp`、`jinja2`、`pydantic`、`typing_extensions`。**不要**在 `requirements.txt` 里重复声明它们，也不要为了它们写降级分支
- **禁止引入**：不引入与原功能无关的依赖；非必要不新增 `requirements.txt` 声明
- **日志库**：唯一来源是 `from astrbot.api import logger`（AstrBot 官方插件文档要求「使用 `astrbot.api` 的 logger，而不是 `logging` 模块」）。**禁止** `import logging` / `logging.getLogger(...)` / `logging.basicConfig(...)`，也禁止 `loguru` 等第三方日志库、禁止把日志库写进 `requirements.txt`。理由与分层项目的写法见下文「日志」

## 插件骨架

```python
from __future__ import annotations

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star

from t2i_plugin.config import T2IConfig

PLUGIN_NAME = "astrbot_plugin_t2i_service"
CLEANUP_TICK_SECONDS = 60


class T2IServicePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.context = context
        self.settings = T2IConfig.from_raw(dict(config or {}))

    @filter.command("t2i_status")
    async def cmd_status(self, event: AstrMessageEvent):
        yield event.plain_result(self._status_text())
```

- 入口是 `Star` 子类，`__init__` 收 `Context` 与 `AstrBotConfig`。
- **本项目不使用 `@register` 装饰器**：AstrBot v3.5.19 之后插件类会被自动识别，名称/版本/描述一律来自 `metadata.yaml`；插件版本也**不在代码里手写常量**，需要展示时从 `metadata.yaml` 读取（见 [`changelog.md`](changelog.md)）。
- 命令用 `@filter.command(...)` 扁平注册（本项目不使用指令组）；管理类命令加 `@filter.permission_type(filter.PermissionType.ADMIN)`。

## 命名约定

| 元素 | 约定 |
|------|------|
| 模块级常量 | `UPPER_SNAKE`（`PLUGIN_NAME`、`CLEANUP_TICK_SECONDS`） |
| 私有方法 | `_` 前缀 + `snake_case`（`_status_payload`、`_apply_endpoint_config`） |
| Web API 方法 | `page_` 前缀（`page_list`、`page_upload`；面板接口在 `t2i_plugin/font_web.py`、`render_web.py`、`template_web.py` 注册） |
| 命令方法 | `cmd_` 前缀（`cmd_status`、`cmd_install`） |
| 类名 | `PascalCase`（`T2IServicePlugin`、`BrowserManager`、`T2IHttpServer`） |
| 文件名 | `snake_case`（`browser.py`、`_conf_schema.json`） |

## 类型与语法

- Python 3.11 现代联合类型写法（`dict | None`、`list[dict]`、`tuple[str, str]`）
- 函数签名**必须完整类型注解**（参数 + 返回类型）；`yield` 返回结果的方法标注返回类型（本项目现有写法 `AsyncIterator[MessageEventResult]`，新写的也可用 `AsyncGenerator[MessageEventResult, None]`；现有命令方法尚未全部补齐，新增的必须补）
- 禁止 `Any` 作为类型注解（除非调用方签名强制要求）
- 禁止 `# type: ignore`（无理由的类型作弊）

## 注释规范

- **注释只写 non-obvious reason**：解释「为什么这么做」，而不是「做了什么」（代码本身应自文档化）
  - 坏：`# 设置超时时间为30秒`（代码已写 `timeout = 30`）
  - 好：`# 插件目录入 sys.path，因为 AstrBot 以包路径加载 main.py，子模块不一定可导入`
- **禁止残留 intermediate attempts**：不保留被注释掉的旧代码、TODO 但未完成的方案、调试输出
- 方法级 docstring 用中文说明用途/参数/返回（仅对 `_` 开头私有方法可省略，如果用途足够明显）
- 代码分区用 `# ---- 分区名 ----` 分隔条（`main.py` 已按此组织：状态信息 / 命令 / 生命周期）

## 日志

- **日志来源唯一**：`from astrbot.api import logger`。**禁止** `import logging` / `logging.getLogger(...)`（含「SDK 缺失时退回标准库」这类降级分支），**禁止** `loguru` 等第三方库——它按调用位置路由到 `astrbot.plugin.<插件名>`，自建 logger 会让插件详情页的独立日志等级与筛选失效。
- **存量同样受检**：老代码、fork 带进来的代码没有豁免。`tools/sync-check.sh <项目路径>` 会扫全仓 `.py`（跳过 `.git`、`__pycache__`、`venv`/`.venv`、`node_modules`、`site-packages`、`build`/`dist`），要求至少一处 `from astrbot.api import logger`，且全仓没有 `import logging` / `logging.getLogger(` / `loguru`；输出「代码」栏为 `❗日志存量` 即不合格，与版本落后无关。改到哪一段就迁哪一段，直到该栏变 ✅。
- **要脱离 AstrBot 单测的层**：留一个可注入出口——`t2i_core/logger.py` 的 `get_logger()` / `set_logger()`，由 `main.py` 注入 AstrBot logger，未注入时写 stderr 兜底。`tests/test_logging_policy.py` 用一条 AST 测试守住「全仓无 `import logging` / `loguru`」。
- 统一 `logger.info/warning/error`，**必须带 `[t2i]` 前缀**（后台安装任务用 `[t2i-install]`）；核心层的消息不带前缀，由 `main.py` 注入时统一补 `[t2i] `
- 错误信息带 emoji 前缀（`❌`、`⚠️`）
- 精确捕获异常类型（`asyncio.TimeoutError`、`OSError`、`ValidationError`），禁止空 `except: pass`（除非注释说明理由）
- 异常分类记录：ValueError/ValidationError = 非法参数，OSError = 文件/IO 错误，`PlaywrightNotInstalledError` = 环境未就绪；单条失败不影响主流程
- 高频轮询（清理、连接检测）用 `logger.debug`，不要用 `info` 刷屏

## 错误处理与防御性编程

- 面对不会按预期工作的输入必须优雅 fallback：配置缺项 → 默认值；浏览器没装 → 透传 `fallback_endpoint`
- 外部 IO 必须 try/except 并记录日志，**不允许静默吞异常**
- 配置值防御式校验：`max(1, int(...))`、端口范围校验、`(TypeError, ValueError)` → 默认值
- 降级链路必须清晰：内嵌渲染 → 透传备用端点 → 明确报错；每级都要能在 `/t2i_status` 里看到

## 并发

- 异步方法使用 `async/await`，**禁止阻塞事件循环**
- 渲染并发由 `asyncio.Semaphore(concurrency)` 控制（`t2i_core/render.py`），每个并发对应一个 Chromium 页面；不要在别处另起渲染通道绕过它
- 阻塞动作（文件清理、磁盘扫描、子进程安装）走 `asyncio.to_thread` 或子进程
- 后台任务（安装、周期清理）必须能被 `_closing` 一类标志在插件卸载时终止，避免卸载后还在跑

## 回复消息

- 统一 `yield event.plain_result(...)`
- 用户可读输出用中文 + emoji 图标风格，长文本按行拼接（见 `_status_text`）

## 权限控制

- 管理类命令加 `@filter.permission_type(filter.PermissionType.ADMIN)`
- `/t2i_install`（下载约 200 MB）与 `/t2i_restart`（重启服务）已按本条收紧为 ADMIN；`/t2i_status`、`/t2i_test`、`/t2i_fonts` 仍是全员可用（只读或自检）。
- **新增命令凡涉及下载、重启、写配置的，必须直接加 ADMIN**；再收紧存量命令属于用户可见的行为变更，需要先在提交说明里提出并由用户确认。

## 指令注册

本项目五条命令扁平注册（不使用指令组）：

```python
@filter.command("t2i_status")
async def cmd_status(self, event: AstrMessageEvent):
    """查看文转图服务与 Chromium 状态。"""
    yield event.plain_result(self._status_text())
```

## 事件监听

`main.py` 的「可复制内容补发」分节用两个被动钩子处理「回复被 AstrBot 渲染成图片后，图里的链接/配置复制不了」：

- `@filter.on_decorating_result()`（`on_decorating_result`）：落图前判定这条结果会不会被渲染，会的话把值得复制的片段挂到 `event` extra 上。
- `@filter.after_message_sent()`（`on_after_message_sent`）：确认原消息确实变成了图片（渲染失败退化成文字时不补发），再按 `output.copy_extra` 补发：`merged` 在 QQ（aiocqhttp）上发合并转发消息（`Node`），其它平台或发送失败时退化成一条普通文本；`single` 一条普通文本；`separate` 每项一条；`off` 不补发。图片本身不改，片段仍保留在图里。

新增其他监听器时参考下面的写法：

```python
@filter.event_message_type(filter.EventMessageType.ALL)
async def on_message(
    self, event: AstrMessageEvent
) -> AsyncGenerator[MessageEventResult, None]:
    # 不 yield 结果时返回类型标注 -> None
    ...
```

> 监听器同样受「并发」一节约束：它起的后台任务要能被 `_closing` 一类标志在插件卸载时终止。

## 命令表格式（README 中呈现）

| 命令 | 权限 | 说明 |
|------|------|------|
| `/t2i_status` | 全部 | 查看服务地址、浏览器状态、渲染统计与端点配置 |
| `/t2i_install` | 管理员 | 下载并安装 Chromium |
| `/t2i_test` | 全部 | 渲染自检卡片并回图 |
| `/t2i_fonts` | 全部 | 查看字体目录并回字体预览图 |
| `/t2i_restart` | 管理员 | 重启内嵌渲染服务 |

## 配置读取模式

```python
# 唯一入口：AstrBotConfig → 嵌套 dataclass
self.settings = T2IConfig.from_raw(dict(config or {}))

# 业务代码读具体字段，不到处 config.get(...)
concurrency = self.settings.render.concurrency
```

`T2IConfig` 的默认值必须与 `_conf_schema.json` 一致，`tests/test_plugin_config.py` 守这条；回写例外与配置分段见 [`config.md`](config.md)。

## 测试

- 全量：`python -m pytest tests -q`
- 只跑插件层：`python -m pytest tests/test_plugin_*.py -q`
- 语法自检：`python -m compileall -q main.py t2i_core t2i_plugin service tests`（CI 也跑这一步）
- 插件层测试会 import AstrBot（`astrbot.api.*`），环境里没有 AstrBot 时整组失败——这不是代码问题；用 [`ENV-REPORT.md`](../docs/ENV-REPORT.md) 里的容器基线跑。
- 涉及真实渲染（浏览器、镜像源、下载）的改动，至少手工跑一次 `tools/envlab/render_baseline.py` 或容器内的集成脚本，并把关键数字写进提交说明。
- 本项目**没有 ruff 配置**，不要引入格式化提交；保持与周边代码的既有风格一致即可。
