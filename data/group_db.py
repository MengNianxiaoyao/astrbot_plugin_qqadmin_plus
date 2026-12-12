"""按群配置库：SQLite 存 JSON + 按插件账号隔离 + 跟随默认模板语义。

隔离规则：
- 每条配置以 (插件账号, 群号) 为主键，账号之间互不影响；
- 旧库（只有 group_id）启动时重建为 (account, group_id) 表，历史行记为共享账号 ""；
- 默认模板分两层：全局 default_cfg（所有账号可用）+ account_defaults 每账号一份，
  账号模板缺省时回退全局；跟随默认的群读该账号的有效默认模板；
- adopt_legacy() 在账号可用后把共享行复制给每个账号并删除，完成一次性迁移；
- 迁移完成前读取账号行缺失会回退到共享行，配置不丢；写入永远落在账号行。
"""

import asyncio
import copy
import json

import aiosqlite
from astrbot.api import logger

from ..config import PluginConfig

_SCHEMA = """
CREATE TABLE IF NOT EXISTS groups (
    account TEXT NOT NULL DEFAULT '',
    group_id TEXT NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (account, group_id)
);
"""

_ACCOUNT_DEFAULT_SCHEMA = """
CREATE TABLE IF NOT EXISTS account_defaults (
    account TEXT PRIMARY KEY,
    data TEXT NOT NULL
);
"""


