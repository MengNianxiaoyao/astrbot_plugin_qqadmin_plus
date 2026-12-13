"""刷屏模块：滑动窗口状态与刷屏禁言执法。"""

import time
from collections import deque

from astrbot.api import logger
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from ...config import PluginConfig
from ...data import QQAdminDB
from ...utils import get_nickname, is_group_admin

# 状态清理检查的最小间隔（秒）：避免每条群消息都全量扫一遍
_SWEEP_INTERVAL = 60
# 刷屏判定阈值：固定为“连续 SPAM_COUNT 条消息且相邻间隔都小于 SPAM_INTERVAL 秒”。
# 与禁言时长（spamming_ban_time，可按群配置）解耦，避免把正常连发误判成刷屏。
SPAM_COUNT = 5
SPAM_INTERVAL = 0.5


class SpamDetector:
    """刷屏模块：滑动窗口状态与刷屏禁言执法。"""

    def __init__(self, config: PluginConfig, db: QQAdminDB):
        self.cfg = config
        self.db = db
        # 不用 maxlen 固定，按 SPAM_COUNT 手动裁剪，便于调整阈值后立即生效
        self.msg_timestamps: dict[tuple[str, str], dict[str, deque[float]]] = {}
        self.last_banned_time: dict[tuple[str, str], dict[str, float]] = {}
        self._last_sweep: dict[tuple[str, str], float] = {}

    async def spamming_ban(self, event: AiocqhttpMessageEvent):
        """刷屏禁言"""
        group_id = event.get_group_id()
        key = (event.get_self_id(), group_id)
        sender_id = str(event.get_sender_id())
        snapshot = self.db.get_group_snapshot(group_id, account=event.get_self_id())
        ban_time = snapshot.get("spamming_ban_time", 0)
        if sender_id == str(event.get_self_id()) or ban_time <= 0 or len(event.get_messages()) == 0:
            return
        if sender_id in self.cfg.admins_id or is_group_admin(event):
            return

        now = time.time()
        group_banned = self.last_banned_time.setdefault(key, {})
        if now - group_banned.get(sender_id, 0) < ban_time:
            return

        group_times = self.msg_timestamps.setdefault(key, {})
        timestamps = group_times.setdefault(sender_id, deque())
        timestamps.append(now)
        count = SPAM_COUNT
        interval_thr = SPAM_INTERVAL
        # 手动按 count 裁剪，保持窗口只保留最近 SPAM_COUNT 条
        while len(timestamps) > count:
            timestamps.popleft()
        if len(timestamps) >= count:
            recent = list(timestamps)[-count:]
            intervals = [recent[i + 1] - recent[i] for i in range(count - 1)]
            if all(interval < interval_thr for interval in intervals):
                # 提前写入禁止标记，防止并发重复禁
                group_banned[sender_id] = now

                try:
                    await event.bot.set_group_ban(
                        group_id=int(group_id),
                        user_id=int(sender_id),
                        duration=ban_time,
                    )
                    nickname = await get_nickname(event, sender_id)
                    await event.send(event.plain_result(f"检测到{nickname}刷屏，已禁言"))
                except Exception:
                    logger.error(f"bot在群{group_id}权限不足，禁言失败")
                timestamps.clear()

        self._sweep(key, ban_time, now)

    def _sweep(self, key: tuple[str, str], ban_time: int, now: float):
        """定期清理长期不活跃用户，避免按用户/群无限累积状态。"""
        if now - self._last_sweep.get(key, 0) < _SWEEP_INTERVAL:
            return
        self._last_sweep[key] = now
        idle_limit = max(ban_time, 3600)
        cutoff = now - idle_limit

        group_times = self.msg_timestamps.get(key)
        if group_times:
            for uid, stamps in list(group_times.items()):
                if not stamps or stamps[-1] < cutoff:
                    group_times.pop(uid, None)
            if not group_times:
                self.msg_timestamps.pop(key, None)

        group_banned = self.last_banned_time.get(key)
        if group_banned:
            for uid, banned_at in list(group_banned.items()):
                if banned_at < cutoff:
                    group_banned.pop(uid, None)
            if not group_banned:
                self.last_banned_time.pop(key, None)

        if key not in self.msg_timestamps and key not in self.last_banned_time:
            self._last_sweep.pop(key, None)
