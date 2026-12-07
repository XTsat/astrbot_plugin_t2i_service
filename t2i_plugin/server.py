"""内嵌在 AstrBot 进程内的文转图 HTTP 服务（aiohttp 实现）。

对外保持与上游 astrbot-t2i-service 完全一致的接口契约，这样 AstrBot 主程序
只需要把 ``t2i_endpoint`` 指向 ``http://127.0.0.1:<port>/text2img``：

* ``POST /text2img/generate`` → ``{"code":0,"data":{"id":"data/xx.png"}}`` 或图片字节流
* ``GET  /text2img/data/{id}`` → 图片
* ``GET  /healthz`` → 健康检查（无鉴权，供自检脚本使用）

当本机 Chromium 不可用或渲染失败时，可以选择把请求透传给上游公共端点：
图片会先下载到本插件的数据目录，再把本地 id 回给调用方，保证「装上就能用」
且不依赖上游的临时文件还能活多久。
"""

from __future__ import annotations

import asyncio
import builtins
import json
import secrets
import time
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout, web
from astrbot.api import logger
from jinja2.exceptions import SecurityError
from pydantic import ValidationError

from t2i_core.metrics import (
    HTTP_REQUEST_DURATION,
    HTTP_REQUESTS,
    RENDER_INPUT_BYTES,
    RENDER_REQUESTS,
)
from t2i_core.render import (
    PlaywrightNotInstalledError,
    RenderTimeoutError,
    ScreenshotOptions,
    Text2ImgRender,
    resolve_scale,
)
from t2i_core.storage import LocalImageStorage
from t2i_core.util import generate_data_path

from .browser import BrowserManager, explain_launch_error, playwright_pip_available
from .config import T2IConfig


class FallbackError(Exception):
    """备用端点没能给出图片（网络异常 / 上游返回错误）。"""


