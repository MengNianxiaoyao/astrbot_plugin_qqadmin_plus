"""全局白名单/黑名单：按插件账号文件夹存储，内存缓存 + 旧版数据懒迁移。"""

import asyncio
from pathlib import Path

from astrbot.core.utils.string_utils import normalize_and_dedupe_strings

from ..utils import account_storage_dir, load_json, save_json_atomic


class QQAdminGlobalList:
    """全局白名单/黑名单，存储在 data/<bot QQ>/ 下。"""

    _NAMES = {
        "allow": "global_allow.json",
        "block": "global_block.json",
    }

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self._legacy_paths = {
            "allow": self.data_dir / "global_allow.json",
            "block": self.data_dir / "global_block.json",
        }
        self._cache: dict[tuple[str, str], list[str]] = {}
        self._lock = asyncio.Lock()

    def load(self) -> None:
        """清空缓存，下次读取时按账号重新加载。"""
        self._cache.clear()

    def _path(self, list_type: str, account: str) -> Path:
        return account_storage_dir(self.data_dir, account) / self._NAMES[list_type]

    def get(self, list_type: str, account: str = "") -> list[str]:
        """获取该账号名单副本；账户文件不存在时从旧版共享文件迁移。"""
        if list_type not in self._NAMES:
            raise ValueError("list_type must be 'allow' or 'block'")
        account = str(account or "")
        key = (list_type, account)
        if key not in self._cache:
            self._cache[key] = self._read(list_type, account)
        return list(self._cache[key])

    async def set(self, list_type: str, ids: list[str], account: str = "") -> list[str]:
        """覆盖指定账号的名单并返回清洗后的结果（写操作串行，避免面板与命令互相覆盖）。"""
        async with self._lock:
            return self._set_locked(list_type, ids, account)

    def _set_locked(self, list_type: str, ids: list[str], account: str = "") -> list[str]:
        if list_type not in self._NAMES:
            raise ValueError("list_type must be 'allow' or 'block'")
        account = str(account or "")
        values = normalize_and_dedupe_strings(str(uid) for uid in ids)
        save_json_atomic(self._path(list_type, account), values, indent=None)
        self._cache[(list_type, account)] = values
        return list(values)

    async def add(self, list_type: str, uid: str, account: str = "") -> list[str]:
        """向指定账号的名单添加用户并返回当前名单。"""
        async with self._lock:
            values = self.get(list_type, account)
            uid = str(uid).strip()
            if uid and uid not in values:
                values.append(uid)
            return self._set_locked(list_type, values, account)

    def _read(self, list_type: str, account: str) -> list[str]:
        path = self._path(list_type, account)
        if path.exists():
            return self._clean(load_json(path, []))
        legacy = self._legacy_paths[list_type]
        if not legacy.exists():
            return []
        data = load_json(legacy, [])
        if isinstance(data, dict):
            # 兼容上一版按账号键存放的单文件；没有该账号时回退共享键
            raw = data.get(account, data.get("", []))
        else:
            raw = data
        values = self._clean(raw if isinstance(raw, list) else [])
        # 首次读取时把旧数据落到账号文件夹，完成懒迁移
        save_json_atomic(path, values, indent=None)
        return values

    @staticmethod
    def _clean(values: list) -> list[str]:
        return normalize_and_dedupe_strings(str(uid) for uid in values if str(uid).strip())
