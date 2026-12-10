# 目录结构与架构

> 本文件是 [`../AGENTS.md`](../AGENTS.md) 的细则页：核心文件清单、项目目录树、架构风格与各层职责、新增代码落点、双形态约束。
> 不在自动注入范围内，需要时用 `read` 打开。

---

## 核心文件清单

| 文件 / 目录 | 必选 | 职责 |
|------|------|------|
| `main.py` | ✅ | Star 插件入口：生命周期、5 个命令、周期清理、端点写入、落图前后的两个钩子 |
| `metadata.yaml` | ✅ | 插件元数据（name/version/author/desc/repo/astrbot_version/tags），**唯一版本源** |
| `_conf_schema.json` | ✅ | WebUI 配置 Schema（`server` / `render` / `browser` / `endpoint` / `output` / `storage` / `fonts` / `templates` 八段） |
| `README.md` + `README_en.md` | ✅ | 用户文档，中文版为权威源 |
| `CHANGELOG.md` | ✅ | 变更日志 |
| `LICENSE` + `NOTICE` | ✅ | Apache-2.0；`NOTICE` 记录上游基底与移植说明，**不可删** |
| `requirements.txt` | ✅ | 插件模式运行时依赖（当前只有固定版本的 `playwright`） |
| `t2i_plugin/` | ✅ | 插件适配层：`config` / `browser` / `server` / `card` / `fonts` / `font_web` / `render_web` / `templates` / `template_web` / `copy_extra` / `plugin_templates/`（随插件发布的转图模板） |
| `t2i_core/` | ✅ | 渲染核心（自上游移植）：`render` / `api` / `storage` / `metrics` / `util` / `logger`，**零 AstrBot 依赖** |
| `service/main.py` | ✅ | 独立服务（FastAPI）入口；插件模式下不执行 |
| `tests/` | ✅ | pytest 套件（核心层 + 插件层），CI 主线 |
| `.astrbot-plugin/i18n/` | 可选 | 元数据与页面 i18n（`zh-CN.json` / `en-US.json`），已存在 |
| `views/` | 可选 | 插件内嵌页面（AstrBot 自动发现 `views/<名字>/index.html`）；当前只有 `fonts/`（「文转图服务面板」：概览 / T2i 模板 / 对接项目三栏切换） |
| `docs/` | 可选 | 插件自己的文档：接口文档（`APIS.md`）、环境基线（`ENV-REPORT.md`）、上游原文（`standalone/`）、文档配图（`assets/`）。**模板细则页不在 `docs/`，在 `agent-docs/`** |
| `agent-docs/` | ✅ | **模板细则页**（随模板复制而来，不是项目文档）：`structure` / `code` / `config` / `metadata` / `views` / `changelog` / `changelog-format` / `commit` / `readme` / `notes` / `checklist` / `llm` / `llm-tools`；项目自己的额外文档另放 `docs/` |
| `tools/envlab/` | 可选 | 环境基线与抓图脚本，非运行时依赖 |
| `pyproject.toml` | 可选 | 开发/独立服务依赖与 pytest 配置 |
| `requirements-standalone.txt` | 可选 | 独立服务额外依赖 |
| `Dockerfile` + `.github/workflows/` | 可选 | 独立服务镜像与「测试 + 发布镜像」CI |
| `logo.png` | ✅ | AstrBot 的图标文件名固定为 `logo.png`，同时用作 WebUI 插件图标与 README 头部图标 |
| `uv.lock` | ⚠️ 滞后 | 当前与依赖声明不同步，**不作为安装依据**；需要时重新生成 |

## 项目结构

本仓库是 `astrbot-t2i-service` 的 fork，仓库根目录**本身就是**插件目录；部署时整仓放入 AstrBot 的 `data/plugins/astrbot_plugin_t2i_service`（目录名必须等于 `metadata.yaml` 的 `name`）。

```
astrbot_plugin_t2i_service/
├── main.py                 # Star 插件入口（命令 / 生命周期）
├── metadata.yaml           # 插件元数据（唯一版本源）
├── _conf_schema.json       # 插件配置 Schema
├── CHANGELOG.md
├── README.md / README_en.md
├── LICENSE / NOTICE
├── requirements.txt        # 插件模式依赖
├── requirements-standalone.txt
├── pyproject.toml
├── t2i_plugin/             # 插件适配层（AstrBot 相关逻辑只出现在这里与 main.py）
│   ├── config.py           # 配置模型：AstrBotConfig → 嵌套 dataclass
│   ├── browser.py          # Chromium 检测 / 下载 / 孤儿清理 / 进程扫描
│   ├── server.py           # aiohttp 内嵌服务，对齐上游 /text2img 契约
│   ├── copy_extra.py       # 文转图回复里可复制内容的提取与补发排版
│   └── card.py             # 状态卡片 / 自检卡片 HTML
├── t2i_core/               # 渲染核心（零 AstrBot 依赖）
│   ├── render.py           # Playwright 渲染、截图参数、模板引擎
│   ├── api.py              # 上游 FastAPI 应用（独立服务模式）
│   ├── storage.py          # 本地 / S3 图片存储
│   ├── metrics.py          # Prometheus 指标
│   ├── logger.py           # 可注入的 logger 出口（未注入时落 stderr）
│   └── util.py             # 文件命名、过期清理
├── service/main.py         # 独立服务入口（uvicorn）
├── .astrbot-plugin/i18n/   # zh-CN.json / en-US.json
├── views/fonts/            # 「文转图服务面板」视图
├── tests/
├── docs/
│   ├── APIS.md             # 对外 HTTP 契约（唯一一份）
│   ├── ENV-REPORT.md       # 环境基线实测
│   ├── standalone/         # 上游 README / MONITORING 原文
│   └── assets/             # 文档配图
├── agent-docs/             # 模板细则页（结构 / 代码 / 配置 / 视图 / 提交 / …）
└── tools/envlab/           # 环境基线脚本与抓图
```

