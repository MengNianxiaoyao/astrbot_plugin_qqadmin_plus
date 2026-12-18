"""共享小工具：JSON 原子读写、群成员/昵称、分片发送、At/引用解析、名单与 CQ 码解析。

- safe_int / load_json / save_json_atomic：跨模块统一的转换与文件 IO。
- get_group_* / get_stranger_info / get_nickname：群资料与成员查询带超时，查不到或占位对象返回空值，昵称自动降级陌生人资料。
- send_lines：按行分片发送，一行内容不会按字数截断。
- get_ats 排除 Bot 自身；parse_bool 认“开/关/on/off/1/0”等，非法回 default。
- extract_list / extract_dicts：从 aiocqhttp 已解包的 OneBot data 中取值。
- TTLCache / BackgroundTasks：带 TTL 的缓存与后台任务集合的共用实现。
- parse_cq_to_chain 只认 at/image，未知类型/非法参数保留原文不丢弃；
  本地图片必须落在 allowed_roots 内，否则拦截为占位符（防任意文件读取）。
"""

import asyncio
import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from aiocqhttp import MessageSegment
from aiohttp import ClientSession
from astrbot.api import logger
from astrbot.api.message_components import At, Image, Plain, Reply
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)


def safe_int(value: Any, default: int | None = 0) -> int | None:
    """尽力转 int，None/空串/非法值回 default。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def load_json(path: Path, default: Any = None) -> Any:
    """读取 JSON；文件不存在或损坏时返回 default。"""
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning(f"读取 JSON 失败({path}): {e}")
    return default


def save_json_atomic(path: Path, data: Any, indent: int | None = 2) -> None:
    """先写临时文件再替换，避免写入中断留下半个 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=indent), encoding="utf-8")
    temp.replace(path)


async def save_json_async(path: Path, snapshot: Any) -> None:
    """取消协程不会停止写盘线程，等它写完再让调用方释放文件锁。"""
    write = asyncio.create_task(asyncio.to_thread(save_json_atomic, path, snapshot))
    try:
        await asyncio.shield(write)
    except asyncio.CancelledError:
        await write
        raise


def account_storage_dir(data_dir: Path, account: str) -> Path:
    """账号级配置目录：data/<bot QQ>/；空/非法账号回退 data 根目录。"""
    name = str(account or "").strip()
    safe = "".join(ch for ch in name if ch.isalnum() or ch in "-_")
    return Path(data_dir) / safe if safe else Path(data_dir)


async def get_group_member(
    client: Any,
    group_id: str | int | None,
    user_id: str | int | None,
    timeout_secs: float = 10.0,
) -> dict:
    """取群成员资料；超时、接口失败或不在群内时返回空 dict。

    部分框架对非群成员不报错，返回 nickname/card/title 为空、时间与等级为 0 的占位对象；
    这类结果按“未查到成员”处理，避免误判用户已在群里。
    各调用点用途：
    - `utils.get_nickname`：取群名片/昵称（失败降级 `get_stranger_info`）。
    - `permission.manager`、`group_cache._fetch_bot_role`：取成员 `role`。
    - `lottery`：取成员 `level`、`title` 做参与门槛。
    - `core.join.review`：只判断是否在群（多群探测、待审对账）。
    统一走实现默认缓存（部分框架强制刷新会全量拉群成员）、超时与占位对象判断都在此处完成。
    """
    gid = str(group_id or "")
    uid = str(user_id or "")
    if client is None or not gid.isdigit() or not uid.isdigit():
        return {}
    try:
        info = await asyncio.wait_for(
            client.get_group_member_info(group_id=int(gid), user_id=int(uid)),
            timeout_secs,
        )
    except Exception as e:
        logger.debug(f"获取群成员资料失败({gid}/{uid}): {e}")
        return {}
    if not isinstance(info, dict):
        return {}
    has_name = any(str(info.get(key) or "").strip() for key in ("nickname", "card", "title"))
    has_time = any((safe_int(info.get(key), 0) or 0) > 0 for key in ("join_time", "last_sent_time"))
    has_level = (safe_int(info.get("level"), 0) or 0) > 0
    return info if has_name or has_time or has_level else {}


