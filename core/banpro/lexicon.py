"""词表模块：内置/全局禁词文件 IO 与命中执法。"""

from pathlib import Path

from astrbot.api import logger
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.utils.string_utils import normalize_and_dedupe_strings

from ...config import PluginConfig
from ...data import QQAdminDB
from ...utils import account_storage_dir, is_group_admin, load_json, save_json_atomic


class LexiconStore:
    """词表模块：内置/全局禁词文件 IO 与命中执法。"""

    def __init__(self, config: PluginConfig, db: QQAdminDB):
        self.cfg = config
        self.db = db
        builtin = load_json(config.ban_lexicon_path, {})
        self.builtin_ban_data = builtin if isinstance(builtin, dict) else {}
        self.builtin_ban_version = str(self.builtin_ban_data.get("lastUpdateDate", "未知"))
        self.builtin_ban_words = self._clean_words(self.builtin_ban_data.get("words", []))
        # account -> 该账号的全局禁词；文件在 data/<bot QQ>/global_ban_words.json
        self._global_cache: dict[str, list[str]] = {}

    @staticmethod
    def _clean_words(words, *, warn: bool = True) -> list[str]:
        cleaned = normalize_and_dedupe_strings(str(word) for word in words)
        single_chars = [word for word in cleaned if len(word) == 1]
        if single_chars and warn:
            # 单字词匹配范围过宽，加载时直接剔除并只提示一次，避免每条消息重复告警
            logger.warning(f"已忽略单字禁词以避免过度匹配: {'、'.join(single_chars)}")
        return [word for word in cleaned if len(word) > 1]

    def _global_path(self, account: str) -> Path:
        return account_storage_dir(self.cfg.data_dir, account) / "global_ban_words.json"

    def _parse_words(self, raw) -> list[str]:
        if isinstance(raw, dict):
            raw = raw.get("words", [])
        if not isinstance(raw, list):
            raw = []
        return self._clean_words(raw, warn=False)

    def _legacy_words(self, raw, account: str) -> list:
        if isinstance(raw, list):
            return raw
        if not isinstance(raw, dict):
            return []
        if isinstance(raw.get("accounts"), dict):
            raw = raw["accounts"]
        if isinstance(raw.get("words"), list):
            return raw["words"]
        values = raw.get(account, raw.get("", []))
        return values if isinstance(values, list) else []

    def _read_global(self, account: str) -> list[str]:
        path = self._global_path(account)
        if path.exists():
            return self._parse_words(load_json(path, None))
        legacy = self.cfg.global_ban_lexicon_path
        if not legacy.exists():
            words = list(self.builtin_ban_words)
        else:
            raw = load_json(legacy, None)
            if raw is None:
                logger.warning("读取全局禁词失败，已回退内置禁词")
                words = list(self.builtin_ban_words)
            else:
                words = self._clean_words(self._legacy_words(raw, account), warn=False)
        # 首次读取时把旧数据落到账号文件夹，完成懒迁移
        save_json_atomic(path, {"words": words})
        return words

    def cleanup_legacy(self, accounts: list[str]) -> None:
        """账号文件都生成后删除旧版全局禁词文件，避免与账号文件重复。"""
        account_ids = sorted({str(a).strip() for a in accounts if str(a).strip()})
        legacy = self.cfg.global_ban_lexicon_path
        if not account_ids or not legacy.exists():
            return
        try:
            raw = load_json(legacy, None)
            keep_legacy = False
            if isinstance(raw, dict):
                source = raw.get("accounts") if isinstance(raw.get("accounts"), dict) else raw
                if isinstance(raw.get("accounts"), dict) or not isinstance(raw.get("words"), list):
                    # 旧版按账号键存放时，等所有键对应的账号都出现再删
                    extra = {str(key) for key in source if str(key).strip() and str(key) not in account_ids}
                    keep_legacy = bool(extra)
            for account in account_ids:
                if not self._global_path(account).exists():
                    self._read_global(account)
            if not keep_legacy and all(self._global_path(account).exists() for account in account_ids):
                legacy.unlink(missing_ok=True)
                logger.info("已删除迁移完成的旧版全局禁词: %s", legacy.name)
        except Exception as exc:
            logger.warning("清理旧版全局禁词失败 %s: %s", legacy.name, exc)

    def _effective(self, account: str = "") -> list[str]:
        account = str(account or "")
        if account not in self._global_cache:
            self._global_cache[account] = self._read_global(account)
        return list(self._global_cache[account])

    def get_global_ban_words(self, account: str = "") -> list[str]:
        return self._effective(account)

    def get_available_builtin_ban_words(self, account: str = "") -> list[str]:
        global_words = set(self._effective(account))
        return [word for word in self.builtin_ban_words if word not in global_words]

    def set_global_ban_words(self, words: list[str], account: str = "") -> list[str]:
        account = str(account or "")
        values = self._clean_words(words)
        save_json_atomic(self._global_path(account), {"words": values})
        self._global_cache[account] = values
        return list(values)

    def import_builtin_ban_words(self, words: list[str], account: str = "") -> list[str]:
        builtin_words = set(self.builtin_ban_words)
        return self.set_global_ban_words(
            self._effective(account) + [word for word in words if word in builtin_words],
            account,
        )

    def restore_builtin_ban_words(self, account: str = "") -> list[str]:
        return self.set_global_ban_words(self.builtin_ban_words, account)

    @staticmethod
    def find_hit(message: str, ban_words: list[str]) -> str | None:
        """纯匹配：返回命中的第一条禁词；空词与单字词直接忽略。"""
        msg = message.lower()
        for word in ban_words:
            w = str(word).strip()
            if len(w) < 2:
                continue
            if w.lower() in msg:
                return w
        return None

    async def on_ban_words(self, event: AiocqhttpMessageEvent):
        """检测禁词并撤回消息、禁言用户；管理/超管发言不处理。"""
        sender_id = str(event.get_sender_id())
        if sender_id in self.cfg.admins_id or is_group_admin(event):
            return

        gid = event.get_group_id()
        account = event.get_self_id()
        snapshot = self.db.get_group_snapshot(gid, account=account)

        # 检测自定义的违禁词
        if ban_words := snapshot.get("custom_ban_words", []):
            if await self.check_ban_words(event, ban_words):
                event.stop_event()
                return

        # 检测内置违禁词（按当前账号的全局词表）
        if snapshot.get("builtin_ban", False):
            if await self.check_ban_words(event, self._effective(account)):
                event.stop_event()
                return

    async def check_ban_words(self, event: AiocqhttpMessageEvent, ban_words: list[str]) -> bool:
        """检测违禁词并撤回消息、禁言发送者；命中返回 True。"""
        gid = event.get_group_id()
        if self.find_hit(event.get_message_str(), ban_words) is None:
            return False
        # 撤回消息
        try:
            message_id = event.message_obj.message_id
            await event.bot.delete_msg(message_id=int(message_id))
        except Exception:
            pass
        # 禁言发送者
        ban_time = await self.db.get(gid, "word_ban_time", 0, account=event.get_self_id())
        if ban_time > 0:
            try:
                await event.bot.set_group_ban(
                    group_id=int(event.get_group_id()),
                    user_id=int(event.get_sender_id()),
                    duration=ban_time,
                )
            except Exception:
                logger.error(f"bot在群{event.get_group_id()}权限不足，禁言失败")
                pass
        return True
