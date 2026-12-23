# -*- coding: utf-8 -*-
"""原神实时便笺查询服务：组织账号、准备设备指纹并汇总结果。"""

from __future__ import annotations

import time
from typing import Any, Callable, Mapping

from ..core import device as devicelib
from ..core.config import find_account
from ..core.http import ApiClient
from ..core.region import REGION_CN, REGION_OS, account_region
from ..tasks.daily_note import DailyNoteQuery, format_duration

QUERY_TIMEOUT_SECONDS = 20.0


def query_daily_notes(
    config: dict[str, Any],
    account_name: str | None = None,
    emit: Callable[[str], None] | None = None,
    challenges: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """查询账号绑定的国服原神角色的实时便笺。

    返回结构见 docs/daily-note.md。``challenges`` 是 Web 控制台缓存的、已完成
    人机验证后拿到的 x-rpc-challenge（按账号名）；CLI 不传。查询期间可能刷新 cookie 或申请 device_fp，
    会直接写回传入的 ``config``；调用方负责落盘（CLI 用 save_config，Web 端合并回配置）。
    只读操作：不会执行签到、兑换或任何游戏内写请求。
    """

    log = emit or (lambda message: None)
    accounts = [find_account(config, account_name)] if account_name else list(config.get("accounts") or [])
    if not accounts:
        # 未配置账号时是正常的空状态（Web 显示空页面，CLI 输出空列表），不是请求错误。
        return {"ok": True, "queried_at": int(time.time()), "accounts": []}
    if not isinstance(config.get("device"), dict):
        config["device"] = {}
    result: dict[str, Any] = {"ok": True, "queried_at": int(time.time()), "accounts": []}

    with ApiClient(timeout=QUERY_TIMEOUT_SECONDS) as client:
        if any(account_region(account) == REGION_CN for account in accounts):
            ok, reason = devicelib.ensure_device_fp(client, config["device"], emit=log)
            if not ok:
                log("device_fp 暂不可用，仍会尝试查询；若返回 5003，请在「设备信息」中重新申请")

        for account in accounts:
            name = str(account.get("name") or account.get("stuid") or "未命名账号")
            region = account_region(account)
            item: dict[str, Any] = {
                "name": name,
                "region": region,
                "region_label": "国服" if region == REGION_CN else "国际服",
                "roles": [],
                "errors": [],
            }
            if region == REGION_OS:
                item["errors"].append(
                    {
                        "stage": "account",
                        "message": "国际服账号暂不支持实时便笺查询",
                        "hint": "当前仅支持国服账号；国际服请在 HoYoLAB 查看实时便笺。",
                    }
                )
                result["accounts"].append(item)
                continue
            if not str(account.get("cookie") or "").strip():
                item["errors"].append(
                    {
                        "stage": "account",
                        "message": "账号未登录或缺少 cookie",
                        "hint": "请先在账号列表中完成扫码登录。",
                    }
                )
                result["accounts"].append(item)
                continue

            log(f"开始查询账号 {name} 的原神实时便笺")
            challenge = ""
            if challenges:
                challenge = str(challenges.get(name) or "").strip()
            query = DailyNoteQuery(
                client,
                config,
                account,
                emit=lambda message, prefix=name: log(f"{prefix}：{message}"),
                challenge=challenge,
            )
            try:
                outcome = query.run()
                item["roles"] = outcome.get("roles") or []
                item["errors"].extend(outcome.get("errors") or [])
            except Exception as exc:  # noqa: BLE001 - 单个账号异常不影响其他账号
                item["errors"].append(
                    {
                        "stage": "daily_note",
                        "message": f"实时便笺查询异常：{exc}",
                        "hint": "请稍后重试。",
                    }
                )
                log(f"账号 {name} 实时便笺查询异常：{exc}")
            if query.cookie_refreshed:
                log(f"账号 {name} 的登录凭证已自动刷新")
            result["accounts"].append(item)

    result["queried_at"] = int(time.time())
    success = sum(len(item.get("roles") or []) for item in result["accounts"])
    errors = sum(len(item.get("errors") or []) for item in result["accounts"])
    log(f"实时便笺查询完成：成功 {success} 个角色，失败 {errors} 项")
    return result


def _format_local_time(timestamp: int | float | None) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(timestamp or 0)))
    except (TypeError, ValueError, OSError):
        return "未知时间"


