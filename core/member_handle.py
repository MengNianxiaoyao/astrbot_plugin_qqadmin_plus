"""群友管理：群友信息展示（按行分片）与清理群友。

清理流程：强制刷新群成员 → 按“活跃时间（从未发言时取入群时间） + 等级”筛候选 →
白名单跳过 → 分片文本确认 → 踢前按最新成员表复核 → 限流并发踢人（失败重试）→
按成员表复核结果并回执。同一群同一时刻只允许一个清理任务（群级互斥锁）。
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime

from astrbot.api import logger
from astrbot.api.util import SessionController, session_waiter
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from ..data import QQAdminDB, QQAdminGlobalList
from ..utils import chunk_lines, format_time, get_group_member_list, resolve_allow_ids, safe_int, send_lines

# 确认清理阶段并发踢人的最大并发数
KICK_CONCURRENCY = 4
# 踢人失败后的重试次数与每次重试前等待的秒数
KICK_RETRIES = 2
KICK_RETRY_DELAY = 1.0
# 单次踢人接口超时封顶（秒）
KICK_TIMEOUT = 10.0
# 回执中最多列出的失败成员数
MAX_FAILURE_LINES = 10


def _short_error(text: str, limit: int = 60) -> str:
    """把接口错误压成一行并截断，避免回执被长堆栈刷屏。"""
    text = " ".join(str(text).split())
    return text[:limit] + ("…" if len(text) > limit else "")


def _is_cleanable(member: dict, self_id: str = "") -> bool:
    """是否可被清理的普通群成员：排除自身、机器人和群主/管理员。"""
    uid = str(member.get("user_id", ""))
    return (
        bool(uid)
        and uid != self_id
        and not member.get("is_robot")
        and str(member.get("role", "")).lower() not in {"owner", "admin"}
    )


def _last_active_text(last_sent: int, now_ts: int) -> str:
    """把上次发言时间转成“从未发言 / N天前”，比绝对日期更易读"""
    if last_sent <= 0:
        return "从未发言"
    return f"{max(1, (now_ts - last_sent) // 86400)}天前"


@dataclass
class _Candidate:
    active_ts: int
    level: int
    user_id: str
    nickname: str
    active_text: str


class MemberHandle:
    def __init__(self, db: QQAdminDB, global_list: QQAdminGlobalList):
        self.db = db
        self.global_list = global_list
        self._clear_locks: dict[str, asyncio.Lock] = {}

    # ============================== 通用 ==============================

    async def _fetch_members(
        self, event: AiocqhttpMessageEvent, group_id: str, *, fresh: bool = False
    ) -> list | None:
        """取群成员列表；fresh 时刷新实现端缓存（不支持 no_cache 时退回普通查询），失败返回 None。"""
        options = ({"no_cache": True}, {}) if fresh else ({},)
        for kwargs in options:
            try:
                return await get_group_member_list(event.bot, group_id, **kwargs)
            except Exception as e:
                error = e
        logger.error(f"获取群成员列表失败：{error}")
        return None

    @staticmethod
    def _eligible_ids(members: list, self_id: str = "") -> set[str]:
        return {str(m.get("user_id", "")) for m in members if _is_cleanable(m, self_id)}

    def _get_clear_lock(self, group_id: str) -> asyncio.Lock:
        """取本群清理任务的互斥锁（按群隔离，惰性创建）"""
        return self._clear_locks.setdefault(group_id, asyncio.Lock())

    @staticmethod
    def _format_member_line(member: dict) -> str:
        name = member.get("card") or member.get("nickname") or "（无昵称）"
        join_time = safe_int(member.get("join_time"))
        joined = format_time(join_time) if join_time > 0 else "未知"
        return f"{joined}：【{member.get('level', 0)}】{member.get('user_id', '?')}-{name}"

    # ============================== 群友信息 ==============================

    async def get_group_member_list(self, event: AiocqhttpMessageEvent) -> list[str]:
        """查看群友信息，按行分片返回文本。"""
        members = await self._fetch_members(event, event.get_group_id())
        if members is None:
            return ["获取群成员信息失败，请稍后重试"]
        if not members:
            return ["群内暂无成员数据"]

        ordered = sorted(members, key=lambda m: safe_int(m.get("join_time")))
        lines = [self._format_member_line(m) for m in ordered]
        return chunk_lines("进群时间：【等级】QQ-昵称", lines)

    # ============================== 清理群友 ==============================

    @staticmethod
    def _collect_candidates(
        members: list, inactive_days: int, under_level: int, now_ts: int, self_id: str = ""
    ) -> list[_Candidate]:
        """按活跃时间与等级筛出候选；从未发言时以入群时间为准，避免误清刚入群成员。"""
        threshold_ts = now_ts - inactive_days * 86400
        candidates: list[_Candidate] = []
        for member in members:
            if not _is_cleanable(member, self_id):
                continue
            last_sent = safe_int(member.get("last_sent_time"))
            active_ts = last_sent if last_sent > 0 else safe_int(member.get("join_time"))
            level = safe_int(member.get("level"))
            if active_ts < threshold_ts and level < under_level:
                candidates.append(
                    _Candidate(
                        active_ts=active_ts,
                        level=level,
                        user_id=str(member.get("user_id", "")),
                        nickname=member.get("card") or member.get("nickname") or "（无昵称）",
                        active_text=_last_active_text(last_sent, now_ts),
                    )
                )
        return candidates

    def _filter_allowlist(
        self, group_id: str, candidates: list[_Candidate], account: str
    ) -> tuple[list[_Candidate], int]:
        """去掉白名单成员，返回剩余候选与跳过数量"""
        config = self.db.get_group_snapshot(group_id, account=account)
        if not config.get("clear_skip_allow", True):
            return candidates, 0
        allow_ids = {str(uid) for uid in resolve_allow_ids(config, self.global_list, account)}
        kept = [c for c in candidates if c.user_id not in allow_ids]
        return kept, len(candidates) - len(kept)

    @staticmethod
    def _format_candidates(candidates: list[_Candidate]) -> list[str]:
        return [
            f"{idx}. {c.nickname}({c.user_id})｜{c.level}级｜{c.active_text}" for idx, c in enumerate(candidates, 1)
        ]

    @staticmethod
    def _build_title(candidates: list[_Candidate], skipped: int, inactive_days: int, under_level: int) -> str:
        title = f"共 {len(candidates)} 位群友符合清理条件（{inactive_days} 天未发言且等级低于 {under_level} 级）"
        if skipped:
            title += f"，已跳过 {skipped} 位白名单"
        return title + "。\n发送「确认清理」执行，或「取消清理」放弃："

    async def _kick_batch(
        self, event: AiocqhttpMessageEvent, group_id: str, candidates: list[_Candidate]
    ) -> dict[str, str]:
        """并发踢一批成员；返回 {user_id: 最后错误}（成功的不在结果里）。"""
        semaphore = asyncio.Semaphore(KICK_CONCURRENCY)

        async def kick(candidate: _Candidate) -> str | None:
            try:
                async with semaphore:
                    await asyncio.wait_for(
                        event.bot.set_group_kick(
                            group_id=int(group_id),
                            user_id=int(candidate.user_id),
                            reject_add_request=False,
                        ),
                        timeout=KICK_TIMEOUT,
                    )
                return None
            except Exception as e:
                logger.warning(f"踢出 {candidate.nickname}({candidate.user_id}) 失败：{e}")
                return str(e) or type(e).__name__

        results = await asyncio.gather(*(kick(c) for c in candidates))
        return {c.user_id: err for c, err in zip(candidates, results) if err}

    async def _execute_cleanup(
        self, event: AiocqhttpMessageEvent, group_id: str, candidates: list[_Candidate]
    ) -> str:
        """按最新成员表复核候选，限流踢人并重试，最后按成员表复核；返回回执文本。"""
        # 确认等待期间成员可能已离群或身份变更，踢前按最新成员表再筛一次
        members = await self._fetch_members(event, group_id, fresh=True)
        eligible = self._eligible_ids(members, event.get_self_id()) if members is not None else None
        targets = [c for c in candidates if eligible is None or c.user_id in eligible]
        skipped = len(candidates) - len(targets)
        if not targets:
            return f"符合条件的 {skipped} 位群友已不在群或身份已变更，无需清理。"

        await event.send(event.plain_result(f"正在执行清理（共 {len(targets)} 位），请稍候……"))
        pending = {c.user_id: c for c in targets}
        errors: dict[str, str] = {}
        for attempt in range(KICK_RETRIES + 1):
            if not pending:
                break
            if attempt:
                await asyncio.sleep(KICK_RETRY_DELAY * attempt)
                logger.info(f"群{group_id}重试踢出 {len(pending)} 位失败群友（第 {attempt} 次）")
            errors = await self._kick_batch(event, group_id, list(pending.values()))
            pending = {uid: c for uid, c in pending.items() if uid in errors}

        if pending:
            # 报错不代表未生效（请求超时或实现端假失败）：按最新成员表复核，已离群的算成功
            members = await self._fetch_members(event, group_id, fresh=True)
            if members is not None:
                alive = {str(m.get("user_id", "")) for m in members}
                pending = {uid: c for uid, c in pending.items() if uid in alive}

        summary = f"清理完成：成功 {len(targets) - len(pending)} 位，失败 {len(pending)} 位。"
        if skipped:
            summary += f"另有 {skipped} 位已不在群或身份变更，已跳过。"
        if not pending:
            return summary

        shown = list(pending.values())[:MAX_FAILURE_LINES]
        lines = [summary]
        lines += [
            f"失败：{c.nickname}({c.user_id})：{_short_error(errors.get(c.user_id, '未知错误'))}" for c in shown
        ]
        if len(pending) > len(shown):
            lines.append(f"…另有 {len(pending) - len(shown)} 位")
        return "\n".join(lines)

    async def _confirm_and_kick(
        self, event: AiocqhttpMessageEvent, group_id: str, sender_id: str, candidates: list[_Candidate]
    ) -> None:
        """等待“确认清理/取消清理”，确认后执行清理并回执。"""

        @session_waiter(timeout=60)  # type: ignore
        async def waiter(controller: SessionController, wait_event: AiocqhttpMessageEvent):
            if group_id != wait_event.get_group_id() or sender_id != wait_event.get_sender_id():
                return
            command = wait_event.get_message_str()
            if command == "取消清理":
                await wait_event.send(wait_event.plain_result("清理群友任务已取消"))
            elif command == "确认清理":
                reply = await self._execute_cleanup(wait_event, group_id, candidates)
                await wait_event.send(wait_event.plain_result(reply))
            else:
                return
            controller.stop()

        try:
            await waiter(event)
        except TimeoutError:
            await event.send(event.plain_result("等待超时！"))
        except Exception as e:
            logger.error(f"清理群友任务出错: {e}")
            await event.send(event.plain_result(f"清理群友任务出错：{e}"))
        finally:
            event.stop_event()

    async def clear_group_member(
        self, event: AiocqhttpMessageEvent, inactive_days: int | None = None, under_level: int | None = None
    ):
        """清理群友 [未发言天数] [群等级]，缺省用本群配置"""
        group_id = event.get_group_id()
        lock = self._get_clear_lock(group_id)
        if lock.locked():
            await event.send(event.plain_result("本群已有清理任务正在进行，请等待其结束或取消后再试"))
            return

        async with lock:
            sender_id = event.get_sender_id()
            account = event.get_self_id()
            config = self.db.get_group_snapshot(group_id, account=account)
            # 命令参数可能以字符串传入，非法值回退本群默认
            inactive_days = safe_int(inactive_days, config.get("clear_inactive_days", 30))
            under_level = safe_int(under_level, config.get("clear_under_level", 10))

            await event.send(event.plain_result("正在获取群友信息，请稍候……"))
            members = await self._fetch_members(event, group_id, fresh=True)
            if members is None:
                await event.send(event.plain_result("获取群成员信息失败，请稍后重试"))
                return

            candidates = self._collect_candidates(
                members,
                inactive_days,
                under_level,
                int(datetime.now().timestamp()),
                self_id=account,
            )
            candidates, skipped = self._filter_allowlist(group_id, candidates, account)
            if not candidates:
                await event.send(
                    event.plain_result(
                        f"符合条件的 {skipped} 位均为白名单成员，已跳过" if skipped else "无符合条件的群友"
                    )
                )
                return

            candidates.sort(key=lambda c: c.active_ts)
            await send_lines(
                event,
                self._build_title(candidates, skipped, inactive_days, under_level),
                self._format_candidates(candidates),
            )
            await self._confirm_and_kick(event, group_id, sender_id, candidates)
