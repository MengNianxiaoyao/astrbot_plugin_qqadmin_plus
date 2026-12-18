import time
from collections.abc import Callable
from pathlib import Path

from astrbot.api import logger

from ...utils import load_json, save_json_atomic

# 跨群申请记录有效期（秒）：QQ 进群申请过期后自动失效，不再阻拦其他群申请
APPLIED_TTL = 7 * 86400
# 待审批默认新鲜期（天）：各群可用 join_pending_ttl 覆盖；计数/对账只认新鲜记录
PENDING_DEFAULT_DAYS = 3
PENDING_TTL = PENDING_DEFAULT_DAYS * 86400
# 待审批登记持久化上限（天）：落盘恢复与兜底清理的宽口径，只防无限增长，不参与业务判定
PENDING_MAX_DAYS = 30
PENDING_MAX_TTL = PENDING_MAX_DAYS * 86400
# 内存登记上限：超出后先清过期、再淘汰最旧记录，避免长期运行无限增长
PENDING_LIMIT = 200


def pending_ttl_secs(value: object) -> float:
    """新鲜期换算（天→秒）：非法/过小回退默认天数。判定与面板共用。"""
    if isinstance(value, bool):
        return PENDING_DEFAULT_DAYS * 86400.0
    try:
        return max(1, int(value)) * 86400.0  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return PENDING_DEFAULT_DAYS * 86400.0


# 待审批登记落盘文件名：重启后恢复，避免未决申请丢失
PENDING_FILE = "join_pending.json"
_FAIL_TTL = 86400


