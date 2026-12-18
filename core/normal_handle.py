"""基础群管动作：禁言/全员禁言/名片/头衔/踢/拉黑/管理员/精华/头像/群名。

约定：方法只返回待发送的字符串（或 None 表无输出），不直接 send；
权限与事件终止由 main 层装饰器处理。target_id 有值时走 LLM/程序调用，
为空时从 @ 解析。
"""

from collections.abc import Awaitable, Callable

from astrbot.api import logger
from astrbot.api.message_components import Reply
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from ..config import PluginConfig
from ..data import QQAdminDB, QQAdminGlobalList
from ..utils import extract_event_image_urls, format_time, get_nickname, resolve_target_ids, safe_int

_TARGET_HINT = "（请使用真正的 @ 或引用其消息）"


class NormalHandle:
    def __init__(
        self,
        config: PluginConfig,
        db: QQAdminDB,
        global_list: QQAdminGlobalList,
    ):
        self.cfg = config
        self.db = db
        self.global_list = global_list

    async def _for_each_target(
        self,
        event: AiocqhttpMessageEvent,
        target_id: str | int,
        empty_action: str,
        fail_action: str,
        op: Callable[[str | int], Awaitable[str]],
    ) -> str:
        tids = [target_id] if target_id else await resolve_target_ids(event)
        if not tids:
            return f"未指定要{empty_action}的用户{_TARGET_HINT}"
        results: list[str] = []
        for tid in tids:
            try:
                results.append(await op(tid))
            except Exception as e:
                logger.warning(f"{fail_action}用户{tid}失败: {e}")
                results.append(f"用户[{tid}]{fail_action}失败")
        return "\n".join(results)

    async def set_group_ban(
        self,
        event: AiocqhttpMessageEvent,
        ban_time: int | str | None = None,
        target_id: str | int = "",
    ):
        group_config = self.db.get_group_snapshot(event.get_group_id(), account=event.get_self_id())
        duration = self.cfg.get_ban_time_with_range(group_config.get("random_ban_time"), safe_int(ban_time, None))
        action = "解除禁言" if duration == 0 else "禁言"
        gid = int(event.get_group_id())

        async def _ban(tid: str | int) -> str:
            await event.bot.set_group_ban(group_id=gid, user_id=int(tid), duration=duration)
            if duration == 0:
                target_name = await get_nickname(event, user_id=tid)
                return f"{target_name}（{tid}）已被解除禁言"
            return f"用户[{tid}]已被禁言{duration}秒"

        return await self._for_each_target(event, target_id, "禁言", action, _ban)

    async def set_group_whole_ban(self, event: AiocqhttpMessageEvent, enable: bool):
        try:
            await event.bot.set_group_whole_ban(group_id=int(event.get_group_id()), enable=enable)
        except Exception as e:
            logger.warning(f"全体禁言操作失败: {e}")
            return f"全体禁言操作失败：{e}"
        return "已开启全体禁言" if enable else "已关闭全体禁言"

    async def set_group_card(
        self,
        event: AiocqhttpMessageEvent,
        target_id: str | int = "",
        target_card: str | int = "",
    ):
        gid = int(event.get_group_id())

        async def _set_card(tid: str | int) -> str:
            target_name = await get_nickname(event, user_id=tid)
            await event.bot.set_group_card(group_id=gid, user_id=int(tid), card=str(target_card))
            return f"已修改{target_name}的群昵称为【{target_card}】" if target_card else f"已清除{target_name}的群昵称"

        return await self._for_each_target(event, target_id, "设置群昵称", "群昵称设置", _set_card)

    async def set_group_special_title(
        self,
        event: AiocqhttpMessageEvent,
        target_id: str | int = "",
        special_title: str | int = "",
    ):
        if special_title and len(str(special_title)) > 6:
            return "头衔长度不能超过6个字符"
        gid = int(event.get_group_id())

        async def _set_title(tid: str | int) -> str:
            target_name = await get_nickname(event, user_id=tid)
            await event.bot.set_group_special_title(
                group_id=gid,
                user_id=int(tid),
                special_title=str(special_title),
                duration=-1,
            )
            return f"已修改{target_name}的头衔为【{special_title}】" if special_title else f"已清除{target_name}的头衔"

        return await self._for_each_target(event, target_id, "设置头衔", "头衔设置", _set_title)

    async def set_group_kick(self, event: AiocqhttpMessageEvent, target_id: str | int = ""):
        gid = int(event.get_group_id())

        async def _kick(tid: str | int) -> str:
            target_name = await get_nickname(event, user_id=tid)
            await event.bot.set_group_kick(group_id=gid, user_id=int(tid), reject_add_request=False)
            return f"已将【{tid}-{target_name}】踢出本群"

        return await self._for_each_target(event, target_id, "踢出", "踢出", _kick)

    async def set_group_block(self, event: AiocqhttpMessageEvent, target_id: str | int = ""):
        gid_str = event.get_group_id()
        gid = int(gid_str)
        account = event.get_self_id()
        use_global_block = await self.db.get(gid_str, "use_global_block", False, account=account)

        async def _block(tid: str | int) -> str:
            target_name = await get_nickname(event, user_id=tid)
            await event.bot.set_group_kick(group_id=gid, user_id=int(tid), reject_add_request=True)
            if use_global_block:
                await self.global_list.add("block", tid, account)
            else:
                await self.db.add(gid_str, "block_ids", str(tid), account=account)
            return f"已将【{tid}-{target_name}】踢出本群并拉黑!"

        return await self._for_each_target(event, target_id, "拉黑", "拉黑", _block)

    async def set_group_admin(self, event: AiocqhttpMessageEvent, enable: bool):
        gid = int(event.get_group_id())

        async def _set_admin(tid: str | int) -> str:
            target_name = await get_nickname(event, user_id=tid)
            await event.bot.set_group_admin(group_id=gid, user_id=int(tid), enable=enable)
            return f"{target_name}已被设为管理员" if enable else f"{target_name}的管理员身份已被取消"

        return await self._for_each_target(event, "", "操作", "管理员操作", _set_admin)

    async def set_essence_msg(
        self,
        event: AiocqhttpMessageEvent,
        enable: bool,
        message_id: str | int = "",
    ):
        if message_id:
            try:
                message = await event.bot.get_msg(message_id=int(message_id))
            except Exception as e:
                logger.warning(f"获取精华目标消息失败: {e}")
                return "无法确认目标消息所属群，请稍后重试"
            if not isinstance(message, dict) or str(message.get("group_id", "")) != event.get_group_id():
                return "只能操作当前群的精华消息"
        else:
            chain = event.get_messages()
            first_seg = chain[0] if chain else None
            if not isinstance(first_seg, Reply):
                return "未指定要设置精华的消息"
            message_id = first_seg.id

        action, api, ok_msg = (
            ("设置精华", event.bot.set_essence_msg, "已设为精华消息")
            if enable
            else ("取消精华", event.bot.delete_essence_msg, "已取消精华消息")
        )
        try:
            await api(message_id=int(message_id))
        except Exception as e:
            logger.warning(f"{action}失败: {e}")
            return f"{action}失败：{e}"
        return ok_msg

    @staticmethod
    def _flatten_essence_content(content) -> str:
        """把 NapCat 的 content 段数组或 go-cqhttp 的纯文本压成一行摘要。"""
        match content:
            case str():
                return content.strip()
            case dict():
                return str(content.get("text", "")).strip()
            case list():
                parts: list[str] = []
                for seg in content:
                    if not isinstance(seg, dict):
                        continue
                    data = seg.get("data") or {}
                    match seg.get("type"):
                        case "text":
                            parts.append(str(data.get("text", "")))
                        case "image":
                            parts.append("[图片]")
                        case "at":
                            parts.append(f"@{data.get('qq', '')}")
                        case "face" | "mface":
                            parts.append("[表情]")
                return "".join(parts).strip()
            case _:
                return ""

    async def get_essence_msg_list(self, event: AiocqhttpMessageEvent):
        """查看群精华"""
        try:
            essence_data = await event.bot.get_essence_msg_list(group_id=int(event.get_group_id()))
        except Exception as e:
            logger.warning(f"获取群精华失败: {e}")
            return f"获取群精华失败：{e}"
        if not isinstance(essence_data, list) or not essence_data:
            return "没有群精华消息"

        lines: list[str] = []
        for idx, item in enumerate(essence_data, 1):
            if not isinstance(item, dict):
                continue
            nickname = item.get("sender_nick") or item.get("sender_id") or "未知"
            meta = [f"{idx}. {nickname}"]
            ts = item.get("sender_time") or item.get("operator_time")
            if ts and (ts_int := safe_int(ts, None)) is not None:
                meta.append(format_time(ts_int))
            if message_id := item.get("message_id"):
                meta.append(f"ID:{message_id}")
            lines.append(" ".join(meta))
            if summary := self._flatten_essence_content(item.get("message") or item.get("content")):
                lines.append(f"   {summary[:200]}")
        return "\n".join(lines) or "没有群精华消息"

    async def set_group_portrait(self, event: AiocqhttpMessageEvent, image_url: str | None = None):
        if not image_url:
            refs = await extract_event_image_urls(event)
            image_url = refs[0] if refs else None
        if not image_url:
            return "未获取到新头像"
        try:
            await event.bot.set_group_portrait(group_id=int(event.get_group_id()), file=image_url)
        except Exception as e:
            logger.warning(f"设置群头像失败: {e}")
            return f"设置群头像失败：{e}"
        return "群头像已更新"

    async def set_group_name(self, event: AiocqhttpMessageEvent, group_name: str | int | None = None):
        if not group_name:
            return "未输入新群名"
        try:
            await event.bot.set_group_name(group_id=int(event.get_group_id()), group_name=str(group_name))
        except Exception as e:
            logger.warning(f"设置群名失败: {e}")
            return f"设置群名失败：{e}"
        return f"本群群名更新为：{group_name}"
