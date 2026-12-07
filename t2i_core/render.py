from __future__ import annotations

import asyncio
import importlib
import os
import re
import time
from pathlib import Path
from typing import Literal

from jinja2.sandbox import SandboxedEnvironment
from pydantic import BaseModel
from typing_extensions import TypedDict

from .logger import get_logger as _get_logger
from .metrics import (
    BROWSER_CONNECTED,
    BROWSER_CONTEXTS,
    BROWSER_RESTARTS,
    BROWSER_STARTS,
    RENDER_ACTIVE_PAGES,
    RENDER_DURATION,
    RENDER_IN_PROGRESS,
    RENDER_OUTPUT_BYTES,
    RENDER_REQUESTS,
    RENDER_VIEWPORT_PIXELS,
)
from .util import generate_data_path

logger = _get_logger()

try:  # playwright 未安装时仍然允许插件加载并提示用户安装
    from playwright._impl._errors import TargetClosedError
    from playwright.async_api import (
        Browser,
        BrowserContext,
        Page,
        Playwright,
        async_playwright,
    )

    PLAYWRIGHT_AVAILABLE = True
except ModuleNotFoundError:  # pragma: no cover - 取决于运行环境
    Browser = BrowserContext = Page = Playwright = object  # type: ignore[misc,assignment]
    async_playwright = None  # type: ignore[assignment]

    class TargetClosedError(Exception):  # type: ignore[no-redef]
        """playwright 缺失时的占位异常。"""

    PLAYWRIGHT_AVAILABLE = False


class PlaywrightNotInstalledError(RuntimeError):
    """Python 包 playwright 或 Chromium 浏览器不可用。"""


class RenderTimeoutError(RuntimeError):
    """单次渲染超过兜底超时。

    超时后的 page/context 处于未知状态，一律不可复用：调用方拿到这个异常时，
    渲染器已经把浏览器整个重建过，下一次请求是干净的。
    """


def refresh_playwright_import() -> bool:
    """重新尝试导入 playwright，成功返回 True。

    模块顶部的 import 是进程级的：插件加载时缺包会把 ``PLAYWRIGHT_AVAILABLE``
    永久钉成 False，即使随后由自愈逻辑装上包也不会自己恢复。首次渲染前再尝试
    一次导入，让「启动后补装」不需要重启 AstrBot 就能生效。
    """
    global PLAYWRIGHT_AVAILABLE, TargetClosedError
    global Browser, BrowserContext, Page, Playwright, async_playwright

    if PLAYWRIGHT_AVAILABLE:
        return True
    importlib.invalidate_caches()
    try:
        from playwright._impl._errors import TargetClosedError as _TargetClosedError
        from playwright.async_api import (
            Browser as _Browser,
            BrowserContext as _BrowserContext,
            Page as _Page,
            Playwright as _Playwright,
            async_playwright as _async_playwright,
        )
    except ImportError:
        return False

    TargetClosedError = _TargetClosedError
    Browser = _Browser
    BrowserContext = _BrowserContext
    Page = _Page
    Playwright = _Playwright
    async_playwright = _async_playwright
    PLAYWRIGHT_AVAILABLE = True
    return True


class FloatRect(TypedDict):
    x: float
    y: float
    width: float
    height: float


