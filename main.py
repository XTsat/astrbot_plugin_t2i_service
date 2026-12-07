"""AstrBot 插件入口：在 AstrBot 进程内提供文转图（text2image）渲染服务。

本插件把上游独立的 ``astrbot-t2i-service``（FastAPI + Playwright）移植进
AstrBot 插件进程，用 aiohttp 暴露**完全一致**的 HTTP 契约，因此 AstrBot 主程序
只需要把 ``t2i_endpoint`` 指向本插件地址即可完成文转图渲染：

* 无需再单独部署一个容器 / 占用一个对外服务端口；
* Chromium 由插件自己管理（可选镜像下载、状态检测、孤儿进程清理）；
* 本机浏览器不可用时，可自动透传到上游公共端点，保证「装上就能用」。

命令：
    /t2i_status   查看服务/浏览器/端点状态
    /t2i_install  安装 Chromium；已装但缺系统库时改为补装系统依赖
    /t2i_test     渲染一张测试卡片，验证链路是否打通
    /t2i_fonts    查看字体目录并渲染字体预览图
    /t2i_restart  重启内嵌 HTTP 服务并释放 Chromium"""

from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path

# 插件目录入 sys.path，保证 t2i_plugin / t2i_core 可导入（AstrBot 以包路径
# data.plugins.<plugin>.main 加载本文件，子模块不一定在 sys.path 中）。
_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

# AstrBot 重载插件只清理 data.plugins.<plugin>.* 模块，而 t2i_plugin / t2i_core 是按
# 顶层包名导入的，会残留在 sys.modules 里：不先清掉，重载后依旧跑旧代码（例如日志
# 注入、错误处理的新逻辑不生效）。
# 代价与对策：t2i_core.metrics 的 Prometheus 指标是进程级注册表单例，重新执行会
# 重复注册——metrics._metric 已改为复用注册表里的同名指标，重载安全。
for _stale in [
    name
    for name in sys.modules
    if name.split(".", 1)[0] in ("t2i_plugin", "t2i_core")
]:
    del sys.modules[_stale]

from astrbot.api import AstrBotConfig, logger  # noqa: E402
from astrbot.api.event import (  # noqa: E402
    AstrMessageEvent,
    MessageChain,
    MessageEventResult,
    filter,
)
from astrbot.api.message_components import Plain  # noqa: E402
from astrbot.api.star import Context, Star  # noqa: E402
from astrbot.core.utils.astrbot_path import (  # noqa: E402
    get_astrbot_plugin_data_path,
)

from t2i_core.logger import (  # noqa: E402
    PREFIX as CORE_LOG_PREFIX,
    reset_logger as reset_core_logger,
    set_logger as set_core_logger,
)
from t2i_core.render import (  # noqa: E402
    Text2ImgRender,
    refresh_playwright_import,
)
from t2i_core.util import cleanup_expired_files  # noqa: E402
from t2i_plugin.browser import (  # noqa: E402
    DONE,
    BrowserManager,
    InstallState,
    deps_install_available,
    playwright_pip_available,
    playwright_pip_spec,
)
from t2i_plugin.card import (  # noqa: E402
    FONT_SPECIMEN_WIDTH,
    build_clarity_sample,
    build_font_specimen,
    build_test_card,
)
from t2i_plugin.config import (  # noqa: E402
    COPY_EXTRA_LABELS,
    DEFAULT_FALLBACK_ENDPOINT,
    MAX_DEVICE_SCALE_FACTOR,
    MAX_QUALITY,
    MIN_DEVICE_SCALE_FACTOR,
    MIN_QUALITY,
    RENDER_TYPES,
    T2IConfig,
    coerce_word_threshold,
    format_copy_kinds_note,
)
from t2i_plugin.copy_extra import (  # noqa: E402
    COPY_EXTRA_KEY,
    FORWARD_PLATFORM,
    build_copy_chains,
    format_copy_text,
    pending_copy_items,
    rendered_as_image,
)
from t2i_plugin.font_web import FontWebApi  # noqa: E402
from t2i_plugin.fonts import (  # noqa: E402
    FONT_FAMILIES,
    FONT_TEMPLATES,
    FontManager,
)
from t2i_plugin.render_web import RenderWebApi  # noqa: E402
from t2i_plugin.server import T2IHttpServer, normalize_render_url  # noqa: E402
from t2i_plugin.template_web import TemplateWebApi  # noqa: E402
from t2i_plugin.templates import (  # noqa: E402
    FONT_PRESET_BY_TEMPLATE,
    SLOT_NAME,
    TemplateGallery,
)

# 历史上会写进用户配置的备用端点，官方已停用；值为空时视为「未自定义」
LEGACY_FALLBACK_ENDPOINTS = {
    "https://t2i.soulter.top/text2img",
    "https://t2i.soulter.top",
}

PLUGIN_NAME = "astrbot_plugin_t2i_service"

INSTALL_PROGRESS_INTERVAL = 20  # 安装进度提示间隔（秒）
INSTALL_PROGRESS_MAX = 8  # 安装进度提示条数上限
INSTALL_POLL_SECONDS = 3
CLEANUP_TICK_SECONDS = 60
# 用户完成过一次手动安装（/t2i_install 或配置页下载开关）后写下这个标记；
# 只有标记存在时，启动才会自动修复缺失的 playwright / 浏览器 / 系统库。
SELF_HEAL_MARKER_NAME = "self_heal_armed"