async def get_group_list(
    client: Any,
    timeout_secs: float = 10.0,
    no_cache: bool = False,
) -> list[dict]:
    """取 Bot 已加入的群列表；超时/失败/返回非列表抛异常，由调用方处理。"""
    if client is None:
        return []
    kwargs = {"no_cache": True} if no_cache else {}
    result = await asyncio.wait_for(client.get_group_list(**kwargs), timeout_secs)
    if not isinstance(result, list):
        raise ValueError(f"get_group_list 返回异常: {type(result).__name__}")
    return extract_list(result)


async def get_group_member_list(
    client: Any,
    group_id: str | int | None,
    timeout_secs: float = 10.0,
    no_cache: bool = False,
) -> list[dict]:
    """取群成员列表；超时/失败抛异常，由调用方处理。"""
    gid = str(group_id or "")
    if client is None or not gid.isdigit():
        return []
    kwargs = {"no_cache": True} if no_cache else {}
    result = await asyncio.wait_for(client.get_group_member_list(group_id=int(gid), **kwargs), timeout_secs)
    return extract_list(result)


async def get_group_info(
    client: Any,
    group_id: str | int | None,
    timeout_secs: float = 10.0,
    no_cache: bool = False,
) -> dict:
    """取群信息；超时、失败或只返回全空占位对象时返回空 dict。"""
    gid = str(group_id or "")
    if client is None or not gid.isdigit():
        return {}
    kwargs = {"no_cache": True} if no_cache else {}
    try:
        info = await asyncio.wait_for(
            client.get_group_info(group_id=int(gid), **kwargs),
            timeout_secs,
        )
    except Exception as e:
        logger.debug(f"获取群信息失败({gid}): {e}")
        return {}
    if not isinstance(info, dict):
        return {}
    has_name = bool(str(info.get("group_name") or "").strip())
    has_count = any((safe_int(info.get(key), 0) or 0) > 0 for key in ("member_count", "max_member_count"))
    return info if has_name or has_count else {}


async def get_stranger_info(
    client: Any,
    user_id: str | int | None,
    timeout_secs: float = 10.0,
) -> dict:
    """取陌生人资料；不存在的用户、超时、接口失败或只返回空占位对象时返回空 dict。

    部分框架查不到资料时不报错，而是返回 nickname 与等级全空的默认对象。
    """
    uid = str(user_id or "")
    if client is None or not uid.isdigit():
        return {}
    try:
        info = await asyncio.wait_for(client.get_stranger_info(user_id=int(uid)), timeout_secs)
    except Exception as e:
        logger.debug(f"获取陌生人资料失败({uid}): {e}")
        return {}
    if not isinstance(info, dict):
        return {}
    has_name = str(info.get("nickname") or info.get("nick") or "").strip()
    has_level = any((safe_int(info.get(key), 0) or 0) > 0 for key in ("qqLevel", "qq_level", "level"))
    # 不存在用户/查不到资料时 nickname 与等级全空；真实资料哪怕昵称空白，只要已有正等级也保留
    if not has_name and not has_level:
        return {}
    return info


async def get_nickname(
    event: AiocqhttpMessageEvent,
    user_id: int | str,
    info: dict | None = None,
    timeout_secs: float = 10.0,
) -> str:
    """获取指定群友的群昵称或 Q 名，群接口失败/空结果自动降级到陌生人资料。

    info 可由调用方预先取好（例如抽奖门槛已经查过群资料），避免重复请求。
    """
    uid = int(user_id)
    client = event.bot
    if info is None:
        info = await get_group_member(client, event.get_group_id(), uid, timeout_secs=timeout_secs)

    # 群资料没拿到就降级到陌生人资料
    if not info:
        info = await get_stranger_info(client, uid, timeout_secs=timeout_secs)

    # 依次取群名片、QQ 昵称、通用 nick，兜底数字 UID
    return info.get("card") or info.get("nickname") or info.get("nick") or str(uid)


