"""按账号配置库：每个 bot QQ 一个 SQLite 文件（data/<bot QQ>/groups.db）。

隔离规则：
- 全局默认模板仍由 PluginConfig 提供，所有账号共用；
- 每个账号的群配置、账号默认模板存各自目录，数据库体积互不叠加；
- 旧版单库按需迁移：账号行复制到账号库，共享行先作为兜底，账号可用后
  由 adopt_legacy() 复制给各账号；
- 迁移完成前读取账号行缺失会回退到共享行，配置不丢；写入永远落在账号库。
"""

import asyncio
import copy
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from astrbot.api import logger

from ..config import PluginConfig
from ..utils import account_storage_dir

_GROUPS_SCHEMA = """
CREATE TABLE IF NOT EXISTS groups (
    group_id TEXT PRIMARY KEY,
    data TEXT NOT NULL
);
"""

_ACCOUNT_DEFAULT_SCHEMA = """
CREATE TABLE IF NOT EXISTS account_default (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    data TEXT NOT NULL
);
"""

_META_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


@dataclass
class _AccountStore:
    """单个插件账号的数据库与内存缓存。"""

    account: str
    path: Path
    conn: sqlite3.Connection
    cache: dict[str, dict] = field(default_factory=dict)
    snapshot_cache: dict[str, dict] = field(default_factory=dict)
    account_default: dict | None = None
    # 旧库共享行是否仍可为该账号兜底；adopt_legacy 迁移后关闭，避免重置被共享行复活
    legacy_open: bool = True
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class QQAdminDB:
    """
    群管插件数据库（按插件账号分库 + 全局默认模板 + 动态字段）
    """

    FOLLOW_DEFAULT_MARKER = "__follow_default__"

    def __init__(self, config: PluginConfig):
        self.data_dir = config.data_dir
        self.legacy_db_path = config.db_path
        self.default_cfg: dict = config.default
        self._stores: dict[str, _AccountStore] = {}
        # 旧版共享账号 "" 的行：迁移完成前作为读取兜底
        self._shared: dict[str, dict] = {}
        self._initialized = False
        self._init_lock = asyncio.Lock()

    # ============================== 初始化 ==============================

    async def init(self):
        async with self._init_lock:
            if self._initialized:
                return
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self._load_legacy_shared()
            self._initialized = True
            logger.info("QQAdminDB initialized (per-account stores, legacy shared %d)", len(self._shared))

    def _load_legacy_shared(self) -> None:
        """读取旧版单库中共享账号 "" 的配置，作为 adopt 前的读取兜底。"""
        path = self.legacy_db_path
        if not path.exists():
            return
        conn = sqlite3.connect(str(path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            columns = self._table_columns(conn, "groups")
            if not columns:
                return
            if "account" in columns:
                rows = conn.execute("SELECT group_id, data FROM groups WHERE account = ''").fetchall()
            else:
                # 更老的库没有 account 列，全部视为共享行
                rows = conn.execute("SELECT group_id, data FROM groups").fetchall()
            for row in rows:
                self._ingest_shared_row(row)
        finally:
            conn.close()

    def _ingest_shared_row(self, row: sqlite3.Row) -> None:
        gid = str(row["group_id"] or "")
        if not gid:
            return
        try:
            data = json.loads(row["data"])
        except Exception:
            logger.exception("解析共享群配置失败: %s", gid)
            return
        if not isinstance(data, dict):
            return
        if self.FOLLOW_DEFAULT_MARKER not in data:
            if self._legacy_values_match_defaults(data):
                return
            data[self.FOLLOW_DEFAULT_MARKER] = False
        self._shared[gid] = data

    # ============================== 账号库 ==============================

    def _store(self, account: str) -> _AccountStore:
        account = str(account or "")
        store = self._stores.get(account)
        if store is not None:
            return store

        if not account:
            # 空账号只用于旧待审核记录的回退读取，使用内存库，避免在数据根目录生成 groups.db
            conn = sqlite3.connect(":memory:", check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute(_GROUPS_SCHEMA)
            conn.execute(_ACCOUNT_DEFAULT_SCHEMA)
            conn.execute(_META_SCHEMA)
            conn.commit()
            store = _AccountStore(account="", path=Path(":memory:"), conn=conn)
            self._stores[account] = store
            self._load_store(store)
            return store

        path = account_storage_dir(self.data_dir, account) / "groups.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute(_GROUPS_SCHEMA)
        conn.execute(_ACCOUNT_DEFAULT_SCHEMA)
        conn.execute(_META_SCHEMA)
        conn.commit()

        store = _AccountStore(account=account, path=path, conn=conn)
        self._stores[account] = store
        self._load_store(store)
        return store

    def _load_store(self, store: _AccountStore) -> None:
        self._load_store_rows(store)
        self._import_legacy_store(store)
        self._migrate_store_rows(store)
        self._reconcile_store(store)

    def _load_store_rows(self, store: _AccountStore) -> None:
        for row in store.conn.execute("SELECT group_id, data FROM groups;"):
            gid = str(row["group_id"] or "")
            try:
                data = json.loads(row["data"])
            except Exception:
                logger.exception("解析群配置失败: %s/%s", store.account, gid)
                continue
            if isinstance(data, dict):
                store.cache[gid] = data

        row = store.conn.execute("SELECT data FROM account_default WHERE id = 1;").fetchone()
        if row is not None:
            try:
                data = json.loads(row["data"])
            except Exception:
                logger.exception("解析账号默认模板失败: %s", store.account)
            else:
                if isinstance(data, dict):
                    store.account_default = data

        # 已迁移过共享行的账号在重启后不再回退旧库，避免重置被共享行复活
        adopted = store.conn.execute("SELECT value FROM meta WHERE key = 'legacy_adopted';").fetchone()
        store.legacy_open = adopted is None

    def _import_legacy_store(self, store: _AccountStore) -> None:
        path = self.legacy_db_path
        if not store.account or not path.exists():
            return
        conn = sqlite3.connect(str(path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            columns = self._table_columns(conn, "groups")
            if "account" in columns:
                rows = conn.execute("SELECT group_id, data FROM groups WHERE account = ?", (store.account,)).fetchall()
                migrated: list[str] = []
                for row in rows:
                    gid = str(row["group_id"] or "")
                    if not gid:
                        continue
                    if gid in store.cache:
                        migrated.append(gid)
                        continue
                    try:
                        data = json.loads(row["data"])
                    except Exception:
                        logger.exception("迁移群配置失败: %s/%s", store.account, gid)
                        continue
                    if isinstance(data, dict):
                        store.cache[gid] = data
                        self._save_to_db(store, gid, data)
                        migrated.append(gid)
                if migrated:
                    conn.executemany(
                        "DELETE FROM groups WHERE account = ? AND group_id = ?",
                        [(store.account, gid) for gid in migrated],
                    )
                    conn.commit()

            if self._table_columns(conn, "account_defaults"):
                row = conn.execute("SELECT data FROM account_defaults WHERE account = ?", (store.account,)).fetchone()
                if row is not None:
                    if store.account_default is not None:
                        conn.execute("DELETE FROM account_defaults WHERE account = ?", (store.account,))
                        conn.commit()
                    else:
                        try:
                            data = json.loads(row["data"])
                        except Exception:
                            logger.exception("迁移账号默认模板失败: %s", store.account)
                        else:
                            if isinstance(data, dict):
                                store.account_default = data
                                self._save_account_default(store, data)
                                conn.execute("DELETE FROM account_defaults WHERE account = ?", (store.account,))
                                conn.commit()
        finally:
            conn.close()
        self._drop_legacy_db_if_empty()

    def _migrate_store_rows(self, store: _AccountStore) -> None:
        """一次性迁移无 marker 的账号行：与默认值一致的删行，其余打显式标记。"""
        for gid, data in list(store.cache.items()):
            if self.FOLLOW_DEFAULT_MARKER in data:
                continue
            if self._legacy_values_match_defaults(data):
                store.conn.execute("DELETE FROM groups WHERE group_id = ?", (gid,))
                store.cache.pop(gid, None)
            else:
                data[self.FOLLOW_DEFAULT_MARKER] = False
                self._save_to_db(store, gid, data)
        store.conn.commit()

    def _reconcile_store(self, store: _AccountStore) -> None:
        """按当前有效默认模板对齐结构，保留账号自定义值。"""
        if store.account_default is not None:
            if self._reconcile_group_data(store.account_default, self.default_cfg):
                self._save_account_default(store, store.account_default)
        defaults = store.account_default if store.account_default is not None else self.default_cfg
        for gid, data in list(store.cache.items()):
            if self._reconcile_group_data(data, defaults):
                self._save_to_db(store, gid, data)

    @staticmethod
    def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
        rows = conn.execute(f"PRAGMA table_info({table});").fetchall()
        return {str(row["name"]) for row in rows}

    # ============================== 旧库迁移 ==============================

    async def adopt_legacy(self, accounts: list[str] | set[str], *, complete: bool = True) -> int:
        """把共享行复制给已知账号，返回迁移条数。

        complete 为 True 时视为账号已全部发现，复制后删除旧库共享行；为 False
        时保留共享行，等后续账号上线再复制，避免暂时离线的账号拿不到旧配置。
        重复调用幂等，已存在的账号行不会被覆盖。
        """
        account_ids = sorted({str(a).strip() for a in accounts if str(a).strip()})
        if not account_ids or not self._initialized:
            return 0

        copied = 0
        for account in account_ids:
            store = self._store(account)
            async with store.write_lock:
                if not store.legacy_open:
                    continue
                for gid, data in self._shared.items():
                    if gid in store.cache:
                        continue
                    store.cache[gid] = copy.deepcopy(data)
                    self._save_to_db(store, gid, store.cache[gid])
                    copied += 1
                store.legacy_open = False
                store.conn.execute(
                    "INSERT INTO meta(key, value) VALUES ('legacy_adopted', '1') "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value;"
                )
                store.conn.commit()

        if complete:
            self._shared.clear()
            self._delete_legacy_shared()
            self._drop_legacy_db_if_empty()
        if copied:
            logger.info("QQAdminDB migrated %d legacy group configs to account stores", copied)
        return copied

    def _delete_legacy_shared(self) -> None:
        path = self.legacy_db_path
        if not path.exists():
            return
        conn = sqlite3.connect(str(path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            columns = self._table_columns(conn, "groups")
            if not columns:
                return
            if "account" in columns:
                conn.execute("DELETE FROM groups WHERE account = ''")
            else:
                conn.execute("DELETE FROM groups")
            conn.commit()
        finally:
            conn.close()

    def _drop_legacy_db_if_empty(self) -> None:
        """旧库已无待迁移行时删除文件，避免与账号库内容重复。"""
        path = self.legacy_db_path
        if not path.exists():
            return
        conn = sqlite3.connect(str(path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            remaining = 0
            if self._table_columns(conn, "groups"):
                remaining += conn.execute("SELECT COUNT(*) FROM groups").fetchone()[0]
            if self._table_columns(conn, "account_defaults"):
                remaining += conn.execute("SELECT COUNT(*) FROM account_defaults").fetchone()[0]
        finally:
            conn.close()
        if remaining:
            return
        for suffix in ("", "-wal", "-shm"):
            candidate = path.with_name(path.name + suffix)
            try:
                candidate.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("删除已迁移的旧库失败 %s: %s", candidate.name, exc)
                return
        logger.info("QQAdminDB removed migrated legacy db: %s", path.name)

    def cleanup_root_store(self) -> None:
        """删除旧版为空账号误建在数据根目录的空 groups.db。"""
        path = self.data_dir / "groups.db"
        if not path.exists():
            return
        conn = sqlite3.connect(str(path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            remaining = 0
            if self._table_columns(conn, "groups"):
                remaining += conn.execute("SELECT COUNT(*) FROM groups").fetchone()[0]
            if self._table_columns(conn, "account_default"):
                remaining += conn.execute("SELECT COUNT(*) FROM account_default").fetchone()[0]
        finally:
            conn.close()
        if remaining:
            logger.warning("数据根目录的 groups.db 仍有 %d 行，未删除: %s", remaining, path.name)
            return
        for suffix in ("", "-wal", "-shm"):
            candidate = path.with_name(path.name + suffix)
            try:
                candidate.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("删除空 groups.db 失败 %s: %s", candidate.name, exc)
                return
        logger.info("已删除数据根目录的空 groups.db: %s", path.name)

    # ============================== 默认模板 ==============================

    def effective_default(self, account: str) -> dict:
        """该账号的有效默认模板：账号模板优先，缺省回退全局模板。"""
        store = self._store(account)
        return copy.deepcopy(store.account_default if store.account_default is not None else self.default_cfg)

    async def set_account_default(self, account: str, data: dict):
        """保存账号默认模板；未显式提供的字段按全局模板补齐形状。"""
        store = self._store(account)
        record = copy.deepcopy(data)
        self._reconcile_group_data(record, self.default_cfg)
        async with store.write_lock:
            store.account_default = record
            self._save_account_default(store, record)
            store.snapshot_cache.clear()

    async def reset_account_default(self, account: str):
        """删除账号默认模板，重新回退到全局模板。"""
        store = self._store(account)
        async with store.write_lock:
            store.account_default = None
            store.conn.execute("DELETE FROM account_default WHERE id = 1")
            store.conn.commit()
            store.snapshot_cache.clear()

    async def reconcile_account_defaults(self) -> None:
        """全局模板结构变化后，同步已加载账号模板的字段集合并落库。"""
        for store in list(self._stores.values()):
            if store.account_default is None:
                continue
            async with store.write_lock:
                if self._reconcile_group_data(store.account_default, self.default_cfg):
                    self._save_account_default(store, store.account_default)
                    store.snapshot_cache.clear()

    # ============================== 读写辅助 ==============================

    def _save_to_db(self, store: _AccountStore, gid: str, data: dict):
        store.conn.execute(
            """
            INSERT INTO groups(group_id, data)
            VALUES (?, ?)
            ON CONFLICT(group_id) DO UPDATE SET data=excluded.data;
            """,
            (str(gid), json.dumps(data, ensure_ascii=False)),
        )
        store.conn.commit()
        store.cache[str(gid)] = data
        store.snapshot_cache.pop(str(gid), None)

    def _save_account_default(self, store: _AccountStore, data: dict):
        store.conn.execute(
            """
            INSERT INTO account_default(id, data)
            VALUES (1, ?)
            ON CONFLICT(id) DO UPDATE SET data=excluded.data;
            """,
            (json.dumps(data, ensure_ascii=False),),
        )
        store.conn.commit()

    def _strip_meta_fields(self, data: dict | None) -> dict | None:
        if data is None:
            return None
        return {key: copy.deepcopy(value) for key, value in data.items() if key != self.FOLLOW_DEFAULT_MARKER}

    def _legacy_values_match_defaults(self, data: dict) -> bool:
        """仅供迁移：无 marker 历史行按值判定（迁移后不再使用）。"""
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
        # 迁移已消除无 marker 行：显式记录必带 marker=False，其余一律跟随。
        # 不再按值比较——显式值恰好等于默认值也不再被误判为跟随。
        if data is None:
            return True
        return data.get(self.FOLLOW_DEFAULT_MARKER, True) is not False

    def _row(self, gid: str, account: str) -> dict | None:
        """取账号行；迁移完成前才回退到旧库共享行。"""
        store = self._store(account)
        row = store.cache.get(str(gid))
        if row is None and store.legacy_open:
            row = self._shared.get(str(gid))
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
                    data[key] = copy.deepcopy(default)
                    changed = True
                else:
                    changed = self._reconcile_group_data(data[key], default) or changed
        return changed

    # ============================== 基础：确保配置存在 ==============================

    def _ensure_group_locked(self, gid: str, account: str):
        """持锁版本：供 set/add 在同一把锁内完成读改写。

        账号行不存在时，以“当前有效配置”（账号行 → 共享行 → 默认模板）为底
        复制成账号自己的显式记录，之后只改这个账号。
        """
        store = self._store(account)
        gid = str(gid)
        if gid not in store.cache or self._is_follow_default_data(store.cache.get(gid)):
            store.cache[gid] = self._build_explicit_group_record(self.get_group_snapshot(gid, account=account))
            self._save_to_db(store, gid, store.cache[gid])

    def list_group_ids(self, *, account: str) -> list[str]:
        account = str(account or "")
        if not account:
            ids = set(self._shared)
        else:
            store = self._store(account)
            ids = set(store.cache) | set(self._shared)
        return sorted(
            ids,
            key=lambda gid: (
                not str(gid).isdigit(),
                int(gid) if str(gid).isdigit() else str(gid),
            ),
        )

    def get_group_snapshot(self, gid: str, *, account: str) -> dict:
        """返回缓存的只读快照；内部按账号缓存，写操作时失效。"""
        store = self._store(account)
        gid = str(gid)
        cached = store.snapshot_cache.get(gid)
        if cached is not None:
            return cached
        raw = self._row(gid, account)
        defaults = store.account_default if store.account_default is not None else self.default_cfg
        if self._is_follow_default_data(raw):
            data = copy.deepcopy(defaults)
        else:
            data = self._strip_meta_fields(raw) or {}
        self._reconcile_group_data(data, defaults)
        store.snapshot_cache[gid] = data
        return data

    def invalidate_snapshot(self) -> None:
        """全局默认模板变化后清掉全部账号的快照缓存。"""
        for store in self._stores.values():
            store.snapshot_cache.clear()

    def invalidate_account_snapshots(self, account: str) -> None:
        """某账号的默认模板变化后，只清该账号的群快照。"""
        store = self._stores.get(str(account))
        if store is not None:
            store.snapshot_cache.clear()

    # ============================== API ==============================

    async def get(self, gid: str, field: str, default=None, *, account: str):
        """读字段；快照已按默认模板补齐，返回拷贝避免调用方改动缓存。"""
        snapshot = self.get_group_snapshot(gid, account=account)
        return copy.deepcopy(snapshot[field] if field in snapshot else default)

    async def set(self, gid: str, field: str, value, *, account: str):
        """写入字段"""
        store = self._store(account)
        async with store.write_lock:
            self._ensure_group_locked(gid, account)
            store.cache[str(gid)][field] = value
            self._save_to_db(store, str(gid), store.cache[str(gid)])

    async def replace_group(self, gid: str, data: dict, *, account: str):
        store = self._store(account)
        async with store.write_lock:
            store.cache[str(gid)] = self._build_explicit_group_record(data)
            self._save_to_db(store, str(gid), store.cache[str(gid)])

    async def add(self, gid: str, field: str, value, *, account: str):
        """列表字段追加（自动创建列表）；读改写在同一把锁内完成"""
        store = self._store(account)
        async with store.write_lock:
            self._ensure_group_locked(gid, account)
            data = store.cache[str(gid)]
            lst = list(data.get(field, []))
            if value in lst:
                return
            lst.append(value)
            data[field] = lst
            self._save_to_db(store, str(gid), data)

    # ============================== 删除群配置 ==============================

    async def delete_group(self, gid: str, *, account: str):
        """删除该账号下的群配置（不影响其他账号）。"""
        store = self._store(account)
        gid = str(gid)
        async with store.write_lock:
            store.conn.execute("DELETE FROM groups WHERE group_id = ?", (gid,))
            store.conn.commit()
            store.cache.pop(gid, None)
            store.snapshot_cache.pop(gid, None)

    # ============================== 关闭 ==============================

    async def close(self):
        for store in self._stores.values():
            store.conn.close()
        self._stores.clear()
        self._shared.clear()
        self._initialized = False

    async def follow_default(self, gid: str, *, account: str):
        """让指定账号下的这个群重新跟随默认配置（删掉该账号的显式记录）。"""
        store = self._store(account)
        gid = str(gid)
        async with store.write_lock:
            store.conn.execute("DELETE FROM groups WHERE group_id = ?", (gid,))
            store.conn.commit()
            store.cache.pop(gid, None)
            store.snapshot_cache.pop(gid, None)
        logger.info(f"群聊{gid}的群管配置已重新跟随默认值（账号 {account}）")
