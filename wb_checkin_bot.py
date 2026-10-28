#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkBuddy 云端签到机器人（Buddy 加油站 · 每日签到 / 派猫猫旅行 / 自动领奖）

面向云端部署的多账号自动签到脚本：仅用 Python 标准库，零第三方依赖，
可在 GitHub Actions / Docker / VPS cron / Windows 计划任务中直接运行。

能力概览
  - 多账号管理：config.json 的 accounts 数组，或环境变量 WB_ACCOUNTS_JSON 注入
  - 鉴权：长效令牌（refresh token）→ 官方插件网关换取接口令牌，轮换令牌自动回写
  - 任务：每日签到（幂等）+ 派猫猫旅行闭环（先领后派，遵守服务端每日上限）
  - 重试：网络错误 / 5xx / 429 指数退避重试；鉴权与业务类失败不重试并给出明确提示
  - 日志：logs/checkin_YYYYMMDD.log 按天滚动，自动清理过期日志
  - 状态上报：stdout JSON 汇总 + state/last_run.json + state/history.jsonl + 多渠道推送
  - 调度：--once（配合 cron / GitHub Actions）或 --loop（内置每日多点调度常驻运行）

用法
  python wb_checkin_bot.py                 # 单轮执行全部账号（等同 --once）
  python wb_checkin_bot.py --check-only    # 只读巡检（刷新令牌+查状态，不领取不派遣）
  python wb_checkin_bot.py --loop          # 常驻模式：按 schedule.run_times 每天自动执行
  python wb_checkin_bot.py --account main  # 只跑指定账号
  python wb_checkin_bot.py --self-test     # 离线自检（不联网、不读令牌）
  python wb_checkin_bot.py --init-config   # 生成配置模板

安全约定
  - 任何输出（日志 / JSON / 推送）都不包含令牌明文，仅脱敏展示；
  - 轮换出的新长效令牌只写回本地 state/rt_store.json（POSIX 下 0600）；
  - 令牌等同账号钥匙：请使用私有仓库 / Secrets，勿提交到公开仓库。

接口事实（来自 WorkBuddy签到助手技能实测，勿凭记忆修改）
  - 令牌刷新：POST https://copilot.tencent.com/v2/plugin/auth/token/refresh
    头：X-Refresh-Token / X-Auth-Refresh-Source: plugin / X-Domain: copilot.tencent.com
    成功：{"code":0,"data":{"accessToken":..., "refreshToken":<轮换新令牌>}}
    旧长效令牌不会立即失效，可作兜底重试候选。
  - 签到：POST https://www.codebuddy.cn/v2/billing/meter/checkin-activity-status（只读）
          POST https://www.codebuddy.cn/v2/billing/meter/daily-checkin（领取）
    code 10001 / 文案含"已签到" = 幂等跳过，非错误。
  - 旅行：域名固定 https://www.workbuddy.cn，路径不带 /v2（用错域名或加 /v2 必 404）
          GET  /activity/growth/buddy/travel/status（只读）
          POST /activity/growth/buddy/travel/claim（领奖，body {}）
          POST /activity/growth/buddy/travel/depart（派遣，body {"location_id":1-4}）
    硬规则：仅 state==idle 且 daily_limit_reached==false 时才发 depart；先领后派。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import shutil
import signal
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta

__version__ = "1.0.0"

# ---------------------------------------------------------------------------
# 端点与常量
# ---------------------------------------------------------------------------
REFRESH_URL = "https://copilot.tencent.com/v2/plugin/auth/token/refresh"

DEFAULT_CHECKIN_DOMAIN = "https://www.codebuddy.cn"
DEFAULT_TRAVEL_DOMAIN = "https://www.workbuddy.cn"

P_CHECKIN_STATUS = "/v2/billing/meter/checkin-activity-status"
P_CHECKIN_CLAIM = "/v2/billing/meter/daily-checkin"

T_STATUS = "/activity/growth/buddy/travel/status"
T_CLAIM = "/activity/growth/buddy/travel/claim"
T_DEPART = "/activity/growth/buddy/travel/depart"

# 余额字段候选名（接口版本间字段名不统一；注意复数形态 total_credits）
BALANCE_KEYS = (
    "total_credits", "total_credit", "total_credit_balance", "credits",
    "total_points", "points_balance", "credit_balance", "balance",
    "remain_credit", "remain_credits", "remain", "score", "integral",
    "totalCredits", "totalCredit", "pointsBalance", "balanceCredit",
)
BALANCE_LEVELS = ("", "data", "result", "data.result")

# 403 时疑似触发风控/验证码的关键词
RISK_HINTS = ("验证码", "安全", "风控", "captcha", "risk", "verify", "shield", "滑动")

# 服务端提示"该账号未激活派猫猫旅行"的关键词
NO_BUDDY_HINTS = ("no active buddy", "尚未激活", "未激活", "没有可用", "不存在", "没有小伙伴")

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

CONFIG_TEMPLATE = {
    "_说明": "WorkBuddy 云端签到机器人配置。复制为 config.json 后填写；带 _ 前缀的键为注释，脚本自动忽略。refresh_token 导出方法见 README。",
    "accounts": [
        {
            "name": "main",
            "refresh_token": "在此粘贴你导出的长效令牌（一整段很长的字符串，含两个点号）",
            "enabled": True,
            "checkin": True,
            "travel": True,
            "location": None,
        }
    ],
    "schedule": {
        "mode": "external",
        "_mode说明": "external=由 cron / GitHub Actions 定时触发，脚本每次跑一轮；loop=脚本常驻，按 run_times 每天自动执行（Docker 部署用）",
        "run_times": ["09:00", "14:00", "20:00"],
        "_run_times说明": "loop 模式的每日执行时刻（24 小时制 HH:MM，本地时区）。签到幂等、旅行遵守每日上限，多点执行可链式领取旅行奖励",
        "jitter_minutes": 10,
        "run_on_start": False,
    },
    "retry": {
        "max_attempts": 3,
        "backoff_seconds": 30,
        "backoff_factor": 2.0,
        "_说明": "仅网络错误/5xx/429 重试；鉴权失效、业务码不重试",
    },
    "notify": {
        "enabled": False,
        "notify_on_success": False,
        "success_notify_on_action": False,
        "daily_first_run_push": False,
        "_notify说明": "失败必推；成功推送策略（可叠加）：notify_on_success=每次成功都推；success_notify_on_action=仅本轮有实际动作（签到领取/旅行领奖/派遣）才推；daily_first_run_push=每天第一次成功运行必推一条汇报（保证每天至少一条，不重复刷屏）",
        "channels": {
            "_说明": "渠道凭据只写你实际使用的，模板不预置占位渠道（避免误推）。微信个人号免实名通道：serverchan（Server酱，微信扫码登录 sct.ftqq.com 复制 SendKey）或 wxpusher（建应用拿 app_token + 关注拿 uids）；另有 dingtalk/feishu/wecom/wechat(pushplus需实名)/email/slack/telegram/bark/webhook/qq/sms(付费需确认)。示例：\"serverchan\": {\"send_key\": \"SCTxxx\"}",
        },
    },
    "storage": {
        "save_rotated_tokens": True,
        "_说明": "save_rotated_tokens=false 时不落盘轮换令牌（如 GitHub Actions 未配缓存时），每次用配置里的原始令牌刷新（实测旧令牌长期可用）",
        "log_dir": "logs",
        "state_dir": "state",
        "log_keep_days": 30,
        "history_max_bytes": 5242880,
    },
    "network": {
        "timeout_seconds": 20,
        "user_agent": "wb-cloud-checkin/1.0",
    },
    "endpoints": {
        "checkin_domain": DEFAULT_CHECKIN_DOMAIN,
        "travel_domain": DEFAULT_TRAVEL_DOMAIN,
        "_说明": "一般不用改；签到域名以客户端登录态 auth.domain 为准，旅行域名固定 www.workbuddy.cn",
    },
}


