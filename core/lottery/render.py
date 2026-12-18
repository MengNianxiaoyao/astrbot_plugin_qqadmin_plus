"""抽奖文案渲染：活动公告、结果、往期与进行中查询（纯函数，便于单测）。"""

import time
import zoneinfo

from ...utils import format_time
from .models import Lottery, instant_chance, participant_total


def threshold_text(lottery: Lottery) -> str:
    level = f"群等级≥{lottery.min_level}" if lottery.min_level else ""
    titles = "头衔为" + "/".join(f"「{title}」" for title in lottery.titles) + "之一" if lottery.titles else ""
    if level and titles:
        # 用“且/或”明确两条门槛的关系，头衔多个时“之一”表示满足任意一个
        return f"{level}{' 且 ' if lottery.threshold_all else ' 或 '}{titles}"
    return level or titles or "无"


def when_text(timestamp: float | None, tz: zoneinfo.ZoneInfo, fmt: str = "%m-%d %H:%M") -> str:
    if not timestamp:
        return "未知时间"
    return format_time(timestamp, fmt, tz)


def time_left_text(lottery: Lottery, suffix: str = "开奖") -> str:
    left = int(max(0, (lottery.expire_at or 0) - time.time()))
    if left >= 3600:
        hours, remain = divmod(left, 3600)
        return f"约 {hours} 小时 {remain // 60} 分钟后{suffix}"
    if left >= 60:
        return f"约 {left // 60} 分钟后{suffix}"
    return f"约 {left} 秒后{suffix}"


def join_progress_text(lottery: Lottery) -> str:
    if lottery.mode == "count":
        return f"已参与（{participant_total(lottery)}/{lottery.target_count} 人）"
    return f"已参与（当前 {participant_total(lottery)} 人，{time_left_text(lottery)}）"


def summary_lines(lottery: Lottery, *, include_prize: bool = True) -> list[str]:
    """开始公告与进行中详情共用的基础字段；公告首行已带奖品时可省略奖品行。"""
    lines: list[str] = []
    if include_prize:
        lines.append(f"奖品：{lottery.prize}（{lottery.copies} 份）")
    lines.append(f"开奖方式：{lottery.label}")
    lines.append(f"参与门槛：{threshold_text(lottery)}")
    if len(lottery.groups) > 1:
        lines.append(f"参与群：{'、'.join(lottery.groups)}")
    lines.append(
        "奖品发放：" + ("开奖后私聊机器人发送「领奖」领取" if lottery.delivery == "private" else "中奖者联系发起人领取")
    )
    return lines


def active_text(lottery: Lottery) -> str:
    lines = ["【进行中的抽奖】", *summary_lines(lottery)]
    match lottery.mode:
        case "time" if lottery.expire_at:
            lines.extend([f"剩余时间：{time_left_text(lottery)}", f"参与人数：{participant_total(lottery)}"])
        case "count":
            lines.append(f"参与人数：{participant_total(lottery)}/{lottery.target_count}")
        case _:
            lines.extend(
                [
                    f"参与人数：{participant_total(lottery)}/{lottery.max_participants or 0}",
                    f"已中奖：{len(lottery.winners)}/{lottery.copies}",
                    f"中奖概率：{instant_chance(lottery):.2%}",
                ]
            )
            if lottery.expire_at:
                lines.append(f"剩余时间：{time_left_text(lottery, '截止')}")
    lines.append("发送「/参与抽奖」参加")
    return "\n".join(lines)


def result_lines(
    lottery: Lottery,
    tz: zoneinfo.ZoneInfo,
    title: str,
    reason: str = "",
    show_drawn_at: bool = True,
    empty_text: str = "无人中奖",
    remaining_hint: bool = False,
    mention_winners: bool = False,
) -> list[str]:
    """开奖公告/查询结果的统一渲染；mention_winners 时中奖行尾追加 CQ at 码。"""
    head = f"{title}（{reason}）" if reason else title
    lines = [head, f"奖品：{lottery.prize}"]
    if len(lottery.groups) > 1:
        lines.append(f"参与群：{'、'.join(lottery.groups)}")
    if show_drawn_at and lottery.drawn_at:
        lines.append(f"开奖时间：{when_text(lottery.drawn_at, tz, '%Y-%m-%d %H:%M')}")
    if lottery.mode == "instant" and lottery.max_participants:
        lines.append(f"参与人数：{participant_total(lottery)}/{lottery.max_participants}")
    else:
        lines.append(f"参与人数：{participant_total(lottery)}")
    if lottery.winners:
        lines.append("中奖名单：")
        for idx, (uid, name) in enumerate(lottery.winners, 1):
            group_id = lottery.user_groups.get(uid)
            suffix = f"｜群 {group_id}" if group_id else ""
            # 公告里直接用 CQ at 码代替昵称，渲染出来就是 @中奖者
            shown = f"[CQ:at,qq={uid}]" if mention_winners and uid.isdigit() else name
            lines.append(f"{idx}. {shown}（{uid}）{suffix}")
        if lottery.delivery == "private":
            if lottery.pending_items:
                lines.append("预存奖品请中奖者私聊机器人发送「领奖」领取")
            else:
                lines.append("预存奖品已领取")
        else:
            lines.append("请中奖者联系发起人领取奖品")
    else:
        lines.append(empty_text)
    if remaining_hint and lottery.mode == "instant" and len(lottery.winners) < lottery.copies:
        lines.append(f"剩余 {lottery.copies - len(lottery.winners)} 份奖品未发放")
    return lines


def history_text(history: list[Lottery], tz: zoneinfo.ZoneInfo) -> str:
    if not history:
        return "本群暂无往期抽奖记录"
    lines = [f"【往期抽奖】最近 {len(history)} 场（发送「/抽奖查询 往期 序号」查看详情）"]
    for idx, item in enumerate(history, 1):
        lines.append(
            f"{idx}. {item.prize}（{item.copies} 份）｜{when_text(item.drawn_at, tz)}｜中奖 {len(item.winners)} 人"
        )
    return "\n".join(lines)


def user_history_text(history: list[Lottery], user_id: str, tz: zoneinfo.ZoneInfo) -> str:
    wins = [
        (idx, item)
        for idx, item in enumerate(history, 1)
        if any(winner_id == user_id for winner_id, _name in item.winners)
    ]
    if not wins:
        return f"用户 {user_id} 暂无往期中奖记录"
    lines = [f"【往期抽奖】用户 {user_id} 共中奖 {len(wins)} 次"]
    for idx, item in wins:
        lines.append(f"{idx}. {item.prize}｜{when_text(item.drawn_at, tz)}")
    return "\n".join(lines)
