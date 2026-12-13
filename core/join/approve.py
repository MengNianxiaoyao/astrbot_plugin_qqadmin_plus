from astrbot.api import logger
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.utils.quoted_message_parser import extract_quoted_message_text

from ...utils import get_reply_message_id
from .state import JoinState


class JoinApprover:
    """人工审批：只处理已登记申请，群聊命令必须在申请所属群执行。"""

    def __init__(self, state: JoinState):
        self.state = state

    @staticmethod
    def _extract_field(text: str, key: str) -> str | None:
        """按“键前缀”定位字段内容，兼容通知行序变化（不依赖固定行号）。"""
        for line in text.splitlines():
            if line.startswith(key):
                value = line[len(key) :].strip()
                if value:
                    return value
        return None

    @staticmethod
    def _settled_hint(exc: Exception) -> str | None:
        """OneBot 报告申请已处理时返回提示，其他错误交给调用方。"""
        msg = str(exc).lower()
        if "already agree" in msg:
            return "这条申请已经被同意了"
        if "already refuse" in msg or "already disagree" in msg:
            return "这条申请已经被驳回了"
        return None

    async def settle(self, client, entry: dict, approve: bool, reason: str = "") -> str:
        """命令与面板共用的审批及状态清理；接口失败保留登记。"""
        flag = entry["flag"]
        account = entry.get("account", "")
        try:
            await client.set_group_add_request(
                flag=flag, sub_type="add", approve=approve, reason="" if approve else reason
            )
        except Exception as exc:
            if (reply := self._settled_hint(exc)) is None:
                raise
        else:
            nickname = entry.get("nickname") or "该用户"
            if approve:
                reply = f"已同意{nickname}进群"
            else:
                reply = f"已拒绝{nickname}进群"
                if reason:
                    reply += f"\n理由：{reason}"
        self.state.drop_application_by_flag(flag, account)
        self.state.drop_pending(lambda k, r: r["flag"] == flag and r.get("account", "") == account)
        return reply

    async def set_approve(self, event: AiocqhttpMessageEvent, extra: str = "", approve: bool = True) -> str | None:
        """引用ID或文本中的 flag 仅用于查登记，不作为可直接执行的凭据。"""
        text = await extract_quoted_message_text(event)
        reply_id = get_reply_message_id(event)
        if not text and not reply_id:
            return "未引用任何【进群申请】"

        account = str(event.get_self_id())
        entry = self.state.pending.get(f"{account}:{reply_id}") or self.state.pending.get(reply_id)
        if entry is None and text:
            flag = self._extract_field(text, "flag：")
            entry = next(
                (r for r in self.state.pending.values() if r["flag"] == flag and r.get("account") == account), None
            )
        if entry is None:
            return "未找到已登记的进群申请，申请可能已失效或已被处理"
        entry_account = entry.get("account", "")
        if entry_account != account and (entry_account or entry.get("platform_id") != event.get_platform_id()):
            return "该申请不属于当前机器人账号"
        if not event.is_private_chat() and entry["gid"] != event.get_group_id():
            return "请在申请所属群内处理，或由 Bot 管理员私聊审批"
        try:
            return await self.settle(event.bot, entry, approve, extra)
        except Exception as e:
            logger.error(f"处理进群申请失败: {e}")
            return "处理失败，该申请可能已失效或已被处理，请核对后重试"

    async def agree_add_group(self, event: AiocqhttpMessageEvent, extra: str = "") -> str | None:
        """批准进群申请"""
        return await self.set_approve(event=event, extra=extra, approve=True)

    async def refuse_add_group(self, event: AiocqhttpMessageEvent, extra: str = "") -> str | None:
        """驳回进群申请"""
        return await self.set_approve(event=event, extra=extra, approve=False)
