"""群文件：上传/删除/查看。路径形态统一经根目录快照解析为 (folder, file)。

路径规则：纯名先按真实目录判文件夹/文件（含点文件夹名优先判文件夹）；
数字按列表序号解析；"a/b" 左为文件夹、右为文件名（数字同样按序号解）。
"""

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path

from astrbot.api import logger
from astrbot.api.message_components import File, Image, Reply, Video
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.utils.datetime_utils import generate_timestamp_id

from ..config import PluginConfig
from ..utils import download_file, extract_dicts, format_time


def _friendly_errors(action: str):
    """入口统一兜底：OneBot 文件接口失败时返回可读文案，不把异常抛给框架。"""

    def decorator(func: Callable[..., Awaitable[str]]):
        @wraps(func)
        async def wrapper(*args, **kwargs) -> str:
            try:
                return await func(*args, **kwargs)
            except Exception as e:
                logger.error(f"{action}失败: {e}")
                return f"{action}失败：{e}"

        return wrapper

    return decorator


@dataclass
class RootFiles:
    """一次根目录快照：文件/文件夹元数据与序号映射，命令内复用避免重复 RPC。"""

    folders: list[dict]
    files: list[dict]
    mapping: dict[int, tuple[str, str]]
    folder_files: dict[str, list[dict]] = field(default_factory=dict)