def chunk_lines(title: str, lines: list[str], chunk_size: int = 50) -> list[str]:
    """按行数分片：一行内容始终完整保留，绝不按字数截断。"""
    total = len(lines)
    texts: list[str] = []
    for start in range(0, total, chunk_size):
        chunk = lines[start : start + chunk_size]
        head = title if start == 0 else f"（续 {start + 1}-{start + len(chunk)}/{total}）"
        texts.append(f"{head}\n" + "\n".join(chunk))
    return texts


async def send_lines(
    event: AiocqhttpMessageEvent,
    title: str,
    lines: list[str],
    chunk_size: int = 50,
):
    """主动发送场景直接发群；命令回执请用 chunk_lines 返回给入口 yield。"""
    for text in chunk_lines(title, lines, chunk_size):
        await event.send(event.plain_result(text))


async def send_group_text(
    client: Any,
    group_id: str | int,
    text: str,
    timeout_secs: float = 10.0,
) -> str | None:
    """发送群纯文本（段格式，不解析 CQ 码），返回消息 ID；失败抛异常。"""
    result = await asyncio.wait_for(
        client.send_group_msg(group_id=int(group_id), message=MessageSegment.text(str(text))),
        timeout_secs,
    )
    return extract_message_id(result)


async def send_private_text(
    client: Any,
    user_id: str | int,
    text: str,
    timeout_secs: float = 10.0,
) -> str | None:
    """发送私聊纯文本（段格式，不解析 CQ 码），返回消息 ID；失败抛异常。"""
    result = await asyncio.wait_for(
        client.send_private_msg(user_id=int(user_id), message=MessageSegment.text(str(text))),
        timeout_secs,
    )
    return extract_message_id(result)


def resolve_allow_ids(config: dict, global_list, account: str) -> list:
    """取本群进群白名单（全局开关开启时返回该账号的全局白名单）"""
    if config.get("use_global_allow"):
        return global_list.get("allow", account)
    return config.get("allow_ids", [])


def resolve_block_ids(config: dict, global_list, account: str) -> list:
    """取本群进群黑名单（全局开关开启时返回该账号的全局黑名单）"""
    if config.get("use_global_block"):
        return global_list.get("block", account)
    return config.get("block_ids", [])


def get_ats(event: AiocqhttpMessageEvent) -> list[str]:
    """获取被 at 者们的 id 列表（排除 Bot 自身与 @全体成员）"""
    return [
        str(seg.qq)
        for seg in event.get_messages()
        if isinstance(seg, At) and str(seg.qq) not in {str(event.get_self_id()), "all"}
    ]


def is_group_admin(event: AiocqhttpMessageEvent) -> bool:
    """群主/管理员判定：优先用 AstrBot 的事件接口，原始 sender.role 兜底。

    部分 AstrBot 版本不会把 OneBot sender.role 写回 event.role，导致
    `event.is_admin()` 在 aiocqhttp 下恒为 False；这里直接读原始事件里的
    sender.role，避免把管理员的发言当成刷屏/违禁词误处理。
    """
    if event.is_admin():
        return True
    raw = getattr(event.message_obj, "raw_message", None)
    sender = raw.get("sender") if isinstance(raw, dict) else None
    role = str((sender or {}).get("role", "")).lower()
    return role in {"owner", "admin"}


def get_moderation_config(event: AiocqhttpMessageEvent, admins_id: list[str], db) -> dict:
    """禁词和刷屏共用本次事件的只读快照，管理员返回空配置以豁免。"""
    key = "qqadmin_plus.moderation"
    cached = event.get_extra(key)
    if cached is not None and cached[0] is db.snapshot_token:
        return cached[1]
    if event.get_sender_id() in admins_id or is_group_admin(event):
        config = {}
    else:
        config = db.get_group_snapshot(event.get_group_id(), account=event.get_self_id())
    event.set_extra(key, (db.snapshot_token, config))
    return config


def get_reply_message_id(event: AiocqhttpMessageEvent) -> str | None:
    """获取被引用消息的消息ID，用于精确匹配进群申请通知等引用消息。"""
    for seg in event.get_messages():
        if isinstance(seg, Reply) and seg.id:
            return str(seg.id)
    return None


