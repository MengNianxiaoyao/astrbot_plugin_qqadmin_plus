"""QQ 群信息缓存：按插件账号隔离，带 TTL 与 DB 兜底。

- 每个 bot QQ 一份缓存（_AccountState），取数只用该账号自己的连接，
  不再跨连接竞速/合并，账号之间的群列表、详情、Bot 身份互不影响。
- 账号发现：枚举 aiocqhttp 适配器并用 get_login_info 解析 bot QQ；
  已解析过的账号写入 accounts.json，离线时仍能在面板中选择。
- 刷新管线：拉群列表 → DB 兜底 → 限流补详情 → Bot 身份懒补（TTL 600s）。
- 失效判定唯一出口 is_stale_group：live 或人数>0 即存活，否则计票，
  连续 STALE_VOTES_REQUIRED 次刷新都缺（且刷新必须拿到实时数据）才判失效。
"""

import asyncio
import copy
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.star import Context
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
    AiocqhttpAdapter,
)

from ..data import QQAdminDB
from ..utils import extract_list, load_json, safe_int, save_json_atomic, unwrap_data
from .normalize import (
    build_fallback_group,
    extract_object,
    format_error,
    needs_detail_refresh,
    normalize_bot_role,
    normalize_group_summary,
    sort_groups,
)

# OneBot 单次调用超时封顶（秒）：防实现端无响应时无限挂起
API_TIMEOUT_SECONDS = 10.0
# 解析 bot 登录信息的超时（连接未就绪时快速失败，面板不卡住）
LOGIN_TIMEOUT_SECONDS = 3.0
# 登录信息探测结果复用窗口（秒）
PROBE_TTL_SECONDS = 10.0
# 详情/身份批量补齐的最大并发数
HYDRATE_CONCURRENCY = 8
# 连续判定失效多少次才清理，避免单次 API 抖动误删
STALE_VOTES_REQUIRED = 2


def iter_aiocqhttp_adapters(context: Any) -> list[AiocqhttpAdapter]:
    """枚举所有 aiocqhttp 平台适配器（连接发现的唯一入口）。"""
    try:
        insts = list(context.platform_manager.platform_insts)
    except Exception as e:
        logger.warning(f"获取平台实例失败: {e}")
        return []
    return [inst for inst in insts if isinstance(inst, AiocqhttpAdapter)]


def iter_aiocqhttp_clients(context: Any) -> list[Any]:
    """遍历所有 aiocqhttp 适配器并返回可用 client（面板与抽奖共用的连接发现）。"""
    clients: list[Any] = []
    for inst in iter_aiocqhttp_adapters(context):
        try:
            client = inst.get_client()
        except Exception:
            continue
        if client is not None:
            clients.append(client)
    return clients