class FileHandle:
    def __init__(self, config: PluginConfig):
        self.data_dir = config.file_dir

    async def _load_root(self, event: AiocqhttpMessageEvent) -> RootFiles:
        response = await event.bot.get_group_root_files(group_id=int(event.get_group_id()))
        folders = extract_dicts(response, "folders")
        files = extract_dicts(response, "files")
        _, mapping = self._build_listing(folders, files)
        return RootFiles(folders=folders, files=files, mapping=mapping)

    @staticmethod
    def _find_folder(root: RootFiles, folder_name: str) -> dict | None:
        return next((folder for folder in root.folders if folder.get("folder_name") == folder_name), None)

    async def _load_folder_files(self, event: AiocqhttpMessageEvent, root: RootFiles, folder: dict) -> list[dict]:
        """读取文件夹内容；同一命令内按文件夹名缓存，序号解析与后续操作共用一次请求。"""
        folder_name = str(folder.get("folder_name", ""))
        if folder_name in root.folder_files:
            return root.folder_files[folder_name]
        folder_id = folder.get("folder_id")
        if folder_id is None:
            return []
        response = await event.bot.get_group_files_by_folder(
            group_id=int(event.get_group_id()),
            folder_id=folder_id,
        )
        files = extract_dicts(response, "files")
        root.folder_files[folder_name] = files
        return files

    async def _resolve_path(
        self, event: AiocqhttpMessageEvent, root: RootFiles, path: str
    ) -> tuple[str | None, str | None]:
        """
        在已加载的根目录快照上解析路径，返回 (folder_name, file_name)
        支持：
        - "文件夹名" -> (folder_name, None)
        - "文件.zip" -> (None, file_name)
        - "文件夹名/文件.zip" -> (folder_name, file_name)
        - "数字" -> 用快照解析 (folder or file)
        - "数字/数字" -> 用快照解析 (folder序号/文件序号)
        """
        path = path.strip()
        if not path:
            return None, None
        mapping = root.mapping

        # 兼容“文件夹 文件名”；真实名称含空格时按名称处理，含歧义可用 / 明确分隔。
        if (
            "/" not in path
            and not any(item.get("folder_name") == path for item in root.folders)
            and not any(item.get("file_name") == path for item in root.files)
        ):
            parts = path.split(maxsplit=1)
            if len(parts) == 2:
                path = "/".join(parts)

        def resolve_index(index: str, kind_filter: str | None = None) -> tuple[str | None, str | None]:
            """根据序号解析文件夹名或文件名，可选过滤类型，返回(kind, name)"""
            if not index.isdigit():
                return None, None
            idx = int(index)
            if idx not in mapping:
                return None, None
            kind, name = mapping[idx]
            if kind_filter and kind != kind_filter:
                return None, None
            return kind, name

        if "/" in path:
            left, right = path.split("/", 1)

            # 先解析左边文件夹
            _, folder_name = resolve_index(left, "folder")
            folder_name = folder_name or left  # 左边不是数字就直接当字符串用

            # 如果右边是数字，需要进入对应文件夹再解析（复用根目录快照与文件夹缓存）
            if right.isdigit() and folder_name:
                target_folder = self._find_folder(root, folder_name)
                if target_folder:
                    files = await self._load_folder_files(event, root, target_folder)
                    _, file_mapping = self._build_listing([], files)
                    idx = int(right)
                    if idx in file_mapping and file_mapping[idx][0] == "file":
                        file_name = file_mapping[idx][1]
                        return folder_name, file_name

            # 如果右边不是纯数字或者没解析到，就直接当文件名
            return folder_name, right

        else:
            # 先按实际目录判断，避免含点的文件夹名（如 v1.0）被误判为文件
            folder_names = {name for kind, name in mapping.values() if kind == "folder"}
            file_names = {name for kind, name in mapping.values() if kind == "file"}
            if path in folder_names:
                return path, None
            if path in file_names:
                return None, path
            if path.isdigit():
                idx = int(path)
                if idx in mapping:
                    kind, name = mapping[idx]
                    return (name, None) if kind == "folder" else (None, name)
                return None, None
            # 兜底：含点按文件，否则按文件夹
            return (None, path) if "." in path else (path, None)

    def _build_listing(self, folders: list[dict], files: list[dict], title: str = "") -> tuple[str, dict]:
        """从文件夹/文件对象构造展示文本与序号映射，每个文件夹下文件序号从 1 开始。"""
        info = [title]
        mapping: dict[int, tuple[str, str]] = {}

        idx = 1
        for folder in folders:
            info.append(f"▶{idx}. {folder.get('folder_name', '未知')}")
            mapping[idx] = ("folder", folder.get("folder_name", ""))
            idx += 1

        for file in files:
            info.append(f"📄{idx}. {file.get('file_name', '未知')}")
            mapping[idx] = ("file", file.get("file_name", ""))
            idx += 1

        return "\n".join(info), mapping

    def _format_file_info(self, file: dict) -> str:
        """格式化文件信息"""
        lines = [f"【📄 {file.get('file_name', '未知')}】"]
        try:
            size = int(file.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        if size < 1024**2:
            lines.append(f"文件大小: {size / 1024:.2f} KB")
        else:
            lines.append(f"文件大小: {size / (1024**2):.2f} MB")

        lines.append(f"上传者：{file.get('uploader_name', '未知')}({file.get('uploader', '未知')})")
        lines.append(f"下载次数：{file.get('download_times', '未知')}")

        if upload_time := file.get("upload_time", 0):
            lines.append(f"上传时间：{format_time(upload_time, '%Y-%m-%d %H:%M:%S')}")
        dead_time = file.get("dead_time") or 0
        lines.append(f"过期时间：{'永久有效' if dead_time == 0 else format_time(dead_time, '%Y-%m-%d %H:%M:%S')}")
        if modify_time := file.get("modify_time", 0):
            lines.append(f"修改时间：{format_time(modify_time, '%Y-%m-%d %H:%M:%S')}")
        logger.debug(f"文件ID：{file.get('file_id', '未知')}")
        return "\n".join(lines)

    async def _get_file_in_folder(
        self, event: AiocqhttpMessageEvent, root: RootFiles, folder_name: str, file_name: str
    ):
        """返回目标文件夹和文件对象，复用根目录快照与文件夹内容缓存。"""
        if not folder_name:
            return None, None
        target_folder = self._find_folder(root, folder_name)
        if not target_folder:
            return None, None
        files = await self._load_folder_files(event, root, target_folder)
        file = next((f for f in files if f.get("file_name") == file_name), None)
        return target_folder, file

    async def _save_temp_file(self, event: AiocqhttpMessageEvent, file_name: str):
        """获取文件URL并下载，返回保存路径"""
        chain = event.message_obj.message
        reply_seg = next((item for item in chain if isinstance(item, Reply)), None)
        reply_chain = reply_seg.chain if reply_seg else None
        seg = next((item for item in (reply_chain or []) if isinstance(item, File | Image | Video)), None)
        if seg:
            if url := getattr(seg, "url", None) or getattr(seg, "file", None):
                logger.info(f"正在从URL下载文件：{url}")
                # 文件名可能源自用户输入：取 basename 并清洗，杜绝 '..' 路径穿越逃出 data_dir
                safe_name = re.split(r"[\\/]", str(file_name))[-1].strip()
                safe_name = re.sub(r'[<>:"|?*]', "_", safe_name)
                if not safe_name or safe_name in {".", ".."}:
                    logger.error(f"非法文件名，已拒绝保存：{file_name}")
                    return None
                file_path = self.data_dir / f"{generate_timestamp_id()}_{safe_name}"
                # 只认本次下载结果：同名旧文件残留时不能当成本次上传内容
                if await download_file(url, file_path):
                    return file_path
                logger.error(f"下载文件失败：{url}")
            else:
                return None

    async def _ensure_folder(self, event: AiocqhttpMessageEvent, root: RootFiles, folder_name: str):
        """
        确保群文件夹存在，如果不存在则创建，返回目标文件夹数据
        """
        group_id = int(event.get_group_id())
        client = event.bot

        target_folder = self._find_folder(root, folder_name)
        if target_folder:
            return target_folder

        # 清理非法字符
        safe_name = re.sub(r"[\\/:*?\"<>|]", "", folder_name)[:30]
        # NapCat 主字段为 name，folder_name 仅作兼容；部分实现没有该扩展接口，
        # 创建失败（含已存在）时仍尝试按名查找一次，找不到由调用方提示。
        try:
            await client.create_group_file_folder(
                group_id=group_id,
                name=safe_name,
            )
        except Exception as e:
            logger.warning(f"创建群文件夹失败: {e}")
        # 创建接口不保证返回 folder_id，重新拉一次根目录快照定位
        created = await self._load_root(event)
        return self._find_folder(created, safe_name)

    @_friendly_errors("上传群文件")
    async def upload_group_file(self, event: AiocqhttpMessageEvent, path: str):
        """上传群文件"""
        root = await self._load_root(event)
        folder_name, file_name = await self._resolve_path(event, root, path)
        if not file_name:
            return "路径未包含文件名，无法上传"

        # 拼接本地缓存路径
        file_path = await self._save_temp_file(event, file_name)
        if not file_path or not file_path.exists():
            return "请引用一个文件"

        try:
            return await self._upload_file(event, root, file_path, file_name, folder_name)
        finally:
            # 本地只是上传中转，无论成功失败都清掉，避免长期堆积
            try:
                file_path.unlink(missing_ok=True)
            except Exception as e:
                logger.debug(f"清理上传临时文件失败: {e}")

    @_friendly_errors("上传群文件")
    async def upload_local_file(self, event: AiocqhttpMessageEvent, path: str, folder: str = ""):
        """上传本地文件；源文件归调用方所有，不作临时文件清理。"""
        file_path = await asyncio.to_thread(Path(path).resolve)
        if not await asyncio.to_thread(file_path.is_file):
            return "本地文件不存在"
        root = await self._load_root(event)
        return await self._upload_file(event, root, file_path, file_path.name, folder)

    async def _upload_file(
        self, event: AiocqhttpMessageEvent, root: RootFiles, file_path: Path, file_name: str, folder_name: str | None
    ) -> str:
        payload = {"group_id": int(event.get_group_id()), "file": str(file_path), "name": file_name}
        if folder_name:
            folder = await self._ensure_folder(event, root, folder_name)
            if not folder:
                return f"群文件夹【{folder_name}】创建或查找失败，已取消上传"
            payload["folder"] = folder["folder_id"]
        await event.bot.upload_group_file(**payload)
        return f"群文件已上传：{folder_name + '/' if folder_name else ''}{file_name}"

    @_friendly_errors("删除群文件")
    async def delete_group_file(self, event: AiocqhttpMessageEvent, path: str):
        """删除群文件夹或群文件"""
        root = await self._load_root(event)
        folder_name, file_name = await self._resolve_path(event, root, path)
        if not folder_name and not file_name:
            return "请指定要删除的文件夹或文件"
        group_id = int(event.get_group_id())

        # 删除文件
        if file_name:
            file = None
            if folder_name:
                target_folder, file = await self._get_file_in_folder(event, root, folder_name, file_name)
                if not target_folder or not file:
                    return f"{path} 不存在"
            else:
                file = next((f for f in root.files if f.get("file_name") == file_name), None)
            if file:
                payload = {"group_id": group_id, "file_id": file["file_id"]}
                if file.get("busid"):
                    payload["busid"] = file["busid"]
                await event.bot.delete_group_file(**payload)
                return f"已删除群文件：📄{file_name}"

        # 删除文件夹
        elif folder_name and not file_name:
            if target_folder := self._find_folder(root, folder_name):
                await event.bot.delete_group_folder(group_id=group_id, folder_id=target_folder["folder_id"])
                return f"已删除群文件夹：▶{folder_name}"
            else:
                return f"群文件夹【{folder_name}】不存在"
        return "未找到要删除的群文件或文件夹"

    @_friendly_errors("查看群文件")
    async def view_group_file(self, event: AiocqhttpMessageEvent, path) -> str:
        """查看群文件/目录，path 可以是 文件夹名、文件名 或 文件夹名/文件名"""
        root = await self._load_root(event)
        if not path:
            # 查看根目录
            text, _ = self._build_listing(root.folders, root.files, "【群文件根目录】")
            return text

        folder_name, file_name = await self._resolve_path(event, root, str(path))

        if folder_name and file_name:
            target_folder, file = await self._get_file_in_folder(event, root, folder_name, file_name)
            if not file:
                return f"未能找到群文件：📄{file_name}"
            return self._format_file_info(file)

        if folder_name and not file_name:
            target_folder = self._find_folder(root, folder_name)
            if target_folder:
                files = await self._load_folder_files(event, root, target_folder)
                text, _ = self._build_listing([], files, f"【{folder_name}】")
                return text
            else:
                # 根目录单文件
                if file := next(
                    (f for f in root.files if folder_name == f.get("file_name")),
                    None,
                ):
                    return self._format_file_info(file)
                else:
                    return f"未能找到【{folder_name}】"
        elif not folder_name and file_name:
            # 根目录文件
            if file := next(
                (f for f in root.files if file_name == f.get("file_name")),
                None,
            ):
                return self._format_file_info(file)

            else:
                return f"未能找到群文件：📄{file_name}"
        return "未找到群文件"
