"""宵禁门面：多 Bot 总管（初始化/命令入口/时间解析/全局启停）。

子模块：curfew_store.CurfewStore / group.GroupCurfew / curfew_manager.BotCurfewManager。
新人找定时逻辑去 group，找多群管理去 manager，这里只做装配与命令入口。
"""

import asyncio

from aiocqhttp import CQHttp
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from astrbot.api import logger
from astrbot.api.star import Context
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from ...config import PluginConfig, get_plugin_timezone
from ...group_cache import iter_aiocqhttp_adapters
from ...utils import parse_clock
from .curfew_manager import BotCurfewManager
from .curfew_store import CurfewStore

__all__ = ["BotCurfewManager", "CurfewHandle", "CurfewStore"]


class CurfewHandle:
    """多 Bot 宵禁处理类"""

    def __init__(self, context: Context, config: PluginConfig):
        self.context = context
        self.timezone = get_plugin_timezone(self.context)
        self.scheduler = AsyncIOScheduler(timezone=self.timezone)
        self.scheduler.start()
        self.store = CurfewStore(config.curfew_file)
        self.store.load()
        self.curfew_managers: dict[str, BotCurfewManager] = {}
        self._init_lock = asyncio.Lock()

    async def _restore(self, bot_id: str, client: CQHttp):
        manager = self.curfew_managers.get(bot_id)
        if manager is None:
            manager = BotCurfewManager(client, bot_id, self.store, self.scheduler)
            self.curfew_managers[bot_id] = manager
            await manager.restore_from_store()
        elif manager.bot is not client:
            await manager.rebind(client)

    async def initialize(self, accounts: list[dict]):
        """复用账号发现结果，平台重载时解绑已移除的连接。"""
        async with self._init_lock:
            clients = {inst.metadata.id: inst.get_client() for inst in iter_aiocqhttp_adapters(self.context)}
            tasks = [
                self._restore(account["bot_id"], clients[account["platform_id"]])
                for account in accounts
                if account["online"] and account["platform_id"] in clients
            ]
            for result in await asyncio.gather(*tasks, return_exceptions=True):
                if isinstance(result, Exception):
                    logger.error(f"宵禁初始化失败: {result}")
            for bot_id, manager in list(self.curfew_managers.items()):
                if manager.bot not in clients.values():
                    for cw in manager.tasks.values():
                        cw.stop_curfew_task()
                    del self.curfew_managers[bot_id]

    async def start_curfew(
        self,
        event: AiocqhttpMessageEvent,
        input_start_time: str | None = None,
        input_end_time: str | None = None,
    ):
        if not input_start_time or not input_end_time:
            return "未输入范围 HH:MM HH:MM"

        start = parse_clock(input_start_time)
        end = parse_clock(input_end_time)
        if not start or not end:
            return "时间格式错误，应为 HH:MM"
        if start == end:
            return "开始时间和结束时间不能相同"

        # 统一存成 HH:MM，兼容命令里写成 9:5 或中文冒号
        start_str = f"{start[0]:02d}:{start[1]:02d}"
        end_str = f"{end[0]:02d}:{end[1]:02d}"

        curfew_mgr = self.curfew_managers.get(event.get_self_id())
        if not curfew_mgr:
            return "宵禁管理器未初始化"

        await curfew_mgr.enable_curfew(event.get_group_id(), start_str, end_str)
        return f"宵禁任务已创建：{start_str}~{end_str}"

    async def stop_curfew(self, event: AiocqhttpMessageEvent):
        curfew_mgr = self.curfew_managers.get(event.get_self_id())
        if not curfew_mgr:
            return "宵禁管理器未初始化"
        try:
            disabled = await curfew_mgr.disable_curfew(event.get_group_id())
        except RuntimeError as exc:
            return str(exc)
        return "本群宵禁任务已取消" if disabled else "本群没有宵禁任务"

    async def stop_all_tasks(self):
        for curfew_mgr in self.curfew_managers.values():
            for cw in list(curfew_mgr.tasks.values()):
                cw.stop_curfew_task()
        self.curfew_managers.clear()
        try:
            if self.scheduler.running:
                self.scheduler.shutdown(wait=False)
        except Exception as e:
            logger.debug(f"关闭宵禁调度器失败（可能已关闭）: {e}")
        await self.store.save_async()
