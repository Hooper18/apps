"""每日对账：拿「微信支付」每天中午发的「昨日记账日报」和自动记上的比。

日报第一行是「昨日支出¥X，共N笔」，是微信自己算的那一天的支出：付款、转账、发红包都算。
自动记上的是那一天的付款和转出去的转账（退还记的是收入，不算支出）。
日报比记上的多，就把差额记成一笔「微信对账差额」（待确认），用户点开改成真正的类目或删掉；
对得上，或者记上的反而多，只记日志。

2026-12-09 定下要做（用户说「都加上吧」）。拿之前 40 天试算：26 天对得上；对不上的 10 天里，
8 天差的正好是当天转出去的转账（那时还没自动记转账）。
"""

from datetime import date, datetime, time, tzinfo


def cents(amount: str) -> int:
    """'72.69' → 7269。金额都是两位小数的字符串，不经过浮点。"""
    whole, _, frac = amount.partition(".")
    return int(whole) * 100 + int((frac + "00")[:2])


def money(value: int) -> str:
    """7269 → '72.69'（只用于非负数）。"""
    return f"{value // 100}.{value % 100:02d}"


def reconcile_day(report: dict, items: list[dict]) -> dict:
    """report：日报（date / total / count）；items：自动记上的付款、转账。返回这一天的对账结果。"""
    day = report["date"]
    spent = [p for p in items if p.get("date") == day and p.get("type") == "expense" and p.get("kind") != "recon"]
    recorded = sum(cents(p["amount"]) for p in spent)
    return {
        "date": day,
        "total": report["total"],
        "count": report["count"],
        "recorded": money(recorded),
        "recorded_count": len(spent),
        "diff_cents": cents(report["total"]) - recorded,
    }


def _reported(result: dict) -> str:
    """'¥72.69（3 笔）'；日报没写笔数时只有金额。"""
    count = f"（{result['count']} 笔）" if result["count"] is not None else ""
    return f"¥{result['total']}{count}"


def describe(result: dict, dry_run: bool = False) -> str:
    """对账结果写成一行日志。"""
    day, diff = result["date"], result["diff_cents"]
    both = f"日报 {_reported(result)}，自动记了 ¥{result['recorded']}（{result['recorded_count']} 笔）"
    if diff == 0:
        return f"对账 {day}：一致，{both}"
    if diff < 0:
        return f"对账 {day}：自动记的比日报多 ¥{money(-diff)}，{both}，没记差额"
    action = "（演练，不记）" if dry_run else "，记成一笔待确认"
    return f"对账 {day}：{both}，差额 ¥{money(diff)}{action}"


def recon_item(result: dict, tz: tzinfo | None = None) -> dict:
    """差额记成的那一笔：支出、待确认，日期是对账的那一天，时间放在那天最后一秒。"""
    day = result["date"]
    end = datetime.combine(date.fromisoformat(day), time(23, 59, 59))
    end = end.replace(tzinfo=tz) if tz else end.astimezone()
    return {
        "external_id": f"wxrecon-{day}",
        "type": "expense",
        "amount": money(result["diff_cents"]),
        "currency": "CNY",
        "merchant": "微信对账差额",
        "method": "",
        "note": f"微信日报：支出 {_reported(result)}，自动记了 ¥{result['recorded']}（{result['recorded_count']} 笔）",
        "price_amount": "",
        "price_currency": "",
        "date": day,
        "occurred_at": end.isoformat(timespec="seconds"),
        "kind": "recon",  # 只在本机用，不发给后端
    }


def day_start(day: str, tz: tzinfo | None = None) -> int:
    """'2026-12-09' 那天 0 点的时间戳。"""
    start = datetime.combine(date.fromisoformat(day), time(0, 0))
    start = start.replace(tzinfo=tz) if tz else start.astimezone()
    return int(start.timestamp())
