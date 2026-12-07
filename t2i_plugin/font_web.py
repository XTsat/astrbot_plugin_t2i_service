"""文转图服务面板的后端 Web API（AstrBot Plugin View 桥）。

页面本身是 ``views/fonts/index.html``，通过 ``window.AstrBotPluginView`` 调用
这里的接口。AstrBot 要求注册的路由带插件名前缀，而页面里的 endpoint 不带，
两者不一致是这套桥的既定约定。

旧版 AstrBot 没有 ``astrbot.api.web`` 与 ``register_web_api``：那种情况下
这里直接跳过注册并留一条日志，字体目录、配置项与字体预览指令仍然可用。
"""

from __future__ import annotations

import asyncio
import base64
import uuid
from pathlib import Path
from typing import Awaitable, Callable

from astrbot.api import logger

from t2i_plugin.config import clamp_device_scale_factor
from t2i_plugin.fonts import FontManager

try:
    from astrbot.api.web import (
        PluginUploadFile,
        error_response,
        json_response,
        request,
    )

    WEB_API_AVAILABLE = True
except Exception:  # noqa: BLE001
    # 老版本 AstrBot：没有统一的 Web API 门面。页面因此不可用，但插件要能加载。
    PluginUploadFile = None  # type: ignore[assignment]
    error_response = None  # type: ignore[assignment]
    json_response = None  # type: ignore[assignment]
    request = None  # type: ignore[assignment]
    WEB_API_AVAILABLE = False


UPLOAD_TMP_DIR = ".upload-tmp"


