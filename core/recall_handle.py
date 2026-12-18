"""撤回：引用单条直接撤；@对象则拉最近 N 条（默认 10，上限 50）并发批量撤。"""

import asyncio

from astrbot.api import logger
from astrbot.api.message_components import At
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from ..utils import extract_messages, get_reply_message_id, resolve_target_ids


class RecallHandle:
    async def delete_msg(self, event: AiocqhttpMessageEvent) -> str | None:
        """(引用消息)撤回 | 撤回 @某人(默认bot) 数量(默认10)"""
        client = event.bot
        chain = event.get_messages()
        if not chain:
            return "未获取到可撤回的消息"
        if reply_id := get_reply_message_id(event):
            try:
                await client.delete_msg(message_id=int(reply_id))
            except Exception:
                return "我无权撤回这条消息"
            return None

        # 真实 @ 或纯文本 @ 都支持；只 @bot/@全体 时仍按旧行为撤回 bot 自己的消息
        target_ids = await resolve_target_ids(event, include_reply=False)
        if any(isinstance(seg, At) for seg in chain):
            target_ids = target_ids or [event.get_self_id()]
        if not target_ids:
            return "用法：引用要撤回的消息，或 撤回 @群友 [数量]"

        target_set = {str(uid) for uid in target_ids}
        # 排除 @ 目标自身的 QQ 号 token，避免“撤回 @12345”把尾号误当成数量
        count_parts = [p for p in event.get_message_str().split() if p not in target_set]
        end_arg = count_parts[-1] if count_parts else ""
        count = max(1, min(int(end_arg) if end_arg.isdigit() else 10, 50))

        # message_seq / reverse_order 在 go-cqhttp 与 NapCat 上兼容性不一致；
        # 不传 message_seq 即取最近消息，顺序对“按发送者筛选撤回”没有影响。
        try:
            async with asyncio.timeout(10):
                result = await client.get_group_msg_history(group_id=int(event.get_group_id()), count=count)
        except Exception as e:
            logger.warning(f"获取群聊消息记录失败: {e}")
            return "获取群聊消息记录失败"

        messages = extract_messages(result)
        msg_ids = [
            mid
            for m in messages
            if str((m.get("sender") or {}).get("user_id")) in target_set and (mid := m.get("message_id"))
        ]
        sem = asyncio.Semaphore(10)

        async def try_delete(message_id) -> bool:
            async with sem:
                try:
                    await client.delete_msg(message_id=message_id)
                    return True
                except Exception:
                    return False

        delete_count = sum(await asyncio.gather(*(try_delete(mid) for mid in msg_ids)))
        return f"已从{len(messages)}条消息中撤回{delete_count}条"
