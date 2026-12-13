"""词表模块：内置/全局禁词文件 IO 与命中执法。"""

from collections import OrderedDict
from pathlib import Path

from astrbot.api import logger
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.utils.string_utils import normalize_and_dedupe_strings

from ...config import PluginConfig
from ...data import QQAdminDB
from ...utils import account_storage_dir, get_moderation_config, load_json, save_json_atomic

type MatchWords = tuple[tuple[str, str], ...]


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
        self._global_cache: dict[str, tuple[list[str], MatchWords]] = {}
        self._custom_match_cache: OrderedDict[int, tuple[list[str], MatchWords]] = OrderedDict()

    @staticmethod
    def _compile_words(words: list[str]) -> MatchWords:
        """词表加载或配置更新时一次性生成大小写匹配项。"""
        compiled = []
        for value in words:
            word = str(value).strip()
            if len(word) > 1:
                compiled.append((word, word.lower()))
        return tuple(compiled)

    def _compile_custom_words(self, words: list[str]) -> MatchWords:
        """快照中的自定义词表按对象身份缓存，避免每条消息重建匹配项。"""
        key = id(words)
        cached = self._custom_match_cache.get(key)
        if cached is not None:
            self._custom_match_cache.move_to_end(key)
            return cached[1]
        compiled = self._compile_words(words)
        self._custom_match_cache[key] = (words, compiled)
        if len(self._custom_match_cache) > 512:
            self._custom_match_cache.popitem(last=False)
        return compiled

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

    def _effective(self, account: str) -> tuple[list[str], MatchWords]:
        account = str(account or "")
        if account not in self._global_cache:
            words = self._read_global(account)
            self._global_cache[account] = words, self._compile_words(words)
        return self._global_cache[account]

    def get_global_ban_words(self, account: str = "") -> list[str]:
        words, _ = self._effective(account)
        return list(words)

    def get_available_builtin_ban_words(self, account: str = "") -> list[str]:
        words, _ = self._effective(account)
        global_words = set(words)
        return [word for word in self.builtin_ban_words if word not in global_words]

    def set_global_ban_words(self, words: list[str], account: str = "") -> list[str]:
        account = str(account or "")
        values = self._clean_words(words)
        save_json_atomic(self._global_path(account), {"words": values})
        self._global_cache[account] = values, self._compile_words(values)
        return list(values)

    def import_builtin_ban_words(self, words: list[str], account: str = "") -> list[str]:
        builtin_words = set(self.builtin_ban_words)
        return self.set_global_ban_words(
            self.get_global_ban_words(account) + [word for word in words if word in builtin_words],
            account,
        )

    def restore_builtin_ban_words(self, account: str = "") -> list[str]:
        return self.set_global_ban_words(self.builtin_ban_words, account)

    @staticmethod
    def find_hit(message: str, ban_words: list[str]) -> str | None:
        """纯匹配：返回命中的第一条禁词；空词与单字词直接忽略。"""
        return LexiconStore._find_hit_lowered(message.lower(), LexiconStore._compile_words(ban_words))

    @staticmethod
    def _find_hit_lowered(message: str, words: MatchWords) -> str | None:
        for word, folded in words:
            if folded in message:
                return word
        return None

    async def on_ban_words(self, event: AiocqhttpMessageEvent):
        """检测禁词并撤回消息、禁言用户；管理/超管发言不处理。"""
        snapshot = get_moderation_config(event, self.cfg.admins_id, self.db)
        custom_words = snapshot.get("custom_ban_words")
        builtin_enabled = snapshot.get("builtin_ban", False)
        if not custom_words and not builtin_enabled:
            return

        message = event.get_message_str().lower()
        hit = self._find_hit_lowered(message, self._compile_custom_words(custom_words)) if custom_words else None
        if hit is None and builtin_enabled:
            _, words = self._effective(event.get_self_id())
            hit = self._find_hit_lowered(message, words)
        if hit is not None:
            await self._punish_hit(event)
            event.stop_event()

    async def check_ban_words(self, event: AiocqhttpMessageEvent, ban_words: list[str]) -> bool:
        """检测违禁词并撤回消息、禁言发送者；命中返回 True。"""
        if self.find_hit(event.get_message_str(), ban_words) is None:
            return False
        await self._punish_hit(event)
        return True

    async def _punish_hit(self, event: AiocqhttpMessageEvent) -> None:
        """对命中消息执行撤回和可选禁言。"""
        gid = event.get_group_id()
        try:
            message_id = event.message_obj.message_id
            await event.bot.delete_msg(message_id=int(message_id))
        except Exception as exc:
            logger.warning(f"撤回群{gid}违禁词消息失败: {exc}")
        ban_time = self.db.get_group_snapshot(gid, account=event.get_self_id()).get("word_ban_time", 0)
        if ban_time > 0:
            try:
                await event.bot.set_group_ban(
                    group_id=int(gid),
                    user_id=int(event.get_sender_id()),
                    duration=ban_time,
                )
            except Exception as exc:
                logger.warning(f"群{gid}违禁词禁言失败: {exc}")