class T2IServicePlugin(Star):
    """文转图服务：在 AstrBot 进程内把 HTML / Jinja2 模板渲染成图片。

    Chromium 由插件自己管理（可配置镜像下载、状态检测、孤儿进程清理），
    并把 AstrBot 主程序的文转图端点直接指向本进程内的内嵌服务，
    因此不需要再单独部署 astrbot-t2i-service 容器。

    命令：
      /t2i_status   查看服务 / 浏览器 / 端点状态
      /t2i_install  安装 Chromium；已装但缺系统库时改为补装系统依赖
      /t2i_test     渲染一张测试卡片，验证链路是否打通
      /t2i_fonts    查看字体目录并渲染字体预览图
      /t2i_restart  重启内嵌 HTTP 服务并释放 Chromium

    注：AstrBot v3.5.19 之后插件类会被自动识别，无需 @register 装饰器；
    名称/版本/描述来自 metadata.yaml。
    """

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.context = context
        self._raw_config = config if config is not None else {}
        self.settings = T2IConfig.from_raw(dict(self._raw_config))

        self.data_dir = Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME
        self.images_dir = self.data_dir / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.images_dir.mkdir(parents=True, exist_ok=True)

        browsers_path = (
            self.settings.browser.browsers_path or str(self.data_dir / "browsers")
        )
        self.browser_manager = BrowserManager(
            Path(browsers_path),
            download_host=self.settings.browser.download_host,
            executable_path=self.settings.browser.executable_path,
            install_timeout_seconds=self.settings.browser.install_timeout_seconds,
            pip_index_url=self.settings.browser.pip_index_url,
        )

        self.renderer = Text2ImgRender(
            data_dir=str(self.images_dir),
            browsers_path=browsers_path,
            no_sandbox=self.settings.render.no_sandbox,
            concurrency=self.settings.render.concurrency,
            executable_path=self.settings.browser.executable_path or None,
            render_timeout_seconds=self.settings.render.timeout_seconds,
        )

        self.server = T2IHttpServer(
            config=self.settings,
            renderer=self.renderer,
            data_dir=str(self.images_dir),
            browser_manager=self.browser_manager,
        )

        self._closing = False
        # 配置回写串行化：多处状态回写可能并发触发（见 _update_plugin_config）
        self._config_write_lock = asyncio.Lock()
        self._background_tasks: set[asyncio.Task] = set()
        self._cleanup_task: asyncio.Task | None = None
        self.loaded_at = time.time()

        # 字体供给：只往 fonts/ 目录里放文件并生成 fontconfig，不介入渲染逻辑。
        # 下载/上传通过插件页面（views/fonts）的接口完成，配置项只放开关与来源。
        self.fonts = FontManager(
            self.data_dir / "fonts",
            github_proxy=self.settings.fonts.github_proxy,
            upload_limit_mb=self.settings.fonts.upload_limit_mb,
            on_changed=self._on_fonts_changed,
        )
        self.font_web = FontWebApi(
            PLUGIN_NAME,
            self.fonts,
            enabled=self.settings.fonts.enabled,
            specimen=self._render_font_specimen,
        )
        # 在 __init__ 里注册：AstrBot 收集的是插件实例注册过的路由，
        # 视图页面在插件卡片打开时才会被发现，两者都早于 initialize() 的执行时机。
        self.font_web.register(context)

        # 出图清晰度：页面里直接填数字并测试出图，比只给几档预设更容易调到满意
        self.render_web = RenderWebApi(
            PLUGIN_NAME,
            state=self._render_settings_state,
            save=self._save_render_settings,
            preview=self._render_clarity_preview,
        )
        self.render_web.register(context)

        # 模板供给：模板文件仍归 AstrBot 的模板目录管，插件只把选中的那套内容写进
        # 自己的槽位，并把 AstrBot 的「当前模板」指向槽位（详见 t2i_plugin/templates.py）。
        self.templates = TemplateGallery(
            self.data_dir,
            plugin_version=_plugin_version(),
            refresh_minutes=self.settings.templates.refresh_minutes,
        )
        self.template_web = TemplateWebApi(
            PLUGIN_NAME,
            self.templates,
            preview=self._render_template_preview,
            preview_draft=self._render_template_draft,
            apply=self._apply_t2i_template,
            state=self._template_slot_state,
            font_need=self._template_font_need,
        )
        self.template_web.register(context)

    # ------------------------------------------------------------ 生命周期

    async def initialize(self) -> None:
        """插件启用时：清理孤儿进程、启动内嵌服务。"""
        # 核心层不能 import astrbot（独立服务形态要复用它，见 agent-docs/structure.md），
        # 日志出口靠这里注入：把 astrbot.api.logger 交给核心层，渲染/清理日志才和
        # 插件层走同一个宿主 logger；[t2i] 前缀由注入时统一补，核心层消息里不用再写。
        try:
            set_core_logger(logger, CORE_LOG_PREFIX)
        except Exception:  # pragma: no cover - 防御：注入失败不影响启动
            pass
        logger.info(f"[t2i] 插件初始化：数据目录 {self.data_dir}")
        if self.settings.browser.cleanup_orphans:
            try:
                self.browser_manager.cleanup_orphans()
            except Exception as exc:  # pragma: no cover - 防御
                logger.warning(f"[t2i] 清理残留 Chromium 失败：{exc}")

        self._apply_fonts_config()

        self._schedule_self_heal()

        # 先把「渲染时机」写进 AstrBot 主配置：AstrBot 的 t2i 总开关在每条消息处理
        # 时现读，写完即生效；字数阈值被 AstrBot 在启动时缓存，阈值改动要等下次
        # 重启 AstrBot 才按新值生效（配置页的提示里已写明）。
        await self._sync_t2i_output()

        if self.settings.server.enabled:
            ok, message = await self.server.start()
            if not ok:
                logger.error(f"[t2i] 内嵌渲染服务启动失败：{message}")
                await self._warn_stale_endpoint(message)
            else:
                await self._apply_endpoint_config()
                if self.settings.render.prelaunch:
                    self._spawn(self._prelaunch_browser())
        else:
            logger.info("[t2i] 内嵌渲染服务未启用（server.enabled = false）")

        await self._migrate_legacy_fallback_endpoint()
        await self._sync_service_url_field()
        self._warn_open_endpoint()
        self._spawn(self._handle_download_switch())
        self._cleanup_task = asyncio.create_task(self._periodic_maintenance())

    async def terminate(self) -> None:
        """插件停用/重载时：停服务、关浏览器、撤销后台任务。"""
        self._closing = True
        if self._cleanup_task is not None:
            self._cleanup_task.cancel()
            await asyncio.gather(self._cleanup_task, return_exceptions=True)
            self._cleanup_task = None
        self.browser_manager.cancel_install()
        self.fonts.cancel()
        try:
            await self.server.stop()
        except Exception as exc:  # pragma: no cover - 防御
            logger.warning(f"[t2i] 停止内嵌服务失败：{exc}")
        try:
            await self.renderer.terminate()
        except Exception as exc:  # pragma: no cover - 防御
            logger.warning(f"[t2i] 关闭 Chromium 失败：{exc}")
        pending = list(self._background_tasks)
        for task in pending:
            task.cancel()
        # 只 cancel 不等，收尾逻辑会在下一个事件循环周期继续跑，可能撞上已关闭的
        # 服务和已释放的 logger；等它们真正结束完再往下走
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._background_tasks.clear()
        reset_core_logger()
        logger.info("[t2i] 插件已卸载")

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _self_heal_marker_path(self) -> Path:
        return self.data_dir / SELF_HEAL_MARKER_NAME

    def _is_self_heal_armed(self) -> bool:
        """用户是否已经完成过一次安装；只有装过才允许启动自愈。"""
        try:
            if self._self_heal_marker_path().exists():
                return True
        except OSError:  # pragma: no cover - 防御
            pass
        # 浏览器已经在位说明之前装过一次（老版本升级上来也走这条）
        return self.browser_manager.is_installed()

    def _arm_self_heal(self) -> None:
        """记录「已装过一次」，此后启动才自动修复依赖。"""
        path = self._self_heal_marker_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
        except OSError as exc:  # pragma: no cover - 防御
            logger.warning(f"[t2i] 写入自动修复标记失败：{exc}")

    def _schedule_self_heal(self) -> None:
        """启动自检：用户装过一次之后，缺依赖才在后台自动补齐。

        首次安装不自动下载任何东西：Chromium 必须由用户用 ``/t2i_install`` 或
        配置页的「下载 Chromium 浏览器」开关主动装一次；装成功后写标记，此后
        每次启动才会自动修复（容器重建丢失 pip 包 / 系统库 / 浏览器目录）。
        """
        if not self._is_self_heal_armed():
            logger.warning(
                "[t2i] 尚未完成首次安装：请发送 /t2i_install，"
                "或在插件配置里打开「下载 Chromium 浏览器」并保存；"
                "完成一次后，启动时会自动修复缺失的依赖"
            )
            return
        self._arm_self_heal()  # 老版本升级上来：浏览器已在位，补写标记
        self._continue_self_heal()

    def _continue_self_heal(self) -> None:
        """已授权自愈后的启动修复链：pip 包 → 浏览器目录 → 系统库。"""
        if not playwright_pip_available():
            logger.warning(
                f"[t2i] 本地渲染不可用：未安装 {playwright_pip_spec()}"
                "（容器重建/升级镜像后 pip 包会丢失），正在后台自动补装…"
            )
            self._spawn(self._self_heal_playwright())
            return
        manager = self.browser_manager
        if not manager.is_installed():
            if manager.install_state.running:
                return
            logger.warning(
                "[t2i] 浏览器目录缺失（之前装过），正在后台重新安装 Chromium…"
            )
            manager.start_install(install_deps=self.settings.browser.auto_install_deps)
            return
        self._schedule_deps_install()

    async def _self_heal_playwright(self) -> None:
        ok, message = await self.browser_manager.install_playwright_pip()
        if not ok:
            logger.warning(f"[t2i] playwright 自愈失败：{message}")
            return
        if not refresh_playwright_import():
            logger.warning(
                "[t2i] playwright 已补装但重新导入失败；请重启 AstrBot 让本地渲染恢复"
            )
            return
        logger.info("[t2i] playwright 自愈完成，本地渲染已恢复")
        self._continue_self_heal()

    def _schedule_deps_install(self) -> None:
        """启动时若浏览器缺系统库且允许自动补装，就在后台补一次。

        缺库的表现是「浏览器明明装好了，一渲染就崩」，用户通常猜不到是系统依赖
        问题，所以一旦检测到缺库就顺手补上，而不是等渲染失败再排查。
        """
        if not self.settings.browser.auto_install_deps:
            return
        manager = self.browser_manager
        missing = manager.missing_shared_libs()
        if not missing:
            return
        if not deps_install_available():
            logger.warning(
                f"[t2i] Chromium 缺少系统库 {'、'.join(missing)}，"
                "但当前环境无法自动补装（需要 root 与 apt-get/dnf）"
            )
            return
        if manager.start_install_deps():
            logger.warning(
                f"[t2i] Chromium 缺少系统库 {'、'.join(missing)}，已在后台自动补装"
            )

    async def _migrate_legacy_fallback_endpoint(self) -> None:
        """把老配置里写死的停用端点换成当前默认值。

        旧默认端点已无可用后端，升级上来的用户配置里仍留着它，透传必然失败；
        只有原值确实等于老默认值时才改，用户自己填的地址一律不动。
        """
        current = self._raw_config.get("server", {}) if isinstance(self._raw_config, dict) else {}
        stored = current.get("fallback_endpoint") if isinstance(current, dict) else None
        if not isinstance(stored, str) or stored.strip() not in LEGACY_FALLBACK_ENDPOINTS:
            return
        logger.info(
            f"[t2i] 备用端点 {stored} 已停用，自动切换为 {DEFAULT_FALLBACK_ENDPOINT}"
        )
        self.settings.server.fallback_endpoint = DEFAULT_FALLBACK_ENDPOINT
        await self._update_plugin_config(
            {"server": {"fallback_endpoint": DEFAULT_FALLBACK_ENDPOINT}}
        )

    async def _sync_service_url_field(self) -> None:
        """把实际生效的端点地址回写到配置页的「本插件当前地址」。

        「写入的端点地址」默认留空时，用户在配置页看不到插件到底会写入什么，
        只能自己按 host/port 拼；这里把算好的地址显式回写，方便直接抄进
        AstrBot 的「文本转图像服务 API 地址」。该字段只用于展示。
        """
        url = self.settings.resolve_service_url()
        self.settings.endpoint.current_service_url = url
        await self._update_plugin_config({"endpoint": {"current_service_url": url}})

    async def _handle_download_switch(self) -> None:
        """处理配置页的「下载 Chromium」开关。

        配置页只有开关 + 保存，没有按钮，所以把开关当一次性按钮用：读到 ``True``
        就启动下载，下载结束（成功或失败）再把开关写回 ``False``；同时按本地实际
        状态维护 ``chromium_ready``，配置页用它显示浏览器是否已就绪。
        """
        try:
            await self._sync_download_switch_state()
        except Exception as exc:  # pragma: no cover - 后台任务不能把异常抛给事件循环
            logger.warning(f"[t2i] 处理下载开关失败：{exc}")

    async def _sync_download_switch_state(self) -> None:
        installed = self.browser_manager.is_installed()
        if installed:
            self._arm_self_heal()
        await self._update_plugin_config({"browser": {"chromium_ready": installed}})
        if not self.settings.browser.download_chromium:
            return
        if installed:
            logger.info("[t2i] 下载开关已打开，但本地 Chromium 已就绪，只关闭开关")
            await self._update_plugin_config({"browser": {"download_chromium": False}})
            return
        if not playwright_pip_available():
            logger.warning(
                "[t2i] 下载开关已打开，但缺少 Python 包 playwright，正在安装…"
            )
            ok, message = await self.browser_manager.install_playwright_pip()
            if not ok or not refresh_playwright_import():
                logger.warning(f"[t2i] playwright 安装失败：{message}")
                await self._update_plugin_config({"browser": {"download_chromium": False}})
                return
            logger.info("[t2i] playwright 已安装，继续下载 Chromium")
        if self.browser_manager.install_state.running:
            logger.info("[t2i] 已有安装任务在进行，忽略配置页的下载请求")
            return
        if not self.browser_manager.start_install(
            install_deps=self.settings.browser.auto_install_deps
        ):
            logger.warning("[t2i] 配置页触发的 Chromium 下载未能启动")
            await self._update_plugin_config({"browser": {"download_chromium": False}})
            return

        logger.info(
            "[t2i] 已按配置页开关开始下载 Chromium："
            f"{self.browser_manager.download_host_effective() or '默认 CDN'}"
        )
        limit = self.settings.browser.install_timeout_seconds
        waited = 0
        while (
            self.browser_manager.install_state.running
            and waited < limit
            and not self._closing
        ):
            await asyncio.sleep(INSTALL_POLL_SECONDS)
            waited += INSTALL_POLL_SECONDS
        if self._closing:
            return

        state = self.browser_manager.install_state
        done = state.status == DONE
        await self._update_plugin_config(
            {
                "browser": {
                    "download_chromium": False,
                    "chromium_ready": self.browser_manager.is_installed(),
                }
            }
        )
        if done:
            self._arm_self_heal()
            logger.info(
                f"[t2i] 配置页触发的 Chromium 下载完成：{self.browser_manager.find_chromium()}"
            )
            await self._apply_endpoint_config()
        else:
            logger.warning(f"[t2i] 配置页触发的 Chromium 下载未成功：{state.message}")

    async def _update_plugin_config(
        self, changes: dict[str, dict[str, object]]
    ) -> None:
        """把少量状态回写到插件自己的配置文件。

        配置页没有按钮与只读文本控件，只能靠开关 + 保存触发动作、靠字段回写
        展示状态，因此这里集中处理三类回写：下载开关与浏览器就绪状态、备用
        端点迁移、以及供展示用的本插件当前地址。除此之外插件不写自己的配置。
        """
        raw = self._raw_config
        if not isinstance(raw, dict):
            return
        # 启动自愈、下载开关、端点回写可能同时触发：没有锁时两次 save_config_async
        # 会拿各自的快照互相覆盖，磁盘上可能少写一个字段
        async with self._config_write_lock:
            await self._write_config_changes(raw, changes)

    async def _write_config_changes(
        self, raw: dict, changes: dict[str, dict[str, object]]
    ) -> None:
        dirty = False
        for section, values in changes.items():
            target = raw.setdefault(section, {})
            if not isinstance(target, dict):
                continue
            for key, value in values.items():
                if target.get(key) != value:
                    target[key] = value
                    dirty = True
        if not dirty:
            return

        saver_async = getattr(raw, "save_config_async", None)
        saver_sync = getattr(raw, "save_config", None)
        try:
            if callable(saver_async):
                await saver_async()
            elif callable(saver_sync):
                # 老版本 AstrBot 只有同步版本；它写整份配置，别放在事件循环里
                await asyncio.to_thread(saver_sync)
            else:  # 非 AstrBot 运行环境（如测试里的裸 dict）
                logger.debug("[t2i] 配置对象不支持回写，跳过")
                return
        except (OSError, TypeError, ValueError) as exc:
            logger.warning(f"[t2i] 回写插件配置失败：{exc}")
            return
        logger.debug(f"[t2i] 插件配置已回写：{changes}")

    async def _prelaunch_browser(self) -> None:
        if self._closing:
            return
        if not playwright_pip_available() or not self.browser_manager.is_installed():
            return
        ok, detail = await self.server.render_probe(build_test_card(quiet=True))
        if ok:
            logger.info("[t2i] 预热浏览器完成")
        else:
            logger.warning(f"[t2i] 预热浏览器失败：{detail}")

    def _warn_open_endpoint(self) -> None:
        """监听在非环回地址又没设 token 时，明说这等于把渲染器对外开放。

        配置项的 hint 里写了这条，但改 host 的人往往不看 hint；启动日志是必经之路。
        """
        server_cfg = self.settings.server
        if not server_cfg.enabled or server_cfg.auth_token:
            return
        if (server_cfg.host or "") in {"", "127.0.0.1", "localhost", "::1"}:
            return
        logger.warning(
            f"[t2i] 内嵌服务监听 {server_cfg.host}:{server_cfg.port} 但没有设置鉴权 Token，"
            "同网段任何人都能调用渲染接口；建议在插件配置的 server.auth_token 里填一个随机串"
        )

    async def _warn_stale_endpoint(self, reason: str) -> None:
        """服务没起来时，提醒用户 AstrBot 的端点可能还指着本插件。

        上一次运行成功时已经把 ``t2i_endpoint`` 写成了本插件地址；这次端口被占、
        绑不上，AstrBot 仍会往一个死地址发请求，而插件这边只留下一条 error 日志，
        用户看到的只是「文转图坏了」。这里把因果关系明确写出来。
        """
        try:
            current = str(self._read_core_config("t2i_endpoint") or "")
        except Exception as exc:  # pragma: no cover - 防御
            logger.debug(f"[t2i] 读取 t2i_endpoint 失败：{exc}")
            return
        own = self.settings.resolve_service_url()
        if not current or normalize_render_url(current) != normalize_render_url(own):
            return
        logger.warning(
            "[t2i] AstrBot 的文转图端点仍指向本插件"
            f"（{current}），但服务没能启动：{reason}。"
            "在修好端口/权限之前，请在 WebUI 里把「文本转图像服务 API 地址」改回其他端点，"
            "否则文转图会持续失败"
        )

    async def _apply_endpoint_config(self) -> None:
        """按配置把 AstrBot 主程序的 t2i 端点指向本插件（可选）。"""
        if not self.settings.endpoint.auto_configure:
            return
        try:
            endpoint = await self._write_endpoint_to_core_config()
            logger.info(f"[t2i] 已把 AstrBot 文转图端点设置为 {endpoint}")
        except Exception as exc:
            logger.warning(
                f"[t2i] 写入 AstrBot 文转图端点失败（可在 WebUI 手动设置）：{exc}"
            )

    async def _write_endpoint_to_core_config(self) -> str:
        """把端点写进 AstrBot 主配置，返回写入的地址。"""
        endpoint = self.settings.resolve_service_url()
        core_config = self.context.get_config()
        core_config["t2i_endpoint"] = endpoint
        core_config["t2i_strategy"] = "remote"
        await _save_config(core_config)
        return endpoint

    async def _sync_t2i_output(self) -> None:
        """把配置页的「AstrBot 文转图输出」写进 AstrBot 主配置。

        首次运行先沿用 AstrBot 现有设置并打上标记：升级上来的用户本来就有自己的
        开关与阈值，直接用插件默认值覆盖会让文转图突然失效或突然开始出图。
        """
        try:
            core_config = self.context.get_config()
        except Exception as exc:  # pragma: no cover - 防御
            logger.warning(f"[t2i] 读取 AstrBot 配置失败，跳过文转图输出设置：{exc}")
            return
        output = self.settings.output
        if not output.core_synced:
            output.enabled = bool(core_config.get("t2i", False))
            output.word_threshold = coerce_word_threshold(
                core_config.get("t2i_word_threshold")
            )
            await self._update_plugin_config(
                {
                    "output": {
                        "enabled": output.enabled,
                        "word_threshold": output.word_threshold,
                        "core_synced": True,
                    }
                }
            )
            logger.info(
                "[t2i] 首次读取文转图输出设置，已沿用 AstrBot 现有开关"
                f"（{'开' if output.enabled else '关'}）与阈值（{output.word_threshold} 字）"
            )
            return
        changed: list[str] = []
        if bool(core_config.get("t2i", False)) != output.enabled:
            core_config["t2i"] = output.enabled
            changed.append("t2i")
        if coerce_word_threshold(
            core_config.get("t2i_word_threshold")
        ) != output.word_threshold:
            core_config["t2i_word_threshold"] = output.word_threshold
            changed.append("t2i_word_threshold")
        if not changed:
            return
        try:
            await _save_config(core_config)
        except Exception as exc:
            logger.warning(f"[t2i] 写入 AstrBot 文转图输出设置失败：{exc}")
            return
        logger.info(f"[t2i] 已按配置页更新 AstrBot 文转图输出：{', '.join(changed)}")

    async def _periodic_maintenance(self) -> None:
        """周期性清理过期图片 + 释放闲置 Chromium。"""
        while not self._closing:
            await asyncio.sleep(CLEANUP_TICK_SECONDS)
            if self._closing:
                break
            try:
                storage = self.settings.storage
                lifetime = storage.image_lifetime_hours * 3600
                await asyncio.to_thread(
                    cleanup_expired_files,
                    str(self.images_dir),
                    lifetime,
                    storage.max_files or None,
                    (storage.max_total_mb * 1024 * 1024) or None,
                )
            except Exception as exc:  # pragma: no cover - 防御
                logger.debug(f"[t2i] 清理过期图片失败：{exc}")
            try:
                await self.renderer.close_idle(
                    self.settings.render.idle_timeout_seconds
                )
            except Exception as exc:  # pragma: no cover - 防御
                logger.debug(f"[t2i] 释放闲置 Chromium 失败：{exc}")

    # ------------------------------------------------------------ 字体供给

    def _apply_fonts_config(self) -> None:
        """接管字体配置。Chromium 只在启动时读取字体环境，所以必须早于渲染。"""
        if not self.settings.fonts.enabled:
            logger.info("[t2i] 字体供给未启用（fonts.enabled = false）")
            return
        try:
            if self.fonts.apply_env():
                logger.info(f"[t2i] 字体目录已接管：{self.fonts.fonts_dir}")
            else:
                logger.warning("[t2i] 字体配置生成失败，渲染将只使用系统字体")
        except OSError as exc:
            logger.warning(f"[t2i] 初始化字体目录失败：{exc}")

    async def _on_fonts_changed(self) -> None:
        """字体增删后的收尾：刷新配置，必要时重启 Chromium 重新枚举字体。"""
        if self._closing:
            return
        if self.settings.fonts.enabled:
            self.fonts.apply_env()
        if not self.settings.fonts.restart_browser_on_change:
            logger.info("[t2i] 字体已更新；未开启自动重启，下次启动渲染时生效")
            return
        try:
            await self.renderer.terminate()
            logger.info("[t2i] 字体已更新，渲染进程已重启以加载新字体")
        except Exception as exc:  # noqa: BLE001 - 重启失败不该打断下载流程
            logger.warning(f"[t2i] 重启渲染进程失败：{exc}")

    async def _render_font_specimen(
        self,
        families: list[str],
        scale: str = "normal",
        text: str = "",
        weights: str = "both",
        factor: float | None = None,
    ) -> tuple[bool, str]:
        """渲染字体预览卡片，返回（是否成功, 图片路径或错误信息）。

        ``factor`` 是页面直接填的像素倍数，给了就以它为准（档位不够用时能试
        1.7、2.3 这种中间值）；没给则用 ``scale`` 档位。
        """
        return await self.server.render_probe(
            build_font_specimen(families, text, weights),
            width=FONT_SPECIMEN_WIDTH,
            scale=None if factor else scale,
            factor=factor,
        )

    # ------------------------------------------------------------ 出图清晰度

    def _render_settings_state(self) -> dict[str, object]:
        """面板「出图清晰度」栏要显示的当前值与可调范围。"""
        render = self.settings.render
        return {
            "default_type": render.default_type,
            "default_quality": render.default_quality,
            "quality_floor": render.quality_floor,
            "device_scale_factor": render.device_scale_factor,
            "external_device_scale_factor": render.external_device_scale_factor,
            "full_page": render.full_page,
            "force_type": render.force_type,
            # 面板显示「实际会用的质量」：AstrBot 固定发 40，真正落盘的是抬完下限的值
            "effective_quality": self._effective_quality(),
            "types": list(RENDER_TYPES),
            "ranges": {
                "device_scale_factor": {
                    "min": MIN_DEVICE_SCALE_FACTOR,
                    "max": MAX_DEVICE_SCALE_FACTOR,
                    "step": 0.1,
                },
                "external_device_scale_factor": {
                    "min": MIN_DEVICE_SCALE_FACTOR,
                    "max": MAX_DEVICE_SCALE_FACTOR,
                    "step": 0.1,
                },
                "quality": {"min": MIN_QUALITY, "max": MAX_QUALITY, "step": 1},
            },
        }

    async def _save_render_settings(
        self,
        factor: float,
        quality_floor: int,
        default_quality: int,
        default_type: str,
        full_page: bool,
        external_factor: float,
    ) -> dict[str, object]:
        """把清晰度、质量、格式与整页开关写回插件配置，并立即对后续出图生效。

        改完要让 ``self.settings`` 与 HTTP 服务手里的那份配置一起更新，否则要等
        重启才生效；服务只读这几个字段，原地改最省事。
        """
        render = self.settings.render
        render.device_scale_factor = factor
        render.external_device_scale_factor = external_factor
        render.quality_floor = quality_floor
        render.default_quality = default_quality
        render.default_type = default_type
        render.full_page = full_page
        server_render = self.server.config.render
        server_render.device_scale_factor = factor
        server_render.external_device_scale_factor = external_factor
        server_render.quality_floor = quality_floor
        server_render.default_quality = default_quality
        server_render.default_type = default_type
        server_render.full_page = full_page
        await self._update_plugin_config(
            {
                "render": {
                    "device_scale_factor": factor,
                    "external_device_scale_factor": external_factor,
                    "quality_floor": quality_floor,
                    "default_quality": default_quality,
                    "default_type": default_type,
                    "full_page": full_page,
                }
            }
        )
        logger.info(
            f"[t2i] 出图参数已更新：{default_type.upper()} · {factor:g}x"
            f"（外部调用 {external_factor:g}x）"
            f" · 质量下限 {quality_floor} · 默认质量 {default_quality}"
            f" · full_page={'开' if full_page else '关'}"
        )
        return self._render_settings_state()

    async def _render_clarity_preview(
        self,
        factor: float,
        quality: int,
        *,
        shot_type: str = "jpeg",
        full_page: bool = True,
    ) -> tuple[bool, str]:
        """按给定参数测试出图，供面板直观比较清晰度、质量与格式。"""
        return await self.server.render_probe(
            build_clarity_sample(factor, quality, shot_type),
            factor=factor,
            quality=quality,
            shot_type=shot_type,
            full_page=full_page,
        )

    def _installed_family_names(self) -> list[str]:
        """已安装字体在文件里自称的家族名，页面预览与命令预览都用它。"""
        names: list[str] = []
        for item in self.fonts.list_installed():
            for name in item.get("families", []):
                text = str(name)
                if text and text not in names:
                    names.append(text)
        return names

    # ------------------------------------------------------------ 模板供给

    async def _render_template_preview(self, name: str) -> tuple[bool, str]:
        """渲染一张模板预览图，返回（是否成功, 图片路径或错误信息）。"""
        try:
            template = await asyncio.to_thread(self.templates.render_text, name)
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            return False, f"读取模板失败：{exc}"
        return await self.server.render_template_probe(
            template, self.templates.sample_data()
        )

    async def _render_template_draft(self, content: str) -> tuple[bool, str]:
        """渲染编辑器里还没保存的正文，返回（是否成功, 图片路径或错误信息）。

        变量与正式预览、真实出图都用同一套样例数据，否则「看着没问题、发出去变形」
        会更难查。
        """
        # 草稿里也可能写着 assets/xxx，渲染前同样要内联
        return await self.server.render_template_probe(
            self.templates.inline_assets(content), self.templates.sample_data()
        )

    async def _apply_t2i_template(self, name: str) -> dict[str, object]:
        """把模板写进本插件的槽位，并让 AstrBot 真的用它来渲染。

        模板名（``t2i_active_template``）会被 AstrBot 的流水线在启动时缓存，插件拿不
        到重建流水线的入口，所以只有「名字还没指向槽位」时才需要重启一次；之后换模板
        只改槽位文件内容，而模板内容是每次渲染现读的，立刻就生效。
        """
        result = await asyncio.to_thread(self.templates.apply, name)
        endpoint = self.settings.resolve_service_url()
        core_config = self.context.get_config()
        wrote: list[str] = []
        if core_config.get("t2i_active_template") != SLOT_NAME:
            core_config["t2i_active_template"] = SLOT_NAME
            wrote.append("t2i_active_template")
        # 模板只在远程渲染策略下参与渲染；端点也要指着本插件，否则模板根本没机会被读到
        if core_config.get("t2i_strategy") != "remote":
            core_config["t2i_strategy"] = "remote"
            wrote.append("t2i_strategy")
        if core_config.get("t2i_endpoint") != endpoint:
            core_config["t2i_endpoint"] = endpoint
            wrote.append("t2i_endpoint")
        if wrote:
            await _save_config(core_config)
            logger.info(
                f"[t2i] 已应用模板 {name} 到槽位 {SLOT_NAME}，写入配置：{', '.join(wrote)}"
            )
        return {
            **result,
            "wrote": wrote,
            "restart_required": "t2i_active_template" in wrote or "t2i_strategy" in wrote,
            "endpoint": endpoint,
            "current": self._read_core_config("t2i_active_template"),
            "output_enabled": self._read_core_flag("t2i"),
        }

    def _template_font_need(self, name: str) -> dict[str, object]:
        """模板想用的那套字体装没装，页面据此在应用前提示一句。

        字体功能关掉时直接返回空：页面不该为一个用不上的功能弹窗。
        """
        preset = FONT_PRESET_BY_TEMPLATE.get(name, "")
        if not preset or not self.settings.fonts.enabled:
            return {}
        template = FONT_TEMPLATES.get(preset)
        if template is None:  # pragma: no cover - 预设写错时只是不提示
            logger.debug(f"[t2i] 模板 {name} 指向的字体预设 {preset} 不存在")
            return {}
        installed = self.fonts.installed_by_family()
        missing = [
            key for key in template.families if not self.fonts.family_installed(key, installed)
        ]
        try:
            declared = self.templates.describe(name).get("font_families") or []
        except (OSError, ValueError, UnicodeDecodeError):
            declared = []
        originals = self.fonts.canonical_originals([str(item) for item in declared])
        original_missing = self.fonts.missing_originals(originals)
        return {
            "preset": preset,
            "label": template.name_en or template.name,
            "families": list(template.families),
            "family_names": [FONT_FAMILIES[key].name for key in template.families],
            "missing": missing,
            "missing_names": [FONT_FAMILIES[key].name for key in missing],
            "approx_mb": round(sum(FONT_FAMILIES[key].approx_mb for key in missing), 1),
            "original_names": originals,
            "original_missing": original_missing,
            # 原版装了、或者替代字体装了，都算够用，不再弹窗
            "installed": not (original_missing and missing),
        }

    async def _template_slot_state(self) -> dict[str, object]:
        """页面用的槽位状态：AstrBot 当前模板是不是槽位、槽位里装的是哪一套。"""
        try:
            source = await asyncio.to_thread(self.templates.applied_source)
        except OSError as exc:  # pragma: no cover - 防御：磁盘异常只影响高亮
            logger.debug(f"[t2i] 比对模板槽位内容失败：{exc}")
            source = ""
        current = self._read_core_config("t2i_active_template")
        return {
            "name": SLOT_NAME,
            "active": current == SLOT_NAME,
            "current": current,
            "source": source,
            "strategy": self._read_core_config("t2i_strategy"),
            "endpoint": self._read_core_config("t2i_endpoint"),
            "service": self.settings.resolve_service_url(),
            "output_enabled": self._read_core_flag("t2i"),
        }

    # ---------------------------------------------------- 可复制内容补发

    def _event_core_config(self, event: AstrMessageEvent) -> dict:
        """取该会话所属配置档案的 AstrBot 配置，配置档案功能未启用时退回默认配置。"""
        try:
            return self.context.get_config(event.unified_msg_origin)
        except (AttributeError, KeyError, TypeError, ValueError):
            return self.context.get_config()

    @filter.on_decorating_result()
    async def on_decorating_result(self, event: AstrMessageEvent) -> None:
        """落图前记下回复里值得复制的片段，等消息真的以图片发出后再补发。"""
        if self.settings.output.copy_extra == "off":
            return
        try:
            items = pending_copy_items(
                event,
                self._event_core_config(event),
                self.settings.output.copy_kinds,
            )
        except Exception as exc:  # pragma: no cover - 钩子异常不能打断发送流程
            logger.warning(f"[t2i] 提取可复制内容失败：{exc}")
            return
        if items:
            event.set_extra(COPY_EXTRA_KEY, items)

    @filter.after_message_sent()
    async def on_after_message_sent(self, event: AstrMessageEvent) -> None:
        """原回复确实变成了图片时，把落图前挑出的可复制片段补发出去。

        图片本身不动（片段仍在图里），这里只额外发一条：默认 QQ 合并转发消息。
        """
        items = event.get_extra(COPY_EXTRA_KEY)
        if not items:
            return
        event.set_extra(COPY_EXTRA_KEY, None)
        # 渲染失败会退化成发文字，这时原消息里本来就能复制，补发只会重复一遍
        if not rendered_as_image(event.get_result()):
            return
        mode = self.settings.output.copy_extra
        platform = event.get_platform_name()
        chains = build_copy_chains(
            items, mode, self_id=event.get_self_id(), platform_name=platform
        )
        for chain in chains:
            try:
                await event.send(chain)
            except Exception as exc:  # pragma: no cover - 补发失败不影响主消息
                logger.warning(f"[t2i] 补发可复制内容失败：{exc}")
                # 合并转发依赖 QQ 协议端；失败时退回一条普通文本，内容别丢
                if mode == "merged" and platform == FORWARD_PLATFORM:
                    try:
                        await event.send(MessageChain([Plain(format_copy_text(items))]))
                    except Exception as fallback_exc:  # pragma: no cover - 防御
                        logger.warning(f"[t2i] 退回普通文本仍失败：{fallback_exc}")
                return

    # -------------------------------------------------------------- 状态信息

    def _status_payload(self) -> dict:
        # status() 每次都要全目录 rglob 一遍，原先连调三次 = 9 次扫描；
        # 这里取一次共享
        font_stats = self.fonts.status()
        return {
            "plugin_name": PLUGIN_NAME,
            "plugin_version": _plugin_version(),
            "plugin_uptime": round(time.time() - self.loaded_at, 1),
            "server": {
                "enabled": self.settings.server.enabled,
                "running": self.server.running,
                "endpoint": self.server.endpoint,
                "requests": self.server.requests_served,
                "fallback_used": self.server.fallback_used,
                "last_error": self.server.last_error,
            },
            "browser": self.browser_manager.status(),
            "self_heal": {
                "armed": self._is_self_heal_armed(),
                "marker": str(self._self_heal_marker_path()),
            },
            "renderer": {
                "connected": self.renderer.is_browser_connected(),
                "concurrency": self.settings.render.concurrency,
                "idle_timeout": self.settings.render.idle_timeout_seconds,
                "timeout_seconds": self.settings.render.timeout_seconds,
                "device_scale_factor": self.settings.render.device_scale_factor,
            },
            "endpoint": {
                "auto_configure": self.settings.endpoint.auto_configure,
                "target": self.settings.resolve_service_url(),
                "astrbot_t2i_endpoint": self._read_core_config("t2i_endpoint"),
                "astrbot_t2i_strategy": self._read_core_config("t2i_strategy"),
                "astrbot_t2i_enabled": self._read_core_flag("t2i"),
            },
            "output": {
                "enabled": self.settings.output.enabled,
                "word_threshold": self.settings.output.word_threshold,
                "copy_extra": self.settings.output.copy_extra,
                "copy_kinds": list(self.settings.output.copy_kinds),
                # AstrBot 主配置里的实际值：阈值改完要重启 AstrBot 才会被流水线读走
                "astrbot_t2i_enabled": self._read_core_flag("t2i"),
                "astrbot_word_threshold": self._read_core_config("t2i_word_threshold"),
            },
            "fonts": {
                "enabled": self.settings.fonts.enabled,
                "dir": str(self.fonts.fonts_dir),
                "families": font_stats["families"],
                "files": font_stats["files"],
                "total_text": font_stats["total_text"],
                "env_active": font_stats["env_active"],
            },
            "templates": {
                # 模板名被 AstrBot 流水线缓存，这里只是用户当前选中的名字
                "slot": SLOT_NAME,
                "active_template": self._read_core_config("t2i_active_template"),
            },
        }

    def _effective_quality(self) -> int:
        """AstrBot 请求实际会用的 JPEG 质量。

        AstrBot 每次固定发 quality=40，所以真实落盘的是「40 抬到下限」后的值；
        默认质量只在请求没带质量时才用得上。显示必须按这条链路算，否则配置页
        写着默认质量 80 时状态里会显示 80、实际却是 70。
        """
        render = self.settings.render
        if render.quality_floor <= 0:
            return render.default_quality
        return max(render.default_quality, render.quality_floor)

    def _render_output_note(self) -> str:
        """自检卡片上展示实际生效的输出参数，别让用户对着硬编码文案猜。"""
        render = self.settings.render
        if render.default_type == "png":
            # png 无损，质量参数不参与，写出来只会让人以为调它有用
            return (
                f"PNG · 无损"
                f" · {render.device_scale_factor:g}x"
                f" · full_page={'开' if render.full_page else '关'}"
            )
        return (
            f"{render.default_type.upper()} · quality {self._effective_quality()}"
            f" · {render.device_scale_factor:g}x"
            f" · full_page={'开' if render.full_page else '关'}"
        )

    def _read_core_config(self, key: str) -> str:
        try:
            return str(self.context.get_config().get(key, ""))
        except Exception:  # pragma: no cover - 防御
            return ""

    def _read_core_flag(self, key: str) -> bool:
        try:
            return bool(self.context.get_config().get(key, False))
        except Exception:  # pragma: no cover - 防御
            return False

    def _status_text(self) -> str:
        payload = self._status_payload()
        server = payload["server"]
        browser = payload["browser"]
        renderer = payload["renderer"]
        endpoint = payload["endpoint"]
        output = payload["output"]
        fonts = payload["fonts"]
        self_heal = payload["self_heal"]

        if browser["installed"]:
            chromium = f"已安装（{Path(browser['chromium_path']).name}）"
        else:
            chromium = "未安装"
        if not browser["installed"]:
            deps = "装好 Chromium 后检查"
        elif browser["missing_libs"]:
            deps = f"缺少 {'、'.join(browser['missing_libs'])}"
        else:
            deps = "齐全"
        lines = [
            "【文转图服务状态】",
            f"内嵌服务：{'运行中' if server['running'] else '未运行'}"
            f"（{server['endpoint']}）",
            f"累计请求：{server['requests']} 次；透传备用端点 {server['fallback_used']} 次",
            f"Python playwright：{'已安装' if browser['pip_playwright'] else '未安装'}",
            f"自动修复：{'已启用' if self_heal['armed'] else '未启用（首次请手动安装）'}",
            f"Chromium：{chromium}",
            f"系统依赖：{deps}",
            f"浏览器进程：{browser['processes']} 个，占用 {browser['process_memory_mb']} MB",
            f"浏览器连接：{'已连接' if renderer['connected'] else '空闲/未启动'}",
            f"输出参数：{self._render_output_note()}"
            f"（清晰度与质量越大越清楚，图片也越大）",
            f"插件浏览器目录：{browser['browsers_path']}",
            f"安装任务：{browser['install']['status']} - {browser['install']['message']}",
            f"渲染字体：{fonts['families']} 个家族 / {fonts['files']} 个文件"
            f"（{fonts['total_text']}，{'已接管' if fonts['env_active'] else '未生效'}）",
            f"AstrBot 文转图端点：{endpoint['astrbot_t2i_endpoint'] or '（未设置）'}"
            f"（策略：{endpoint['astrbot_t2i_strategy'] or '未知'}，"
            f"输出开关：{'开' if endpoint['astrbot_t2i_enabled'] else '关'}，"
            f"字数阈值：{output['astrbot_word_threshold'] or output['word_threshold']} 字）",
            f"可复制内容补发：{_copy_extra_label(output['copy_extra'])}"
            f"{format_copy_kinds_note(output['copy_kinds'])}",
        ]
        if browser["pip"]["status"] != "idle":
            lines.append(
                f"依赖自愈：{browser['pip']['status']} - {browser['pip']['message']}"
            )
        if browser["deps"]["status"] != "idle":
            lines.append(
                f"依赖补装：{browser['deps']['status']} - {browser['deps']['message']}"
            )
        if server["last_error"]:
            lines.append(f"最近错误：{server['last_error']}")
        if not browser["pip_playwright"]:
            if self_heal["armed"]:
                lines.append("提示：启动时会自动补装 playwright；若持续失败请重装插件")
            else:
                lines.append("提示：首次使用请发送 /t2i_install 或重装插件安装 playwright")
        elif not browser["installed"]:
            lines.append(
                "提示：发送 /t2i_install 安装 Chromium，"
                "或在插件配置里打开「下载 Chromium 浏览器」并保存"
            )
        elif browser["missing_libs"]:
            lines.append("提示：Chromium 缺少系统运行库，发送 /t2i_install 可自动补装")
        return "\n".join(lines)

    # ---------------------------------------------------------------- 命令

    @filter.command("t2i_status")
    async def cmd_status(self, event: AstrMessageEvent):
        """查看文转图服务与 Chromium 状态。"""
        yield event.plain_result(self._status_text())

    def _install_plan(self) -> str:
        """决定 /t2i_install 该做什么：装浏览器、只补系统库，还是什么都不用做。"""
        manager = self.browser_manager
        if not manager.is_installed():
            return "install"
        return "deps" if manager.missing_shared_libs() else "none"

    def _install_progress_text(self, state_name: str) -> str:
        """任务已在跑时回报当前进度，而不是只丢一句「已有任务在进行中」。"""
        state = getattr(self.browser_manager, state_name)
        label = "补装系统依赖" if state_name == "deps_state" else "安装 Chromium"
        return (
            f"已有任务在进行：正在{label}，已用时 {state.elapsed:.0f}s｜{state.message}\n"
            "继续为你推送进度…"
        )

    def _install_result_text(self, state: InstallState, state_name: str) -> str:
        if state.status != DONE:
            return f"❌ 安装未成功：{state.message}"
        if state_name == "deps_state":
            return f"✅ {state.message}\n可以发送 /t2i_test 验证渲染效果。"
        return (
            f"✅ {state.message}\n浏览器路径：{self.browser_manager.find_chromium()}\n"
            "可以发送 /t2i_test 验证渲染效果。"
        )

    def _install_hint(self) -> str:
        """渲染失败时补一句「现在能做什么」：正在补装就给进度，否则给下一步动作。"""
        manager = self.browser_manager
        if manager.deps_state.running:
            return (
                f"\n\n系统依赖正在补装（已用时 {manager.deps_state.elapsed:.0f}s）："
                f"{manager.deps_state.message}\n补装完成后再试一次即可。"
            )
        if manager.install_state.running:
            return f"\n\nChromium 正在安装（已用时 {manager.install_state.elapsed:.0f}s），完成后重试。"
        if manager.is_installed() and manager.missing_shared_libs():
            if deps_install_available():
                return "\n\n可发送 /t2i_install 自动补装系统依赖。"
            return (
                "\n\n补装需要 AstrBot 进程为 root 且容器内有 apt-get/dnf；"
                "也可手动执行 `playwright install-deps chromium`。"
            )
        return ""

    async def _follow_install(
        self, event: AstrMessageEvent, state_name: str
    ) -> AsyncIterator[MessageEventResult]:
        """轮询安装状态并推送进度；日志尾巴里就是用户最关心的下载/安装进度。"""
        manager = self.browser_manager
        limit = self.settings.browser.install_timeout_seconds
        started = time.time()
        sent = 0
        while True:
            state = getattr(manager, state_name)
            if not state.running:
                break
            await asyncio.sleep(INSTALL_POLL_SECONDS)
            state = getattr(manager, state_name)
            if not state.running:
                break
            waited = time.time() - started
            if waited > limit:
                break
            if sent >= INSTALL_PROGRESS_MAX:
                continue
            if waited < (sent + 1) * INSTALL_PROGRESS_INTERVAL:
                continue
            sent += 1
            tail = "\n".join(state.log_tail[-2:])
            yield event.plain_result(
                f"安装中…已用时 {waited:.0f}s｜{state.message}"
                + (f"\n{tail}" if tail else "")
            )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("t2i_install")
    async def cmd_install(self, event: AstrMessageEvent):
        """安装 Chromium；浏览器已就绪但缺系统库时改为补装系统依赖。"""
        if not playwright_pip_available():
            yield event.plain_result("未检测到 Python 包 playwright，正在安装…")
            ok, message = await self.browser_manager.install_playwright_pip()
            if not ok or not refresh_playwright_import():
                yield event.plain_result(
                    f"❌ playwright 安装失败：{message}\n"
                    "请重装本插件（会自动安装 requirements.txt），"
                    "或在 AstrBot 环境执行 `pip install playwright`。"
                )
                return
            yield event.plain_result("playwright 已安装，继续安装 Chromium…")
        manager = self.browser_manager
        if manager.install_state.running or manager.deps_state.running:
            running_state = "deps_state" if manager.deps_state.running else "install_state"
            yield event.plain_result(self._install_progress_text(running_state))
            async for progress in self._follow_install(event, running_state):
                yield progress
            state = getattr(manager, running_state)
            if state.status == DONE:
                self._arm_self_heal()
            yield event.plain_result(self._install_result_text(state, running_state))
            return

        plan = self._install_plan()
        if plan == "none":
            self._arm_self_heal()
            yield event.plain_result(
                f"Chromium 已安装且系统依赖齐全：{manager.find_chromium()}\n"
                "如需强制重装，请删除插件数据目录下的 browsers 文件夹后重试。"
            )
            return

        if plan == "deps":
            if not deps_install_available():
                yield event.plain_result(
                    "❌ Chromium 缺少系统运行库："
                    f"{'、'.join(manager.missing_shared_libs())}\n"
                    "自动补装需要 AstrBot 进程为 root 且容器内有 apt-get/dnf；"
                    "请手动执行 `playwright install-deps chromium`。"
                )
                return
            manager.start_install_deps()
            yield event.plain_result(
                f"Chromium 已安装，但缺少系统运行库："
                f"{'、'.join(manager.missing_shared_libs())}\n正在自动补装…"
            )
            state_name = "deps_state"
        else:
            manager.start_install(install_deps=self.settings.browser.auto_install_deps)
            yield event.plain_result(
                "已开始安装 Chromium…\n"
                f"下载源：{manager.download_host_effective() or '默认 CDN'}\n"
                f"安装目录：{manager.browsers_path}"
            )
            state_name = "install_state"

        async for progress in self._follow_install(event, state_name):
            yield progress

        state = getattr(manager, state_name)
        if state.status == DONE:
            self._arm_self_heal()
        if state.status == DONE and state_name == "install_state":
            await self._apply_endpoint_config()
        yield event.plain_result(self._install_result_text(state, state_name))

    @filter.command("t2i_test")
    async def cmd_test(self, event: AstrMessageEvent):
        """渲染一张测试卡片，验证文转图链路是否正常。"""
        payload = self._status_payload()
        html = build_test_card(
            quiet=False,
            server_running=payload["server"]["running"],
            endpoint=payload["server"]["endpoint"],
            chromium_installed=payload["browser"]["installed"],
            chromium_path=payload["browser"]["chromium_path"],
            renderer_connected=payload["renderer"]["connected"],
            render_note=self._render_output_note(),
        )
        started = time.perf_counter()
        ok, detail = await self.server.render_probe(html)
        elapsed = time.perf_counter() - started
        if ok:
            yield event.image_result(detail)
            yield event.plain_result(f"渲染成功，用时 {elapsed * 1000:.0f} ms")
        else:
            yield event.plain_result(f"渲染失败：{detail}{self._install_hint()}")

    @filter.command("t2i_fonts")
    async def cmd_fonts(
        self, event: AstrMessageEvent
    ) -> AsyncIterator[MessageEventResult]:
        """查看字体目录，并渲染一张字体预览图。"""
        status = self.fonts.status()
        enabled = self.settings.fonts.enabled
        lines = [
            "【渲染字体】",
            f"状态：{'已启用' if enabled else '已关闭（fonts.enabled = false）'}",
            f"目录：{status['dir']}",
            f"已装：{status['families']} 个家族 · {status['files']} 个文件 · "
            f"{status['total_text']}",
            f"fontconfig：{'已接管' if status['env_active'] else '未生效'}"
            f"；fc-cache：{'可用' if status['fc_cache'] else '不可用'}",
            "下载预置字体、按链接下载、上传字体：WebUI 插件详情页的「文转图服务面板」页面",
        ]
        yield event.plain_result("\n".join(lines))

        names = self._installed_family_names()
        if not enabled or not names:
            return
        ok, detail = await self._render_font_specimen(names[:16])
        if ok:
            yield event.image_result(detail)
        else:
            yield event.plain_result(f"❌ 字体预览渲染失败：{detail}{self._install_hint()}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("t2i_restart")
    async def cmd_restart(self, event: AstrMessageEvent):
        """重启内嵌服务并释放 Chromium。"""
        try:
            await self.renderer.terminate()
        except Exception as exc:  # pragma: no cover - 防御
            logger.warning(f"[t2i] 关闭 Chromium 失败：{exc}")
        if not self.settings.server.enabled:
            yield event.plain_result(
                "内嵌服务未启用（server.enabled = false），已释放 Chromium。"
            )
            return
        ok, message = await self.server.restart()
        if ok:
            yield event.plain_result(f"✅ 内嵌服务已重启：{self.server.endpoint}")
        else:
            yield event.plain_result(f"❌ 重启失败：{message}")


def _copy_extra_label(mode: str) -> str:
    """状态文本里显示补发方式的中文名。"""
    return COPY_EXTRA_LABELS.get(mode, COPY_EXTRA_LABELS["merged"])


def _plugin_version() -> str:
    """从 metadata.yaml 读插件版本（唯一版本源，见 agent-docs/changelog.md）。

    不在代码里手写版本常量：手写值会与 metadata.yaml 漂移，
    状态卡片和 WebUI 页面就会显示错误版本号。
    """
    try:
        import yaml

        data = yaml.safe_load(
            (_PLUGIN_DIR / "metadata.yaml").read_text(encoding="utf-8")
        )
    except (OSError, ImportError, ValueError):
        return ""
    version = data.get("version") if isinstance(data, dict) else None
    return str(version) if version else ""


async def _save_config(core_config) -> None:
    """持久化 AstrBot 配置：新版有 async 版本，旧版回退到同步写入。"""
    save_async = getattr(core_config, "save_config_async", None)
    if save_async is not None:
        await save_async()
    else:  # pragma: no cover - 旧版 AstrBot 兼容
        core_config.save_config()
