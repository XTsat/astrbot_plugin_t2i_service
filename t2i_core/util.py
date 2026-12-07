import glob
import os
import time
import uuid
from typing import Optional

from .logger import get_logger as _get_logger

logger = _get_logger()


def get_image_lifetime() -> int:
    """
    从环境变量读取图片生命时间，默认为24小时

    Returns:
        int: 图片生命时间（秒）
    """
    lifetime_hours = os.getenv("IMAGE_LIFETIME_HOURS", "24")
    try:
        return int(lifetime_hours) * 3600
    except ValueError:
        logger.warning(
            f"Invalid IMAGE_LIFETIME_HOURS value: {lifetime_hours}, using default 24 hours"
        )
        return 24 * 3600


def _remove_file(file_path: str) -> bool:
    """删一个文件；成功返回 True，失败记一条 error 并返回 False。"""
    try:
        os.remove(file_path)
        return True
    except OSError as exc:
        logger.error(f"Failed to remove file {file_path}: {exc}")
        return False


def cleanup_expired_files(
    data_dir: str = "data",
    lifetime_seconds: Optional[int] = None,
    max_files: Optional[int] = None,
    max_total_bytes: Optional[int] = None,
) -> int:
    """
    清理过期的文件，并可选地把目录总量压在上限以内。

    只按 TTL 清理有个前提：写入速率低到 TTL 之内不会把磁盘写满。高频出图
    （1 张/秒、约 200KB）一天能写十几 GB，在 24 小时 TTL 生效前就 ENOSPC，
    而磁盘满只会在截图落盘时报错，表现为「出图全挂」。所以额外按「文件数」
    与「总字节」两个上限，从最旧的文件开始删。

    Args:
        data_dir: 数据目录路径
        lifetime_seconds: 文件生命时间（秒），如果不提供则从环境变量读取
        max_files: 文件数上限；None 表示不限
        max_total_bytes: 总字节上限；None 表示不限

    Returns:
        int: 清理的文件数量
    """
    if lifetime_seconds is None:
        lifetime_seconds = get_image_lifetime()

    if not os.path.exists(data_dir):
        return 0

    current_time = time.time()
    cleanup_count = 0
    expired_count = 0

    # 查找所有文件
    pattern = os.path.join(data_dir, "*")
    files = [path for path in glob.glob(pattern) if os.path.isfile(path)]

    # 收集 (修改时间, 大小, 路径)，任何一项取不到就跳过：删不掉的文件不该让整轮清理失败
    entries: list[tuple[float, int, str]] = []
    for file_path in files:
        try:
            stat = os.stat(file_path)
        except OSError as exc:
            logger.warning(f"Failed to stat {file_path}: {exc}")
            continue
        if current_time - stat.st_mtime > lifetime_seconds:
            if _remove_file(file_path):
                cleanup_count += 1
                expired_count += 1
            continue
        entries.append((stat.st_mtime, stat.st_size, file_path))

    # 剩下的都还没过期：按容量上限从最旧的开始删，保证目录不会无限增长
    if max_files is not None or max_total_bytes is not None:
        entries.sort(key=lambda item: item[0])
        total_bytes = sum(item[1] for item in entries)
        kept = len(entries)
        capped_count = 0
        for _mtime, size, file_path in entries:
            over_files = max_files is not None and kept > max_files
            over_bytes = max_total_bytes is not None and total_bytes > max_total_bytes
            if not (over_files or over_bytes):
                break
            if _remove_file(file_path):
                cleanup_count += 1
                capped_count += 1
                kept -= 1
                total_bytes -= size
        if capped_count:
            logger.warning(
                f"输出目录超过容量上限，已按最旧优先清理 {capped_count} 个文件"
                f"（限制 {max_files if max_files is not None else '不限'} 个 / "
                f"{max_total_bytes if max_total_bytes is not None else '不限'} 字节）"
            )

    # 只按过期删才报「expired」：容量淘汰已经单独打过 warning，别混成一句话
    if expired_count > 0:
        logger.info(f"Cleaned up {expired_count} expired files")

    return cleanup_count


def generate_data_path(
    suffix: str = "html", namespace: str = "default", data_dir: str = "data"
) -> tuple[str, str]:
    """生成 data 目录下的文件路径。

    Args:
        suffix: 文件后缀（不含点）。
        namespace: 文件名前缀，便于区分用途。
        data_dir: 数据目录；插件模式传入插件数据目录，独立服务模式默认为 ./data。
    """
    os.makedirs(data_dir, exist_ok=True)
    # 同时返回相对和绝对路径
    filename = f"{namespace}_{int(time.time())}_{uuid.uuid4().hex[:8]}.{suffix}"
    return os.path.join(data_dir, filename), os.path.abspath(
        os.path.join(data_dir, filename)
    )