def get_replyer_id(event: AiocqhttpMessageEvent) -> str | None:
    """获取被引用消息发送者的id（排除机器人自己）"""
    for seg in event.get_messages():
        if isinstance(seg, Reply) and seg.sender_id and str(seg.sender_id) != str(event.get_self_id()):
            return str(seg.sender_id)
    return None


def get_target_ids(event: AiocqhttpMessageEvent) -> list[str]:
    """操作目标：优先取 @ 的群友，没有则取被引用消息的发送者。"""
    tids = get_ats(event)
    if tids:
        return tids
    replyer_id = get_replyer_id(event)
    return [replyer_id] if replyer_id else []


_QQ_TOKEN_RE = re.compile(r"\d{5,12}")


def _at_token_end(rest: str, end: int) -> bool:
    """@ 后紧跟字母或数字，说明是更长名字的一部分，不算命中。"""
    nxt = rest[end : end + 1]
    return not nxt or not nxt.isalnum()


async def _resolve_plain_at_ids(event: AiocqhttpMessageEvent) -> list[str]:
    """把纯文本 @昵称 / @QQ 解析成群友 QQ；未命中、同名或歧义时返回空。"""
    text = (event.get_message_str() or "").replace("＠", "@")
    gid = event.get_group_id()
    if "@" not in text or not str(gid).isdigit():
        return []
    try:
        members = await get_group_member_list(event.bot, gid)
    except Exception as e:
        logger.debug(f"纯文本 @ 解析获取群成员失败({gid}): {e}")
        return []

    bot_id = str(event.get_self_id())
    member_ids: set[str] = set()
    name_uids: dict[str, set[str]] = {}
    for member in members:
        uid = str(member.get("user_id") or "")
        if not uid.isdigit() or uid == bot_id:
            continue
        member_ids.add(uid)
        for field in ("card", "nickname"):
            name = str(member.get(field) or "").strip()
            if name:
                name_uids.setdefault(name, set()).add(uid)

    # 同名多人无法判断，直接剔除；长名优先，避免“张三”抢在“张三丰”前面
    names = {name: next(iter(uids)) for name, uids in name_uids.items() if len(uids) == 1}
    ordered = sorted(names, key=len, reverse=True)
    pattern = re.compile("|".join(map(re.escape, ordered))) if ordered else None

    found: list[str] = []
    for hit in re.finditer("@", text):
        rest = text[hit.end() :]
        match = (pattern.match(rest) if pattern else None) or _QQ_TOKEN_RE.match(rest)
        if not match or not _at_token_end(rest, match.end()):
            continue
        token = match.group(0)
        uid = names.get(token) or (token if token in member_ids else "")
        if uid and uid not in found:
            found.append(uid)
    return found


async def resolve_target_ids(event: AiocqhttpMessageEvent, *, include_reply: bool = True) -> list[str]:
    """解析操作目标：真实 @ → 引用发送者 → 纯文本 @昵称/@QQ，结果按事件缓存。

    权限校验与业务处理共用一次群成员查询。
    """
    cache_key = "qqadmin_plus.targets_reply" if include_reply else "qqadmin_plus.targets_at"
    cached = event.get_extra(cache_key)
    if cached is not None:
        return list(cached)

    tids = get_target_ids(event) if include_reply else get_ats(event)
    if not tids:
        tids = await _resolve_plain_at_ids(event)
    event.set_extra(cache_key, tids)
    return list(tids)


def extract_list(result: Any) -> list[dict]:
    """从 aiocqhttp 返回的 OneBot data 列表中取 dict 条目。"""
    return [item for item in result if isinstance(item, dict)] if isinstance(result, list) else []


def extract_dicts(result: dict | None, key: str) -> list[dict]:
    """从 aiocqhttp 返回的 OneBot data 字典字段中取 dict 列表。"""
    return extract_list(result.get(key)) if result else []


def extract_messages(result: dict | list | None) -> list[dict]:
    """群历史消息的 data 可以是消息列表或包含 messages 的字典。"""
    return extract_list(result) if isinstance(result, list) else extract_dicts(result, "messages")