# ---------------------------------------------------------------------------
# 异常与工具
# ---------------------------------------------------------------------------
class BotError(Exception):
    """统一业务异常。kind: config/auth/risk/network/api；retryable 标记是否可重试。"""

    def __init__(self, kind, msg, hint="", retryable=False):
        super().__init__(msg)
        self.kind = kind
        self.hint = hint or ""
        self.retryable = bool(retryable)

    def __str__(self):
        base = Exception.__str__(self)
        if self.hint:
            return "%s（%s）" % (base, self.hint)
        return base


def fmt_error(e):
    """把异常整理为一条用于上报的字符串（不含任何凭据）。"""
    if isinstance(e, BotError):
        return str(e)
    return "未预期异常: %s" % e


def mask_token(t):
    """令牌脱敏：仅保留前 6 位与后 4 位。"""
    t = (t or "").strip()
    if not t:
        return "***"
    if len(t) <= 14:
        return "***"
    return "%s...%s" % (t[:6], t[-4:])


def humanize_seconds(sec):
    """把秒数转成人类可读时长。"""
    if sec is None or sec < 0:
        return "未知"
    sec = int(sec)
    if sec < 60:
        return "%d 秒" % sec
    minutes = sec // 60
    if minutes < 60:
        return "%d 分钟" % minutes
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return "%d 小时 %02d 分" % (hours, minutes)
    return "%d 天" % (hours // 24)


def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def deep_merge(base, over):
    """递归合并配置字典（over 优先；忽略 _ 开头的注释键）。"""
    out = dict(base)
    for k, v in (over or {}).items():
        if k.startswith("_"):
            continue
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


# ---------------------------------------------------------------------------
# 配置加载
# ---------------------------------------------------------------------------
def token_looks_valid(rt):
    """宽松校验长效令牌形态：一段较长的 base64url 串、含至少一个点号、无空白。"""
    rt = (rt or "").strip()
    if len(rt) < 80 or any(ch.isspace() for ch in rt):
        return False
    if rt.count(".") < 1:
        return False
    return all(ch.isalnum() or ch in "-_.~" for ch in rt)


def normalize_account(raw, idx, endpoints):
    """规范化单个账号配置；返回 (account, config_error_msg)。"""
    if not isinstance(raw, dict):
        return None, "accounts[%d] 必须是对象" % idx
    name = str(raw.get("name") or ("account-%d" % (idx + 1))).strip()
    rt = str(raw.get("refresh_token") or raw.get("token") or "").strip()
    acc = {
        "name": name,
        "refresh_token": rt,
        "enabled": bool(raw.get("enabled", True)),
        "checkin": bool(raw.get("checkin", True)),
        "travel": bool(raw.get("travel", True)),
        "location": None,
        "checkin_domain": str(raw.get("checkin_domain") or endpoints["checkin_domain"]).rstrip("/"),
        "travel_domain": str(raw.get("travel_domain") or endpoints["travel_domain"]).rstrip("/"),
        "config_error": "",
    }
    loc = raw.get("location")
    if loc is not None and str(loc).strip() != "":
        try:
            loc_i = int(loc)
            if loc_i in (1, 2, 3, 4):
                acc["location"] = loc_i
            else:
                acc["config_error"] = "location 必须为 1-4（咖啡馆/商场店铺/健身房/古镇客栈），已忽略"
        except (TypeError, ValueError):
            acc["config_error"] = "location 必须为整数 1-4，已忽略"
    if not rt:
        acc["config_error"] = "缺少 refresh_token：请在已登录 WorkBuddy 客户端的电脑上运行 " \
                              "`python rt_auth.py --export-rt` 导出长效令牌后填入配置"
    elif "在此粘贴" in rt or "YOUR" in rt.upper():
        acc["config_error"] = "refresh_token 仍是占位符，请填入真实长效令牌"
    elif not token_looks_valid(rt):
        acc["config_error"] = "refresh_token 形态不像有效令牌（应为含点号的长 base64 串），" \
                              "请确认复制完整、未混入换行或引号"
    return acc, acc["config_error"]


def merge_env_accounts(accounts, env_list, endpoints):
    """把环境变量注入的账号按 name 合并进账号列表（新名称追加，重名覆盖）。

    覆盖语义：refresh_token / location 等以环境变量值为准（非空才覆盖）；
    config_error 以环境变量账号自身的校验结果为准——旧账号针对旧令牌的
    校验错误（如"占位符"）在令牌被覆盖后必须作废，否则会误报。
    """
    by_name = {a["name"]: a for a in accounts if a}
    for i, item in enumerate(env_list):
        acc, _err = normalize_account(item, i, endpoints)
        if acc and acc["name"] in by_name:
            merged = deep_merge(by_name[acc["name"]], acc)
            for k in ("refresh_token", "enabled", "checkin", "travel",
                      "location", "checkin_domain", "travel_domain"):
                if acc.get(k) not in (None, "") or k in ("enabled", "checkin", "travel"):
                    merged[k] = acc[k]
            merged["config_error"] = acc["config_error"]
            accounts[accounts.index(by_name[acc["name"]])] = merged
        elif acc:
            accounts.append(acc)
    return accounts


def load_config(path=None):
    """加载并校验配置。返回 cfg；解析失败抛 BotError(kind=config)。"""
    candidates = []
    if path:
        candidates.append(path)
    env_path = os.environ.get("WB_CONFIG_PATH")
    if env_path:
        candidates.append(env_path)
    candidates.append(os.path.join(os.getcwd(), "config.json"))
    candidates.append(os.path.join(os.getcwd(), "config", "config.json"))

    cfg_path = None
    for c in candidates:
        if c and os.path.isfile(c):
            cfg_path = c
            break
    raw = {}
    if cfg_path:
        try:
            with open(cfg_path, "r", encoding="utf-8-sig") as f:
                raw = json.load(f)
        except (OSError, UnicodeError, json.JSONDecodeError) as e:
            raise BotError("config", "配置文件 %s 解析失败: %s" % (cfg_path, e),
                           hint="请检查 JSON 语法（多余逗号/引号），可用 --init-config 重新生成模板")
        if not isinstance(raw, dict):
            raise BotError("config", "配置文件根节点必须是 JSON 对象")
    cfg = deep_merge(CONFIG_TEMPLATE, raw)
    cfg["_config_path"] = cfg_path

    # 账号规范化
    accounts_raw = cfg.get("accounts")
    if accounts_raw is None:
        accounts_raw = []
    if not isinstance(accounts_raw, list):
        raise BotError("config", "accounts 必须是数组")
    accounts = []
    for i, item in enumerate(accounts_raw):
        acc, _err = normalize_account(item, i, cfg["endpoints"])
        accounts.append(acc)

    # 环境变量注入（GitHub Actions Secrets 等）：WB_ACCOUNTS_JSON = 账号数组 JSON
    env_accounts = os.environ.get("WB_ACCOUNTS_JSON", "").strip()
    if env_accounts:
        try:
            env_list = json.loads(env_accounts)
        except json.JSONDecodeError as e:
            raise BotError("config", "环境变量 WB_ACCOUNTS_JSON 不是合法 JSON: %s" % e)
        if not isinstance(env_list, list):
            raise BotError("config", "环境变量 WB_ACCOUNTS_JSON 必须是账号对象数组")
        accounts = merge_env_accounts(accounts, env_list, cfg["endpoints"])

    if not accounts:
        raise BotError(
            "config", "没有任何账号配置",
            hint="创建 config.json（可用 --init-config 生成模板）并在 accounts 里填入长效令牌；"
                 "或设置环境变量 WB_ACCOUNTS_JSON（账号数组 JSON）")
    cfg["accounts"] = accounts
    return cfg


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------
def setup_logging(log_dir, keep_days, verbose=False):
    os.makedirs(log_dir, exist_ok=True)
    logfile = os.path.join(log_dir, "checkin_%s.log" % time.strftime("%Y%m%d"))
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.FileHandler(logfile, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.handlers = [fh, sh]
    cleanup_old_logs(log_dir, keep_days)
    return logfile


def cleanup_old_logs(log_dir, keep_days):
    """清理 keep_days 天前的 checkin_*.log（仅限本项目日志目录）。"""
    if not keep_days or keep_days <= 0 or not os.path.isdir(log_dir):
        return
    cutoff = time.time() - keep_days * 86400
    try:
        for fn in os.listdir(log_dir):
            if not (fn.startswith("checkin_") and fn.endswith(".log")):
                continue
            p = os.path.join(log_dir, fn)
            try:
                if os.path.getmtime(p) < cutoff:
                    os.remove(p)
            except OSError:
                pass
    except OSError:
        pass


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------
def http_json(url, method="GET", headers=None, body=None, timeout=20):
    """发起请求并解析 JSON。返回 (http_status, obj|None, text)。

    网络层异常统一抛 BotError(kind=network, retryable=True)；
    HTTP 状态码本身不在这里判定，由调用方解释（非 2xx 也可能携带业务语义）。
    """
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json, text/plain, */*")
    if headers:
        for k, v in headers.items():
            req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.getcode()
            text = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        status = e.code
        try:
            text = e.read().decode("utf-8", "replace")
        except Exception:
            text = ""
    except OSError as e:  # URLError / 超时 / 连接错误均属 OSError 族
        raise BotError("network", "网络请求失败: %s" % (str(e)[:200] or e.__class__.__name__),
                       hint="检查云端出口网络 / DNS / 目标域名连通性", retryable=True)
    obj = None
    try:
        obj = json.loads(text) if text.strip() else None
    except json.JSONDecodeError:
        obj = None
    return status, obj, text


def raise_for_auth_status(status, text):
    """401/403 统一转鉴权/风控异常（不可重试），给出明确处置提示。"""
    if status == 401:
        raise BotError("auth", "接口返回 401 未授权",
                       hint="接口令牌无效或已过期；若刷新刚成功仍 401，请稍后重试一次，"
                            "持续出现则重新导出长效令牌")
    if status == 403:
        low = (text or "").lower()
        if any(h.lower() in low for h in RISK_HINTS):
            raise BotError("risk", "疑似触发安全验证/风控（HTTP 403）",
                           hint="请在本机 WorkBuddy 客户端登录并手动完成一次签到/验证后重试；"
                                "云端出口 IP 可能被风控，可更换部署地区或改用本机定时任务")
        raise BotError("auth", "接口返回 403 拒绝访问",
                       hint="令牌权限异常或网关拒绝，请重新导出长效令牌后重试")


def with_retries(fn, what, attempts=3, backoff=30, factor=2.0, log=None, sleep_fn=time.sleep):
    """通用重试：只重试 retryable 的 BotError，指数退避 + 随机抖动。"""
    attempts = max(1, int(attempts))
    for i in range(attempts):
        try:
            return fn()
        except BotError as e:
            if not e.retryable or i >= attempts - 1:
                raise
            delay = float(backoff) * (float(factor) ** i) + random.uniform(0, 2)
            if log:
                log.warning("%s 第 %d/%d 次失败（%s），%.0f 秒后重试",
                            what, i + 1, attempts, e, delay)
            sleep_fn(delay)


def api_json(url, method, headers, body, timeout, what, retry_cfg, log):
    """带重试的接口调用：5xx/429 可重试；401/403 直接判鉴权/风控。"""
    def _call():
        status, obj, text = http_json(url, method, headers, body, timeout)
        raise_for_auth_status(status, text)
        if status >= 500 or status == 429:
            raise BotError("network", "%s HTTP %d" % (what, status),
                           hint="服务端暂时不可用或被限流", retryable=True)
        return status, obj, text
    return with_retries(
        _call, what,
        attempts=retry_cfg.get("max_attempts", 3),
        backoff=retry_cfg.get("backoff_seconds", 30),
        factor=retry_cfg.get("backoff_factor", 2.0),
        log=log)


def bearer_headers(access_token, user_agent):
    return {
        "Authorization": "Bearer %s" % access_token,
        "Content-Type": "application/json",
        "User-Agent": user_agent,
    }


# ---------------------------------------------------------------------------
# 接口封装：令牌刷新 / 签到 / 旅行
# ---------------------------------------------------------------------------
def refresh_access_token(rt, cfg, log):
    """用长效令牌换取接口令牌。返回 (accessToken, 轮换出的新 refreshToken)。"""
    headers = {
        "Content-Type": "application/json",
        "X-Refresh-Token": rt,
        "X-Auth-Refresh-Source": "plugin",
        "X-Domain": "copilot.tencent.com",
        "User-Agent": cfg["network"].get("user_agent", "wb-cloud-checkin/1.0"),
    }

    def _call():
        status, obj, text = http_json(REFRESH_URL, "POST", headers, {}, cfg["network"]["timeout_seconds"])
        raise_for_auth_status(status, text)
        if status >= 500 or status == 429:
            raise BotError("network", "令牌刷新 HTTP %d" % status, retryable=True)
        obj = obj if isinstance(obj, dict) else {}
        if status == 200 and obj.get("code") == 0:
            return obj
        raise BotError(
            "auth", "长效令牌刷新失败 code=%s %s" % (obj.get("code"), str(obj.get("msg") or text[:120])[:150]),
            hint="长效令牌已失效（服务端会话过期）。请在已登录 WorkBuddy 客户端的电脑上重新导出："
                 "python rt_auth.py --export-rt，然后更新配置中的 refresh_token")

    obj = with_retries(
        _call, "刷新长效令牌",
        attempts=cfg["retry"].get("max_attempts", 3),
        backoff=cfg["retry"].get("backoff_seconds", 30),
        factor=cfg["retry"].get("backoff_factor", 2.0),
        log=log)
    data = obj.get("data") or {}
    at = data.get("accessToken") or ""
    new_rt = data.get("refreshToken") or ""
    if not at:
        raise BotError("api", "刷新应答缺少 accessToken", hint="接口返回结构可能已变更，请反馈/更新脚本")
    return at, new_rt


def extract_balance(obj):
    """按候选字段名与层级尽力提取积分余额；找不到返回 None。"""
    for level in BALANCE_LEVELS:
        node = obj
        for part in filter(None, level.split(".")):
            if isinstance(node, dict):
                node = node.get(part)
            else:
                node = None
                break
        if isinstance(node, dict):
            for k in BALANCE_KEYS:
                v = node.get(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    return int(v)
    return None


def travel_decision(state, limit_reached):
    """纯函数：根据旅行状态决定动作。action ∈ claim/depart/wait/none。"""
    if state == "arrived":
        return "claim", "已到达，待领取奖励"
    if state == "traveling":
        return "wait", "旅行中"
    if state == "idle" and limit_reached:
        return "none", "今日派遣次数已用完（服务端限额，次日恢复）"
    if state == "idle":
        return "depart", "空闲，可派遣"
    return "none", "未知旅行状态 %r" % state


def run_checkin(acc, at, cfg, check_only, log):
    """每日签到：先查状态（幂等），未签才领取。返回结果字典。"""
    retry_cfg = cfg["retry"]
    headers = bearer_headers(at, cfg["network"].get("user_agent", "wb-cloud-checkin/1.0"))
    timeout = cfg["network"]["timeout_seconds"]

    def _status():
        return api_json(acc["checkin_domain"] + P_CHECKIN_STATUS, "POST", headers, {},
                        timeout, "查询签到状态", retry_cfg, log)

    status, st_obj, _ = _status()
    st_obj = st_obj if isinstance(st_obj, dict) else {}
    data = st_obj.get("data") if isinstance(st_obj.get("data"), dict) else {}
    # 字段快照：余额字段名跨版本易漂移，把原始数值字段打进日志便于核对与排障
    try:
        snapshot = {k: v for k, v in data.items() if isinstance(v, (int, float, str, bool))}
        log.info("[%s] 签到状态字段快照: %s", acc["name"],
                 json.dumps(snapshot, ensure_ascii=False, sort_keys=True)[:1200])
    except Exception:  # noqa: BLE001 - 快照仅辅助排障，失败不影响主流程
        pass
    balance = extract_balance(st_obj)
    streak = data.get("streak_days")
    daily_credit = data.get("daily_credit")

    if data.get("today_checked_in"):
        return {"action": "skip_already_signed", "ok": True,
                "msg": "今日已签到（幂等跳过）", "balance": balance, "streak_days": streak}
    if check_only:
        return {"action": "check_only", "ok": True,
                "msg": "今日尚未签到（只读巡检，未领取）", "balance": balance, "streak_days": streak}

    status, c_obj, c_text = api_json(acc["checkin_domain"] + P_CHECKIN_CLAIM, "POST", headers, {},
                                     timeout, "领取签到", retry_cfg, log)
    c_obj = c_obj if isinstance(c_obj, dict) else {}
    code = c_obj.get("code")
    msg = str(c_obj.get("msg") or "")
    if status == 200 and code == 0:
        cdata = c_obj.get("data") if isinstance(c_obj.get("data"), dict) else {}
        credit = c_obj.get("credit") or cdata.get("credit") or daily_credit
        streak2 = c_obj.get("streak_days") or cdata.get("streak_days") or streak
        balance2 = extract_balance(c_obj) or balance
        return {"action": "clicked", "ok": True,
                "msg": "签到成功 +%s%s" % (credit or "?", ("（连签 %s 天）" % streak2) if streak2 else ""),
                "balance": balance2, "streak_days": streak2}
    if code == 10001 or "已签到" in msg:
        return {"action": "skip_already_signed", "ok": True,
                "msg": "今日已签到（幂等跳过）", "balance": balance, "streak_days": streak}
    raise BotError("api", "签到领取失败 HTTP %s code=%s %s" % (status, code, msg[:120]),
                   hint="若反复出现，请用 --check-only 巡检并核对接口返回")


def _travel_call(acc, at, cfg, path, method, body, what, log):
    headers = bearer_headers(at, cfg["network"].get("user_agent", "wb-cloud-checkin/1.0"))
    return api_json(acc["travel_domain"] + path, method, headers, body or {},
                    cfg["network"]["timeout_seconds"], what, cfg["retry"], log)


def _travel_get_status(acc, at, cfg, log):
    """查询旅行状态。失败按可用性降级处理：auth/risk 上抛，其余返回 None。"""
    try:
        status, obj, _ = _travel_call(acc, at, cfg, T_STATUS, "GET", None, "查询旅行状态", log)
    except BotError as e:
        if e.kind in ("auth", "risk"):
            raise
        log.warning("旅行状态查询失败，旅行任务降级跳过（不影响签到结论）：%s", e)
        return None
    obj = obj if isinstance(obj, dict) else {}
    if status // 100 != 2 or obj.get("code") not in (0, None):
        log.warning("旅行状态返回异常，旅行任务降级跳过：HTTP %s code=%s", status, obj.get("code"))
        return None
    data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
    return data


def _travel_note(out, text):
    out["log"].append(text)


def run_travel(acc, at, cfg, check_only, log):
    """派猫猫旅行闭环：先领后派；遵守 idle/daily_limit 硬规则，绝不盲目写。"""
    out = {"available": True, "state": None, "claimed": None, "departed": None,
           "limit_reached": None, "summary": "", "log": []}
    data = _travel_get_status(acc, at, cfg, log)
    if data is None:
        out["available"] = False
        out["summary"] = "旅行接口不可用（已降级，不影响签到）"
        return out

    state = data.get("state")
    limit = bool(data.get("daily_limit_reached"))
    out["state"] = state
    out["limit_reached"] = limit
    # 字段快照：旅行状态原始数值字段（排障余额/奖励来源）
    try:
        tsnap = {k: v for k, v in data.items() if isinstance(v, (int, float, str, bool))}
        log.info("[%s] 旅行状态字段快照: %s", acc["name"],
                 json.dumps(tsnap, ensure_ascii=False, sort_keys=True)[:1200])
    except Exception:  # noqa: BLE001
        pass

    def _apply_state(d):
        nonlocal state, limit
        state = d.get("state")
        limit = bool(d.get("daily_limit_reached"))
        out["state"] = state
        out["limit_reached"] = limit

    # 1) 已到达 → 领取
    if state == "arrived":
        if check_only:
            out["summary"] = "已到达待领取（只读巡检，未领取）"
            _travel_note(out, "只读模式：检测到 arrived，实际运行时可领取")
        else:
            status, cobj, _ = _travel_call(acc, at, cfg, T_CLAIM, "POST", {}, "领取旅行奖励", log)
            cobj = cobj if isinstance(cobj, dict) else {}
            cdata = cobj.get("data") if isinstance(cobj.get("data"), dict) else {}
            if status == 200 and cobj.get("code") == 0:
                reward = cdata.get("reward_credit") or cobj.get("reward_credit")
                out["claimed"] = {"reward_credit": reward}
                out["summary"] = "已领取旅行奖励 +%s" % (reward if reward is not None else "?")
                _travel_note(out, "claim 成功 reward_credit=%s" % reward)
            else:
                msg = str(cobj.get("msg") or "")
                _travel_note(out, "claim 未成功：HTTP %s code=%s %s" % (status, cobj.get("code"), msg[:100]))
                if any(h in msg.lower() for h in NO_BUDDY_HINTS):
                    _travel_note(out, "提示：该账号尚未激活派猫猫旅行，请在客户端 Buddy 加油站手动派遣一次")
            # 领取后重查状态，继续判断能否再派
            data2 = _travel_get_status(acc, at, cfg, log)
            if data2:
                _apply_state(data2)

    # 2) 空闲 → 派遣（先领后派）
    if state == "idle" and not check_only:
        if limit:
            _travel_note(out, "今日派遣次数已用完，跳过派遣（不发送任何写请求）")
        else:
            loc = acc["location"] or random.randint(1, 4)
            status, dobj, _ = _travel_call(acc, at, cfg, T_DEPART, "POST",
                                           {"location_id": loc}, "派遣 Buddy", log)
            dobj = dobj if isinstance(dobj, dict) else {}
            ddata = dobj.get("data") if isinstance(dobj.get("data"), dict) else {}
            if status == 200 and dobj.get("code") == 0:
                locinfo = ddata.get("location") if isinstance(ddata.get("location"), dict) else {}
                arrive_at = ddata.get("arrive_at")
                eta = humanize_seconds((arrive_at - time.time()) if isinstance(arrive_at, (int, float)) else None)
                out["departed"] = {"location_id": locinfo.get("id") or loc,
                                   "location_name": locinfo.get("name"), "eta": eta}
                parts = ["已派遣 → %s" % (locinfo.get("name") or ("地点 %s" % loc))]
                if eta != "未知":
                    parts.append("预计 %s 后到达" % eta)
                seg = "，".join(parts)
                out["summary"] = (out["summary"] + "；" + seg) if out["summary"] else seg
            else:
                msg = str(dobj.get("msg") or "")
                _travel_note(out, "depart 未成功：HTTP %s code=%s %s" % (status, dobj.get("code"), msg[:100]))
                if any(h in msg.lower() for h in NO_BUDDY_HINTS):
                    _travel_note(out, "提示：该账号尚未激活派猫猫旅行，请在客户端 Buddy 加油站手动派遣一次")
    elif state == "idle" and check_only and not limit:
        seg = "空闲可派遣（只读巡检，未派遣）"
        out["summary"] = (out["summary"] + "；" + seg) if out["summary"] else seg

    # 3) 旅行中 → 倒计时
    if state == "traveling":
        arrive_at = data.get("arrive_at")
        server_now = data.get("server_now")
        eta = humanize_seconds(
            (arrive_at - server_now) if isinstance(arrive_at, (int, float))
            and isinstance(server_now, (int, float)) else None)
        seg = "旅行中，预计 %s 后到达" % eta
        out["summary"] = (out["summary"] + "；" + seg) if out["summary"] else seg

    if not out["summary"]:
        out["summary"] = "；".join(out["log"]) or "无动作"
    return out


# ---------------------------------------------------------------------------
# 长效令牌轮换库（本地 state/rt_store.json）
# ---------------------------------------------------------------------------
def rt_store_path(cfg):
    return os.path.join(cfg["storage"].get("state_dir", "state"), "rt_store.json")


def load_rt_store(cfg):
    p = rt_store_path(cfg)
    try:
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8") as f:
                obj = json.load(f)
            if isinstance(obj, dict) and isinstance(obj.get("accounts"), dict):
                return {k: str(v.get("rt") or "") for k, v in obj["accounts"].items()
                        if isinstance(v, dict) and v.get("rt")}
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def save_rt_store(cfg, store):
    p = rt_store_path(cfg)
    try:
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        payload = {"v": 1, "updated_at": int(time.time()),
                   "accounts": {k: {"rt": v, "updated_at": int(time.time())}
                                for k, v in store.items() if v}}
        with open(p, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        try:
            os.chmod(p, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        return True
    except OSError as e:
        logging.getLogger("wb").warning("轮换令牌写盘失败（旧令牌仍可用作兜底）：%s", e)
        return False


# ---------------------------------------------------------------------------
# 账号级执行
# ---------------------------------------------------------------------------
def run_account(acc, cfg, check_only, no_travel, rt_store, log):
    """执行单个账号：刷新令牌 →（可选）签到 →（可选）旅行。"""
    started = time.time()
    out = {"name": acc["name"], "status": "ok", "checkin": None, "travel": None,
           "balance": None, "errors": [], "notes": [],
           "started_at": now_str(), "finished_at": None, "duration_seconds": None}

    if acc.get("config_error"):
        out["status"] = "config_error"
        out["errors"].append(acc["config_error"])
        out["finished_at"] = now_str()
        out["duration_seconds"] = round(time.time() - started, 1)
        return out
    if not acc["enabled"]:
        out["status"] = "disabled"
        out["finished_at"] = now_str()
        out["duration_seconds"] = round(time.time() - started, 1)
        return out

    # ---- 1. 刷新接口令牌（候选：轮换库 → 配置原始令牌；网络类异常直接上抛） ----
    candidates = []
    stored = rt_store.get(acc["name"])
    if stored:
        candidates.append(("轮换库", stored))
    if acc["refresh_token"] and acc["refresh_token"] != stored:
        candidates.append(("配置", acc["refresh_token"]))
    if not candidates:
        out["status"] = "config_error"
        out["errors"].append("缺少 refresh_token，请先导出并配置长效令牌")
        out["finished_at"] = now_str()
        out["duration_seconds"] = round(time.time() - started, 1)
        return out

    at, used_rt = None, None
    last_err = None
    for src, rt in candidates:
        try:
            log.info("使用候选长效令牌（%s，%s）刷新接口令牌", src, mask_token(rt))
            at, new_rt = refresh_access_token(rt, cfg, log)
            used_rt = rt
            # ---- 轮换令牌回写（写失败不影响本次签到） ----
            if new_rt and new_rt != rt and cfg["storage"].get("save_rotated_tokens", True):
                rt_store[acc["name"]] = new_rt
                ok = save_rt_store(cfg, rt_store)
                out["notes"].append("轮换令牌已%s回写" % ("" if ok else "尝试"))
            break
        except BotError as e:
            if e.kind == "network":
                raise  # 网络类已重试穷尽，换候选无意义
            last_err = e
            log.warning("候选令牌（%s）刷新失败：%s", src, e)
    if not at:
        out["status"] = "failed"
        out["errors"].append(fmt_error(last_err or BotError("auth", "刷新失败")))
        log.error("[%s] 鉴权失败，本轮跳过该账号", acc["name"])
        out["finished_at"] = now_str()
        out["duration_seconds"] = round(time.time() - started, 1)
        return out
    log.info("[%s] 接口令牌就绪（%s）", acc["name"], mask_token(at))

    # ---- 2. 签到（主任务；失败记入 errors） ----
    if acc["checkin"]:
        try:
            ck = run_checkin(acc, at, cfg, check_only, log)
            out["checkin"] = ck
            out["balance"] = ck.get("balance") if ck.get("balance") is not None else out["balance"]
            log.info("[%s] 签到：%s", acc["name"], ck["msg"])
        except BotError as e:
            out["errors"].append("签到：" + fmt_error(e))
            log.error("[%s] 签到失败：%s", acc["name"], e)
    else:
        out["notes"].append("签到任务已按配置关闭")

    # ---- 3. 派猫猫旅行（副任务；业务失败只记 notes，不影响签到结论） ----
    if acc["travel"] and not no_travel:
        try:
            tv = run_travel(acc, at, cfg, check_only, log)
            out["travel"] = tv
            if tv.get("available"):
                log.info("[%s] 旅行：%s", acc["name"], tv["summary"])
                for line in tv.get("log", []):
                    log.info("[%s] 旅行日志：%s", acc["name"], line)
            else:
                log.warning("[%s] 旅行：%s", acc["name"], tv["summary"])
        except BotError as e:
            out["errors"].append("旅行：" + fmt_error(e))
            log.error("[%s] 旅行失败：%s", acc["name"], e)
    else:
        out["notes"].append("旅行任务已按配置/参数关闭")

    # ---- 4. 汇总状态 ----
    ck_err = any(e.startswith("签到") for e in out["errors"])
    if out["errors"]:
        out["status"] = "failed" if ck_err else "partial"
    else:
        out["status"] = "ok"
    out["finished_at"] = now_str()
    out["duration_seconds"] = round(time.time() - started, 1)
    return out


# ---------------------------------------------------------------------------
# 整轮执行 / 状态上报
# ---------------------------------------------------------------------------
def append_history(path, record, max_bytes):
    try:
        if os.path.isfile(path) and os.path.getsize(path) > max_bytes:
            os.replace(path, path + ".old")
    except OSError:
        pass
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as e:
        logging.getLogger("wb").warning("历史状态写盘失败：%s", e)


def write_state(cfg, run):
    state_dir = cfg["storage"].get("state_dir", "state")
    try:
        os.makedirs(state_dir, exist_ok=True)
        with open(os.path.join(state_dir, "last_run.json"), "w", encoding="utf-8") as f:
            json.dump(run, f, ensure_ascii=False, indent=2)
    except OSError as e:
        logging.getLogger("wb").warning("last_run.json 写盘失败：%s", e)
    append_history(os.path.join(state_dir, "history.jsonl"), run,
                   int(cfg["storage"].get("history_max_bytes", 5 * 1024 * 1024)))


def run_once(cfg, check_only=False, no_travel=False, only_account=None, log=None):
    """跑一轮全部账号，返回运行汇总（同时写状态文件）。"""
    log = log or logging.getLogger("wb")
    started = time.time()
    log.info("=" * 60)
    log.info("WorkBuddy 云端签到机器人 v%s · 单轮开始%s%s", __version__,
             "（只读巡检）" if check_only else "",
             "（仅账号 %s）" % only_account if only_account else "")

    rt_store = load_rt_store(cfg) if cfg["storage"].get("save_rotated_tokens", True) else {}
    results = []
    for acc in cfg["accounts"]:
        if only_account and acc["name"] != only_account:
            continue
        results.append(run_account(acc, cfg, check_only, no_travel, rt_store, log))

    if only_account and not results:
        log.error("未找到名为 %r 的账号（可用账号：%s）", only_account,
                  ", ".join(a["name"] for a in cfg["accounts"]))
        return {
            "version": __version__, "mode": "check_only" if check_only else "once",
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(started)),
            "finished_at": now_str(), "duration_seconds": 0.0,
            "overall": "config_error", "totals": {}, "accounts": [],
        }

    counts = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    has_config_err = any(r["status"] == "config_error" for r in results)
    bad = counts.get("failed", 0) + counts.get("partial", 0)
    overall = "config_error" if has_config_err else ("failed" if bad else "ok")

    run = {
        "version": __version__,
        "mode": "check_only" if check_only else "once",
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(started)),
        "finished_at": now_str(),
        "duration_seconds": round(time.time() - started, 1),
        "overall": overall,
        "totals": counts,
        "accounts": results,
    }
    write_state(cfg, run)
    log.info("单轮结束：overall=%s 明细=%s，耗时 %.1f 秒", overall, counts, run["duration_seconds"])
    return run


# ---------------------------------------------------------------------------
# 消息推送（复用 WorkBuddy签到助手 push_message 模块，12 渠道，纯标准库）
# ---------------------------------------------------------------------------
def prune_channels(channels):
    return {k: v for k, v in (channels or {}).items() if not str(k).startswith("_")}


def build_report(run):
    """把运行汇总压缩成几行中文播报（用于推送正文）。"""
    icons = {"ok": "✅", "partial": "⚠️", "failed": "❌", "disabled": "⏸", "config_error": "⚙️"}
    lines = []
    for acc in run.get("accounts", []):
        icon = icons.get(acc["status"], "•")
        parts = []
        ck = acc.get("checkin")
        if ck:
            parts.append(ck.get("msg", ""))
        tv = acc.get("travel")
        if tv:
            parts.append("旅行：" + tv.get("summary", "无"))
        if acc.get("balance") is not None:
            parts.append("余额 %s" % acc["balance"])
        line = "- %s %s：%s" % (icon, acc["name"], "｜".join(p for p in parts if p) or "无任务执行")
        if acc.get("errors"):
            line += "\n  错误：" + "；".join(acc["errors"])
        lines.append(line)
    head = "WorkBuddy 云端签到报告（%s）overall=%s" % (run.get("finished_at", ""), run.get("overall"))
    return head + "\n" + "\n".join(lines)


def run_has_action(run):
    """判断本轮是否有"实际动作"：签到领取、旅行领奖或派遣。

    用于 success_notify_on_action 策略：纯幂等跳过的轮次（已签到、
    旅行中/限额）不值得推送，避免每日多次运行造成重复骚扰。
    """
    for acc in run.get("accounts", []):
        ck = acc.get("checkin") or {}
        tv = acc.get("travel") or {}
        if ck.get("action") == "clicked":
            return True
        if tv.get("claimed") or tv.get("departed"):
            return True
    return False


def _notify_state_path(cfg):
    return os.path.join(cfg["storage"].get("state_dir", "state"), "notify_state.json")


def _load_notify_state(cfg):
    try:
        p = _notify_state_path(cfg)
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8") as f:
                obj = json.load(f)
            if isinstance(obj, dict):
                return obj
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _daily_push_pending(cfg):
    """每日首跑汇报：True=今天还没推过成功汇报。"""
    return _load_notify_state(cfg).get("last_push_date") != time.strftime("%Y-%m-%d")


def _mark_daily_push(cfg):
    """记录"今天已推过成功汇报"。写失败只记日志，不影响推送流程。"""
    st = _load_notify_state(cfg)
    st["last_push_date"] = time.strftime("%Y-%m-%d")
    try:
        p = _notify_state_path(cfg)
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=2)
    except OSError as e:
        logging.getLogger("wb").warning("notify_state.json 写盘失败：%s", e)


def maybe_notify(run, cfg, log):
    """按配置推送。失败必推；成功推送优先级：
    1. notify_on_success=true        每次成功都推；
    2. success_notify_on_action=true 有实际动作（签到领取/旅行领奖/派遣）才推；
    3. daily_first_run_push=true     每天第一次成功运行必推一条汇报（保证每天至少一条）。
    任一成功推送都会记录"当日已汇报"，供策略 3 判断。"""
    if run.get("mode") == "check_only":
        return
    n = cfg.get("notify") or {}
    if not n.get("enabled"):
        return
    channels = prune_channels(n.get("channels"))
    if not channels:
        log.info("notify.enabled=true 但未配置任何推送渠道，跳过推送")
        return
    reason = None
    if run.get("overall") == "ok":
        always = bool(n.get("notify_on_success"))
        on_action = bool(n.get("success_notify_on_action"))
        daily = bool(n.get("daily_first_run_push"))
        acted = run_has_action(run)
        if always:
            reason = "每次成功播报"
        elif acted and on_action:
            reason = "本轮有实际动作"
        elif daily and _daily_push_pending(cfg):
            reason = "每日首跑汇报"
        if not reason:
            log.info("本轮无实际动作（幂等跳过），按策略不推送")
            return
        log.info("推送原因：%s", reason)
    title = ("✅ WorkBuddy 云端签到" if run.get("overall") == "ok"
             else "❌ WorkBuddy 云端签到异常")
    content = build_report(run)
    derived = os.path.join(cfg["storage"].get("state_dir", "state"), "notify_config.json")
    try:
        os.makedirs(os.path.dirname(derived) or ".", exist_ok=True)
        with open(derived, "w", encoding="utf-8") as f:
            json.dump({"enabled": True, "success_notify": bool(n.get("notify_on_success")),
                       "channels": channels}, f, ensure_ascii=False, indent=2)
    except OSError as e:
        log.warning("推送配置落盘失败，跳过推送：%s", e)
        return
    try:
        import push_message  # 与本脚本同目录
    except ImportError:
        log.warning("未找到 push_message.py，推送能力不可用（不影响签到与退出码）")
        return
    try:
        res = push_message.send_message(title, content,
                                        timeout=int(n.get("timeout", 10)),
                                        config_path=derived)
        for r in res.get("results", []):
            log.info("推送[%s]: %s %s", r.get("channel"), r.get("status"),
                     str(r.get("detail", ""))[:80])
        # 成功推送后记录"当日已汇报"，供 daily_first_run_push 判断
        if run.get("overall") == "ok" and res.get("ok"):
            _mark_daily_push(cfg)
    except Exception as e:  # 推送异常绝不影响签到退出码
        log.warning("推送执行异常（忽略）：%s", e)


# ---------------------------------------------------------------------------
# 内置调度（--loop 常驻模式）
# ---------------------------------------------------------------------------
def next_run_after(now, run_times, jitter_minutes, rand_fn=random.uniform):
    """计算 now 之后下一次执行时间（含随机抖动）。"""
    cands = []
    for t in run_times:
        try:
            h, m = str(t).strip().split(":")
            hh, mm = int(h), int(m)
        except (ValueError, AttributeError):
            continue
        base = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if base <= now:
            base += timedelta(days=1)
        if jitter_minutes and jitter_minutes > 0:
            base += timedelta(seconds=rand_fn(0, jitter_minutes * 60))
        cands.append(base)
    if not cands:
        raise BotError("config", "schedule.run_times 没有合法的 HH:MM 时刻",
                       hint="示例：[\"09:00\", \"14:00\", \"20:00\"]")
    return min(cands)


def loop_mode(cfg, check_only=False, no_travel=False, log=None):
    """常驻调度：按 schedule.run_times 每天多点执行，SIGTERM/SIGINT 优雅退出。"""
    log = log or logging.getLogger("wb")
    sched = cfg["schedule"]
    times = [t for t in (sched.get("run_times") or []) if t]
    jitter = int(sched.get("jitter_minutes", 0) or 0)
    stop = {"flag": False}

    def _handle(signum, _frame):
        stop["flag"] = True

    for s in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(s, _handle)
        except (ValueError, OSError, AttributeError):
            pass

    log.info("进入常驻调度模式：每日 %s（抖动 0-%d 分钟；本地时区 %s）",
             ", ".join(times), jitter, time.tzname[0])
    if sched.get("run_on_start"):
        log.info("run_on_start=true：启动时先立即执行一轮")
        try:
            run = run_once(cfg, check_only, no_travel, log=log)
            maybe_notify(run, cfg, log)
        except BotError as e:
            log.error("启动轮执行失败：%s", e)

    while not stop["flag"]:
        try:
            nxt = next_run_after(datetime.now(), times, jitter)
        except BotError as e:
            log.error("调度配置错误：%s", e)
            return 2
        log.info("下次运行：%s", nxt.strftime("%Y-%m-%d %H:%M:%S"))
        while not stop["flag"]:
            remain = (nxt - datetime.now()).total_seconds()
            if remain <= 0:
                break
            time.sleep(min(5.0, remain))
        if stop["flag"]:
            log.info("收到退出信号，常驻模式结束")
            return 0
        try:
            run = run_once(cfg, check_only, no_travel, log=log)
            maybe_notify(run, cfg, log)
        except BotError as e:
            log.error("本轮执行失败（继续下一轮）：%s", e)
        except Exception as e:  # 任何异常都不终止常驻进程
            log.error("本轮未预期异常（继续下一轮）：%s", e)
    return 0


# ---------------------------------------------------------------------------
# 离线自检（--self-test，不联网、不读令牌）
# ---------------------------------------------------------------------------
def self_test():
    results = []

    def check(name, fn):
        try:
            fn()
            results.append((name, True, ""))
        except Exception as e:  # noqa: BLE001
            results.append((name, False, str(e)[:200]))

    def t_mask():
        assert mask_token("abcdefghijklmnopqrstuvwxyz0123456789") == "abcdef...6789"
        assert mask_token("") == "***"
        assert mask_token(None) == "***"

    def t_balance():
        assert extract_balance({"data": {"total_credits": 1340}}) == 1340
        assert extract_balance({"code": 0, "credit": 100}) is None
        assert extract_balance({"result": {"points_balance": 88}}) == 88

    def t_travel_decision():
        assert travel_decision("arrived", False)[0] == "claim"
        assert travel_decision("idle", False)[0] == "depart"
        assert travel_decision("idle", True)[0] == "none"
        assert travel_decision("traveling", False)[0] == "wait"

    def t_next_run():
        now = datetime(2026, 10, 27, 10, 0, 0)
        assert next_run_after(now, ["09:00"], 0) == datetime(2026, 10, 28, 9, 0, 0)
        assert next_run_after(now, ["23:00", "08:00"], 0) == datetime(2026, 10, 27, 23, 0, 0)

    def t_token():
        assert token_looks_valid("a" * 90 + ".b" * 30 + ".c" * 30)
        assert not token_looks_valid("在此粘贴你导出的长效令牌")
        assert not token_looks_valid("short.token")

    def t_merge():
        m = deep_merge({"a": {"x": 1, "y": 2}, "b": 1}, {"a": {"y": 3}, "_c": 0})
        assert m == {"a": {"x": 1, "y": 3}, "b": 1}

    def t_push_offline():
        import push_message
        tmp = tempfile.mkdtemp(prefix="wbselftest_")
        try:
            r = push_message.send_message("t", "c", config_path=os.path.join(tmp, "none.json"))
            assert r.get("skipped"), r
            assert hmac_style_ok() is True
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def hmac_style_ok():
        import push_message
        import base64 as b64
        import hashlib as hl
        import hmac as hm
        expect = b64.b64encode(hm.new(b"s", b"1700000000\ns", hl.sha256).digest()).decode()
        assert push_message.hmac_sign("s", 1700000000) == expect
        return True

    def t_retry():
        calls = {"n": 0}

        def fn():
            calls["n"] += 1
            if calls["n"] < 3:
                raise BotError("network", "模拟网络抖动", retryable=True)
            return "ok"
        assert with_retries(fn, "t", attempts=3, backoff=0, factor=1,
                            sleep_fn=lambda s: None) == "ok"
        assert calls["n"] == 3

    def t_retry_no():
        calls = {"n": 0}

        def fn():
            calls["n"] += 1
            raise BotError("auth", "鉴权失败", retryable=False)
        try:
            with_retries(fn, "t", attempts=3, backoff=0, factor=1, sleep_fn=lambda s: None)
            raise AssertionError("应当抛出")
        except BotError:
            pass
        assert calls["n"] == 1

    def t_history():
        tmp = tempfile.mkdtemp(prefix="wbselftest_")
        try:
            p = os.path.join(tmp, "history.jsonl")
            append_history(p, {"a": 1}, 100000)
            append_history(p, {"a": 2}, 100000)
            with open(p, "r", encoding="utf-8") as f:
                lines = f.readlines()
            assert len(lines) == 2
            append_history(p, {"a": 3}, 5)  # 触发轮转
            assert os.path.isfile(p + ".old")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def t_config_template():
        obj = deep_merge(CONFIG_TEMPLATE, {})
        assert isinstance(obj["accounts"], list) and obj["accounts"]
        assert obj["endpoints"]["travel_domain"] == DEFAULT_TRAVEL_DOMAIN

    def t_notify_prune():
        ch = prune_channels({"_说明": "x", "dingtalk": {"webhook": "u"}})
        assert list(ch.keys()) == ["dingtalk"]

    def t_env_merge():
        accounts = []
        acc0, _ = normalize_account(
            {"name": "main", "refresh_token": "在此粘贴你导出的长效令牌（一整段很长的字符串，含两个点号）"},
            0, CONFIG_TEMPLATE["endpoints"])
        accounts.append(acc0)
        assert acc0["config_error"], "占位账号应带配置错误"
        good = "a" * 90 + "." + "b" * 30 + "." + "c" * 30
        accounts = merge_env_accounts(
            accounts, [{"name": "main", "refresh_token": good}], CONFIG_TEMPLATE["endpoints"])
        assert accounts[0]["refresh_token"] == good, "环境变量令牌应覆盖占位令牌"
        assert accounts[0]["config_error"] == "", "旧占位错误不应泄漏：%s" % accounts[0]["config_error"]

    def t_push_channel_cfg():
        """回归：send_message 必须把渠道自身的凭据子配置交给构造器（新结构）。"""
        import push_message
        tmp = tempfile.mkdtemp(prefix="wbselftest_")
        try:
            cfgp = os.path.join(tmp, "notify_config.json")
            with open(cfgp, "w", encoding="utf-8") as f:
                json.dump({"enabled": True,
                           "channels": {"wechat": {"pushplus_token": "T0KENT0KEN"}}}, f)
            captured = {}

            def fake_post(url, payload, headers=None, timeout=10):
                captured["url"] = url
                captured["payload"] = payload
                return 200, '{"code":200}'
            orig = push_message.http_post
            push_message.http_post = fake_post
            try:
                r = push_message.send_message("t", "c", config_path=cfgp)
            finally:
                push_message.http_post = orig
            we = [x for x in r["results"] if x.get("channel") == "wechat"][0]
            assert we["status"] == "success", we
            assert captured["url"].startswith("https://www.pushplus.plus/send"), captured
            assert captured["payload"].get("token") == "T0KENT0KEN", "渠道凭据未正确解析"

            # 业务码失败（HTTP 200 但 code=905 未实名）必须记为 failed
            def fake_post_reject(url, payload, headers=None, timeout=10):
                return 200, '{"code":905,"msg":"\u672a\u5b9e\u540d\u8ba4\u8bc1"}'
            push_message.http_post = fake_post_reject
            try:
                r2 = push_message.send_message("t", "c", config_path=cfgp)
            finally:
                push_message.http_post = orig
            we2 = [x for x in r2["results"] if x.get("channel") == "wechat"][0]
            assert we2["status"] == "failed", we2
            assert "905" in str(we2.get("detail", "")), we2

            # 免实名微信渠道：serverchan / wxpusher 凭据与请求形态
            with open(cfgp, "w", encoding="utf-8") as f:
                json.dump({"enabled": True, "channels": {
                    "serverchan": {"send_key": "SCT123"},
                    "wxpusher": {"app_token": "AT_xxx", "uids": ["UID_1"]},
                }}, f)
            calls = []

            def fake_post_multi(url, payload, headers=None, timeout=10):
                calls.append((url, payload))
                return 200, '{"code":1000}'
            push_message.http_post = fake_post_multi
            try:
                r3 = push_message.send_message("t", "c", config_path=cfgp)
            finally:
                push_message.http_post = orig
            by = {x["channel"]: x for x in r3["results"]}
            assert by.get("serverchan", {}).get("status") == "success", by
            assert by.get("wxpusher", {}).get("status") == "success", by
            assert calls[0][0] == "https://sctapi.ftqq.com/SCT123.send", calls[0]
            assert calls[1][1].get("uids") == ["UID_1"], calls[1]
            assert calls[1][0] == "https://wxpusher.zjiecode.com/api/send/message", calls[1]
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def t_daily_push_marker():
        tmp = tempfile.mkdtemp(prefix="wbselftest_")
        try:
            cfg_stub = {"storage": {"state_dir": tmp}}
            assert _daily_push_pending(cfg_stub) is True, "首日应视为待推送"
            _mark_daily_push(cfg_stub)
            assert _daily_push_pending(cfg_stub) is False, "当天推送后不应再触发"
            # 模拟跨天：把记录改回昨天
            st = _load_notify_state(cfg_stub)
            st["last_push_date"] = "2000-01-01"
            p = _notify_state_path(cfg_stub)
            with open(p, "w", encoding="utf-8") as f:
                json.dump(st, f)
            assert _daily_push_pending(cfg_stub) is True, "跨天后应重新触发"
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def t_run_has_action():
        base = {"accounts": [{"name": "m", "checkin": {"action": "skip_already_signed"},
                              "travel": {"claimed": None, "departed": None}}]}
        assert run_has_action(base) is False, "纯幂等跳过不应算动作"
        ck = {"accounts": [{"name": "m", "checkin": {"action": "clicked"}}]}
        assert run_has_action(ck) is True, "签到领取应算动作"
        claimed = {"accounts": [{"name": "m", "checkin": None,
                                 "travel": {"claimed": {"reward_credit": 5}, "departed": None}}]}
        assert run_has_action(claimed) is True, "旅行领奖应算动作"
        departed = {"accounts": [{"name": "m", "checkin": None,
                                  "travel": {"claimed": None, "departed": {"location_id": 1}}}]}
        assert run_has_action(departed) is True, "派遣应算动作"

    check("令牌脱敏 mask_token", t_mask)
    check("余额字段提取 extract_balance", t_balance)
    check("旅行状态机 travel_decision", t_travel_decision)
    check("调度计算 next_run_after", t_next_run)
    check("令牌形态校验 token_looks_valid", t_token)
    check("配置深合并 deep_merge", t_merge)
    check("推送模块离线可用 + 加签算法", t_push_offline)
    check("重试机制（可重试路径）", t_retry)
    check("重试机制（不可重试路径）", t_retry_no)
    check("历史状态轮转 append_history", t_history)
    check("配置模板结构 CONFIG_TEMPLATE", t_config_template)
    check("推送渠道清洗 prune_channels", t_notify_prune)
    check("环境变量账号合并 merge_env_accounts", t_env_merge)
    check("动作判定 run_has_action", t_run_has_action)
    check("每日首跑汇报标记 _daily_push_pending", t_daily_push_marker)
    check("推送渠道凭据解析 t_push_channel_cfg", t_push_channel_cfg)

    ok = all(r[1] for r in results)
    print(json.dumps({
        "status": "ok" if ok else "failed",
        "passed": sum(1 for r in results if r[1]),
        "failed": sum(1 for r in results if not r[1]),
        "items": [{"name": n, "ok": o, "err": e} for n, o, e in results],
    }, ensure_ascii=False, indent=2))
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_arg_parser():
    p = argparse.ArgumentParser(
        prog="wb_checkin_bot",
        description="WorkBuddy 云端签到机器人（Buddy 加油站：签到 / 派猫猫旅行 / 领奖）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="部署与配置说明见项目 README.md；令牌导出：在已登录客户端的电脑上运行 "
               "`python rt_auth.py --export-rt`（WorkBuddy签到助手技能自带）。")
    p.add_argument("--config", help="配置文件路径（默认依次找 ./config.json、./config/config.json）")
    p.add_argument("--once", action="store_true", help="单轮执行全部账号（默认行为）")
    p.add_argument("--loop", action="store_true", help="常驻模式：按 schedule.run_times 每天自动执行")
    p.add_argument("--check-only", "--probe", dest="check_only", action="store_true",
                   help="只读巡检：刷新令牌并查询状态，不领取、不派遣、不推送")
    p.add_argument("--account", help="仅执行指定名称的账号")
    p.add_argument("--no-travel", action="store_true", help="本轮跳过派猫猫旅行")
    p.add_argument("--no-notify", action="store_true", help="本轮跳过消息推送")
    p.add_argument("--location", type=int, choices=[1, 2, 3, 4],
                   help="覆盖所有账号的派遣地点（1咖啡馆/2商场店铺/3健身房/4古镇客栈）")
    p.add_argument("--init-config", nargs="?", const="config.json", default=None,
                   metavar="PATH", help="生成配置模板到指定路径（默认 ./config.json）")
    p.add_argument("--self-test", action="store_true", help="离线自检（不联网、不读令牌）")
    p.add_argument("--verbose", action="store_true", help="输出 DEBUG 日志")
    p.add_argument("--version", action="store_true", help="显示版本号")
    return p


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass
    args = build_arg_parser().parse_args(argv)

    if args.version:
        print("wb_checkin_bot %s" % __version__)
        return 0

    if args.init_config is not None:
        target = args.init_config
        if os.path.exists(target):
            print(json.dumps({"status": "skip", "msg": "文件已存在，不覆盖：%s" % target},
                             ensure_ascii=False))
            return 1
        os.makedirs(os.path.dirname(os.path.abspath(target)) or ".", exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            json.dump(CONFIG_TEMPLATE, f, ensure_ascii=False, indent=2)
        print(json.dumps({"status": "ok", "msg": "配置模板已生成：%s" % target,
                          "next": "编辑该文件填入 refresh_token（导出方法见 README），然后运行 "
                                  "python wb_checkin_bot.py --check-only 验证"},
                         ensure_ascii=False, indent=2))
        return 0

    if args.self_test:
        return self_test()

    try:
        cfg = load_config(args.config)
    except BotError as e:
        print(json.dumps({"status": "config_error", "msg": fmt_error(e)},
                         ensure_ascii=False, indent=2), file=sys.stderr)
        return 2

    # 账号级参数覆盖
    if args.location:
        for acc in cfg["accounts"]:
            if isinstance(acc, dict):
                acc["location"] = args.location

    logfile = setup_logging(cfg["storage"].get("log_dir", "logs"),
                            int(cfg["storage"].get("log_keep_days", 30) or 0),
                            verbose=args.verbose)
    log = logging.getLogger("wb")
    log.info("配置文件：%s | 日志文件：%s", cfg.get("_config_path") or "(仅环境变量注入)", logfile)

    if args.loop:
        return loop_mode(cfg, check_only=args.check_only, no_travel=args.no_travel, log=log)

    try:
        run = run_once(cfg, check_only=args.check_only, no_travel=args.no_travel,
                       only_account=args.account, log=log)
    except BotError as e:
        log.error("执行失败：%s", e)
        print(json.dumps({"status": "error", "msg": fmt_error(e)}, ensure_ascii=False, indent=2))
        return 1

    print(json.dumps(run, ensure_ascii=False, indent=2))
    if not args.no_notify:
        maybe_notify(run, cfg, log)

    if run["overall"] == "config_error":
        return 2
    return 0 if run["overall"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