class ScreenshotOptions(BaseModel):
    """Playwright 截图参数

    详见：https://playwright.dev/python/docs/api/class-page#page-screenshot

    Args:
        timeout (float, optional): 截图超时时间.
        type (Literal["jpeg", "png"], optional): 截图图片类型.
        path (Union[str, Path]], optional): 截图保存路径，如不需要则留空.
        quality (int, optional): 截图质量，仅适用于 JPEG 格式图片.
        omit_background (bool, optional): 是否允许隐藏默认的白色背景，这样就可以截透明图了，仅适用于 PNG 格式.
        full_page (bool, optional): 是否截整个页面而不是仅设置的视口大小，默认为 True.
        clip (FloatRect, optional): 截图后裁切的区域，xy为起点.
        animations: (Literal["allow", "disabled"], optional): 是否允许播放 CSS 动画.
        caret: (Literal["hide", "initial"], optional): 当设置为 `hide` 时，截图时将隐藏文本插入符号，默认为 `hide`.
        scale: (Literal["css", "device"], optional): 页面缩放设置.
            当设置为 `css` 时，则将设备分辨率与 CSS 中的像素一一对应，在高分屏上会使得截图变小.
            当设置为 `device` 时，则根据设备的屏幕缩放设置或当前 Playwright 的 Page/Context 中的
            device_scale_factor 参数来缩放.
        viewport_width: (int, optional): 自定义视口宽度，用于控制截图宽度.
            优先级：
            1. 显式指定此参数；
            2. 从 HTML 的 <meta name="viewport" content="width=..."> 自动解析；
            3. 未指定时默认为 800px.
        viewport_height: (int, optional): 自定义视口高度，用于控制截图高度.
            优先级：
            1. 显式指定此参数；
            2. 从 HTML 的 <meta name="viewport" content="height=..."> 自动解析；
            3. 未指定时默认为 720px.
        device_scale_factor_level: (Literal["normal", "high", "ultra"], optional): 设备像素比等级.
            - normal: 1.0
            - high: 1.3
            - ultra: 1.8
        device_scale_factor: (float, optional): 自定义设备像素比，优先于上面的档位.
            1.0 表示与 CSS 像素一比一，越大出图越清晰、体积也越大。

    @author: Redlnn(https://github.com/GraiaCommunity/graiax-text2img-playwright)
    """

    timeout: float | None = None
    type: Literal["jpeg", "png", None] = None
    quality: int | None = None
    omit_background: bool | None = None
    full_page: bool | None = True
    clip: FloatRect | None = None
    animations: Literal["allow", "disabled", None] = None
    caret: Literal["hide", "initial", None] = None
    scale: Literal["css", "device", None] = None
    viewport_width: int | None = None
    viewport_height: int | None = None
    device_scale_factor_level: Literal["normal", "high", "ultra", None] = None
    device_scale_factor: float | None = None


# Mapping from device_scale_factor_level to actual device_scale_factor
SCALE_FACTOR_MAP = {
    "normal": 1.0,
    "high": 1.3,
    "ultra": 1.8,
}

# 像素比的硬边界：低于 1.0 只会更糊，高于 4.0 会把整页截图放大到不可接受的体积
MIN_DEVICE_SCALE_FACTOR = 1.0
MAX_DEVICE_SCALE_FACTOR = 4.0

# Chromium 的单张位图上限是 32767 像素（Skia 的 kMaxDimension），整页截图超过它
# 会静默产出 0 字节文件而不是报错，所以按内容高度把像素比降下来
MAX_CANVAS_PIXELS = 32000

# 单次渲染的兜底超时（秒）。Playwright 只给 page.goto 设了动作超时，
# page.evaluate / set_viewport_size / screenshot 都没有超时；页面里跑一个
# requestAnimationFrame 自循环就能让协程永不返回，把并发槽永久占死。
DEFAULT_RENDER_TIMEOUT_SECONDS = 60
# 浏览器里同时保留的上下文数量上限：三个预设档位 + 最近用过的数字像素比。
# 数字像素比是 1.00–4.00 两位小数的连续键，不限量会让 context 只增不减。
MAX_CONTEXT_POOL_SIZE = 4
# Jinja 模板的渲染计算挂到线程里也要限时，否则一个超大循环会把线程池占满
DEFAULT_TEMPLATE_TIMEOUT_SECONDS = 10
# 面板的「测试出图 / 字体预览 / 模板预览」必须与聊天出图分开排队：它们都是
# 用户随手点的，一旦和真实消息抢同一个信号量，群聊就会「回图变慢」。
DEFAULT_PROBE_CONCURRENCY = 1
# 单次渲染能接受的 HTML/模板字节数上限（插件与独立服务共用这一份）。
# 注意 AstrBot 每次出图都会把 2.4MB 的代码高亮运行时内联进 tmpl（见它的
# network_strategy.inject_shiki_runtime），所以 4MB 这种量级只剩 1.6MB 余量，
# 模板里再内联几张图就会被误伤；这里给到 12MB，仍低于 aiohttp 的 16MB 兜底。
MAX_RENDER_SOURCE_BYTES = 12 * 1024 * 1024