@dataclass
class _AccountState:
    """单个插件账号的缓存状态。"""

    groups: list[dict[str, Any]] = field(default_factory=list)
    groups_at: float = 0.0
    last_error: str | None = None
    details: dict[str, dict[str, Any]] = field(default_factory=dict)
    detail_ts: dict[str, float] = field(default_factory=dict)
    roles: dict[str, str] = field(default_factory=dict)
    role_ts: dict[str, float] = field(default_factory=dict)
    # 失效投票：按刷新代次计票（同一次刷新最多一票，记录 (代次, 票数)）
    stale_votes: dict[str, tuple[int, int]] = field(default_factory=dict)
    refresh_seq: int = 0
    had_live: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    role_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class QQGroupInfoCache:
    """QQ 群信息缓存：按插件账号隔离群列表/详情/Bot 身份，带 TTL 与 DB 兜底。"""

    def __init__(
        self,
        context: Context,
        db: QQAdminDB,
        ttl_seconds: int = 90,
        known_accounts_path: Path | None = None,
    ):
        self.context = context
        self.db = db
        self.ttl_seconds = ttl_seconds
        self.role_ttl_seconds = 600
        self._known_path = known_accounts_path
        self._known: dict[str, str] = {}
        if known_accounts_path is not None:
            known = load_json(known_accounts_path, {})
            if isinstance(known, dict):
                self._known = {str(k): str(v) for k, v in known.items() if str(v).isdigit()}

        self._states: dict[str, _AccountState] = {}
        # id(client) -> bot QQ；连接对象被替换后会重新解析
        self._bot_ids: dict[int, str] = {}
        self._probe_at: dict[int, float] = {}
        self._probe_ok: dict[int, bool] = {}
        # 本次账号发现是否已解析全部适配器；用于决定能否清理旧版共享文件
        self.legacy_complete = False

    # ---------- 账号发现 ----------

    async def list_accounts(self) -> list[dict[str, Any]]:
        """返回 [{bot_id, platform_id, online}]；在线账号在前，已知的离线账号在后。

        顺带把共享账号（旧库）的配置迁移到已发现的账号上。
        """
        self.legacy_complete = False
        adapters = iter_aiocqhttp_adapters(self.context)
        probed = await asyncio.gather(*(self._probe_adapter(inst) for inst in adapters))
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for platform_id, bot_id, online in probed:
            if not bot_id:
                bot_id = self._known.get(platform_id, "")
            if not bot_id or bot_id in seen:
                continue
            seen.add(bot_id)
            entries.append({"bot_id": bot_id, "platform_id": platform_id, "online": online})
            if online:
                self._remember(platform_id, bot_id)

        for platform_id, bot_id in self._known.items():
            if bot_id and bot_id not in seen:
                seen.add(bot_id)
                entries.append({"bot_id": bot_id, "platform_id": platform_id, "online": False})

        # 仍有适配器未解析出 bot QQ（未登录且无历史映射）时先保留旧库共享行，
        # 等它上线后再迁移，避免暂时离线的账号拿不到旧配置。
        unresolved = any(not bot_id and platform_id not in self._known for platform_id, bot_id, _ in probed)
        await self.db.adopt_legacy([entry["bot_id"] for entry in entries], complete=not unresolved)
        self.legacy_complete = not unresolved
        return entries

    async def _probe_adapter(self, inst: AiocqhttpAdapter) -> tuple[str, str, bool]:
        """解析适配器的 platform_id / bot QQ / 是否在线。"""
        platform_id = str(getattr(inst.metadata, "id", "") or "")
        try:
            client = inst.get_client()
        except Exception:
            client = None
        if client is None:
            return platform_id, "", False
        bot_id, online = await self._identify(client)
        return platform_id, bot_id, online

    async def _identify(self, client: Any) -> tuple[str, bool]:
        """返回 (bot QQ, 是否在线)；探测结果在 PROBE_TTL 内复用，避免反复打接口。"""
        key = id(client)
        if time.time() - self._probe_at.get(key, 0.0) < PROBE_TTL_SECONDS:
            return self._bot_ids.get(key, ""), self._probe_ok.get(key, False)
        info = await self._login_info(client)
        bot_id = str(info.get("user_id") or "").strip()
        if bot_id.isdigit():
            self._bot_ids[key] = bot_id
        self._probe_at[key] = time.time()
        self._probe_ok[key] = bool(info)
        return self._bot_ids.get(key, ""), bool(info)

    @staticmethod
    async def _login_info(client: Any) -> dict[str, Any]:
        try:
            result = await asyncio.wait_for(client.get_login_info(), LOGIN_TIMEOUT_SECONDS)
        except Exception:
            return {}
        info = unwrap_data(result)
        return info if isinstance(info, dict) else {}

    def _remember(self, platform_id: str, bot_id: str) -> None:
        if not platform_id or self._known.get(platform_id) == bot_id:
            return
        self._known[platform_id] = bot_id
        if self._known_path is None:
            return
        try:
            save_json_atomic(self._known_path, self._known)
        except Exception as e:
            logger.debug(f"保存账号映射失败: {e}")

    async def client_for(self, account: str) -> Any | None:
        """取指定插件账号的连接；只按 bot QQ 匹配，不跨账号竞速。"""
        account = str(account or "").strip()
        if not account:
            return None
        for client in iter_aiocqhttp_clients(self.context):
            bot_id, online = await self._identify(client)
            if bot_id == account and online:
                return client
        return None

    async def get_client(self, bot_id: str = "", group_id: str = "") -> Any | None:
        """按 bot QQ 取连接；未指定 bot_id（旧抽奖数据）时取第一个在线账号。"""
        if bot_id:
            return await self.client_for(bot_id)
        for client in iter_aiocqhttp_clients(self.context):
            resolved, online = await self._identify(client)
            if resolved and online:
                return client
        return None

    # ---------- 对外接口 ----------

    def _state(self, account: str) -> _AccountState:
        return self._states.setdefault(str(account or ""), _AccountState())

    async def list_groups(
        self,
        account: str,
        force: bool = False,
        with_details: bool = False,
    ) -> list[dict[str, Any]]:
        state = self._state(account)
        await self._ensure_list_cache(account, state, force=force, with_details=with_details)
        return copy.deepcopy(state.groups)

    async def list_groups_with_bot_roles(
        self,
        account: str,
        force_bot_roles: bool = False,
    ) -> list[dict[str, Any]]:
        state = self._state(account)
        await self._ensure_list_cache(account, state)
        await self._hydrate_bot_roles(account, state, force=force_bot_roles)
        return copy.deepcopy(state.groups)

    async def get_group(self, account: str, group_id: str, force: bool = False) -> dict[str, Any]:
        normalized_group_id = str(group_id).strip()
        if not normalized_group_id:
            raise ValueError("group_id must not be empty")

        state = self._state(account)
        # 仅当群不在缓存的列表里时，才刷新一次全量列表（新增/失效群兜底），
        # 避免切换群时频繁触发整表重建。
        if self._find_group_from_cache(state, normalized_group_id) is None:
            if force or not state.groups or not self._is_fresh(state):
                await self._refresh_group_list(account, state, force=force)

        now = time.time()
        cached_detail = state.details.get(normalized_group_id)
        if cached_detail and not force and (now - state.detail_ts.get(normalized_group_id, 0)) < self.ttl_seconds:
            return copy.deepcopy(cached_detail)

        detail = await self._load_group_detail(account, state, normalized_group_id)
        state.details[normalized_group_id] = detail
        state.detail_ts[normalized_group_id] = now
        return copy.deepcopy(detail)

    def get_cached_group(self, account: str, group_id: str) -> dict[str, Any] | None:
        """从列表缓存中取群摘要（不触发任何网络请求）。"""
        return self._find_group_from_cache(self._state(account), str(group_id).strip())

    def invalidate(self, account: str, group_id: str | None = None) -> None:
        state = self._state(account)
        if group_id:
            gid = str(group_id).strip()
            state.details.pop(gid, None)
            state.detail_ts.pop(gid, None)
            return
        state.details.clear()
        state.detail_ts.clear()

    def invalidate_all(self) -> None:
        for state in self._states.values():
            state.details.clear()
            state.detail_ts.clear()

    def remove_group(self, account: str, group_id: str | None) -> None:
        normalized_group_id = str(group_id or "").strip()
        if not normalized_group_id:
            return

        state = self._state(account)
        state.groups = [item for item in state.groups if item.get("group_id") != normalized_group_id]
        self.invalidate(account, normalized_group_id)
        state.roles.pop(normalized_group_id, None)
        state.role_ts.pop(normalized_group_id, None)
        state.stale_votes.pop(normalized_group_id, None)

    def last_refresh_error(self, account: str) -> str | None:
        """最近一次群列表刷新的错误（无错误返回 None），供 Web 面板展示。"""
        return self._state(account).last_error

    def is_stale_group(self, account: str, group_info: dict[str, Any]) -> bool:
        """群存活判定：live 来源或人数有效即存活；否则按刷新代次计票。

        存活策略的唯一 owner（判定 + 计票 + 删除都在本模块）。
        只有最近一次刷新真的拿到过实时群数据时才计票；账号离线或接口整体失败时，
        列表里的群只是 DB 兜底条目（人数必为 0），不能据此判失效。
        "__default__" 字面量对应 page_service.DEFAULT_GROUP_ID（避免循环导入而未引用），
        该条目不会进入缓存路径，此处仅作防御。
        """
        state = self._state(account)
        group_id = str(group_info.get("group_id", "")).strip()
        if not group_id or group_id == "__default__":
            return False
        if not state.had_live:
            return False
        # live 来源或人数有效 → 存活，清除投票
        if group_info.get("source") == "live":
            state.stale_votes.pop(group_id, None)
            return False
        member_count = safe_int(group_info.get("member_count", 0), 0)
        if member_count > 0:
            state.stale_votes.pop(group_id, None)
            return False

        # 同一次刷新内无论查询多少次都只记一票；票数跨刷新累积，群复活时
        # is_stale_group 会主动清掉投票，因此无需限制为“上一次刷新”。
        stored = state.stale_votes.get(group_id)
        if stored is None or stored[0] != state.refresh_seq:
            votes = stored[1] + 1 if stored else 1
            state.stale_votes[group_id] = (state.refresh_seq, votes)
        else:
            votes = stored[1]
        if votes >= STALE_VOTES_REQUIRED:
            state.stale_votes.pop(group_id, None)
            return True
        return False

    async def delete_group_data(self, account: str, group_id: str | int | None) -> str:
        """删库（仅该账号）+ 清缓存，返回归一化群号；非数字群号抛 ValueError。"""
        gid = str(group_id or "").strip()
        if not gid or not gid.isdigit():
            raise ValueError("group_id must be a numeric string")
        await self.db.delete_group(gid, account=str(account or ""))
        self.remove_group(account, gid)
        return gid

    # ---------- 列表刷新管线 ----------

    def _is_fresh(self, state: _AccountState) -> bool:
        return (time.time() - state.groups_at) < self.ttl_seconds

    async def _ensure_list_cache(
        self,
        account: str,
        state: _AccountState,
        force: bool = False,
        with_details: bool = False,
    ) -> None:
        if force or with_details or not self._is_fresh(state) or not state.groups:
            await self._refresh_group_list(account, state, force=force, with_details=with_details)

    async def _refresh_group_list(
        self,
        account: str,
        state: _AccountState,
        force: bool = False,
        with_details: bool = False,
    ) -> None:
        async with state.lock:
            if not force and not with_details and self._is_fresh(state) and state.groups:
                return

            client = await self.client_for(account)
            merged_groups: dict[str, dict[str, Any]] = {}
            missing_detail_group_ids: set[str] = set()
            refresh_errors: list[str] = []

            if client is None:
                logger.warning(f"插件账号 {account or '未知'} 没有可用连接，使用缓存/DB 兜底群列表")
            else:
                items, error = await self._fetch_group_list(account, client)
                if error is not None:
                    refresh_errors.append(error)
                for item in items:
                    group_id = str(item.get("group_id", "")).strip()
                    if not group_id or group_id in merged_groups:
                        continue
                    merged_groups[group_id] = normalize_group_summary(item)
                    if needs_detail_refresh(item, group_id):
                        missing_detail_group_ids.add(group_id)

            self._add_db_fallbacks(account, merged_groups, missing_detail_group_ids)

            if with_details:
                # 手动同步要求数据最新：列表接口的人数可能是缓存值，用实时详情全量校准
                missing_detail_group_ids.update(
                    group_id for group_id, group in merged_groups.items() if group.get("source") == "live"
                )

            if missing_detail_group_ids:
                await self._hydrate_missing_groups(account, client, merged_groups, missing_detail_group_ids)

            live_count = sum(1 for group in merged_groups.values() if group.get("source") == "live")
            state.last_error = self._refresh_error(client is not None, live_count, refresh_errors)
            # 本次刷新是否真的拿到实时数据：决定后续能否据此判群失效
            state.had_live = client is not None and live_count > 0
            state.refresh_seq += 1

            groups = list(merged_groups.values())
            self._attach_cached_bot_roles(state, groups)
            state.groups = sort_groups(groups)
            # 整表已刷新，逐群详情缓存即视为过期，避免右侧面板读到旧人数
            self.invalidate(account)
            state.groups_at = time.time()

    async def _fetch_group_list(
        self,
        account: str,
        client: Any,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """用该账号的连接拉取群列表，返回 (群条目, 错误信息)。"""
        label = f"bot {account}"
        try:
            result = await self._call_action(client, "get_group_list")
        except Exception as exc:
            formatted = format_error(exc)
            logger.warning("Failed to load QQ group list via %s: %s", label, formatted)
            return [], f"{label}: {formatted}"
        items = extract_list(result)
        if not items and not (
            isinstance(result, list) or (isinstance(result, dict) and isinstance(result.get("data"), list))
        ):
            logger.warning("QQ group list via %s returned unexpected result: %s", label, repr(result)[:500])
            return [], f"{label}：接口返回异常"
        return items, None

    def _add_db_fallbacks(
        self,
        account: str,
        merged_groups: dict[str, dict[str, Any]],
        missing_detail_group_ids: set[str],
    ) -> None:
        """实时接口拿不到的已知群，用 DB 兜底条目补齐并标记待补详情。"""
        for group_id in self.db.list_group_ids(account=account):
            if group_id not in merged_groups:
                merged_groups[group_id] = build_fallback_group(group_id)
                missing_detail_group_ids.add(group_id)

    def _refresh_error(self, has_client: bool, live_count: int, refresh_errors: list[str]) -> str | None:
        """记录本次刷新的面板可见错误：拿到实时数据即视为成功并清零。"""
        if not has_client:
            return "群列表刷新失败：该插件账号没有可用的 aiocqhttp 连接，请检查机器人是否在线"
        if live_count == 0 and refresh_errors:
            detail = "; ".join(refresh_errors)
            return f"群列表刷新失败：{detail[:500]}"
        return None

    async def _load_group_detail(
        self,
        account: str,
        state: _AccountState,
        group_id: str,
    ) -> dict[str, Any]:
        group_detail = self._find_group_from_cache(state, group_id) or build_fallback_group(group_id)
        detail = await self._fetch_group_detail(account, group_id)
        if detail:
            group_detail.update(detail)
        return group_detail

    async def refresh_details_only(self, account: str) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        """只为当前缓存中的群补实时详情（不重拉整表、不做失效计票/删除）；返回 (更新后的列表, 失败群条目)。"""
        state = self._state(account)
        async with state.lock:
            cached = [group for group in state.groups if str(group.get("group_id", "")).strip()]
            if not cached:
                return [], []
            merged_groups = {str(group["group_id"]): dict(group) for group in cached}
            failed_ids = await self._hydrate_missing_groups(account, None, merged_groups, set(merged_groups))
            self._attach_cached_bot_roles(state, list(merged_groups.values()))
            state.groups = sort_groups(list(merged_groups.values()))
            failed = [
                {"group_id": group_id, "group_name": merged_groups[group_id].get("group_name") or group_id}
                for group_id in failed_ids
                if group_id in merged_groups
            ]
            return list(merged_groups.values()), failed

    async def _hydrate_missing_groups(
        self,
        account: str,
        client: Any | None,
        merged_groups: dict[str, dict[str, Any]],
        group_ids: set[str],
    ) -> list[str]:
        """批量补详情，返回失败群号（调用方可忽略）。"""
        failed_ids: list[str] = []
        if client is None:
            client = await self.client_for(account)
        if client is None:
            return sorted(group_ids)

        async def _load(group_id: str) -> None:
            detail = await self._fetch_group_detail(account, group_id, client=client)
            if not detail:
                failed_ids.append(group_id)
                return
            merged_groups[group_id].update(detail)

        await self._gather_limited(_load(group_id) for group_id in sorted(group_ids))
        return sorted(failed_ids)

    def _parse_group_detail(self, info: dict[str, Any]) -> dict[str, Any] | None:
        if not info:
            return None
        detail = normalize_group_summary(info)
        detail["source"] = "live"
        return detail

    def _parse_bot_role(self, info: dict[str, Any]) -> str | None:
        return normalize_bot_role(info.get("role")) if info else None

    async def _fetch_group_detail(
        self,
        account: str,
        group_id: str,
        client: Any | None = None,
    ) -> dict[str, Any] | None:
        if client is None:
            client = await self.client_for(account)
        if client is None:
            return None
        try:
            result = await self._call_action(client, "get_group_info", group_id=int(group_id))
        except Exception as exc:
            logger.debug("Failed to fetch QQ group detail for %s via bot %s: %s", group_id, account, format_error(exc))
            return None
        return self._parse_group_detail(extract_object(result))

    async def _hydrate_bot_roles(self, account: str, state: _AccountState, force: bool = False) -> None:
        async with state.role_lock:
            groups = [group for group in state.groups if str(group.get("group_id", "")).strip()]
            if not groups:
                return

            async def load_role(group: dict[str, Any]) -> None:
                group_id = str(group.get("group_id", "")).strip()
                if not group_id:
                    return
                if (
                    not force
                    and group_id in state.roles
                    and (time.time() - state.role_ts.get(group_id, 0)) < self.role_ttl_seconds
                ):
                    return

                role = await self._fetch_bot_role(account, group_id)
                if role != "unknown":
                    # 探测失败不写缓存：账号恢复在线后下次刷新即可补上，避免“未知”占用 600s
                    state.roles[group_id] = role
                    state.role_ts[group_id] = time.time()

            await self._gather_limited(load_role(group) for group in groups)
            self._attach_cached_bot_roles(state, state.groups)
            state.groups = sort_groups(state.groups)

    async def _fetch_bot_role(self, account: str, group_id: str) -> str:
        if not account.isdigit():
            return "unknown"
        client = await self.client_for(account)
        if client is None:
            return "unknown"
        try:
            try:
                result = await self._call_action(
                    client,
                    "get_group_member_info",
                    group_id=int(group_id),
                    user_id=int(account),
                    no_cache=True,
                )
            except TypeError:
                # 部分 OneBot 实现不认 no_cache，退回普通查询
                result = await self._call_action(
                    client,
                    "get_group_member_info",
                    group_id=int(group_id),
                    user_id=int(account),
                )
        except Exception as exc:
            logger.debug("Failed to fetch bot role for %s via bot %s: %s", group_id, account, format_error(exc))
            return "unknown"
        return self._parse_bot_role(extract_object(result)) or "unknown"

    # ---------- 并发原语 ----------

    @staticmethod
    async def _call_with_timeout(coro: Any) -> Any:
        """给 OneBot 调用加超时封顶，超时抛 TimeoutError 由调用处按失败处理。"""
        return await asyncio.wait_for(coro, timeout=API_TIMEOUT_SECONDS)

    @classmethod
    async def _call_action(cls, client: Any, action: str, **kwargs: Any) -> Any:
        return await cls._call_with_timeout(client.call_action(action, **kwargs))

    @staticmethod
    async def _gather_limited(coroutines: Any, limit: int = HYDRATE_CONCURRENCY) -> list[Any]:
        """限流并发执行一组协程，结果顺序与输入一致。"""
        semaphore = asyncio.Semaphore(limit)

        async def _run(coro: Any) -> Any:
            async with semaphore:
                return await coro

        return await asyncio.gather(*(_run(coro) for coro in coroutines))

    # ---------- 实例相关小工具（纯数据变换见 .normalize，可单测） ----------

    def _attach_cached_bot_roles(self, state: _AccountState, groups: list[dict[str, Any]]) -> None:
        for group in groups:
            group_id = str(group.get("group_id", "")).strip()
            group["bot_role"] = state.roles.get(group_id, "unknown")

    @staticmethod
    def _find_group_from_cache(state: _AccountState, group_id: str) -> dict[str, Any] | None:
        for item in state.groups:
            if item.get("group_id") == group_id:
                return copy.deepcopy(item)
        return None