def extract_message_id(result: dict | None) -> str | None:
    """从 aiocqhttp send 类接口返回的 OneBot data 字典中提取消息 ID。"""
    message_id = result.get("message_id") if result else None
    return str(message_id) if message_id else None


def format_time(timestamp, fmt: str = "%Y-%m-%d", tz=None):
    """格式化时间戳；默认本地日期。"""
    return datetime.fromtimestamp(timestamp, tz).strftime(fmt)


async def download_file(
    url: str, save_path: Path, max_size: int = 10 * 1024 * 1024, timeout_secs: int = 10
) -> Path | None:
    """下载文件并保存到本地。优先使用原协议，失败后回退到另一种协议（http/https 互转）。带超时与大小限制。"""
    candidates = [url]
    if url.startswith("https://"):
        candidates.append("http://" + url[len("https://") :])
    elif url.startswith("http://"):
        candidates.append("https://" + url[len("http://") :])

    async with ClientSession() as client:
        for candidate in candidates:
            try:
                async with client.get(candidate, timeout=timeout_secs) as response:
                    response.raise_for_status()
                    # 预检 Content-Length
                    clen = response.headers.get("Content-Length")
                    if clen and clen.isdigit() and int(clen) > max_size:
                        logger.warning(f"文件过大拒绝下载({candidate} {clen} > {max_size})")
                        continue
                    # 分块读取并累计大小，避免 Content-Length 缺失时把超大响应读进内存
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        total += len(chunk)
                        if total > max_size:
                            logger.warning(f"文件过大拒绝保存({candidate} > {max_size})")
                            chunks.clear()
                            break
                        chunks.append(chunk)
                    else:
                        file = b"".join(chunks)
                        await asyncio.to_thread(save_path.parent.mkdir, parents=True, exist_ok=True)
                        await asyncio.to_thread(save_path.write_bytes, file)
                        logger.info(f"文件已保存: {save_path}")
                        return save_path
            except Exception as e:
                logger.error(f"文件下载失败({candidate}): {e}")

    return None


def parse_clock(value: str) -> tuple[int, int] | None:
    """解析 HH:MM 时刻（兼容中文冒号），非法返回 None。"""
    parts = value.strip().replace("：", ":").split(":")
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        return None
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def parse_bool(mode: str | bool | None, default: bool | None = False):
    """解析布尔值；输入为 None 时返回 None，无法识别时返回 default（可传 None 表示保留原值）"""
    if mode is None:
        return None
    if isinstance(mode, bool):
        return mode
    mode = str(mode).strip().lower()
    match mode:
        case "开" | "开启" | "启用" | "on" | "true" | "1" | "是" | "真" | "yes":
            return True
        case "关" | "关闭" | "禁用" | "off" | "false" | "0" | "否" | "假" | "no":
            return False
        case _:
            return default


# 匹配 [CQ:type] 或 [CQ:type,param=val,...]; param 部分可选,兼容无参 CQ
_CQ_PATTERN = re.compile(r"\[CQ:(\w+)(?:,([^\]]*))?\]")

# 允许的本地图片根目录由调用方传入时校验;默认仅允许 data/plugin 目录