def _format_metric(label: str, metric: Any, *, unit: str = "") -> list[str]:
    if not isinstance(metric, Mapping):
        return [f"    {label}    暂未开启或暂无数据"]
    current = metric.get("current", 0)
    maximum = metric.get("max", 0)
    recovery = metric.get("recovery_seconds")
    if maximum and current >= maximum:
        status = "已回满"
    elif recovery is None:
        status = "回满时间未知"
    elif int(recovery) <= 0:
        status = "已回满"
    else:
        status = f"约 {format_duration(recovery)}后回满"
    suffix = f"（{unit}）" if unit else ""
    return [f"    {label}    {current} / {maximum}{suffix}    {status}"]


def _format_extra(extra: Any) -> str:
    if not isinstance(extra, Mapping):
        return ""
    parts: list[str] = []
    commission = extra.get("commission")
    if isinstance(commission, Mapping):
        total = int(commission.get("total") or 0)
        finished = int(commission.get("finished") or 0)
        if total or finished:
            text = f"今日委托 {finished}/{total}"
            if commission.get("extra_reward"):
                text += "（额外奖励已领取）"
            parts.append(text)
    expedition = extra.get("expedition")
    if isinstance(expedition, Mapping):
        current = int(expedition.get("current") or 0)
        maximum = int(expedition.get("max") or 0)
        if current or maximum:
            parts.append(f"探索派遣 {current}/{maximum}")
    discount = extra.get("weekly_boss_discount")
    if isinstance(discount, Mapping):
        remaining = int(discount.get("remaining") or 0)
        limit = int(discount.get("limit") or 0)
        if remaining or limit:
            parts.append(f"周本折扣 {remaining}/{limit}")
    return "    " + " · ".join(parts) if parts else ""


def format_daily_notes_text(result: Mapping[str, Any]) -> str:
    """把查询结果格式化为命令行可读文本。"""

    lines = [f"原神实时便笺 · {_format_local_time(result.get('queried_at'))}"]
    accounts = result.get("accounts") or []
    for account in accounts:
        if not isinstance(account, Mapping):
            continue
        lines.append("")
        region_label = str(account.get("region_label") or "")
        suffix = f"（{region_label}）" if region_label else ""
        lines.append(f"账号 {account.get('name') or '未命名账号'}{suffix}")
        roles = account.get("roles") or []
        for role in roles:
            if not isinstance(role, Mapping):
                continue
            uid = str(role.get("uid") or "")
            nickname = str(role.get("nickname") or "未命名角色")
            server_name = str(role.get("server_name") or role.get("server") or "")
            detail = f"UID {uid}" if uid else "UID 未知"
            if server_name:
                detail += f" · {server_name}"
            lines.append(f"  原神 {nickname}（{detail}）")
            lines.extend(_format_metric("原粹树脂", role.get("resin")))
            lines.extend(_format_metric("洞天财瓮", role.get("home_coin"), unit="洞天宝钱"))
            extra_line = _format_extra(role.get("extra"))
            if extra_line:
                lines.append(extra_line)

        for error in account.get("errors") or []:
            if not isinstance(error, Mapping):
                continue
            target = ""
            if error.get("uid") or error.get("nickname"):
                target = f"{error.get('nickname') or '角色'}（UID {error.get('uid') or '未知'}）："
            lines.append(f"  ! {target}{error.get('message') or '查询失败'}")
            if error.get("hint"):
                lines.append(f"    提示：{error['hint']}")
        if not roles and not account.get("errors"):
            lines.append("  没有可显示的原神实时便笺数据")

    lines.append("")
    lines.append(
        "提示：只读查询，不会修改游戏数据。若遇到人机验证（1034），"
        "可在 Web 便笺页点击「去验证」完成人工安全验证；命令行模式请先在米游社 App 打开一次「实时便笺」后重试。"
    )
    return "\n".join(lines)