class FontWebApi:
    """把 FontManager 暴露成页面可调用的 REST 接口。"""

    def __init__(
        self,
        plugin_name: str,
        manager: FontManager,
        *,
        enabled: bool = True,
        specimen: Callable[..., Awaitable[tuple[bool, str]]] | None = None,
    ) -> None:
        self.plugin_name = plugin_name
        self.manager = manager
        self.enabled = enabled
        self.specimen = specimen
        self.registered: list[str] = []

    # ------------------------------------------------------------ 注册

    def register(self, context: object) -> list[str]:
        """注册全部路由；返回注册成功的路径，便于状态里展示。"""
        register = getattr(context, "register_web_api", None)
        if not WEB_API_AVAILABLE or not callable(register):
            logger.warning(
                "[t2i] 当前 AstrBot 版本不支持插件页面 Web API，"
                "文转图服务面板不可用（字体目录与配置项仍然有效）"
            )
            return []
        routes: list[tuple[str, Callable[[], Awaitable[object]], list[str], str]] = [
            (f"/{self.plugin_name}/fonts/list", self.page_list, ["GET"], "字体清单"),
            (f"/{self.plugin_name}/fonts/job", self.page_job, ["GET"], "字体任务进度"),
            (f"/{self.plugin_name}/fonts/download", self.page_download, ["POST"], "下载字体"),
            (
                f"/{self.plugin_name}/fonts/download-url",
                self.page_download_url,
                ["POST"],
                "按链接下载字体",
            ),
            (f"/{self.plugin_name}/fonts/upload", self.page_upload, ["POST"], "上传字体"),
            (f"/{self.plugin_name}/fonts/delete", self.page_delete, ["POST"], "删除字体"),
            (f"/{self.plugin_name}/fonts/refresh", self.page_refresh, ["POST"], "刷新字体配置"),
            (f"/{self.plugin_name}/fonts/specimen", self.page_specimen, ["POST"], "字体预览"),
        ]
        for route, handler, methods, desc in routes:
            try:
                register(route, handler, methods, desc)
            except Exception as exc:  # noqa: BLE001 - 单条失败不影响其它路由
                logger.warning(f"[t2i] 注册字体接口失败 {route}：{exc}")
                continue
            self.registered.append(route)
        logger.info(f"[t2i] 渲染字体接口已注册 {len(self.registered)} 条")
        return list(self.registered)

    # ------------------------------------------------------------ 响应工具

    def _ok(self, payload: dict[str, object]) -> object:
        if json_response is None:  # pragma: no cover - 注册阶段已拦下
            return payload
        return json_response(payload)

    def _fail(self, message: str, status_code: int = 400) -> object:
        if error_response is None:  # pragma: no cover
            return {"status": "error", "message": message}
        return error_response(message, status_code=status_code)

    # ------------------------------------------------------------ 接口实现

    def _snapshot(self) -> dict[str, object]:
        """同步收集页面要的全量状态。

        catalog() / status() / list_installed() 三个方法都会把整棵字体目录 rglob
        一遍并逐个读字体名，目录大了是几百毫秒级的磁盘活儿；必须放进线程，否则
        一次面板刷新就把 AstrBot 的事件循环占住，聊天收发一起卡。
        """
        return {
            "status": self.manager.status(),
            "catalog": self.manager.catalog(),
            "installed": self.manager.list_installed(),
        }

    async def page_list(self) -> object:
        try:
            snapshot = await asyncio.to_thread(self._snapshot)
        except Exception as exc:  # noqa: BLE001 - 页面不该因为磁盘异常白屏
            logger.warning(f"[t2i] 读取字体清单失败：{exc}")
            return self._fail(f"读取字体清单失败：{exc}", status_code=500)
        return self._ok(
            {
                "enabled": self.enabled,
                "status": snapshot["status"],
                "catalog": snapshot["catalog"],
                "installed": snapshot["installed"],
                "page_api": True,
            }
        )

    async def page_job(self) -> object:
        """只回任务进度。

        前端只读 ``job`` 字段，任务结束后会自己再拉一次 ``fonts/list`` 刷新清单；
        原先这里每次轮询都顺带全量重扫目录，1.2 秒一次，白烧 CPU 还卡事件循环。
        """
        job = self.manager.job
        return self._ok({"job": job.as_dict() if job else None})

    async def page_download(self) -> object:
        payload = await request.json(default={})
        template = str(payload.get("template") or "").strip()
        keys = payload.get("keys") or []
        if not isinstance(keys, list):
            return self._fail("keys 必须是数组")
        try:
            if template:
                job = self.manager.start_template(template)
            else:
                job = self.manager.start_families([str(key) for key in keys])
        except (ValueError, RuntimeError) as exc:
            return self._fail(str(exc))
        return self._ok({"job": job.as_dict()})

    async def page_download_url(self) -> object:
        payload = await request.json(default={})
        url = str(payload.get("url") or "")
        filename = str(payload.get("filename") or "")
        try:
            job = self.manager.start_url(url, filename)
        except (ValueError, RuntimeError) as exc:
            return self._fail(str(exc))
        return self._ok({"job": job.as_dict()})

    async def page_upload(self) -> object:
        if PluginUploadFile is None:  # pragma: no cover
            return self._fail("当前 AstrBot 版本不支持上传", status_code=500)
        files = await request.files()
        upload = files.get("file")
        if not isinstance(upload, PluginUploadFile):
            return self._fail("没有收到文件（字段名必须是 file）")
        temp_dir = self.manager.fonts_dir / UPLOAD_TMP_DIR
        temp_dir.mkdir(parents=True, exist_ok=True)
        # 毫秒时间戳会撞名：两个并发上传写同一个 .part，后一个把前一个截断
        temp = temp_dir / f"upload-{uuid.uuid4().hex}.part"
        try:
            await upload.save(temp, max_bytes=self.manager.upload_limit_bytes)
            data = await asyncio.to_thread(temp.read_bytes)
        except OSError as exc:
            return self._fail(f"读取上传文件失败：{exc}", status_code=500)
        finally:
            temp.unlink(missing_ok=True)
        try:
            info = await self.manager.install_upload(upload.filename or "", data)
        except ValueError as exc:
            return self._fail(str(exc))
        return self._ok({"file": info})

    async def page_delete(self) -> object:
        payload = await request.json(default={})
        try:
            removed = await asyncio.to_thread(
                self.manager.remove, str(payload.get("path") or "")
            )
        except ValueError as exc:
            return self._fail(str(exc))
        except OSError as exc:
            return self._fail(f"删除失败：{exc}", status_code=500)
        await self.manager.after_change()
        return self._ok({"removed": removed, "status": self.manager.status()})

    async def page_refresh(self) -> object:
        """重写字体配置并让渲染侧重新加载（手工改过字体目录后用）。"""
        await self.manager.after_change()
        return self._ok(
            {
                "config_path": str(self.manager.config_path),
                "status": self.manager.status(),
            }
        )

    async def page_specimen(self) -> object:
        """渲染一张字体预览图，验证字体在 Chromium 里确实生效。"""
        if self.specimen is None:
            return self._fail("当前插件实例没有提供渲染能力", status_code=500)
        payload = await request.json(default={})
        families = payload.get("families")
        names = (
            [str(item) for item in families if str(item).strip()]
            if isinstance(families, list)
            else []
        )
        if not names:
            names = _installed_family_names(self.manager)
        # 清晰度：优先用页面填的数字像素比，老客户端仍可传档位名
        factor = _coerce_factor(payload.get("device_scale_factor"))
        raw_scale = payload.get("scale")
        scale = raw_scale if raw_scale in SPECIMEN_SCALES else ""
        raw_text = payload.get("text")
        text = raw_text.strip()[:SPECIMEN_TEXT_LIMIT] if isinstance(raw_text, str) else ""
        raw_weights = payload.get("weights")
        weights = raw_weights if raw_weights in SPECIMEN_WEIGHTS else "both"
        try:
            ok, detail = await self.specimen(names, scale, text, weights, factor)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[t2i] 渲染字体预览失败：{exc}")
            return self._fail(f"渲染失败：{exc}", status_code=500)
        if not ok:
            return self._fail(f"渲染失败：{detail}", status_code=500)
        refused = await asyncio.to_thread(_too_large, detail)
        if refused:
            return self._fail(refused, status_code=500)
        data = await asyncio.to_thread(_read_b64, detail)
        if not data:
            return self._fail("渲染结果读取失败", status_code=500)
        return self._ok(
            {
                "image": f"data:image/png;base64,{data}",
                "families": names,
                "device_scale_factor": factor,
                "scale": scale,
                "text": text,
                "weights": weights,
            }
        )