def parse_cq_to_chain(text: str, allowed_roots: list[Path] | None = None) -> list:
    """将含 CQ 码的文本解析为 AstrBot 消息组件列表.

    支持:
      - [CQ:at,qq=123] -> At
      - [CQ:image,file=.../url=...] -> Image (http(s) 走 fromURL, 本地走 fromFileSystem)
    未识别的 CQ 类型、参数缺失/非法时保留为 Plain 原文,避免静默丢弃.
    本地图片不存在时记录日志并插入通用占位 Plain,不暴露文件系统路径.
    """
    if not text:
        return []

    chain: list = []
    last_pos = 0

    for match in _CQ_PATTERN.finditer(text):
        # 前缀纯文本
        plain_text = text[last_pos : match.start()]
        if plain_text:
            chain.append(Plain(plain_text))

        raw = match.group(0)
        cq_type = match.group(1)
        params_str = match.group(2) or ""

        params: dict[str, str] = {}
        if params_str:
            for item in params_str.split(","):
                if "=" in item:
                    k, v = item.split("=", 1)
                    # CQ 码中 &amp; 为 & 的转义
                    v = v.replace("&amp;", "&")
                    params[k.strip()] = v.strip()

        if cq_type == "at":
            qq = (params.get("qq") or "").strip()
            if qq and qq.isdigit():
                chain.append(At(qq=qq, name=""))
            else:
                # qq 缺失或非法:保留原文便于发现配置问题
                logger.warning(f"CQ at 缺少合法 qq 参数,保留原文: {raw}")
                chain.append(Plain(raw))
        elif cq_type == "image":
            # OneBot 的 file 常是本地文件名，url 才是可访问地址；优先用 url
            file_path = params.get("url") or params.get("file") or ""
            file_path = file_path.strip()
            if not file_path:
                logger.warning(f"CQ image 缺少 file/url 参数,保留原文: {raw}")
                chain.append(Plain(raw))
            elif file_path.startswith("http://") or file_path.startswith("https://"):
                try:
                    chain.append(Image.fromURL(file_path))
                except Exception as e:
                    logger.warning(f"CQ image URL 解析失败: {e}, 原文: {raw}")
                    chain.append(Plain(raw))
            else:
                # 本地路径: 必须限制在 allowed_roots 内，未传入则默认拒绝，防止任意文件读取
                p = Path(file_path)
                try:
                    resolved = p.resolve()
                    if not allowed_roots:
                        logger.warning(f"CQ image 未配置可访问目录已拦截: {raw}")
                        chain.append(Plain("[图片加载失败]"))
                        last_pos = match.end()
                        continue

                    if not any(resolved.is_relative_to(root.resolve()) for root in allowed_roots):
                        logger.warning(f"CQ image 越权访问已拦截: {raw}")
                        chain.append(Plain("[图片加载失败]"))
                        last_pos = match.end()
                        continue
                    if p.exists() and p.is_file():
                        chain.append(Image.fromFileSystem(str(resolved)))
                    else:
                        logger.warning(f"CQ image 本地文件不存在,已省略: {raw}")
                        chain.append(Plain("[图片加载失败]"))
                except Exception as e:
                    logger.warning(f"CQ image 本地文件处理失败: {e}")
                    chain.append(Plain("[图片加载失败]"))
        else:
            # 未知类型:保留原文,避免丢弃未来扩展的 CQ
            chain.append(Plain(raw))

        last_pos = match.end()

    # 尾段纯文本
    rest = text[last_pos:]
    if rest:
        chain.append(Plain(rest))

    return chain


class TTLCache:
    """带过期时间与容量上限的缓存：过期条目按访问惰性删除，写满后淘汰最旧的一条。"""

    def __init__(self, ttl: float, capacity: int):
        self._ttl = ttl
        self._capacity = capacity
        self._items: dict[Any, tuple[Any, float]] = {}

    def get(self, key: Any, default: Any = None) -> Any:
        item = self._items.get(key)
        if item is None:
            return default
        value, ts = item
        if time.time() - ts >= self._ttl:
            self._items.pop(key, None)
            return default
        return value

    def set(self, key: Any, value: Any) -> None:
        self._items[key] = (value, time.time())
        if len(self._items) > self._capacity:
            oldest = min(self._items.items(), key=lambda item: item[1][1])[0]
            self._items.pop(oldest, None)

    def clear(self) -> None:
        self._items.clear()


class BackgroundTasks:
    """后台任务集合：保留任务引用防回收，异常统一记日志。"""

    def __init__(self, label: str):
        self._label = label
        self._tasks: set[asyncio.Task] = set()

    def spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._on_done)

    def _on_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        if exc := task.exception():
            logger.error(f"{self._label}异常: {exc}", exc_info=exc)

    def cancel(self) -> list[asyncio.Task]:
        """取消未完成任务并清空集合；返回被取消的任务，供调用方 gather。"""
        tasks = [task for task in self._tasks if not task.done()]
        for task in tasks:
            task.cancel()
        self._tasks.clear()
        return tasks