class QQAdminDB:
    """
    群管插件数据库（极简 API + 按账号隔离 + 动态字段 + 自动补齐）
    """

    FOLLOW_DEFAULT_MARKER = "__follow_default__"

    # ================================================================

    def __init__(self, config: PluginConfig):
        self.db_path = config.db_path

        # 默认字段（动态配置核心）
        self.default_cfg: dict = config.default

        self._conn = None
        # (account, group_id) -> 配置
        self._cache: dict[tuple[str, str], dict] = {}
        # account -> 该账号的默认群模板；缺省时回退全局 default_cfg
        self._account_defaults: dict[str, dict] = {}
        # 群配置快照缓存：热路径（每条群消息的禁词/刷屏检查）避免重复 deepcopy
        self._snapshot_cache: dict[tuple[str, str], dict] = {}
        self._initialized = False
        self._init_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()

    # ============================== 初始化 ==============================

    async def init(self):
        async with self._init_lock:
            if self._initialized:
                return

            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = await aiosqlite.connect(str(self.db_path))
            self._conn.row_factory = aiosqlite.Row
            await self._ensure_schema()

            # 加载缓存
            async with self._conn.execute("SELECT account, group_id, data FROM groups;") as cur:
                async for row in cur:
                    account = str(row["account"] or "")
                    group_id = str(row["group_id"] or "")
                    try:
                        data = json.loads(row["data"])
                    except Exception:
                        logger.exception("解析 group 数据失败: %s/%s", account, group_id)
                        continue
                    if not isinstance(data, dict):
                        # JSON 合法但不是对象（手改/旧版本残留）时忽略该行，避免后续 .get() 崩溃
                        logger.warning("群配置不是 JSON 对象，已忽略: %s/%s", account, group_id)
                        continue
                    self._cache[(account, group_id)] = data

            # 加载每个账号自己的默认群模板
            async with self._conn.execute("SELECT account, data FROM account_defaults;") as cur:
                async for row in cur:
                    account = str(row["account"] or "")
                    try:
                        data = json.loads(row["data"])
                    except Exception:
                        logger.exception("解析账号默认模板失败: %s", account)
                        continue
                    if isinstance(data, dict):
                        self._account_defaults[account] = data

            # 账号默认模板按全局默认结构对齐（补新字段、删废弃字段），保留账号自定义值
            for account, record in list(self._account_defaults.items()):
                if self._reconcile_group_data(record, self.default_cfg):
                    await self._save_account_default(account, record)

            # 一次性迁移无 marker 的历史行：与默认值一致的删行（缺席即跟随），
            # 其余打上显式标记落库。此后跟随判定只看 marker，不再按值比较。
            for key in list(self._cache.keys()):
                record = self._cache[key]
                if isinstance(record, dict) and self.FOLLOW_DEFAULT_MARKER not in record:
                    if self._legacy_values_match_defaults(record):
                        self._cache.pop(key, None)
                        await self._conn.execute(
                            "DELETE FROM groups WHERE account = ? AND group_id = ?", key
                        )
                    else:
                        record[self.FOLLOW_DEFAULT_MARKER] = False
                        await self._save_to_db(key[0], key[1], record)
            await self._conn.commit()

            # 按当前有效默认结构对齐历史行：补新增字段、删已废弃字段
            # （含 perms 中被移除的旧权限键），一次性落库，之后读取时保持幂等。
            for key, record in list(self._cache.items()):
                if isinstance(record, dict) and self._reconcile_group_data(
                    record, self.effective_default(key[0])
                ):
                    await self._save_to_db(key[0], key[1], record)

            self._initialized = True
            logger.info("QQAdminDB initialized (%d group configs)", len(self._cache))

    async def _ensure_schema(self) -> None:
        """建表；旧库（无 account 列）重建为账号主键表，并确保账号默认模板表存在。"""
        if not self._conn:
            raise RuntimeError("请先 init()")
        async with self._conn.execute("PRAGMA table_info(groups);") as cur:
            columns = [str(row["name"]) for row in await cur.fetchall()]
        if not columns:
            await self._conn.execute(_SCHEMA)
        elif "account" not in columns:
            await self._conn.execute("ALTER TABLE groups RENAME TO groups_legacy")
            await self._conn.execute(_SCHEMA)
            await self._conn.execute(
                "INSERT INTO groups(account, group_id, data) SELECT '', group_id, data FROM groups_legacy"
            )
            await self._conn.execute("DROP TABLE groups_legacy")
            logger.info("QQAdminDB upgraded: group configs are now isolated per bot account")
        await self._conn.execute(_ACCOUNT_DEFAULT_SCHEMA)
        await self._conn.commit()

    async def adopt_legacy(self, accounts: list[str] | set[str]) -> int:
        """把共享账号的历史配置复制给每个已知账号并删除共享行；返回迁移条数。

        只在拿到至少一个账号时执行；重复调用幂等，已存在的账号行不会被覆盖。
        """
        account_ids = sorted({str(a).strip() for a in accounts if str(a).strip()})
        if not account_ids or not self._initialized:
            return 0
        legacy = {gid: data for (account, gid), data in self._cache.items() if account == ""}
        if not legacy:
            return 0

        async with self._write_lock:
            copied = 0
            for account in account_ids:
                for gid, data in legacy.items():
                    key = (account, gid)
                    if key in self._cache:
                        continue
                    self._cache[key] = copy.deepcopy(data)
                    await self._save_to_db(account, gid, self._cache[key])
                    copied += 1
            for gid in legacy:
                self._cache.pop(("", gid), None)
            if self._conn:
                await self._conn.execute("DELETE FROM groups WHERE account = ''")
                await self._conn.commit()
            self._snapshot_cache.clear()
        if copied:
            logger.info("QQAdminDB migrated %d legacy group configs to accounts", copied)
        return copied

    async def _save_to_db(self, account: str, gid: str, data):
        if not self._conn:
            raise RuntimeError("请先 init()")

        await self._conn.execute(
            """
            INSERT INTO groups(account, group_id, data)
            VALUES (?, ?, ?)
            ON CONFLICT(account, group_id) DO UPDATE SET data=excluded.data;
            """,
            (account, gid, json.dumps(data, ensure_ascii=False)),
        )
        await self._conn.commit()

    async def _save_account_default(self, account: str, data: dict):
        if not self._conn:
            raise RuntimeError("请先 init()")
        await self._conn.execute(
            """
            INSERT INTO account_defaults(account, data)
            VALUES (?, ?)
            ON CONFLICT(account) DO UPDATE SET data=excluded.data;
            """,
            (account, json.dumps(data, ensure_ascii=False)),
        )
        await self._conn.commit()

    def _strip_meta_fields(self, data: dict | None) -> dict | None:
        if data is None:
            return None
        return {key: copy.deepcopy(value) for key, value in data.items() if key != self.FOLLOW_DEFAULT_MARKER}

    def _legacy_values_match_defaults(self, data: dict) -> bool:
        """仅供 init 迁移：无 marker 历史行按值判定（迁移后不再使用）。"""
        clean = {key: value for key, value in data.items() if key != self.FOLLOW_DEFAULT_MARKER}
        if not clean:
            return True
        for key, value in clean.items():
            if key not in self.default_cfg:
                return False
            if value != self.default_cfg[key]:
                return False
        return True

    def _is_follow_default_data(self, data: dict | None) -> bool:
        # init 迁移已消除无 marker 行：显式记录必带 marker=False，其余一律跟随。
        # 不再按值比较——显式值恰好等于默认值也不再被误判为跟随。
        if data is None:
            return True
        return data.get(self.FOLLOW_DEFAULT_MARKER, True) is not False

    def _row(self, gid: str, account: str) -> dict | None:
        """取账号行；不存在时回退到共享行（旧库迁移窗口内）。"""
        row = self._cache.get((account, gid))
        if row is None and account:
            row = self._cache.get(("", gid))
        return row

    def is_group_follow_default(self, gid: str, *, account: str) -> bool:
        return self._is_follow_default_data(self._row(gid, account))

    def _build_explicit_group_record(self, data: dict | None = None) -> dict:
        base = copy.deepcopy(data if data is not None else self.default_cfg)
        base[self.FOLLOW_DEFAULT_MARKER] = False
        return base

    def _reconcile_group_data(self, data: dict, defaults: dict) -> bool:
        """按默认配置的“形状”就地同步：补缺失键、删已废弃键，dict 递归下钻。

        `defaults` 是唯一来源（顶层字段 + `perms`/`vote_ban` 等嵌套），
        因此后续增删改配置字段只需改 `_conf_schema.json`，无需再动这里。
        只调整结构，不覆盖已存在的值（默认值变化不会抹掉用户的显式配置）。
        """
        changed = False
        for key in [k for k in data if k != self.FOLLOW_DEFAULT_MARKER and k not in defaults]:
            data.pop(key, None)
            changed = True
        for key, default in defaults.items():
            if key not in data:
                data[key] = copy.deepcopy(default)
                changed = True
            elif isinstance(default, dict):
                if not isinstance(data[key], dict):
                    # 手改/旧版本残留可能把嵌套对象写成标量，结构对齐时重置回默认形状
                    data[key] = copy.deepcopy(default)
                    changed = True
                else:
                    changed = self._reconcile_group_data(data[key], default) or changed
        return changed

    # ============================== 基础：确保配置存在 ==============================

    async def _ensure_group_locked(self, gid: str, account: str):
        """持锁版本：供 set/add 在同一把锁内完成读改写。

        账号行不存在时，以“当前有效配置”（账号行 → 共享行 → 默认模板）为底
        复制成账号自己的显式记录，之后只改这个账号。
        """
        key = (account, gid)
        if key not in self._cache or self._is_follow_default_data(self._cache.get(key)):
            self._cache[key] = self._build_explicit_group_record(self.get_group_snapshot(gid, account=account))
            await self._save_to_db(account, gid, self._cache[key])
            self._snapshot_cache.pop(key, None)

    def list_group_ids(self, *, account: str) -> list[str]:
        return sorted(
            {gid for (row_account, gid) in self._cache if row_account == account},
            key=lambda gid: (
                not str(gid).isdigit(),
                int(gid) if str(gid).isdigit() else str(gid),
            ),
        )

    def get_group_snapshot(self, gid: str, *, account: str) -> dict:
        """返回缓存的只读快照；内部按 (账号, 群) 缓存，写操作时失效。"""
        key = (account, gid)
        cached = self._snapshot_cache.get(key)
        if cached is not None:
            return cached
        raw = self._row(gid, account)
        defaults = self._account_defaults.get(str(account))
        if defaults is None:
            defaults = self.default_cfg
        if self._is_follow_default_data(raw):
            data = copy.deepcopy(defaults)
        else:
            data = self._strip_meta_fields(raw) or {}
        self._reconcile_group_data(data, defaults)
        self._snapshot_cache[key] = data
        return data

    def invalidate_snapshot(self) -> None:
        """默认模板变化后清掉全部快照缓存。"""
        self._snapshot_cache.clear()

    def invalidate_account_snapshots(self, account: str) -> None:
        """某账号的默认模板变化后，只清该账号下的群快照。"""
        account = str(account)
        for key in [k for k in self._snapshot_cache if k[0] == account]:
            self._snapshot_cache.pop(key, None)

    # ============================== 默认群模板 ==============================

    def effective_default(self, account: str) -> dict:
        """该账号的有效默认模板：账号模板优先，缺省回退全局模板。"""
        data = self._account_defaults.get(str(account))
        return copy.deepcopy(data if data is not None else self.default_cfg)

    async def set_account_default(self, account: str, data: dict):
        """保存账号默认模板；未显式提供的字段按全局模板补齐形状。"""
        account = str(account)
        record = copy.deepcopy(data)
        self._reconcile_group_data(record, self.default_cfg)
        async with self._write_lock:
            self._account_defaults[account] = record
            await self._save_account_default(account, record)
            self.invalidate_account_snapshots(account)

    async def reset_account_default(self, account: str):
        """删除账号默认模板，重新回退到全局模板。"""
        account = str(account)
        async with self._write_lock:
            self._account_defaults.pop(account, None)
            if self._conn:
                await self._conn.execute("DELETE FROM account_defaults WHERE account = ?", (account,))
                await self._conn.commit()
            self.invalidate_account_snapshots(account)

    async def reconcile_account_defaults(self) -> None:
        """全局模板结构变化后，同步所有账号默认模板的字段集合并落库。"""
        for account, record in list(self._account_defaults.items()):
            if self._reconcile_group_data(record, self.default_cfg):
                self._account_defaults[account] = record
                await self._save_account_default(account, record)

    # ============================== API ==============================

    async def get(self, gid: str, field: str, default=None, *, account: str):
        """读字段；快照已按默认模板补齐，返回拷贝避免调用方改动缓存。"""
        snapshot = self.get_group_snapshot(gid, account=account)
        return copy.deepcopy(snapshot[field] if field in snapshot else default)

    async def set(self, gid: str, field: str, value, *, account: str):
        """
        写入字段
        """
        async with self._write_lock:
            await self._ensure_group_locked(gid, account)
            self._cache[(account, gid)][field] = value
            await self._save_to_db(account, gid, self._cache[(account, gid)])
            self._snapshot_cache.pop((account, gid), None)

    async def replace_group(self, gid: str, data: dict, *, account: str):
        async with self._write_lock:
            self._cache[(account, gid)] = self._build_explicit_group_record(data)
            await self._save_to_db(account, gid, self._cache[(account, gid)])
            self._snapshot_cache.pop((account, gid), None)

    async def add(self, gid: str, field: str, value, *, account: str):
        """
        列表字段追加（自动创建列表）；读改写在同一把锁内完成
        """
        async with self._write_lock:
            await self._ensure_group_locked(gid, account)
            data = self._cache[(account, gid)]
            lst = list(data.get(field, []))
            if value in lst:
                return
            lst.append(value)
            data[field] = lst
            await self._save_to_db(account, gid, data)
            self._snapshot_cache.pop((account, gid), None)

    # ============================== 删除群配置 ==============================

    async def delete_group(self, gid: str, *, account: str):
        """删除该账号下的群配置（不影响其他账号）。"""
        async with self._write_lock:
            key = (account, gid)
            if self._conn:
                await self._conn.execute(
                    "DELETE FROM groups WHERE account = ? AND group_id = ?", key
                )
                await self._conn.commit()
            self._cache.pop(key, None)
            self._snapshot_cache.pop(key, None)

    # ============================== 关闭 ==============================

    async def close(self):
        if self._conn:
            await self._conn.close()
            self._conn = None
            self._initialized = False
            self._snapshot_cache.clear()
            self._account_defaults.clear()

    async def follow_default(self, gid: str, *, account: str):
        """让指定账号下的这个群重新跟随默认配置（删掉该账号的显式记录）。"""
        async with self._write_lock:
            if self._conn:
                await self._conn.execute(
                    "DELETE FROM groups WHERE account = ? AND group_id = ?",
                    (str(account), str(gid)),
                )
                await self._conn.commit()
            self._cache.pop((str(account), str(gid)), None)
            self._snapshot_cache.pop((str(account), str(gid)), None)
        logger.info(f"群聊{gid}的群管配置已重新跟随默认值（账号 {account}）")