## 架构倾向

AstrBot 插件有两种主流架构风格，**新建项目时二选一，全程保持一致**：

| 风格 | 适用场景 |
|---|---|
| **单文件** | 逻辑简单（< 1500 行） |
| **分层多文件** | 逻辑复杂，需模块化 |

**本项目已选定分层多文件，并在整个生命周期内保持不变**（`main.py` 已 >500 行，且核心层要与独立服务共用，**不要再往单文件风格回退**）。

**分层多文件的通用口径**（新建项目时参考）：依赖方向严格单向 `main.py → core → utils / domain`，`domain` 不依赖任何人；新增常量放 `domain/constants.py`，禁止散落硬编码。

**本项目的实际分层**（与上面的通用口径对应关系）：

```
main.py ──► t2i_plugin/{config,browser,card,server,fonts,font_web,render_web,templates,template_web,copy_extra} ──► t2i_core/{render,storage,metrics,util,logger,api}
service/main.py ────────────────────────────────────► t2i_core
```

- `t2i_core/` 是移植层，**禁止** import `astrbot`、`t2i_plugin`、`main`（唯一例外是文档字符串里提到上游）。破坏这条就等于砍掉独立服务形态，`tests/test_api.py`、`test_metrics.py` 也会一起失效。核心层的日志因此不绑定任何库：模块里 `logger = get_logger()`（`t2i_core/logger.py`），插件模式由 `main.py` 注入 `astrbot.api.logger`，独立服务模式无人注入时落到内置 stderr 出口。
- `t2i_plugin/` 允许 import `t2i_core`，但**不 import `main.py`**（避免循环）。
- 只有 `main.py` 接触 AstrBot API（`astrbot.api.*`、`astrbot.core.utils.astrbot_path`）。

### 新增代码落点

| 新增内容 | 落点 |
|------|------|
| 聊天命令 / 生命周期钩子 | `main.py`（命令方法按要求分节注释） |
| 配置项 | `t2i_plugin/config.py` 的 dataclass 字段 + `_conf_schema.json` + README 配置表 |
| 浏览器供给（检测、下载、清理） | `t2i_plugin/browser.py` |
| 卡片用的 HTML 片段 | `t2i_plugin/card.py` |
| 字体下载/上传/fontconfig 供给 | `t2i_plugin/fonts.py` |
| 面板的字体 Web API | `t2i_plugin/font_web.py` |
| 面板的出图清晰度 Web API（读写清晰度/质量/格式/整页、测试出图） | `t2i_plugin/render_web.py` |
| 面板的模板 Web API | `t2i_plugin/template_web.py` |
| 转图模板清单 / 新建编辑删除 / 应用 / 预览缓存 | `t2i_plugin/templates.py`（用户目录、插件自带目录与内置目录三处模板合并、新建与保存用户模板、显示名与删除、槽位模板写入、预览图缓存） |
| 随插件发布的转图模板 | `t2i_plugin/plugin_templates/*.html` + `plugin_templates/assets/`（文件名即模板名，面板来源显示为「插件」；模板里按 `assets/文件名` 引用图片，读模板时内联成 data URI；同名的以用户副本为准，其次以插件自带为准） |
| 面板页面（插件内嵌页面） | `views/fonts/`（一个页面，tab 切换「概览」「T2i 模板」「对接项目」，「对接项目」栏里再用二级 tab 显示上游项目名；栏位切换按 DOM 里的 tab/panel 配对自动接管，加栏位只改 HTML，不要再拆视图；配色只跟随桥写到 `<html data-theme>` 的浅/深色，文案一律走 `views.fonts.*` 的 i18n（旧 WebUI 兼容键 `pages.fonts.*` 同步写），不在 JS 里写死中文；视图的通用规则见 [`views.md`](views.md)） |
| 转图回复里可复制内容的提取与补发排版 | `t2i_plugin/copy_extra.py`（钩子的注册与发送在 `main.py`） |
| HTTP 契约、鉴权、失败透传 | `t2i_plugin/server.py` |
| 渲染与截图行为、模板处理 | `t2i_core/render.py` |
| 图片存储与过期 | `t2i_core/storage.py`、`t2i_core/util.py` |
| 监控指标 | `t2i_core/metrics.py` |

## 双形态约束

任何改动都必须让两种形态同时成立，且 HTTP 契约**只能有一份**：

| 形态 | 入口 | 服务实现 | 浏览器 |
|---|---|---|---|
| 插件（默认） | `main.py` | `t2i_plugin/server.py`（aiohttp） | 插件自己管理，装在插件数据目录 |
| 独立服务 | `service/main.py` | `t2i_core/api.py`（FastAPI） | 镜像内 Playwright 自带 |

- 对外接口（`POST /text2img/generate`、`GET /text2img/data/{id}`、`GET /healthz`）以 [`APIS.md`](../docs/APIS.md) 为准；AstrBot 客户端会自行把 endpoint 补成 `.../text2img` 再拼 `/generate`，**不要**在插件层私自改路径或请求/响应结构。
- 插件层新增能力时，先问一句「独立服务模式会不会因此坏掉」；会坏就下沉到 `t2i_core` 或做成可选。
