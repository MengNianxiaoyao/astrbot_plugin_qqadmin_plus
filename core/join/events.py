from collections.abc import AsyncIterator

from aiocqhttp import CQHttp, MessageSegment
from astrbot.api import logger
from astrbot.api.message_components import Plain
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from ...config import PluginConfig
from ...data import QQAdminDB, QQAdminGlobalList
from ...utils import (
    extract_message_id,
    get_nickname,
    parse_cq_to_chain,
    resolve_allow_ids,
    safe_int,
    unwrap_data,
)
from .review import JoinReviewer
from .state import JoinState


class JoinEvents:
    """进群事件监听：入群申请审核、退群、欢迎与禁言。"""

    def __init__(
        self,
        config: PluginConfig,
        db: QQAdminDB,
        global_list: QQAdminGlobalList,
        group_cache,
        state: JoinState,
        reviewer: JoinReviewer,
    ):
        self.cfg = config
        self.db = db
        self.global_list = global_list
        self._group_cache = group_cache
        self.state = state
        self.reviewer = reviewer

    async def _get_group_name(self, gid: str, account: str) -> str:
        if self._group_cache:
            try:
                group = await self._group_cache.get_group(account, gid)
                name = group.get("group_name", "")
                if name:
                    return name
            except Exception:
                pass
        return gid

    async def _send_admin(self, client: CQHttp, message: str) -> AsyncIterator[str]:
        """向bot管理员私聊发送消息，逐条返回消息ID以便立即登记。"""
        for admin_id in self.cfg.admins_id:
            try:
                result = await client.send_private_msg(user_id=int(admin_id), message=MessageSegment.text(message))
                mid = extract_message_id(result)
                if mid:
                    yield mid
            except Exception as e:
                logger.error(f"无法发送消息给bot管理员：{e}")

    async def event_monitoring(self, event: AiocqhttpMessageEvent):
        """监听进群/退群事件：按事件类型派发到三个命名分支。"""
        raw = getattr(event.message_obj, "raw_message", None)
        if not isinstance(raw, dict):
            logger.debug(f"event_monitoring 忽略非 dict raw_message: {type(raw)}")
            return

        gid: str = str(raw.get("group_id", ""))
        client = event.bot
        uid: str = str(raw.get("user_id", ""))

        # 进群申请事件
        if raw.get("post_type") == "request" and raw.get("request_type") == "group" and raw.get("sub_type") == "add":
            await self._on_join_request(event, raw, gid, uid, client)
        elif raw.get("post_type") == "request" and raw.get("request_type") == "group":
            # 非加群申请（如邀请入群）：本插件只处理主动申请
            logger.debug(f"忽略非主动加群请求: gid={gid} uid={uid} sub_type={raw.get('sub_type')}")
        # 主动退群事件
        elif (
            raw.get("post_type") == "notice"
            and raw.get("notice_type") == "group_decrease"
            and raw.get("sub_type") == "leave"
        ):
            await self._on_leave(event, gid, uid)
        # 进群欢迎、禁言
        elif raw.get("notice_type") == "group_increase" and uid != event.get_self_id():
            await self._on_increase(event, gid, uid, client)

    async def _on_join_request(self, event: AiocqhttpMessageEvent, raw: dict, gid: str, uid: str, client):
        account = str(event.get_self_id())
        # 进群审核总开关
        if not await self.db.get(gid, "join_switch", account=account):
            logger.debug(f"进群审核未开启，跳过: gid={gid} uid={uid}")
            return
        comment = raw.get("comment")
        flag = raw.get("flag", "")
        # 登记本次申请，用于多群同时申请判定
        self.state.register_application(uid, gid, flag, await self._get_group_name(gid, account), account)
        try:
            info = unwrap_data(await client.get_stranger_info(user_id=int(uid))) or {}
            if not isinstance(info, dict):
                info = {}
        except Exception as e:
            logger.warning(f"获取申请人 {uid} 资料失败，转人工审核: {e}")
            info = {}
        nickname = info.get("nickname") or "未知昵称"
        level = None if info.get("isHideQQLevel") else safe_int(info.get("qqLevel") or info.get("level"), None)

        # 判断是否通过（满群时直接拒绝，白名单也不放行）
        approve, reason, code = await self.reviewer.should_approve(gid, uid, account, comment, level, client=client)
        logger.debug(f"进群判定: gid={gid} uid={uid} approve={approve} code={code} reason={reason}")
        # 清理缓存
        if approve is True:
            self.state.clear_fail(f"{account}_{gid}_{uid}")

        # 自动审核
        if approve is not None:
            try:
                await client.set_group_add_request(
                    flag=flag,
                    sub_type="add",
                    approve=approve,
                    reason="" if approve else reason,
                )
                # 自动落定后清除跨群申请记录（转人工的保留，继续阻拦其他群申请）
                self.state.drop_application(uid, gid, account)
                self.state.drop_pending(lambda k, r: r["flag"] == flag and r.get("account", "") == account)
                # 命中免通知类型时不发送通知（按结果代号判定，与展示文案解耦；自动批准/驳回均适用）
                silent = await self.db.get(
                    gid,
                    "join_silent_reasons",
                    ["full", "pending_full", "allow", "white_word", "block", "empty_msg"],
                    account=account,
                )
                silent = set(silent or [])
                if code in silent:
                    return
                approve_msg = f"自动{'批准' if approve else '驳回'}，{reason}"
            except Exception as e:
                logger.warning(f"set_group_add_request failed: {e}")
                return
        else:
            approve_msg = reason

        pending_info = None
        if approve is None:
            pending_info = {
                "gid": gid,
                "uid": uid,
                "nickname": nickname,
                "flag": flag,
                "platform_id": event.get_platform_id(),
                "comment": comment if isinstance(comment, str) else None,
                "account": account,
            }
            # 先登记申请；通知阻塞或失败时，面板与引用文本中的 flag 仍可审批。
            self.state.track_pending(flag, **pending_info)

        # 生成并发送通知
        group_name = await self._get_group_name(gid, account)
        tip = "批准/驳回" if approve is None else "自动审核"
        notice = f"【进群申请-{tip}】\n群：{group_name}\n昵称：{nickname}\nQQ：{uid}\nflag：{flag}\n等级：{level}"
        # 验证消息首尾的空白/换行只会影响排版，拼入前先清理，避免与分隔 \n 叠出空行
        if comment_text := str(comment).strip() if comment else "":
            notice += f"\n{comment_text}"
        if approve_msg:
            notice += f"\n处理结果：{approve_msg}"

        group_config = self.db.get_group_snapshot(gid, account=account)
        if group_config.get("admin_audit", self.cfg.admin_audit):
            async for mid in self._send_admin(client, notice):
                if pending_info and f"{account}:{flag}" in self.state.pending:
                    self.state.track_pending(mid, **pending_info)
        else:
            # event.send() 固定返回 None，拿不到 message_id；这里直接调 OneBot 接口取回执。
            try:
                result = await client.send_group_msg(group_id=int(gid), message=MessageSegment.text(notice))
                mid = extract_message_id(result)
                # 只补充仍待审批的申请，避免慢回执复活已处理记录。
                if mid and pending_info and f"{account}:{flag}" in self.state.pending:
                    self.state.track_pending(mid, **pending_info)
            except Exception as e:
                logger.warning(f"发送进群审核通知失败，尝试事件通道: {e}")
                await event.send(event.plain_result(notice))

    async def _on_leave(self, event: AiocqhttpMessageEvent, gid: str, uid: str):
        account = str(event.get_self_id())
        should_block = await self.db.get(gid, "leave_block", False, account=account)
        should_notify = await self.db.get(gid, "leave_notify", False, account=account)
        if should_block:
            allow_ids = await resolve_allow_ids(self.db, self.global_list, gid, account)
            if uid not in allow_ids:
                await self.reviewer.add_to_block(gid, uid, account)
                did_block = True
            else:
                did_block = False
        else:
            did_block = False
        if should_notify:
            nickname = await get_nickname(event, uid)
            msg = f"{nickname}({uid}) 主动退群了"
            if did_block:
                msg += "，已拉黑"
            await event.send(event.plain_result(msg))

    async def _on_increase(self, event: AiocqhttpMessageEvent, gid: str, uid: str, client):
        account = str(event.get_self_id())
        # 有人进群（含站外直接审批）：对账清除其待审批登记，待审核计数不再占位
        self.state.drop_pending(lambda k, r: r["gid"] == gid and r["uid"] == uid and r.get("account", "") == account)
        self.state.drop_application(uid, gid, account)
        # 进群欢迎
        join_welcome = await self.db.get(gid, "join_welcome", account=account)
        if join_welcome:
            nickname = await get_nickname(event, uid)
            template = str(join_welcome)
            # 纯文本兜底：plain_result 按文本段发送，不会被解析成 CQ 指令
            welcome = template.replace("{nickname}", nickname).replace("{qq}", uid)
            try:
                chain = parse_cq_to_chain(template, allowed_roots=[self.cfg.data_dir, self.cfg.plugin_dir])
            except Exception as e:
                logger.warning(f"解析进群欢迎词失败: {e}, 回退为纯文本")
                chain = []
            # 变量只替换 Plain 文本，昵称/QQ 里携带的 CQ 码不会被当成指令执行
            for seg in chain:
                if isinstance(seg, Plain):
                    seg.text = seg.text.replace("{nickname}", nickname).replace("{qq}", uid)
            if chain:
                try:
                    # 优先用 chain_result (当前主干通用写法)
                    await event.send(event.chain_result(chain))
                except Exception as e:
                    logger.warning(f"发送欢迎词富文本失败: {e}, 回退为纯文本")
                    await event.send(event.plain_result(welcome))
            else:
                await event.send(event.plain_result(welcome))
        # 进群禁言
        join_ban_time = await self.db.get(gid, "join_ban_time", 0, account=account)
        if join_ban_time > 0:
            try:
                await client.set_group_ban(
                    group_id=int(gid),
                    user_id=int(uid),
                    duration=join_ban_time,
                )
            except Exception:
                pass