def resolve_scale(screenshot_options: ScreenshotOptions) -> tuple[str, float]:
    """把截图参数换算成（上下文池键, 实际像素比）。

    请求显式给了数字像素比时优先于档位；数值夹在硬边界内，避免一个手滑的
    请求让整页截图变成几万像素宽。
    """
    raw = screenshot_options.device_scale_factor
    if raw is not None:
        try:
            factor = float(raw)
        except (TypeError, ValueError):
            factor = MIN_DEVICE_SCALE_FACTOR
        factor = min(MAX_DEVICE_SCALE_FACTOR, max(MIN_DEVICE_SCALE_FACTOR, factor))
        # 先量化再当池键：键与上下文实际像素比必须完全一致，否则 2.004 与 2.006
        # 会共用 2.00 的上下文却各自以为自己生效了
        factor = round(factor, 2)
        return f"{factor:.2f}", factor

    level = screenshot_options.device_scale_factor_level or "normal"
    return level, SCALE_FACTOR_MAP.get(level, 1.0)


def fit_scale_to_height(height_px: int, factor: float) -> float:
    """把像素比压到「内容高度 × 像素比 ≤ 位图上限」以内。

    长回复（几千行）在 2 倍像素下会超过 Chromium 的单张位图上限，此时宁可降一点
    清晰度也要出图；短页面不受影响。
    """
    if height_px <= 0:
        return factor
    allowed = MAX_CANVAS_PIXELS / height_px
    if allowed >= factor:
        return factor
    # 向下取两位小数，确保压完仍在限制内
    fitted = max(MIN_DEVICE_SCALE_FACTOR, int(allowed * 100) / 100)
    return round(fitted, 2)


