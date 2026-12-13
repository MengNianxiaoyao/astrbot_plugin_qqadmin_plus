"""应用装配根：组装配置、存储、平台缓存、业务能力、权限与 Web 面板。

``main.py`` 只负责 AstrBot 的 Handler 注册与转发；所有对象在这里创建，
生命周期（初始化/停止/后台任务）也收敛在这里，避免框架层与业务层互相缠绕。
"""

import asyncio

from astrbot.api import AstrBotConfig
from astrbot.api.star import Context

from .config import PluginConfig
from .core import (
    BanproHandle,
    CurfewHandle,
    FileHandle,
    JoinHandle,
    LotteryHandle,
    MemberHandle,
    NormalHandle,
    NoticeHandle,
    RecallHandle,
)
from .data import QQAdminDB, QQAdminGlobalList
from .group_cache import QQGroupInfoCache, iter_aiocqhttp_clients
from .permission import PermissionManager
from .utils import BackgroundTasks
from .web import QQAdminWebController


class QQAdminApp:
    """插件运行时容器，持有全部业务对象与后台任务。"""

    def __init__(self, context: Context, config: AstrBotConfig, plugin_name: str | None = None):
        self.context = context
        self.cfg = PluginConfig(config, context, plugin_name=plugin_name)
        self.db = QQAdminDB(self.cfg)
        self.db.default_cfg = self.cfg.build_group_default_config()
        self.group_cache = QQGroupInfoCache(
            context,
            self.db,
            known_accounts_path=self.cfg.data_dir / "accounts.json",
        )
        self.global_list = QQAdminGlobalList(self.cfg.data_dir)
        self.permissions = PermissionManager(self.cfg, self.db)

        self.normal = NormalHandle(self.cfg, self.db, self.global_list)
        self.recall = RecallHandle()
        self.notice = NoticeHandle(self.cfg)
        self.banpro = BanproHandle(self.cfg, self.db, self.permissions)
        self.join = JoinHandle(self.cfg, self.db, self.global_list, self.group_cache)
        self.member = MemberHandle(self.db, self.global_list)
        self.file = FileHandle(self.cfg)
        self.curfew = CurfewHandle(context, self.cfg)
        self.lottery = LotteryHandle(context, self.cfg, self.group_cache)
        self.web = QQAdminWebController(
            context,
            self.cfg,
            self.db,
            self.group_cache,
            self.global_list,
            self.banpro,
            self.permissions,
            self.join.state,
        )

        self._background = BackgroundTasks("后台任务")
        self._listeners = {}

    # ---------- 生命周期 ----------

    def register_web_api(self) -> None:
        self.web.register_routes()

    async def start(self) -> None:
        """初始化存储，发现插件账号，并恢复依赖平台连接的定时任务。"""
        await self.db.init()
        self._watch_clients()
        accounts = await self._sync_accounts()
        self.spawn(self.curfew.initialize(accounts))
        self.spawn(self.lottery.initialize())

    async def _sync_accounts(self) -> list[dict]:
        """发现账号并迁移旧数据；全部适配器都解析后才清理旧版共享文件。"""
        accounts = await self.group_cache.list_accounts()
        self.db.cleanup_root_store()
        if self.group_cache.legacy_complete:
            account_ids = [item["bot_id"] for item in accounts]
            self.global_list.cleanup_legacy(account_ids)
            self.banpro.cleanup_legacy(account_ids)
        return accounts

    async def stop(self) -> None:
        self.web.unregister_routes()
        self.banpro.stop()
        self._watch_clients(stop=True)
        await self._cancel_bg_tasks()
        await self.lottery.stop()
        await self.curfew.stop_all_tasks()
        await self.db.close()

    def _watch_clients(self, stop: bool = False) -> None:
        """平台创建和 WebSocket 上线是两个事件，每个连接只监听一次。"""
        clients = set() if stop else set(iter_aiocqhttp_clients(self.context))
        for client in self._listeners.keys() - clients:
            client.unsubscribe("meta_event.lifecycle.connect", self._listeners.pop(client))
        for client in clients - self._listeners.keys():

            async def connected(event, client=client):
                if client in self._listeners:
                    self.group_cache.connected(client, str(event.self_id))
                    self.spawn(self._restore_accounts())

            self._listeners[client] = client.on_websocket_connection(connected)

    async def _restore_accounts(self) -> None:
        accounts = await self._sync_accounts()
        await self.curfew.initialize(accounts)

    def on_platform_loaded(self) -> None:
        self._watch_clients()
        self.spawn(self._restore_accounts())

    # ---------- 后台任务 ----------

    def spawn(self, coro) -> None:
        """保留后台任务引用，避免被回收，并统一记录异常。"""
        self._background.spawn(coro)

    async def _cancel_bg_tasks(self) -> None:
        tasks = self._background.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
