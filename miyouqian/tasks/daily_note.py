# -*- coding: utf-8 -*-
"""原神实时便笺：只读查询原粹树脂与洞天财瓮（洞天宝钱）。

数据来自米游社「战绩」页的实时便笺接口，与游戏内实时便笺同源。请求链路：

1. 用 ``getUserGameRolesByCookie`` 找到账号绑定的国服原神角色；
2. 对每个角色请求 ``dailyNote``，携带 V2 cookie、DS2 签名和设备指纹；
3. 把 ``current_resin`` / ``max_resin`` 与
   ``current_home_coin`` / ``max_home_coin`` 归一化为页面和 CLI 使用的快照。

本模块只做读取，不执行任何游戏内写操作。接口在缺少设备指纹时可能返回 5003，
在账号被风控时返回 1034；这两种情况都不应被误报成登录失效。
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable, Mapping
from urllib.parse import quote

from .. import constants as c
from ..auth.login import refresh_cookie_token
from ..core import crypto, device as devicelib
from ..core.http import ApiClient, ApiError
from ..core.verification import Verifier

# 登录态失效可能返回的错误码。实测/社区资料对这几个码的归类略有差异，
# 统一尝试用 stoken 刷新一次 cookie，再重试一次；仍失败就提示重新登录。
AUTH_RETCODES = frozenset({-100, -111, -10001, 10001})
# 人机验证/风险控制族。1034 是 game_record 的账号级验证码，10035/10041 是同族风控码。
RISK_RETCODES = frozenset({1034, 10035, 10041})

HOME_CURRENT_KEYS = ("current_home_coin", "current_home_currency")
HOME_MAX_KEYS = ("max_home_coin", "max_home_currency")
HOME_RECOVERY_KEYS = ("home_coin_recovery_time", "home_currency_recovery_time")

EmitFn = Callable[[str], None]


class DailyNoteError(RuntimeError):
    """可展示给用户的实时便笺错误，带阶段、retcode 与处理提示。"""

    def __init__(
        self,
        message: str,
        *,
        stage: str = "daily_note",
        retcode: int | None = None,
        hint: str = "",
        trace_id: str = "",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.stage = stage
        self.retcode = retcode
        self.hint = hint
        self.trace_id = trace_id

    def as_dict(self, **context: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"stage": self.stage}
        if self.retcode is not None:
            payload["retcode"] = self.retcode
        payload["message"] = self.message
        payload["hint"] = self.hint
        if self.trace_id:
            payload["trace_id"] = self.trace_id
        for key, value in context.items():
            if value not in (None, ""):
                payload[key] = value
        return payload


def _as_int(value: Any, default: int | None = None) -> int | None:
    if isinstance(value, bool):
        return int(value)
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default


def _first(raw: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in raw and raw[key] is not None:
            return raw[key]
    return None


def _build_metric(
    raw: Mapping[str, Any],
    current_keys: tuple[str, ...],
    max_keys: tuple[str, ...],
    recovery_keys: tuple[str, ...],
    fetched_at: int,
) -> dict[str, Any] | None:
    current_value = _first(raw, current_keys)
    max_value = _first(raw, max_keys)
    if current_value is None and max_value is None:
        return None
    current = max(_as_int(current_value, 0) or 0, 0)
    maximum = max(_as_int(max_value, 0) or 0, 0)
    recovery = _as_int(_first(raw, recovery_keys), None)
    if recovery is not None:
        recovery = max(recovery, 0)
    return {
        "current": current,
        "max": maximum,
        "recovery_seconds": recovery,
        "full_at": fetched_at + recovery if recovery is not None else None,
    }


def _build_extra(raw: Mapping[str, Any]) -> dict[str, Any]:
    daily = raw.get("daily_task")
    daily = daily if isinstance(daily, Mapping) else {}
    finished = _as_int(daily.get("finished_num"), _as_int(raw.get("finished_task_num"), 0)) or 0
    total = _as_int(daily.get("total_num"), _as_int(raw.get("total_task_num"), 0)) or 0
    extra_reward = daily.get(
        "is_extra_task_reward_received",
        raw.get("is_extra_task_reward_received", False),
    )
    return {
        "commission": {
            "finished": max(finished, 0),
            "total": max(total, 0),
            "extra_reward": bool(extra_reward),
        },
        "expedition": {
            "current": max(_as_int(raw.get("current_expedition_num"), 0) or 0, 0),
            "max": max(_as_int(raw.get("max_expedition_num"), 0) or 0, 0),
        },
        "weekly_boss_discount": {
            "remaining": max(_as_int(raw.get("remain_resin_discount_num"), 0) or 0, 0),
            "limit": max(_as_int(raw.get("resin_discount_num_limit"), 0) or 0, 0),
        },
    }


def normalize_note(
    raw: Mapping[str, Any],
    role: Mapping[str, Any],
    fetched_at: int | None = None,
) -> dict[str, Any]:
    """把 dailyNote 的 data 与角色信息归一化为稳定结构。"""

    if not isinstance(raw, Mapping):
        raise ValueError("实时便笺响应格式异常")
    fetched = int(fetched_at if fetched_at is not None else time.time())
    role_data = role if isinstance(role, Mapping) else {}
    return {
        "uid": str(role_data.get("game_uid") or role_data.get("uid") or "").strip(),
        "nickname": str(role_data.get("nickname") or "").strip(),
        "server": str(role_data.get("region") or role_data.get("server") or "").strip(),
        "server_name": str(role_data.get("region_name") or role_data.get("server_name") or "").strip(),
        "fetched_at": fetched,
        "resin": _build_metric(
            raw,
            ("current_resin",),
            ("max_resin",),
            ("resin_recovery_time",),
            fetched,
        ),
        "home_coin": _build_metric(raw, HOME_CURRENT_KEYS, HOME_MAX_KEYS, HOME_RECOVERY_KEYS, fetched),
        "extra": _build_extra(raw),
    }


def build_note_query(params: Mapping[str, Any]) -> str:
    """按 key 排序并 URL 编码，生成与 DS2 的 q 完全一致的查询串。"""

    return "&".join(
        f"{quote(str(key), safe='')}={quote(str(value), safe='')}"
        for key, value in sorted(params.items())
    )


def build_note_headers(
    account: Mapping[str, Any],
    device: Mapping[str, Any],
    query: str,
) -> dict[str, str]:
    """构造 dailyNote 请求头。query 必须与真正发出去的查询串一致。"""

    headers = {
        "Cookie": str(account.get("cookie") or ""),
        "x-rpc-app_version": c.GAME_RECORD_APP_VERSION,
        "x-rpc-client_type": "5",
        "x-rpc-device_id": str(device.get("id") or ""),
        "x-rpc-platform": "4",
        "Content-Type": "application/json",
        "Referer": c.GAME_RECORD_REFERER,
        "User-Agent": c.GAME_RECORD_USER_AGENT,
        "DS": crypto.ds_x4(query=query),
    }
    # 没有可用指纹时不发空头；接口会用 5003 提示设备校验未通过。
    device_fp = devicelib.effective_fp(device)
    if device_fp:
        headers["x-rpc-device_fp"] = device_fp
    return headers


def build_verification_headers(
    account: Mapping[str, Any],
    device: Mapping[str, Any],
    *,
    query: str = "",
    body: str = "",
    trace_id: str = "",
) -> dict[str, str]:
    """构造 game_record 人机验证的 create/verify 请求头。

    ``x-rpc-challenge_path`` 必须是触发 1034 的相对业务路径（含 /game_record，不含域名
    与查询参数），create 与 verify 两步保持一致。POST verify 时 DS2 的 b 必须等于
    真正发送的 body。
    """

    headers = build_note_headers(account, device, query)
    headers.update(
        {
            "x-rpc-challenge_path": c.GENSHIN_DAILY_NOTE_VERIFY_PATH,
            "x-rpc-challenge_game": "2",
            "x-rpc-page": "/ys",
        }
    )
    if trace_id:
        headers["x-rpc-challenge_trace"] = trace_id
    if body:
        headers["DS"] = crypto.ds_x4(query=query, body=body)
        headers["Content-Type"] = "application/json; charset=UTF-8"
    return headers


_CAPTCHA_FIELDS = (
    "gt",
    "challenge",
    "new_captcha",
    "success",
    "captcha_id",
    "risk_type",
    "use_v4",
    "captcha_version",
)
_GEETEST_FIELDS = ("geetest_challenge", "geetest_validate", "geetest_seccode")


def create_note_verification(
    client: ApiClient,
    account: Mapping[str, Any],
    device: Mapping[str, Any],
    *,
    trace_id: str = "",
) -> dict[str, Any]:
    """为被 1034 拦截的 dailyNote 请求申请一次人机验证任务。

    返回前端 ``initGeetest`` / ``initGeetest4`` 需要的公开字段，以及
    ``version``（v3 或 v4）。不返回任何凭据。
    """

    query = build_note_query({"is_high": "true"})
    url = f"{c.GAME_RECORD_CREATE_VERIFICATION_URL}?{query}"
    headers = build_verification_headers(account, device, query=query, trace_id=trace_id)
    try:
        data = client.get_json(url, headers=headers)
    except ApiError as exc:
        raise DailyNoteError(
            "发起人机验证失败，无法连接米游社验证接口",
            stage="verification",
            hint=str(exc),
        ) from exc
    retcode = _as_int(data.get("retcode"), -1)
    if retcode != 0:
        raise make_api_error("verification", int(retcode), str(data.get("message") or ""))
    payload = data.get("data")
    if not isinstance(payload, Mapping):
        raise DailyNoteError(
            "人机验证初始化结果格式异常",
            stage="verification",
            retcode=0,
            hint="请稍后重试。",
        )
    captcha = {
        key: payload[key]
        for key in _CAPTCHA_FIELDS
        if key in payload and payload[key] is not None
    }
    is_v4 = bool(captcha.get("use_v4")) or (
        not captcha.get("challenge")
        and bool(captcha.get("captcha_id") or (captcha.get("gt") and captcha.get("risk_type")))
    )
    if is_v4:
        captcha["version"] = "v4"
    elif captcha.get("gt") and captcha.get("challenge"):
        captcha["version"] = "v3"
    else:
        raise DailyNoteError(
            "人机验证初始化结果缺少必要字段",
            stage="verification",
            hint="请稍后重试。",
        )
    return captcha


def verify_note_verification(
    client: ApiClient,
    account: Mapping[str, Any],
    device: Mapping[str, Any],
    validate: Mapping[str, Any],
    *,
    trace_id: str = "",
) -> str:
    """提交滑块验证结果，换取可附带在 dailyNote 请求上的 ``x-rpc-challenge``。"""

    if not isinstance(validate, Mapping):
        raise ValueError("人机验证结果格式异常，请重新验证")
    fields: dict[str, str] = {}
    for key in _GEETEST_FIELDS:
        value = str(validate.get(key) or "").strip()
        if not value:
            raise ValueError("人机验证结果不完整，请重新验证")
        if len(value) > 2048:
            raise ValueError("人机验证结果过长，请重新验证")
        fields[key] = value
    body = json.dumps(fields, ensure_ascii=False, separators=(",", ":"))
    headers = build_verification_headers(account, device, body=body, trace_id=trace_id)
    try:
        data = client.post_json(
            c.GAME_RECORD_VERIFY_VERIFICATION_URL,
            content=body,
            headers=headers,
        )
    except ApiError as exc:
        raise DailyNoteError(
            "提交人机验证失败，无法连接米游社验证接口",
            stage="verification",
            hint=str(exc),
        ) from exc
    retcode = _as_int(data.get("retcode"), -1)
    if retcode != 0:
        raise make_api_error("verification", int(retcode), str(data.get("message") or ""))
    payload = data.get("data")
    challenge = ""
    if isinstance(payload, Mapping):
        challenge = str(payload.get("challenge") or "").strip()
    if not challenge:
        raise DailyNoteError(
            "人机验证已通过，但接口没有返回可用的验证凭证",
            stage="verification",
            retcode=0,
            hint="请重新点击「去验证」再试一次。",
        )
    return challenge


def make_api_error(stage: str, retcode: int, raw_message: str = "") -> DailyNoteError:
    """把接口错误码翻译成用户能执行下一步的中文提示。"""

    detail = str(raw_message or "").strip()
    if retcode == 5003:
        return DailyNoteError(
            "米游社拒绝了本次实时便笺请求（5003，设备校验未通过）",
            stage=stage,
            retcode=retcode,
            hint="请先在 Web 控制台「设备信息」中重新申请 device_fp，或稍后重试；短时间连续重试可能加重风控。",
        )
    if retcode in RISK_RETCODES:
        hint = "请先在米游社 App 打开一次「实时便笺」，再回来重试。"
        if retcode == 1034:
            hint = "可在 Web 控制台的便笺页点击「去验证」完成人工安全验证；也可以先在米游社 App 打开一次「实时便笺」后重试。"
        return DailyNoteError(
            f"米游社要求完成人机验证（{retcode}）",
            stage=stage,
            retcode=retcode,
            hint=hint,
        )
    if retcode in AUTH_RETCODES:
        prefix = {
            "roles": "获取原神角色失败",
            "daily_note": "实时便笺查询失败",
            "verification": "人机验证提交失败",
        }.get(stage, "实时便笺查询失败")
        return DailyNoteError(
            f"{prefix}：登录状态可能已失效（{retcode}）",
            stage=stage,
            retcode=retcode,
            hint="请到账号列表重新扫码登录后再试。",
        )
    if stage == "verification" and retcode == 10306:
        return DailyNoteError(
            "安全验证票据无效或已过期（10306）",
            stage=stage,
            retcode=retcode,
            hint="请重新点击「去验证」，完成一次新的安全验证。",
        )
    prefix = {
        "roles": "获取原神角色失败",
        "daily_note": "实时便笺接口返回异常",
        "verification": "人机验证提交失败",
    }.get(stage, "实时便笺接口返回异常")
    message = f"{prefix}（{retcode}）"
    if detail:
        message += f"：{detail}"
    return DailyNoteError(
        message,
        stage=stage,
        retcode=retcode,
        hint="请稍后重试；若持续失败，请在米游社 App 中确认「实时便笺」可以正常打开。",
    )


def describe_snapshot(snapshot: Mapping[str, Any]) -> str:
    """给日志用的一句话摘要。"""

    parts: list[str] = []
    resin = snapshot.get("resin")
    if isinstance(resin, Mapping):
        parts.append(f"原粹树脂 {resin.get('current', 0)}/{resin.get('max', 0)}")
    home_coin = snapshot.get("home_coin")
    if isinstance(home_coin, Mapping):
        parts.append(f"洞天财瓮 {home_coin.get('current', 0)}/{home_coin.get('max', 0)}")
    return "，".join(parts) if parts else "未返回树脂/洞天财瓮字段"


def format_duration(seconds: int | float | None) -> str:
    """把秒数格式化为便于阅读的中文时长，例如「20 小时 51 分钟」。"""

    if seconds is None:
        return "未知"
    try:
        total = max(int(round(float(seconds))), 0)
    except (TypeError, ValueError):
        return "未知"
    if total == 0:
        return "0 秒"
    days, remainder = divmod(total, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, secs = divmod(remainder, 60)
    if days:
        return f"{days} 天 {hours} 小时" if hours else f"{days} 天"
    if hours:
        return f"{hours} 小时 {minutes} 分钟" if minutes else f"{hours} 小时"
    if minutes:
        return f"{minutes} 分钟 {secs} 秒" if secs else f"{minutes} 分钟"
    return f"{secs} 秒"


class DailyNoteQuery:
    """单个米游社账号的实时便笺查询器。"""

    def __init__(
        self,
        client: ApiClient,
        config: dict[str, Any],
        account: dict[str, Any],
        emit: EmitFn | None = None,
        challenge: str = "",
    ) -> None:
        self.client = client
        self.config = config
        self.account = account
        self.device = config.get("device") or {}
        self.emit = emit
        self.challenge = str(challenge or "").strip()
        self.cookie_refreshed = False
        self.verifier = Verifier(client, config, account, self.device, emit=emit)

    def _add(self, message: str) -> None:
        if self.emit:
            self.emit(message)

    def _refresh_session(self) -> bool:
        before = str(self.account.get("cookie") or "")
        if not refresh_cookie_token(self.client, self.account, self.device):
            return False
        changed = str(self.account.get("cookie") or "") != before
        if changed:
            self.cookie_refreshed = True
            self._add("登录凭证已刷新，正在重试")
        return changed

    def _role_headers(self) -> dict[str, str]:
        # 沿用现有游戏签到获取绑定角色时的请求头；该接口需要 DS1（web salt）。
        return {
            "Accept": "application/json, text/plain, */*",
            "DS": crypto.ds(web=True),
            "x-rpc-channel": "miyousheluodi",
            "Origin": "https://act.mihoyo.com",
            "x-rpc-app_version": c.BBS_VERSION,
            "User-Agent": devicelib.mobile_ua(self.device),
            "x-rpc-client_type": "5",
            "Referer": "https://act.mihoyo.com/",
            "Accept-Language": "zh-CN,en-US;q=0.8",
            "X-Requested-With": "com.mihoyo.hyperion",
            "Cookie": str(self.account.get("cookie") or ""),
            "x-rpc-device_id": str(self.device.get("id") or ""),
            "x-rpc-signgame": "hk4e",
        }

    def _get_roles(self) -> list[dict[str, Any]]:
        if not str(self.account.get("cookie") or "").strip():
            raise DailyNoteError(
                "账号未登录或缺少 cookie",
                stage="roles",
                hint="请先在账号列表完成登录。",
            )
        refreshed = False
        while True:
            data = self.verifier.get(
                c.ACCOUNT_ROLES_URL,
                self._role_headers,
                "获取原神角色",
                params={"game_biz": "hk4e_cn"},
            )
            retcode = _as_int(data.get("retcode"), -1)
            if retcode == 0:
                break
            if retcode in AUTH_RETCODES and not refreshed:
                refreshed = True
                if self._refresh_session():
                    continue
            raise make_api_error("roles", int(retcode if retcode is not None else -1), str(data.get("message") or ""))

        payload = data.get("data")
        raw_roles = payload.get("list") if isinstance(payload, Mapping) else None
        roles: list[dict[str, Any]] = []
        if isinstance(raw_roles, list):
            for role in raw_roles:
                if not isinstance(role, Mapping):
                    continue
                uid = str(role.get("game_uid") or role.get("uid") or "").strip()
                if not uid:
                    continue
                game_biz = str(role.get("game_biz") or "").strip()
                region = str(role.get("region") or "").strip()
                # game_biz 为空时仍保留（旧接口可能不返回），但非原神国服的角色必须过滤掉。
                if game_biz and game_biz != "hk4e_cn":
                    continue
                if region and not region.startswith("cn_"):
                    continue
                roles.append(dict(role))
        if not roles:
            raise DailyNoteError(
                "未找到原神绑定角色",
                stage="roles",
                hint="请确认该米游社账号已绑定国服《原神》角色，且登录状态有效。",
            )
        return roles

    def _query_role(self, role: Mapping[str, Any], *, allow_refresh: bool = True) -> dict[str, Any]:
        uid = str(role.get("game_uid") or role.get("uid") or "").strip()
        server = str(role.get("region") or role.get("server") or "").strip()
        if not uid or not server:
            raise DailyNoteError(
                "角色信息缺少 UID 或区服，无法查询实时便笺",
                stage="daily_note",
                hint="请重新登录并确认角色绑定信息完整。",
            )
        query = build_note_query({"role_id": uid, "server": server})
        url = f"{c.GENSHIN_DAILY_NOTE_URL}?{query}"
        headers = build_note_headers(self.account, self.device, query)
        if self.challenge:
            headers["x-rpc-challenge"] = self.challenge
        trace_id = ""
        try:
            # 真实 ApiClient 能拿到响应头；离线测试的假客户端通常只实现 get_json。
            get_with_headers = getattr(self.client, "get_json_with_headers", None)
            if callable(get_with_headers):
                data, response_headers = get_with_headers(url, headers=headers)
                if response_headers is not None:
                    trace_id = str(
                        response_headers.get("x-trace-id")
                        or response_headers.get("X-Trace-Id")
                        or ""
                    ).strip()
            else:
                data = self.client.get_json(url, headers=headers)
        except ApiError as exc:
            raise DailyNoteError(
                "网络请求失败，无法连接米游社实时便笺接口",
                stage="daily_note",
                hint=str(exc),
            ) from exc
        retcode = _as_int(data.get("retcode"), -1)
        if retcode == 0:
            payload = data.get("data")
            if not isinstance(payload, Mapping):
                raise DailyNoteError(
                    "实时便笺接口返回格式异常（data 不是对象）",
                    stage="daily_note",
                    retcode=0,
                    hint="请稍后重试。",
                )
            return normalize_note(payload, role)
        if retcode in AUTH_RETCODES and allow_refresh and not self.cookie_refreshed and self._refresh_session():
            return self._query_role(role, allow_refresh=False)
        error = make_api_error(
            "daily_note",
            int(retcode if retcode is not None else -1),
            str(data.get("message") or ""),
        )
        # 1034 的 createVerification 需要被拒响应的 x-trace-id；把它带到错误结构里，
        # Web 控制台据此申请人工人机验证。
        if retcode in RISK_RETCODES:
            error.trace_id = trace_id
        raise error

    def run(self) -> dict[str, Any]:
        """返回 ``{"roles": [...], "errors": [...]}``；单个角色失败不影响其它角色。"""

        try:
            roles = self._get_roles()
        except DailyNoteError as exc:
            return {"roles": [], "errors": [exc.as_dict()]}
        except Exception as exc:  # noqa: BLE001 - 单个账号异常交给服务层汇总
            return {
                "roles": [],
                "errors": [
                    {
                        "stage": "roles",
                        "message": f"获取原神角色异常：{exc}",
                        "hint": "请稍后重试。",
                    }
                ],
            }

        snapshots: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for role in roles:
            uid = str(role.get("game_uid") or role.get("uid") or "").strip()
            nickname = str(role.get("nickname") or "").strip()
            server = str(role.get("region") or role.get("server") or "").strip()
            label = f"{nickname}({uid})" if nickname else uid
            self._add(f"正在查询原神实时便笺：{label}")
            try:
                snapshot = self._query_role(role)
            except DailyNoteError as exc:
                self._add(f"{label} 查询失败：{exc.message}")
                errors.append(exc.as_dict(uid=uid, nickname=nickname, server=server))
                continue
            except Exception as exc:  # noqa: BLE001
                self._add(f"{label} 查询异常：{exc}")
                errors.append(
                    {
                        "stage": "daily_note",
                        "message": f"查询异常：{exc}",
                        "hint": "请稍后重试。",
                        "uid": uid,
                        "nickname": nickname,
                        "server": server,
                    }
                )
                continue
            snapshots.append(snapshot)
            self._add(f"{label}：{describe_snapshot(snapshot)}")
        return {"roles": snapshots, "errors": errors}
