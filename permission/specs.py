"""命令权限元数据：全仓唯一出处（single source of truth）。

一条命令一行，只写与 perm_required 默认不同的项：
- 键是 QQAdminPlugin 里的命令方法名，值就是 perm_required 的关键字参数；
- perm_key 不写就取方法名（_conf_schema.json 的权限键）；
- LLM 工具名固定为 llm_<方法名>，与本行共用权限；
- main.py 只用两个无参装饰器：@perm_required_for（群聊命令）/ @llm_guarded_for（LLM）。
"""

from collections.abc import AsyncGenerator, Awaitable, Callable
from functools import wraps
from typing import Any

from .levels import PermLevel
from .manager import perm_required, permission_manager_for

_Gen = AsyncGenerator[Any, Any]

# Keyed by command method name in QQAdminPlugin.
COMMAND_SPECS: dict[str, dict[str, Any]] = {
    # ---------- 基础群管 ----------
    "set_group_ban": {"perm_key": "group_ban", "check_quote": True},
    "cancel_group_ban": {"perm_key": "group_ban", "check_quote": True},
    "set_group_whole_ban": {"perm_key": "whole_ban", "check_at": False},
    "set_group_card": {"check_quote": True},
    "set_group_special_title": {"bot_perm": PermLevel.OWNER, "check_quote": True},
    "set_group_special_title_me": {"bot_perm": PermLevel.OWNER, "public": True},
    "set_group_kick": {"check_quote": True},
    "set_group_block": {"check_quote": True},
    "set_group_admin": {"perm_key": "admin", "bot_perm": PermLevel.OWNER, "check_at": False},
    "cancel_group_admin": {"perm_key": "admin", "bot_perm": PermLevel.OWNER, "check_at": False},
    "set_essence_msg": {"perm_key": "essence", "check_at": False},
    "delete_essence_msg": {"perm_key": "essence", "check_at": False},
    "get_essence_msg_list": {"bot_perm": PermLevel.MEMBER, "public": True},
    "set_group_portrait": {"check_at": False},
    "set_group_name": {"check_at": False},
    "delete_msg": {},
    "send_group_notice": {"check_at": False},
    "get_group_notice": {"bot_perm": PermLevel.MEMBER, "public": True},
    # ---------- 投票 / 宵禁 ----------
    "start_vote_mute": {"perm_key": "vote", "check_quote": True},
    "agree_vote_mute": {"perm_key": "vote"},
    "disagree_vote_mute": {"perm_key": "vote"},
    "cancel_vote_mute": {"perm_key": "vote"},
    "start_vote_kick": {"perm_key": "vote", "check_quote": True},
    "agree_vote_kick": {"perm_key": "vote"},
    "disagree_vote_kick": {"perm_key": "vote"},
    "start_curfew": {"perm_key": "curfew", "check_at": False},
    "stop_curfew": {"perm_key": "curfew", "check_at": False},
    # ---------- 抽奖 ----------
    # 发起仅超管私聊：main 的 private_only 先于权限判定拦截群聊，不走可配置的 perm_key
    "start_lottery": {
        "perm_key": "lottery_start",
        "bot_perm": PermLevel.MEMBER,
        "check_at": False,
        "allow_private": True,
    },
    "join_lottery": {"perm_key": "lottery_join", "bot_perm": PermLevel.MEMBER, "public": True},
    "query_lottery": {"perm_key": "lottery_query", "bot_perm": PermLevel.MEMBER, "public": True},
    "draw_lottery": {"perm_key": "lottery_draw", "bot_perm": PermLevel.MEMBER, "check_at": False},
    "cancel_lottery": {"perm_key": "lottery_cancel", "bot_perm": PermLevel.MEMBER, "check_at": False},
    # ---------- 进群审批 / 群友管理 / 群文件 ----------
    "agree_add_group": {"perm_key": "approve", "allow_private": True, "check_at": False},
    "refuse_add_group": {"perm_key": "approve", "allow_private": True, "check_at": False},
    "get_group_member_list": {"bot_perm": PermLevel.MEMBER, "public": True},
    "clear_group_member": {"check_at": False},
    "upload_group_file": {"bot_perm": PermLevel.MEMBER, "public": True},
    "delete_group_file": {"check_at": False},
    "view_group_file": {"bot_perm": PermLevel.MEMBER, "public": True},
}


def perm_required_for(func: Callable[..., Any]) -> Callable[..., _Gen]:
    """按同名 COMMAND_SPECS 条目装饰群聊命令。"""
    return perm_required(**{"perm_key": func.__name__, **COMMAND_SPECS[func.__name__]})(func)


def llm_guarded_for(func: Callable[..., Awaitable[Any]]) -> Callable[..., _Gen]:
    """Collapse the `llm_perm_block` preamble and emit-if-result into one gate.

    LLM 工具名固定为 llm_<命令方法名>，权限与同名命令共用一行 COMMAND_SPECS。
    必须写在 `@filter.llm_tool()` 内侧：`llm_tool` 在注册时就把当时的函数对象
    存进工具表，之后再套在外层的装饰器不会生效（权限门禁会被绕过）::

        @filter.llm_tool()
        @llm_guarded_for
        async def llm_set_group_ban(...):
            ...
            return await self.app.normal.set_group_ban(...)
    """
    method_name = func.__name__.removeprefix("llm_")
    spec = COMMAND_SPECS[method_name]

    @wraps(func)
    async def wrapper(plugin_instance: Any, event: Any, *args: Any, **kwargs: Any) -> _Gen:
        service = permission_manager_for(plugin_instance)
        if service is None:
            yield "内部错误：权限系统未正确加载"
            return
        # LLM 工具直接给目标 QQ，没有 @/引用可解析；拿出来一起做等级校验，
        # 否则管理员可借 LLM 对群主/其他管理员执行踢人、禁言等操作。
        target_id = kwargs.get("user_id") or kwargs.get("target_id")
        error = await service.llm_perm_block(
            event,
            perm_key=spec.get("perm_key", method_name),
            bot_perm=spec.get("bot_perm", PermLevel.ADMIN),
            target_ids=[str(target_id)] if target_id else None,
            public=spec.get("public", False),
        )
        if error:
            yield error
            return
        if result := await func(plugin_instance, event, *args, **kwargs):
            yield result

    return wrapper