class Text2ImgRender:
    SCALE_FACTOR_MAP = SCALE_FACTOR_MAP

    def __init__(
        self,
        data_dir: str = "data",
        browsers_path: str | None = None,
        no_sandbox: bool = False,
        concurrency: int = 2,
        executable_path: str | None = None,
        launch_args: list[str] | None = None,
        render_timeout_seconds: float = DEFAULT_RENDER_TIMEOUT_SECONDS,
        max_contexts: int = MAX_CONTEXT_POOL_SIZE,
        probe_concurrency: int = DEFAULT_PROBE_CONCURRENCY,
    ):
        """
        Args:
            data_dir: 渲染中间产物（html/图片）存放目录。
            browsers_path: Chromium 安装目录，会写入 ``PLAYWRIGHT_BROWSERS_PATH``。
                必须在 Playwright 首次启动前设置。
            no_sandbox: 以 ``--no-sandbox`` 启动 Chromium（容器内 root 用户必需）。
            concurrency: 同时进行的截图数量上限。
            executable_path: 自定义 Chromium 可执行文件路径。
            launch_args: 追加的 Chromium 启动参数。
            render_timeout_seconds: 单次渲染的兜底超时；<=0 表示不设超时（不推荐，
                页面卡住时并发槽会被永久占死）。
            max_contexts: 浏览器里同时保留的上下文数量上限，超出按最久未用淘汰。
            probe_concurrency: 面板试渲染（测试出图 / 字体预览 / 模板预览）的
                独立并发数，与生产出图分开排队。
        """
        self.playwright: Playwright | None = None
        self.browser: Browser | None = None
        # Context pool: {"normal": context, "high": context, "ultra": context}
        self.contexts: dict[str, BrowserContext] = {}
        self.data_dir = data_dir
        self.browsers_path = browsers_path
        self.no_sandbox = no_sandbox
        self.executable_path = executable_path
        self.launch_args = list(launch_args or [])
        self.render_timeout_seconds = max(0.0, float(render_timeout_seconds))
        self.max_contexts = max(1, int(max_contexts))
        # 上下文的最近使用顺序：LRU 淘汰要用，dict 本身不保证「谁最久没用」
        self._context_used: dict[str, float] = {}
        self._last_used = time.monotonic()
        self._sem = asyncio.Semaphore(max(1, int(concurrency)))
        # 试渲染走单独的槽：面板点一下不该把聊天消息的出图挤到后面
        self._probe_sem = asyncio.Semaphore(max(1, int(probe_concurrency)))

        if browsers_path:
            # Playwright 在启动 driver 时读取该环境变量，必须早于 launch 设置。
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = browsers_path

    @property
    def last_used(self) -> float:
        """最近一次使用渲染器的时间（单调时钟）。"""
        return self._last_used

    def is_browser_connected(self) -> bool:
        """Chromium 是否处于已连接状态。"""
        return self.browser is not None and bool(self.browser.is_connected())

    def _launch_options(self) -> dict:
        args = list(self.launch_args)
        if self.no_sandbox and "--no-sandbox" not in args:
            args.append("--no-sandbox")
        options: dict = {"headless": True}
        if args:
            options["args"] = args
        if self.executable_path:
            options["executable_path"] = self.executable_path
        return options

    async def _ensure_context(
        self, level: str = "normal", scale_factor: float | None = None
    ) -> BrowserContext:
        """Ensure that Playwright, Browser and BrowserContext are initialized.

        Args:
            level: 上下文池的键：像素比档位名（"normal"/"high"/"ultra"）或数字像素比.
            scale_factor: 该上下文实际使用的 device_scale_factor；不传时按档位查表.

        Returns:
            The BrowserContext for the specified level.

        Raises:
            PlaywrightNotInstalledError: playwright 未安装。
        """
        if not refresh_playwright_import():
            raise PlaywrightNotInstalledError(
                "未安装 Python 包 playwright，本地渲染不可用。"
                "插件会尝试自动补装；若持续失败请重装本插件或执行 "
                "`pip install playwright`。"
            )

        if self.playwright is None:
            self.playwright = await async_playwright().start()

        # ensure browser launched
        if self.browser is None or not self.browser.is_connected():
            if self.browser is not None:
                try:
                    await self.browser.close()
                except Exception as e:
                    logger.debug(f"Close old browser failed: {e}")
            self.browser = await self.playwright.chromium.launch(
                **self._launch_options()
            )
            # 浏览器是新的，旧 context 全部失效：不清掉的话下一次同档位请求会
            # 命中死对象，要等 new_page 抛 TargetClosedError 才走慢恢复
            self.contexts.clear()
            self._context_used.clear()
            BROWSER_CONTEXTS.set(0)
            BROWSER_STARTS.inc()
            BROWSER_CONNECTED.set(1)
            logger.info(
                f"Chromium launched (no_sandbox={self.no_sandbox}, "
                f"executable={self.executable_path or 'playwright-bundled'})"
            )

        # ensure context available for the specified level
        if level not in self.contexts:
            await self._evict_contexts()
            factor = (
                scale_factor
                if scale_factor is not None
                else SCALE_FACTOR_MAP.get(level, MIN_DEVICE_SCALE_FACTOR)
            )
            self.contexts[level] = await self.browser.new_context(
                device_scale_factor=factor,
            )
            logger.info(
                f"Created context for level '{level}' with device_scale_factor={factor}"
            )
            BROWSER_CONTEXTS.set(len(self.contexts))

        self._context_used[level] = time.monotonic()
        return self.contexts[level]

    async def _evict_contexts(self) -> None:
        """按最久未用淘汰多余的上下文，给新档位腾位置。

        数字像素比是连续键（1.00–4.00 两位小数），不限量时每试一个新清晰度就多
        一个常驻 ``BrowserContext``，内存只增不减。
        """
        while len(self.contexts) >= self.max_contexts:
            oldest = min(
                self.contexts,
                key=lambda key: self._context_used.get(key, 0.0),
            )
            context = self.contexts.pop(oldest, None)
            self._context_used.pop(oldest, None)
            BROWSER_CONTEXTS.set(len(self.contexts))
            if context is None:  # pragma: no cover - 防御
                continue
            try:
                await context.close()
                logger.debug(f"Evicted idle context for level '{oldest}'")
            except Exception as exc:  # noqa: BLE001 - 淘汰失败不该打断渲染
                logger.debug(f"Evict context for level '{oldest}' failed: {exc}")

    async def from_jinja_template(self, template: str, data: dict) -> tuple[str, str]:
        """渲染 Jinja 模板。

        ``SandboxedEnvironment`` 只拦属性访问，不拦循环：模板里写一个超大 ``range``
        就能让事件循环同步阻塞数分钟，期间 AstrBot 的所有消息处理与健康检查全部停摆。
        所以整段计算挂到线程里执行，并加一层兜底超时。

        注意：超时只让调用方不再等待，线程里的渲染会自己跑完（Python 无法打断
        正在执行的线程）。相比「整个事件循环被冻住」，这是可接受的代价；模板来自
        用户自己或 AstrBot 内置，不是外部请求可控的输入。
        """
        env = SandboxedEnvironment()
        template_obj = env.from_string(template)
        html = await asyncio.wait_for(
            asyncio.to_thread(template_obj.render, data),
            timeout=DEFAULT_TEMPLATE_TIMEOUT_SECONDS,
        )
        return await self.from_html(html)

    async def from_html(self, html: str) -> tuple[str, str]:
        html_file_path, abs_path = generate_data_path(
            suffix="html", namespace="rendered", data_dir=self.data_dir
        )
        # 报告类 HTML 可达数 MB，同步写盘会占住事件循环
        await asyncio.to_thread(
            Path(html_file_path).write_text, html, encoding="utf-8"
        )
        return html_file_path, abs_path

    def _resolve_viewport_size(
        self, html_file_path: str, screenshot_options: ScreenshotOptions
    ) -> tuple[int | None, int | None]:
        """根据截图参数与 HTML 内容推断 viewport 大小（宽, 高）。

        优先级：
        1. 调用方在 ScreenshotOptions 中显式指定 `viewport_width` / `viewport_height`；
        2. 从 HTML 中的 `<meta name="viewport" content="width=...; height=...">` 自动解析；
        3. 未能解析到时返回对应的 None（调用方可选择使用 Playwright 默认值）。

        将逻辑集中到独立方法，便于后续扩展：
        - 支持更多 meta 语法 / 自定义 data-* 属性；
        - 支持从额外配置源中读取默认宽度等。
        """

        viewport_width: int | None = screenshot_options.viewport_width
        viewport_height: int | None = screenshot_options.viewport_height

        # 如果两者都有显式值，直接返回
        if viewport_width is not None and viewport_height is not None:
            return viewport_width, viewport_height

        # 未指定时，尝试从 HTML meta 中解析（只读前几 KB 即可命中 <head> 区域）
        try:
            with open(html_file_path, "r", encoding="utf-8") as f:
                head_snippet = f.read(4096)

            # 尝试解析宽度和高度（允许任意顺序出现在 content 中）
            if viewport_width is None:
                pattern = (
                    r'<meta\s+[^>]*name=["\']viewport["\'][^>]*'
                    r'content=["\'][^"\']*width\s*=\s*(\d+)[^"\']*["\'][^>]*>'
                )
                if m := re.search(pattern, head_snippet, re.IGNORECASE):
                    viewport_width = int(m[1])

            if viewport_height is None:
                pattern = (
                    r'<meta\s+[^>]*name=["\']viewport["\'][^>]*'
                    r'content=["\'][^"\']*height\s*=\s*(\d+)[^"\']*["\'][^>]*>'
                )
                if m := re.search(pattern, head_snippet, re.IGNORECASE):
                    viewport_height = int(m[1])
        except (OSError, UnicodeDecodeError, re.error, ValueError) as e:
            logger.debug(f"Adjust viewport from meta tag failed: {e}")

        return viewport_width, viewport_height

    async def terminate(self) -> None:
        """Terminate Playwright and close browser."""
        # Close all contexts in the pool
        for level, context in list(self.contexts.items()):
            try:
                await context.close()
                logger.debug(f"Closed context for level '{level}'")
            except Exception as e:
                logger.debug(f"Close context for level '{level}' failed: {e}")
        self.contexts.clear()
        self._context_used.clear()
        BROWSER_CONTEXTS.set(0)

        if self.browser is not None:
            try:
                await self.browser.close()
            except Exception as e:
                logger.debug(f"Close browser failed: {e}")
            self.browser = None
        BROWSER_CONNECTED.set(0)

        if self.playwright is not None:
            try:
                await self.playwright.stop()
            except Exception as e:
                logger.debug(f"Stop Playwright failed: {e}")
            self.playwright = None

    async def close_idle(self, idle_seconds: float) -> bool:
        """闲置超时后释放 Chromium，回收内存。

        Args:
            idle_seconds: 空闲秒数阈值；<=0 表示不回收。

        Returns:
            bool: 本次是否真的关闭了浏览器。
        """
        if idle_seconds <= 0:
            return False
        if self.browser is None and self.playwright is None:
            return False
        if time.monotonic() - self._last_used < idle_seconds:
            return False
        if self.browser is not None or self.playwright is not None:
            logger.info(f"Idle for {idle_seconds:.0f}s, releasing Chromium to free memory")
            await self.terminate()
            return True
        return False

    async def html2pic(
        self,
        html_file_path: str,
        screenshot_options: ScreenshotOptions,
        *,
        probe: bool = False,
    ) -> str:
        """截图入口：并发限流 + 兜底超时 + 空闲时间戳更新。

        Playwright 只给 ``page.goto`` 设了动作超时，``evaluate`` / ``set_viewport_size``
        / ``screenshot`` 都可能永远不返回（页面里一个自循环就够）。没有整体超时时，
        卡住的渲染会永久占住信号量，之后所有请求排队、插件看起来「还活着但不出图」。

        Args:
            probe: 面板的试渲染。走独立的信号量，避免和聊天消息抢并发槽。
        """
        semaphore = self._probe_sem if probe else self._sem
        async with semaphore:
            self._last_used = time.monotonic()
            try:
                if self.render_timeout_seconds > 0:
                    result = await asyncio.wait_for(
                        self._screenshot(html_file_path, screenshot_options),
                        timeout=self.render_timeout_seconds,
                    )
                else:  # pragma: no cover - 显式关闭超时才走这里
                    result = await self._screenshot(html_file_path, screenshot_options)
            except asyncio.TimeoutError as exc:
                timeout_text = f"{self.render_timeout_seconds:g}"
                logger.warning(
                    f"html2pic: 渲染超过 {timeout_text}s 未完成，正在重建浏览器"
                )
                await self._rebuild_after_timeout()
                raise RenderTimeoutError(
                    f"渲染超时（>{timeout_text}s），"
                    "页面可能在加载后一直有长任务，已重建浏览器"
                ) from exc
            finally:
                self._last_used = time.monotonic()
            return result

    async def _rebuild_after_timeout(self) -> None:
        """超时后的 page/context 状态未知，整个丢弃重建。

        重建失败只记日志：真正的失败原因是超时，这里再抛异常会把更有用的信息盖掉。
        """
        try:
            await self.terminate()
        except Exception as exc:  # noqa: BLE001 - 重建失败不该盖掉超时本身
            logger.warning(f"html2pic: 超时后重建浏览器失败：{exc}")

    @staticmethod
    async def _content_height(page: Page) -> int:
        """整页截图的内容高度（CSS 像素）；读不到时按 0 处理（不降级）。"""
        try:
            height = await page.evaluate(
                "() => Math.ceil(Math.max("
                "document.documentElement.scrollHeight,"
                "document.body ? document.body.scrollHeight : 0))"
            )
        except Exception as exc:  # noqa: BLE001 - 量高度失败不该让截图失败
            logger.debug(f"html2pic: measure content height failed: {exc}")
            return 0
        try:
            return int(height)
        except (TypeError, ValueError):
            return 0

    async def _screenshot(
        self, html_file_path: str, screenshot_options: ScreenshotOptions
    ) -> str:
        # 数字像素比优先于档位；池键同时用于指标标签，便于对照「哪档在慢」
        level, scale_factor = resolve_scale(screenshot_options)
        suffix = screenshot_options.type if screenshot_options.type else "png"
        started = time.perf_counter()
        result = "error"
        page = None
        content_height = 0
        RENDER_IN_PROGRESS.inc()
        try:
            context = await self._ensure_context(level, scale_factor)
            result_path, _ = generate_data_path(
                suffix=suffix, namespace="rendered", data_dir=self.data_dir
            )

            try:
                page = await context.new_page()
            except TargetClosedError as e:
                BROWSER_RESTARTS.labels(reason="target_closed").inc()
                logger.warning(
                    f"html2pic: Failed to create new page, restarting browser context: {e}"
                )
                # Close and remove the specific context, then recreate it
                if level in self.contexts:
                    try:
                        await self.contexts[level].close()
                    except Exception as exc:  # noqa: BLE001 - 关不掉也要继续重建
                        logger.debug(f"Close broken context failed: {exc}")
                    del self.contexts[level]
                    self._context_used.pop(level, None)
                    BROWSER_CONTEXTS.set(len(self.contexts))
                context = await self._ensure_context(level, scale_factor)
                page = await context.new_page()
            RENDER_ACTIVE_PAGES.inc()

            viewport_width, viewport_height = self._resolve_viewport_size(
                html_file_path, screenshot_options
            )

            width = viewport_width if viewport_width is not None else 800
            height = viewport_height if viewport_height is not None else 720
            RENDER_VIEWPORT_PIXELS.labels(scale=level).observe(
                width * height * scale_factor * scale_factor
            )
            # Always set viewport size to ensure defaults are applied
            await page.set_viewport_size({"width": width, "height": height})
            logger.info(f"html2pic: set viewport size to {width}x{height}")

            try:
                await page.goto(
                    f"file://{html_file_path}", timeout=screenshot_options.timeout
                )
                # 整页截图时按内容高度再压一次像素比：超长页面在 2 倍像素下会突破
                # Chromium 的单张位图上限，Playwright 不报错、只留下 0 字节文件。
                # 只截视口时高度固定，不需要这一步
                full_page = screenshot_options.full_page is not False
                if full_page:
                    content_height = await self._content_height(page)
                fitted = fit_scale_to_height(content_height, scale_factor)
                if fitted < scale_factor:
                    logger.info(
                        f"html2pic: 内容高 {content_height}px，像素比 {scale_factor} → {fitted}"
                    )
                    await page.close()
                    page = None
                    RENDER_ACTIVE_PAGES.dec()
                    level = f"{fitted:.2f}"
                    scale_factor = fitted
                    context = await self._ensure_context(level, scale_factor)
                    page = await context.new_page()
                    RENDER_ACTIVE_PAGES.inc()
                    await page.set_viewport_size({"width": width, "height": height})
                    await page.goto(
                        f"file://{html_file_path}", timeout=screenshot_options.timeout
                    )

                screenshot_kwargs = screenshot_options.model_dump(exclude_none=True)
                screenshot_kwargs.pop("viewport_width", None)
                screenshot_kwargs.pop("viewport_height", None)
                screenshot_kwargs.pop("device_scale_factor_level", None)
                screenshot_kwargs.pop("device_scale_factor", None)

                # Robustness: Remove quality if type is png, as Playwright errors out
                if screenshot_options.type == "png":
                    screenshot_kwargs.pop("quality", None)

                await page.screenshot(path=result_path, **screenshot_kwargs)
            finally:
                # Ensure the page is closed to free resources
                if page is not None:
                    await page.close()
                    page = None
                RENDER_ACTIVE_PAGES.dec()

            size = os.path.getsize(result_path)
            if size <= 0:
                # Playwright 在位图超限时留下空文件却不抛错，这里必须自己判失败
                raise RuntimeError(
                    f"截图输出为空（{suffix}，内容高 {content_height}px，像素比 {scale_factor}）"
                )
            RENDER_OUTPUT_BYTES.labels(format=suffix).observe(size)
            result = "success"
            logger.info(f"Rendered {html_file_path} to {result_path}")
            return result_path
        finally:
            # 指标收尾放在最外层 finally 的第一段：page 关闭失败时也不能让
            # RENDER_IN_PROGRESS 之类只增不减，否则监控上看不出真实并发
            if page is not None:
                try:
                    await page.close()
                except Exception as exc:  # noqa: BLE001 - 关不掉也要把指标记完
                    logger.debug(f"html2pic: close page failed: {exc}")
                finally:
                    RENDER_ACTIVE_PAGES.dec()
            if self.browser is None or not self.browser.is_connected():
                BROWSER_CONNECTED.set(0)
            RENDER_REQUESTS.labels(
                result=result,
                format=suffix,
                scale=level,
            ).inc()
            RENDER_DURATION.labels(result=result, scale=level).observe(
                time.perf_counter() - started
            )
            RENDER_IN_PROGRESS.dec()