class JoinState:
    """进群模块的运行时状态：失败计数、待审批登记、跨群申请记录。"""

    def __init__(self, data_dir: Path | None = None):
        # 进群尝试计数：{(账号, 群, QQ): (次数, 最近失败时间戳)}，带 24h 过期
        self._fails: dict[tuple[str, str, str], tuple[int, float]] = {}
        # 待人工审批的进群申请：{账号:通知消息ID: {flag, gid, uid, nickname, ts}}，落盘重启可恢复
        self.pending: dict[str, dict] = {}
        self._pending_dirty = False
        self._pending_path = (data_dir / PENDING_FILE) if data_dir is not None else None
        if self._pending_path is not None:
            self._load_pending()
        # 跨群申请记录：{(account, uid): {gid: {flag, ts, name}}}
        self.applied: dict[tuple[str, str], dict[str, dict]] = {}

    def fail_count(self, account: str, gid: str, uid: str, now: float | None = None) -> int:
        """读取失败计数（含 24h 过期语义，只读不 mutation）。"""
        now = time.time() if now is None else now
        entry = self._fails.get((account, gid, uid))
        if entry is None or now - entry[1] > _FAIL_TTL:
            return 0
        return entry[0]

    def record_fail(self, account: str, gid: str, uid: str, now: float | None = None) -> int:
        """失败计数 +1（含 24h 过期语义），返回累加后的次数。"""
        now = time.time() if now is None else now
        count = self.fail_count(account, gid, uid, now) + 1
        self._fails[(account, gid, uid)] = (count, now)
        return count

    def clear_fail(self, account: str, gid: str, uid: str) -> None:
        """清零指定键的失败计数。"""
        self._fails.pop((account, gid, uid), None)

    def fresh_entries(
        self, gid: str, account: str, now: float | None = None, ttl: float = PENDING_TTL
    ) -> list[tuple[str, dict]]:
        """本账号本群的新鲜申请，含无账号旧记录；同一申请发送多份通知只计一次。"""
        now = time.time() if now is None else now
        entries: dict[str, tuple[str, dict]] = {}
        for key, record in self.pending.items():
            if record.get("account") in (None, "", account) and record["gid"] == gid and now - record["ts"] < ttl:
                entries.setdefault(record["flag"], (key, record))
        return list(entries.values())

    def drop_pending(self, match: Callable[[str, dict], bool]) -> int:
        """按谓词批量清除登记并落盘，返回清除条数。"""
        keys = [k for k, v in self.pending.items() if match(k, v)]
        for k in keys:
            self.pending.pop(k, None)
        if keys:
            self._save_pending()
        return len(keys)

    def drop_pending_by_flag(self, flag: str, account: str = "") -> int:
        """清除指定账号下同 flag 的全部待审批登记。"""
        return self.drop_pending(lambda _k, r: r["flag"] == flag and r.get("account", "") == account)

    def drop_pending_by_users(
        self, gid: str, uids: set[str], account: str = "", *, include_legacy: bool = False
    ) -> int:
        """批量清除指定群下多个用户的待审批登记（单次落盘）。"""
        if not uids:
            return 0
        allowed_accounts = (None, "", account) if include_legacy else (account,)
        return self.drop_pending(
            lambda _k, r: r["gid"] == gid and r["uid"] in uids and r.get("account", "") in allowed_accounts
        )

    def has_pending(self, key: str, account: str = "") -> bool:
        return f"{account}:{key}" in self.pending

    def find_pending(self, account: str, reply_id: str | None = None, flag: str | None = None) -> dict | None:
        """按引用消息 ID（兼容无账号旧键）或 flag 查找已登记的待审批记录。"""
        if reply_id:
            if entry := self.pending.get(f"{account}:{reply_id}") or self.pending.get(reply_id):
                return entry
        if flag:
            return next(
                (r for r in self.pending.values() if r["flag"] == flag and r.get("account") == account),
                None,
            )
        return None

    def _trim_pending(self) -> None:
        """同一申请的占位和管理员通知共用一个名额，淘汰时一起删除。"""
        threshold = time.time() - PENDING_MAX_TTL
        requests = {}
        for key, record in list(self.pending.items()):
            if record["ts"] < threshold:
                del self.pending[key]
                continue
            request = (record.get("account") or "", record["gid"], record["flag"])
            requests.setdefault(request, []).append(key)
        for keys in list(requests.values())[:-PENDING_LIMIT]:
            for key in keys:
                del self.pending[key]

    def reload_pending(self) -> None:
        """有未落盘变更时先重试保存，避免旧文件恢复已清除的记录。"""
        if self._pending_dirty:
            self._save_pending()
            return
        self._load_pending()

    def _load_pending(self) -> None:
        """重启恢复：只认新鲜且结构完整的登记，过期/坏数据直接丢弃。"""
        if self._pending_path is None:
            return
        data = load_json(self._pending_path, None)
        if not isinstance(data, dict):
            return
        now = time.time()
        self.pending = {
            str(k): v
            for k, v in data.items()
            if isinstance(v, dict)
            and isinstance(v.get("gid"), str)
            and isinstance(v.get("uid"), str)
            and isinstance(v.get("flag"), str)
            and (v.get("platform_id") is None or isinstance(v.get("platform_id"), str))
            and (v.get("account") is None or isinstance(v.get("account"), str))
            and (v.get("comment") is None or isinstance(v.get("comment"), str))
            and isinstance(v.get("ts"), (int, float))
            and now - v["ts"] < PENDING_MAX_TTL
        }

    def _save_pending(self) -> None:
        """写透落盘；IO 失败不影响审核主流程。"""
        if self._pending_path is None:
            return
        self._pending_dirty = True
        try:
            save_json_atomic(self._pending_path, self.pending, indent=None)
        except OSError as exc:
            logger.error(f"保存待审核登记失败，保留内存变更等待重试: {exc}")
        else:
            self._pending_dirty = False

    def track_pending(
        self,
        key: str,
        gid: str,
        uid: str,
        nickname: str,
        flag: str,
        platform_id: str | None = None,
        comment: str | None = None,
        account: str | None = None,
    ):
        """登记一条待人工审批的进群申请，供管理员回复审批时精确匹配；platform_id 用于面板直接批驳时定位 bot。"""
        self.pending[f"{account or ''}:{key}"] = {
            "gid": gid,
            "uid": uid,
            "nickname": nickname,
            "flag": flag,
            "platform_id": platform_id,
            "comment": (str(comment).strip()[:500] if comment else ""),
            "account": str(account or ""),
            "ts": time.time(),
        }
        if len(self.pending) > PENDING_LIMIT:
            self._trim_pending()
        self._save_pending()

    def register_application(self, uid: str, gid: str, flag: str, name: str, account: str = ""):
        """登记一次进群申请，并清理过期记录；account 用于区分同一用户在不同账号下的申请。"""
        now = time.time()
        expiry = now - APPLIED_TTL
        for u in list(self.applied):
            groups = self.applied[u]
            for g in [g for g, r in groups.items() if r.get("ts", 0) < expiry]:
                groups.pop(g, None)
            if not groups:
                self.applied.pop(u, None)
        # 简单限流，防止内存无限增长
        total = sum(len(groups) for groups in self.applied.values())
        if total > 1000:
            oldest = sorted((r.get("ts", now), u, g) for u, groups in self.applied.items() for g, r in groups.items())
            for _, u, g in oldest[: total - 1000]:
                self.applied.get(u, {}).pop(g, None)
        self.applied.setdefault((account, uid), {})[gid] = {
            "flag": flag,
            "ts": now,
            "name": name or gid,
            "account": str(account or ""),
        }

    def drop_application(self, uid: str, gid: str, account: str):
        """清除指定用户的指定群申请记录（申请已落定）。"""
        key = (account, uid)
        groups = self.applied.get(key)
        if groups:
            groups.pop(gid, None)
            if not groups:
                self.applied.pop(key, None)

    def drop_application_by_flag(self, flag: str, account: str):
        """按 flag 清除申请记录（人工审批落定后调用）。"""
        if not flag:
            return
        for u in list(self.applied):
            groups = self.applied[u]
            for g in [g for g, r in groups.items() if r.get("flag") == flag and r.get("account", "") == account]:
                groups.pop(g, None)
            if not groups:
                self.applied.pop(u, None)

    def find_earlier_application(self, uid: str, gid: str, account: str = "") -> str | None:
        """查找同一用户在同一账号管理的其他群更早的待定申请，返回群名（无则返回 None）。"""
        recs = self.applied.get((account, uid), {})
        mine = recs.get(gid)
        if not mine:
            return None
        my_key = (mine.get("ts", 0), gid)
        earliest = None
        for g, r in recs.items():
            if g == gid:
                continue
            key = (r.get("ts", 0), g)
            if key < my_key and (earliest is None or key < earliest[0]):
                earliest = (key, r.get("name") or g)
        return earliest[1] if earliest else None
