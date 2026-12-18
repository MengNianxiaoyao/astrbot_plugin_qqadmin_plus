"""群公告：发布（纯文本/带图）与查看。图片先下载到本地再传 OneBot 接口。"""

import asyncio
import contextlib
import textwrap
import time
from pathlib import Path

from astrbot.api import logger
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.utils.datetime_utils import generate_timestamp_id

from ..config import PluginConfig
from ..utils import download_file, extract_event_image_urls, format_time, safe_int


class NoticeHandle:
    def __init__(self, config: PluginConfig):
        self.cfg = config

    @staticmethod
    async def _call_first(client, actions: tuple[str, ...], **payload):
        """按顺序尝试扩展接口名（下划线/不带下划线），返回 (data, 最后异常)。"""
        last_error: Exception | None = None
        for action in actions:
            try:
                return await client.call_action(action, **payload), None
            except Exception as e:
                last_error = e
        return None, last_error

    async def send_group_notice(
        self,
        event: AiocqhttpMessageEvent,
        content: str = "",
        image_url: str | None = None,
    ):
        """(引用图片)发布群公告 xxx"""
        if not content:
            parts = event.get_message_str().split(maxsplit=1)
            content = parts[1].strip() if len(parts) > 1 else ""
        if not content:
            return "未指定群公告内容"

        gid = event.get_group_id()
        image_path: Path | None = None
        if not image_url:
            refs = await extract_event_image_urls(event)
            image_url = next((ref for ref in refs if ref.startswith(("http://", "https://"))), None)
        if image_url:
            if image_url.startswith(("http://", "https://")):
                temp_path = self.cfg.group_notice_dir / f"{gid}_{generate_timestamp_id()}.png"
                logger.debug(f"Group notice image temp path: {temp_path}")
                image_path = await download_file(image_url, temp_path)
                if not image_path:
                    return "图片获取失败"
            else:
                # LLM 工具允许直接给本地图片路径，无需再下载
                local_path = Path(image_url)
                if not await asyncio.to_thread(local_path.is_file):
                    return "图片获取失败"
                image_path = local_path

        payload: dict[str, int | str] = {"group_id": int(gid), "content": content}
        if image_path:
            payload["image"] = str(image_path)

        # go-cqhttp / NapCat 用带下划线的扩展接口名；部分实现只提供不带下划线的版本
        _, last_error = await self._call_first(event.bot, ("_send_group_notice", "send_group_notice"), **payload)
        if last_error is not None:
            logger.warning(f"发布群公告失败: {last_error}")
            return f"群公告发布失败：{last_error}"

        if image_path:
            await self._cleanup_old_images()
        return "群公告已发布"

    async def _cleanup_old_images(self, keep: int = 50, max_age_days: int = 7):
        def _do():
            try:
                d = self.cfg.group_notice_dir
                if not d.exists():
                    return
                files = sorted(((p, p.stat().st_mtime) for p in d.iterdir() if p.is_file()), key=lambda x: x[1])
                cutoff = time.time() - max_age_days * 86400
                total = len(files)
                for idx, (p, mtime) in enumerate(files):
                    if mtime < cutoff or total - idx > keep:
                        with contextlib.suppress(OSError):
                            p.unlink(missing_ok=True)
            except Exception as e:
                logger.debug(f"清理群公告图片失败: {e}")

        await asyncio.to_thread(_do)

    async def get_group_notice(self, event: AiocqhttpMessageEvent):
        """查看群公告"""
        notices, last_error = await self._call_first(
            event.bot, ("_get_group_notice", "get_group_notice"), group_id=int(event.get_group_id())
        )
        if last_error is not None:
            logger.warning(f"获取群公告失败: {last_error}")
            return "获取群公告失败"

        if not isinstance(notices, list):
            return "当前群没有群公告"

        formatted_messages = []
        for notice in notices:
            if not isinstance(notice, dict):
                continue
            ts = safe_int(notice.get("publish_time", 0), None)
            if ts is None:
                continue
            sender_id = notice.get("sender_id", "未知")
            publish_time = format_time(ts, "%Y-%m-%d %H:%M:%S")
            message = notice.get("message") or {}
            message_text = str(message.get("text", "")).replace("&#10;", "\n\n")
            formatted_messages.append(f"【{publish_time}-{sender_id}】\n\n{textwrap.indent(message_text, '    ')}")

        return "\n\n".join(formatted_messages) or "当前群没有群公告"