def _upstream_image_id(body: bytes) -> str:
    """从上游 JSON 响应里取出 ``data.id``（有些实现会忽略 json=false）。"""
    try:
        payload = json.loads(body.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return ""
    if not isinstance(payload, dict):
        return ""
    data = payload.get("data")
    if not isinstance(data, dict):
        return ""
    image_id = data.get("id")
    return image_id if isinstance(image_id, str) else ""


def _upstream_message(body: bytes, status: int) -> str:
    """把上游失败响应压成一行可读文字。"""
    try:
        payload = json.loads(body.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        text = body.decode("utf-8", "replace").strip()
        return f"HTTP {status} {text[:120]}".strip()
    if isinstance(payload, dict) and payload.get("message"):
        return f"HTTP {status} {payload['message']}"
    return f"HTTP {status}"


def normalize_render_url(url: str) -> str:
    """把任意形式的上游地址归一化成 ``.../text2img``（对齐 AstrBot 主程序逻辑）。"""
    url = (url or "").strip().removesuffix("/")
    if not url:
        return ""
    if not url.endswith("text2img"):
        url += "/text2img"
    return url


def _format_body_size(size: int | None) -> str:
    """把请求体字节数写成日志里好读的尺寸。

    报告 HTML 常有几 MB，只报 KB 反而不直观；没有 Content-Length（分块传输）时
    明确写「未知」，避免显示成 0 KB 误导排查。
    """
    if not size:
        return "未知"
    if size >= 1024 * 1024:
        return f"{size / 1024 / 1024:.1f} MB"
    return f"{round(size / 1024)} KB"


SERVER_REGISTRY_ATTR = "__t2i_service_servers__"
PORT_BIND_RETRY_SECONDS = 6.0
PORT_BIND_RETRY_INTERVAL = 0.5
# 模板预览图的 jpeg 质量：够看清排版细节，又不至于让面板里一次拉好几兆
TEMPLATE_PREVIEW_QUALITY = 72
# 单次渲染能接受的 HTML/模板字节数上限：超过它先回 413，别让一条超大请求
# 把并发槽占满几十秒（aiohttp 的 16MB 只是「别把内存打爆」的兜底）
MAX_RENDER_SOURCE_BYTES = 4 * 1024 * 1024


def _server_registry() -> dict[str, "T2IHttpServer"]:
    """进程级服务注册表，按 ``host:port`` 记住当前活着的实例。

    注册表挂在 ``builtins`` 上而不是模块全局：AstrBot 重载插件时本模块会被重新
    导入并丢弃旧模块对象，只有进程级容器才能让新实例看到上一次加载留下的监听。
    """
    registry = getattr(builtins, SERVER_REGISTRY_ATTR, None)
    if not isinstance(registry, dict):
        registry = {}
        setattr(builtins, SERVER_REGISTRY_ATTR, registry)
    return registry


class T2IHttpServer:
    """把渲染器、存储以 HTTP 接口暴露给 AstrBot 主程序。"""

    def __init__(
        self,
        config: T2IConfig,
        renderer: Text2ImgRender,
        data_dir: str,
        storage: LocalImageStorage | None = None,
        browser_manager: BrowserManager | None = None,
    ) -> None:
        self.config = config
        self.renderer = renderer
        self.data_dir = data_dir
        self.browser_manager = browser_manager
        self.storage = storage or LocalImageStorage(data_dir=data_dir)
        self.runner: web.AppRunner | None = None
        self.site: web.TCPSite | None = None
        self.bound_port: int | None = None
        self.started_at: float | None = None
        self.last_error: str = ""
        self.fallback_used = 0
        self.requests_served = 0
        self.last_request_at: float | None = None
        self._session: ClientSession | None = None

    # ------------------------------------------------------------ 生命周期

    @property
    def running(self) -> bool:
        return self.runner is not None

    @property
    def endpoint(self) -> str:
        port = self.bound_port or self.config.server.port
        return f"http://{self.config.server.host}:{port}/text2img"

    def _build_app(self) -> web.Application:
        app = web.Application(client_max_size=16 * 1024 * 1024)
        app.router.add_post("/text2img/generate", self.handle_generate)
        app.router.add_get("/text2img/data/{image_id}", self.handle_data)
        app.router.add_get("/healthz", self.handle_health)
        return app

    def _address_key(self) -> str:
        return f"{self.config.server.host}:{self.config.server.port}"

    async def _listener_is_own_service(self) -> bool:
        """端口被占时探一下对端是不是本插件自己的服务（上一次加载遗留的实例）。"""
        host = self.config.server.host
        probe_host = host if host and host != "0.0.0.0" else "127.0.0.1"
        url = f"http://{probe_host}:{self.config.server.port}/healthz"
        try:
            async with ClientSession(timeout=ClientTimeout(total=2)) as session:
                async with session.get(url) as resp:
                    if resp.status != 200:
                        return False
                    payload = await resp.json(content_type=None)
        except (ClientError, asyncio.TimeoutError, OSError, ValueError):
            return False
        if not isinstance(payload, dict):
            return False
        return payload.get("service") == "astrbot_plugin_t2i_service"

    async def _release_stale_listener(self) -> None:
        """停掉上一次插件加载遗留的同端口实例。

        AstrBot 连续加载两次插件时，先加载的实例仍占着端口：新实例绑定失败、状态里
        显示「服务未运行」，而对外服务其实由那份已经没有引用的实例提供。
        """
        key = self._address_key()
        stale = _server_registry().pop(key, None)
        if stale is None or stale is self:
            return
        try:
            await stale.stop()
            logger.warning(f"[t2i] 已接管上次加载遗留的同端口服务：{key}")
        except (OSError, RuntimeError) as exc:
            logger.warning(f"[t2i] 停用遗留服务失败：{exc}")

    async def start(self) -> tuple[bool, str]:
        """启动服务。返回 (是否成功, 说明)。"""
        if self.running:
            return True, f"服务已在运行：{self.endpoint}"

        await self._release_stale_listener()
        deadline = time.monotonic() + PORT_BIND_RETRY_SECONDS
        while True:
            runner = web.AppRunner(self._build_app(), access_log=None)
            await runner.setup()
            site = web.TCPSite(
                runner, self.config.server.host, self.config.server.port
            )
            try:
                await site.start()
            except OSError as exc:
                await runner.cleanup()
                # 上一个监听可能还在优雅关闭，先重试再判定失败
                if time.monotonic() >= deadline:
                    if await self._listener_is_own_service():
                        self.last_error = (
                            f"端口 {self.config.server.port} 由上一次加载的插件实例占用，"
                            "渲染仍可用；重启 AstrBot 进程后状态恢复正常"
                        )
                    else:
                        self.last_error = (
                            f"端口 {self.config.server.port} 启动失败：{exc}；"
                            "该端口被其它程序占用，释放后重试或换端口"
                        )
                    logger.error(f"[t2i] {self.last_error}")
                    return False, self.last_error
                await asyncio.sleep(PORT_BIND_RETRY_INTERVAL)
                continue
            self.runner, self.site = runner, site
            break

        self.started_at = time.time()
        self.bound_port = self._resolve_bound_port(site)
        self.last_error = ""
        _server_registry()[self._address_key()] = self
        logger.info(f"[t2i] 内嵌渲染服务已启动：{self.endpoint}")
        return True, self.endpoint

    @staticmethod
    def _resolve_bound_port(site: web.TCPSite) -> int | None:
        try:
            addresses = site._server.sockets  # type: ignore[union-attr]
            if addresses:
                return int(addresses[0].getsockname()[1])
        except (AttributeError, IndexError, OSError):
            return None
        return None

    async def stop(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None
        registry = _server_registry()
        if registry.get(self._address_key()) is self:
            registry.pop(self._address_key(), None)
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None
            self.site = None
            logger.info("[t2i] 内嵌渲染服务已停止")

    # ---------------------------------------------------------------- 工具

    def _authorized(self, request: web.Request) -> bool:
        token = self.config.server.auth_token
        if not token:
            return True
        header = request.headers.get("Authorization", "")
        expected = f"Bearer {token}"
        return secrets.compare_digest(header, expected)

    def _error(self, status: int, message: str, **extra) -> web.Response:
        payload = {"code": 1, "message": message, "data": {}}
        payload.update(extra)
        return web.json_response(payload, status=status)

    async def _forward_to_fallback(self, payload: dict) -> web.Response:
        """把请求透传给备用端点，并把图片落到本地存储。

        上游返回的 id 只在它自己的存储里有效，而 AstrBot 拿到 id 后会回本插件
        取 ``/text2img/data/{id}``，所以必须向上游要图片字节、落盘后换成本地 id。
        """
        url = normalize_render_url(self.config.server.fallback_endpoint)
        if not url:
            return self._error(503, "本地渲染不可用，且未配置备用端点")
        if self._session is None or self._session.closed:
            self._session = ClientSession(timeout=ClientTimeout(total=120))

        want_json = bool(payload.get("json"))
        # 无论调用方要不要图片字节，都向上游要图，避免拿到对岸的临时 id
        try:
            body, media_type = await self._fetch_fallback_image(
                url, {**payload, "json": False}
            )
        except FallbackError as exc:
            self.last_error = str(exc)
            logger.warning(f"[t2i] {self.last_error}")
            return self._error(503, self.last_error)

        suffix = {"image/png": "png", "image/webp": "webp"}.get(media_type, "jpg")
        path, _ = generate_data_path(
            suffix=suffix, namespace="fallback", data_dir=self.data_dir
        )
        try:
            await asyncio.to_thread(Path(path).write_bytes, body)
            image_id = await self.storage.save(path)
        except OSError as exc:
            self.last_error = f"备用端点图片保存失败：{exc}"
            logger.warning(f"[t2i] {self.last_error}")
            return self._error(503, self.last_error)

        self.fallback_used += 1
        logger.info(
            f"[t2i] 备用端点渲染完成：{url} → {image_id}（{len(body)} 字节，{media_type}）"
        )
        if want_json:
            return web.json_response(
                {"code": 0, "message": "success", "data": {"id": f"data/{image_id}"}}
            )
        return web.FileResponse(path, headers={"Content-Type": media_type})

    async def _fetch_fallback_image(
        self, url: str, payload: dict
    ) -> tuple[bytes, str]:
        """向上游要一张图，返回 (图片字节, media type)。"""
        session = self._session
        if session is None:  # pragma: no cover - 调用方已保证
            raise FallbackError("备用端点会话未就绪")
        try:
            async with session.post(f"{url}/generate", json=payload) as resp:
                body = await resp.read()
                status = resp.status
                content_type = (resp.headers.get("Content-Type") or "").split(";")[0]
                media_type = content_type.strip().lower()
        except (ClientError, asyncio.TimeoutError, OSError) as exc:
            raise FallbackError(f"备用端点转发失败：{exc}") from exc

        if status < 400 and media_type.startswith("image/"):
            return body, media_type

        # 少数部署会忽略 json=false，仍然回 {"data": {"id": ...}}，按 id 再取一次
        image_id = _upstream_image_id(body) if status < 400 else ""
        if image_id:
            try:
                async with session.get(f"{url}/{image_id}") as resp:
                    fetched = await resp.read()
                    fetched_type = (resp.headers.get("Content-Type") or "").split(";")[0]
                    fetch_status = resp.status
            except (ClientError, asyncio.TimeoutError, OSError) as exc:
                raise FallbackError(f"备用端点图片下载失败：{exc}") from exc
            if fetch_status < 400 and fetched and fetched_type.strip().startswith("image/"):
                return fetched, fetched_type.strip().lower()
            raise FallbackError(
                f"备用端点图片下载失败：{_upstream_message(fetched, fetch_status)}"
            )

        raise FallbackError(f"备用端点渲染失败：{_upstream_message(body, status)}")

    def _local_render_available(self) -> bool:
        if not playwright_pip_available():
            return False
        if self.browser_manager is not None:
            return self.browser_manager.is_installed()
        return True

    def _build_options(
        self, raw_options: dict | None, *, external: bool = False
    ) -> ScreenshotOptions:
        render_cfg = self.config.render
        # 外部调用（第三方插件直连出图）拿像素自己拼版，画布按 CSS 像素一比一建，
        # 给 2 倍图会被当成 1 倍贴上去、只剩左上角，所以那一路单独取配置项；
        # AstrBot 自己的出图只是发到聊天窗口，放大到 2 倍只影响清晰度。
        scale_factor = (
            render_cfg.external_device_scale_factor
            if external
            else render_cfg.device_scale_factor
        )
        base = ScreenshotOptions(
            type=render_cfg.default_type,  # type: ignore[arg-type]
            quality=render_cfg.default_quality or None,
            full_page=render_cfg.full_page,
            device_scale_factor=scale_factor,
        ).model_dump()
        request_options = dict(raw_options or {})
        # AstrBot 会自带 type/quality 但从不带清晰度；请求只要显式指定了档位或
        # 数字像素比，就整体让请求决定，别让配置里的数字把请求的档位顶掉
        if "device_scale_factor_level" in request_options:
            base["device_scale_factor"] = None
        base.update(request_options)
        # AstrBot 每次请求都写死 type=jpeg，配置里选 png 会被请求顶掉。开了
        # force_type 才反过来：格式以配置为准，请求只决定质量
        if render_cfg.force_type:
            base["type"] = render_cfg.default_type
        # AstrBot 固定发 quality=40，2 倍像素下压缩痕迹肉眼可见；只抬下限，
        # 请求要更高的质量照旧，配置为 0 时完全不干预
        floor = render_cfg.quality_floor
        if base.get("type") == "png":
            # png 无损，质量对它没有意义；留着只会让下游以为这个数字生效了
            base["quality"] = None
        elif floor > 0:
            current = base.get("quality")
            if not isinstance(current, int) or current < floor:
                base["quality"] = floor
        return ScreenshotOptions(**base)

    # ------------------------------------------------------------- 处理函数

    async def handle_health(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "status": "ok",
                "service": "astrbot_plugin_t2i_service",
                "endpoint": self.endpoint,
                "uptime": round(time.time() - self.started_at, 1)
                if self.started_at
                else 0,
                "requests": self.requests_served,
                "fallback_used": self.fallback_used,
            }
        )

    async def handle_data(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return self._error(401, "unauthorized")
        image_id = request.match_info.get("image_id", "")
        image = await self.storage.get(image_id)
        if image is None or image.path is None:
            return self._error(404, "file not found")
        return web.FileResponse(image.path, headers={"Content-Type": image.media_type})

    async def handle_generate(self, request: web.Request) -> web.Response:
        started = time.perf_counter()
        status = "500"
        size = request.content_length
        try:
            if not self._authorized(request):
                status = "401"
                return self._error(401, "unauthorized")
            try:
                payload = await request.json()
            except Exception:
                status = "400"
                return self._error(400, "invalid json body")
            if not isinstance(payload, dict):
                status = "400"
                return self._error(400, "json body must be an object")

            response = await self._handle_payload(payload)
            status = str(response.status)
            return response
        except Exception as exc:  # noqa: BLE001 - 见下
            # 漏网异常会被 aiohttp 兜成纯文本 500，调用方只看到「Server got itself
            # in trouble」而服务端留不下任何原因。这里只补日志、不改响应形态。
            self.last_error = f"处理渲染请求时发生未捕获异常：{exc}"
            logger.exception(f"[t2i] {self.last_error}")
            raise
        finally:
            elapsed = time.perf_counter() - started
            HTTP_REQUESTS.labels(
                method="POST", route="/text2img/generate", status_code=status
            ).inc()
            HTTP_REQUEST_DURATION.labels(
                method="POST", route="/text2img/generate"
            ).observe(elapsed)
            # 这一行代替 aiohttp 的 access_log（后者写进 stdlib logging，AstrBot 的
            # 日志页看不到）。出问题时至少能对齐「何时、多大的请求、多久返回、什么状态」。
            logger.info(
                f"[t2i] POST /text2img/generate → {status}"
                f"（{elapsed:.1f}s，请求体 {_format_body_size(size)}）"
            )
            self.requests_served += 1
            self.last_request_at = time.time()

    async def _handle_payload(self, payload: dict) -> web.Response:
        html = payload.get("html")
        tmpl = payload.get("tmpl")
        tmplname = payload.get("tmplname")
        tmpldata = payload.get("tmpldata") or {}
        want_json = bool(payload.get("json"))
        raw_options = payload.get("options")

        if tmplname and not tmpl:
            return self._error(
                400, "tmplname 不受支持：插件模式请直接传 tmpl 字符串"
            )
        if not html and not tmpl:
            return self._error(400, "html or tmpl not found")
        if raw_options is not None and not isinstance(raw_options, dict):
            return self._error(400, "options must be an object")
        # aiohttp 只兜住 16MB 的请求体，一条 16MB 的 HTML 渲染会把整个并发槽
        # 占住好几十秒；报告类模板实测远小于 4MB，这里给一个明确的上限
        source_text = tmpl if tmpl else html
        if len(str(source_text).encode("utf-8")) > MAX_RENDER_SOURCE_BYTES:
            limit_mb = MAX_RENDER_SOURCE_BYTES // (1024 * 1024)
            return self._error(413, f"html/tmpl 超过 {limit_mb} MB 上限")

        try:
            # 带 tmpl 的是 AstrBot 主程序的出图契约（内置/自定义模板），其余（只给
            # html）按外部调用处理，两者默认清晰度不同，见 _build_options
            options = self._build_options(raw_options, external=not tmpl)
        except ValidationError as exc:
            return self._error(400, f"invalid options: {exc.errors()[:1]}")

        # 1) 本地渲染
        if self._local_render_available():
            try:
                if tmpl:
                    source = "template"
                    RENDER_INPUT_BYTES.labels(source=source).observe(
                        len(str(tmpl).encode("utf-8"))
                    )
                    _, abs_path = await self.renderer.from_jinja_template(
                        tmpl, tmpldata
                    )
                else:
                    RENDER_INPUT_BYTES.labels(source="html").observe(
                        len(str(html).encode("utf-8"))
                    )
                    _, abs_path = await self.renderer.from_html(html)

                picture = await self.renderer.html2pic(abs_path, options)
                return await self._success_response(picture, want_json)
            except SecurityError as exc:
                return self._error(400, f"security error: {exc}")
            except PlaywrightNotInstalledError as exc:
                self.last_error = str(exc)
                logger.warning(f"[t2i] {exc}")
            except RenderTimeoutError as exc:
                # 超时是「这次太慢」，不是「本地不可用」：不走备用端点，
                # 直接用 504 告诉调用方可以重试，别把上游也一起拖慢
                self.last_error = str(exc)
                logger.warning(f"[t2i] {self.last_error}")
                return self._error(504, self.last_error)
            except Exception as exc:
                # 缺系统库时原始报错是一整段浏览器启动日志，翻译成可执行提示
                self.last_error = f"本地渲染失败：{explain_launch_error(str(exc))}"
                logger.warning(f"[t2i] {self.last_error}", exc_info=True)

        # 2) 本地不可用 → 备用端点
        if self.config.server.fallback_enabled:
            return await self._forward_to_fallback(payload)
        return self._error(503, self.last_error or "本地渲染不可用")

    async def _success_response(self, picture: str, want_json: bool) -> web.Response:
        media_type = "image/png" if picture.endswith(".png") else "image/jpeg"
        if want_json:
            image_id = await self.storage.save(picture)
            return web.json_response(
                {"code": 0, "message": "success", "data": {"id": f"data/{image_id}"}}
            )
        return web.FileResponse(picture, headers={"Content-Type": media_type})

    # ------------------------------------------------------------- 测试渲染

    async def render_probe(
        self,
        html: str,
        width: int | None = None,
        scale: str | None = None,
        *,
        factor: float | None = None,
        quality: int | None = None,
        shot_type: str | None = None,
        full_page: bool = True,
    ) -> tuple[bool, str]:
        """同步渲染一段 HTML，用于 /t2i_test、状态页自检与面板的出图测试。

        ``width`` 覆盖视口宽度（不传走渲染器默认值）；``scale`` 选像素比档位
        （normal / high / ultra）；``factor`` 直接指定像素比，``quality`` 指定
        JPEG 质量。``shot_type`` 可选 jpeg / png：面板要能试出「糊是压缩还是
        像素不够」，所以两种格式都得能出；不传时保持旧行为（给质量就是 jpeg，
        否则 png）。不传清晰度参数时用配置里的值，让自检图与真实出图同一分辨率。
        """
        try:
            if factor is not None:
                level, use_factor = None, factor
            elif scale:
                level, use_factor = scale, None
            else:
                level, use_factor = None, self.config.render.device_scale_factor
            # png 会丢掉质量参数，指定了质量就只能出 jpeg；没指定时按调用方要的格式
            if shot_type in ("jpeg", "png"):
                resolved_type = shot_type
            else:
                resolved_type = "jpeg" if quality is not None else "png"
            if resolved_type == "png":
                quality = None
            options = ScreenshotOptions(
                type=resolved_type,
                quality=quality,
                full_page=full_page,
                viewport_width=width,
                device_scale_factor_level=level,
                device_scale_factor=use_factor,
            )
            _, abs_path = await self.renderer.from_html(html)
            picture = await self.renderer.html2pic(abs_path, options, probe=True)
            label, _ = resolve_scale(options)
            RENDER_REQUESTS.labels(
                result="success", format=resolved_type, scale=label
            ).inc()
            return True, picture
        except PlaywrightNotInstalledError as exc:
            return False, str(exc)
        except RenderTimeoutError as exc:
            return False, str(exc)
        except Exception as exc:  # noqa: BLE001 - 需要把原因回给用户
            return False, f"渲染失败：{explain_launch_error(str(exc))}"

    async def render_template_probe(
        self, tmpl: str, data: dict[str, str], *, width: int | None = None
    ) -> tuple[bool, str]:
        """按模板 + 变量渲染一张预览图，供面板「模板」栏展示排版效果。

        与真实渲染走同一条链路（同一个渲染器、同一套 Jinja2 沙箱），只是输出换成体积
        更小的 jpeg：预览图要在页面里逐张加载，png 会白等好几秒。清晰度跟随配置，
        否则面板里的效果图永远是一倍像素，比真实出图更糊、对比时会被误导。
        """
        try:
            _, abs_path = await self.renderer.from_jinja_template(tmpl, data)
            picture = await self.renderer.html2pic(
                abs_path,
                ScreenshotOptions(
                    type="jpeg",
                    quality=TEMPLATE_PREVIEW_QUALITY,
                    full_page=True,
                    viewport_width=width,
                    device_scale_factor=self.config.render.device_scale_factor,
                ),
                probe=True,
            )
            RENDER_REQUESTS.labels(result="success", format="jpeg", scale="normal").inc()
            return True, picture
        except PlaywrightNotInstalledError as exc:
            return False, str(exc)
        except RenderTimeoutError as exc:
            return False, str(exc)
        except Exception as exc:  # noqa: BLE001 - 需要把原因回给用户
            return False, f"渲染失败：{explain_launch_error(str(exc))}"

    async def ensure_started(self) -> tuple[bool, str]:
        if self.running:
            return True, self.endpoint
        return await self.start()

    async def restart(self) -> tuple[bool, str]:
        await self.stop()
        await asyncio.sleep(0)
        return await self.start()
