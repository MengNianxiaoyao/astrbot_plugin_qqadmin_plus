"""投票模块：一群一票的状态机、阈值提前通过与 TTL 多数决结算。"""

import asyncio
from dataclasses import dataclass, field

from astrbot.api import logger
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from ...config import PluginConfig
from ...data import QQAdminDB
from ...permission.levels import PermLevel
from ...permission.manager import PermissionManager
from ...utils import BackgroundTasks, get_nickname, resolve_target_ids, safe_int, send_group_text


@dataclass(slots=True)
class _VoteRecord:
    kind: str
    target: str
    starter: str
    ban_time: int
    threshold: int
    votes: dict[str, bool] = field(default_factory=dict)
    settling: bool = False
    expired: bool = False

    @property
    def label(self) -> tuple[str, str]:
        return ("踢出投票", "踢出") if self.kind == "kick" else ("禁言投票", "禁言")

    def tally(self) -> tuple[int, int]:
        agree = sum(self.votes.values())
        return agree, len(self.votes) - agree


class VoteSession:
    """投票模块：一群一票的状态机、阈值提前通过与 TTL 多数决结算。"""

    def __init__(self, config: PluginConfig, db: QQAdminDB, permissions: PermissionManager):
        self.cfg = config
        self.db = db
        self.permissions = permissions
        # (账号, 群号) -> 当前投票；settling 标记处罚已经开始，之后不能取消或再次结算。
        self.vote_cache: dict[tuple[str, str], _VoteRecord] = {}
        self._settle_tasks = BackgroundTasks("投票结算任务")

    async def _punish(self, bot_client, gid_int: int, record: _VoteRecord):
        """执行投票通过的处罚（禁言/踢出）；失败抛异常由调用方处理。"""
        if record.kind == "kick":
            await bot_client.set_group_kick(
                group_id=gid_int,
                user_id=int(record.target),
                reject_add_request=False,
            )
        else:
            await bot_client.set_group_ban(
                group_id=gid_int,
                user_id=int(record.target),
                duration=record.ban_time,
            )

    def _clear_record(self, key: tuple[str, str], record: _VoteRecord) -> None:
        if self.vote_cache.get(key) is record:
            self.vote_cache.pop(key)

    async def _settle_vote(self, group_id: str, gid_int: int, bot_client, event, record: _VoteRecord, ttl: int):
        """TTL 到期按多数票结算（平票视为否决）；仅清理自己那条记录。"""
        await asyncio.sleep(ttl)
        key = (event.get_self_id(), group_id)
        if self.vote_cache.get(key) is not record or record.settling:
            return  # 已被提前结算或取消
        record.expired = True
        agree_count, disagree_count = record.tally()
        _, action = record.label
        nickname2 = await get_nickname(event, record.target)

        if self.vote_cache.get(key) is not record or record.settling:
            return
        record.settling = True

        # 到期按多数票决定（平票视为否决）
        try:
            if agree_count > disagree_count:
                try:
                    await self._punish(bot_client, gid_int, record)
                except Exception:
                    logger.error(f"bot在群{group_id}权限不足，{action}失败")
                    await send_group_text(bot_client, gid_int, f"投票通过，但{action}{nickname2}失败（权限不足）")
                else:
                    await send_group_text(bot_client, gid_int, f"投票时间到！已{action}{nickname2}")
            else:
                await send_group_text(bot_client, gid_int, f"投票时间到！{action}被否决，{nickname2}安全了")
        except Exception as e:
            logger.warning(f"群{group_id}投票结算通知发送失败: {e}")
        finally:
            self._clear_record(key, record)

    async def start_vote_mute(self, event, ban_time: int | None = None) -> str | None:
        """发起投票禁言：一群同时只能有一场投票"""
        return await self._start_vote(event, "mute", ban_time)

    async def start_vote_kick(self, event) -> str | None:
        """发起投票踢人：一群同时只能有一场投票"""
        return await self._start_vote(event, "kick")

    async def _start_vote(self, event, kind: str, ban_time: int | None = None) -> str | None:
        target_ids = await resolve_target_ids(event)
        if not target_ids:
            return "未指定要投票的用户（请使用真正的 @ 或引用其消息）"
        target_id = target_ids[0]
        group_id = event.get_group_id()
        key = (event.get_self_id(), group_id)
        group_config = self.db.get_group_snapshot(group_id, account=event.get_self_id())
        if kind == "mute":
            # 命令参数可能以字符串传入，先归一化再交给范围解析
            ban_time = self.cfg.get_ban_time_with_range(group_config.get("random_ban_time"), safe_int(ban_time, None))
        # 结算不依赖发起时的 event 会话：预捕获 client 与群号，TTL 后直发群消息
        bot_client = event.bot
        gid_int = int(group_id)

        if existing := self.vote_cache.get(key):
            existing_name, _ = existing.label
            if existing.target == target_id:
                return f"已存在对该用户的{existing_name}，可发送「取消投票」结束当前投票"
            nickname0 = await get_nickname(event, existing.target)
            return f"群内已有对 {nickname0} 正在进行的{existing_name}，可发送「取消投票」结束当前投票"

        vote_ban = group_config.get("vote_ban", {})
        ttl = int(vote_ban.get("ttl", self.cfg.vote_ban.ttl))
        threshold = int(vote_ban.get("threshold", self.cfg.vote_ban.threshold))

        record = _VoteRecord(
            kind=kind,
            target=target_id,
            starter=str(event.get_sender_id()),
            ban_time=ban_time if kind == "mute" else 0,
            threshold=threshold,
        )
        self.vote_cache[key] = record
        self._settle_tasks.spawn(self._settle_vote(group_id, gid_int, bot_client, event, record, ttl))

        nickname = await get_nickname(event, target_id)
        if self.vote_cache.get(key) is not record or record.expired:
            return "该投票已结束"
        vote_name, _ = record.label
        if kind == "kick":
            return f"已发起对 {nickname} 的踢出投票，输入“【/赞同踢人】或【/反对踢人】”进行表态\n赞同满{threshold}票直接通过，{ttl}秒后结算（仅发起人/管理员可取消投票）"
        return f"已发起对 {nickname} 的{vote_name}(禁言{ban_time}秒)，输入“【/赞同禁言】或【/反对禁言】”进行表态\n赞同满{threshold}票直接通过，{ttl}秒后结算（仅发起人/管理员可取消投票）"

    def stop(self):
        """插件停止时取消所有待结算任务并丢弃投票状态，避免重载后旧任务仍执行处罚。"""
        self._settle_tasks.cancel()
        self.vote_cache.clear()

    async def cancel_vote_mute(self, event: AiocqhttpMessageEvent) -> str | None:
        """取消当前群正在进行的投票（仅发起人/管理员；权限由装饰器校验）；结算任务醒来后见记录已消失会自动退出"""
        key = (event.get_self_id(), event.get_group_id())
        record = self.vote_cache.get(key)
        if not record:
            return "当前没有进行中的投票"
        sender_id = str(event.get_sender_id())
        if sender_id != record.starter and await self.permissions.get_perm_level(event, sender_id) > PermLevel.ADMIN:
            return "仅投票发起人或管理员可取消投票"
        if self.vote_cache.get(key) is not record:
            return "该投票已结束"
        if record.settling:
            return "投票已开始结算，无法取消"
        self.vote_cache.pop(key)
        vote_name, _ = record.label
        nickname = await get_nickname(event, record.target)
        return f"已取消对 {nickname} 的{vote_name}"

    async def vote_mute(self, event: AiocqhttpMessageEvent, agree: bool) -> str | None:
        """
        赞同/反对当前投票（一群同时只有一场）
        agree=True 表示赞同，False 表示反对
        """
        group_id = event.get_group_id()
        key = (event.get_self_id(), group_id)
        voter_id = event.get_sender_id()

        record = self.vote_cache.get(key)
        if not record:
            return "当前没有进行中的投票"
        if str(voter_id) == str(record.target):
            return "被投票者不能参与表态"
        if record.settling or record.expired:
            return "投票正在结算，请稍候"

        record.votes[voter_id] = agree
        nickname = await get_nickname(event, record.target)
        if self.vote_cache.get(key) is not record:
            return "该投票已结束"
        if record.settling:
            return "投票正在结算，请稍候"

        _, action = record.label
        agree_count, disagree_count = record.tally()

        # 提前达成赞同阈值 → 立即执行
        if agree_count >= record.threshold:
            record.settling = True
            try:
                await self._punish(event.bot, int(group_id), record)
            except Exception:
                logger.error(f"bot在群{group_id}权限不足，{action}失败")
                return f"投票通过，但{action}失败，请查看插件日志"
            finally:
                self._clear_record(key, record)
            return f"投票通过！已{action}{nickname}"

        # 移除“反对阈值提前否决”，仅保留赞同阈值提前通过；否则等待 TTL 多数决，避免少数反对劫持
        return f"{action}【{nickname}】：\n赞同({agree_count}/{record.threshold})\n反对({disagree_count}/{record.threshold})"