# 老客户端仍可能传档位名；新页面直接传数字像素比
SPECIMEN_SCALES = ("normal", "high", "ultra")


def _coerce_factor(value: object) -> float | None:
    """把页面传来的清晰度转成像素比；非法值返回 None（交给渲染器默认值）。

    越界值夹到与出图清晰度相同的范围：字体预览自检与真实出图应当能直接对比，
    两处上限不一致时「预览清楚、出图糊」会被误判成渲染问题。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        factor = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if factor <= 0:
        return None
    return clamp_device_scale_factor(factor)

# 每个家族要画哪几种字重的行：两者都画 / 只画常规 / 只画粗体
SPECIMEN_WEIGHTS = ("both", "regular", "bold")

# 自定义预览文字的字符上限：预览图宽度有限，太长会挤成一片
SPECIMEN_TEXT_LIMIT = 120


def _installed_family_names(manager: FontManager) -> list[str]:
    names: list[str] = []
    for item in manager.list_installed():
        for name in item.get("families", []):
            text = str(name)
            if text and text not in names:
                names.append(text)
    return names[:24]


# 预览图要以 data URL 塞进页面，整张常驻前端内存；超过这个大小就不传了
MAX_INLINE_IMAGE_BYTES = 8 * 1024 * 1024


def _too_large(path: str) -> str:
    """预览图过大时返回可读原因，否则空串。"""
    try:
        size = Path(path).stat().st_size
    except OSError as exc:
        logger.warning(f"[t2i] 读取预览图大小失败：{exc}")
        return ""
    if size <= MAX_INLINE_IMAGE_BYTES:
        return ""
    limit_mb = MAX_INLINE_IMAGE_BYTES // (1024 * 1024)
    return (
        f"预览图太大（{size / 1024 / 1024:.1f} MB，上限 {limit_mb} MB），"
        "把清晰度调低一些再试"
    )


def _read_b64(path: str) -> str:
    try:
        return base64.b64encode(Path(path).read_bytes()).decode("ascii")
    except OSError as exc:
        logger.warning(f"[t2i] 读取预览图失败：{exc}")
        return ""
