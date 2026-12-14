# -*- coding: utf-8 -*-
"""企业微信登录（2026-12-11）

两种入口，一套回调：
  · 企微客户端内打开 → `snsapi_base` 静默授权（不弹扫码，直接带 code 回来）
  · 普通浏览器     → `wwlogin/sso/login` 扫码（CorpApp）
两者回调都带 code，用 `auth/getuserinfo` 换 userid，再按 `account == userid` 对本地账号。

身份口径（用户 2026-12-11）：
  · 企微 userid **就是**账号名（account），不按手机号、不按姓名模糊匹配；
  · 首次登录自动建号，角色先给**超管**（后续在「系统与设置 → 权限分配」里手工改）；
  · 建号后 status=active，可以直接用。

配置放 `runtime/config.json` 的 `wx` 段（该目录在 .gitignore 里，secret 不入库）：
    "wx": {"corp_id": "...", "agent_id": "1000006", "secret": "...",
           "default_company": "jinze"}
"""
from __future__ import annotations

import json
import secrets
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CFG_FILE = ROOT / "runtime" / "config.json"

_STATE_TTL = 600                     # 授权链接 10 分钟内有效
_states: dict[str, float] = {}       # state → 过期时间（进程内即可，单机部署）
_tok = {"v": "", "exp": 0.0}         # access_token 缓存（企微限频，必须缓存）


def cfg() -> dict:
    try:
        d = json.loads(CFG_FILE.read_text(encoding="utf-8")) or {}
        return d.get("wx") or {}
    except Exception:
        return {}


def enabled() -> bool:
    c = cfg()
    return bool(c.get("corp_id") and c.get("agent_id") and c.get("secret"))


def _http_json(url: str, timeout: int = 10) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def access_token(force: bool = False) -> str:
    """企业微信 access_token（缓存到过期前 5 分钟）。"""
    c = cfg()
    now = time.time()
    if not force and _tok["v"] and _tok["exp"] > now:
        return _tok["v"]
    q = urllib.parse.urlencode({"corpid": c["corp_id"], "corpsecret": c["secret"]})
    d = _http_json("https://qyapi.weixin.qq.com/cgi-bin/gettoken?" + q)
    if int(d.get("errcode") or 0) != 0:
        raise RuntimeError(f"企业微信 gettoken 失败：{d.get('errmsg')}")
    _tok.update(v=d["access_token"], exp=now + int(d.get("expires_in") or 7200) - 300)
    return d["access_token"]


def new_state() -> str:
    """一次性 state（防伪造回调 / 登录 CSRF），10 分钟过期。"""
    s = secrets.token_urlsafe(16)
    now = time.time()
    for k in [k for k, e in _states.items() if e < now]:
        _states.pop(k, None)
    _states[s] = now + _STATE_TTL
    return s


def check_state(s: str) -> bool:
    exp = _states.pop(str(s or ""), 0)
    return bool(exp) and exp > time.time()


def build_url(redirect_uri: str, state: str, in_wxwork: bool) -> str:
    """按入口生成授权链接。"""
    c = cfg()
    q = {"appid": c["corp_id"], "redirect_uri": redirect_uri, "state": state}
    if in_wxwork:
        q.update({"response_type": "code", "scope": "snsapi_base"})
        return ("https://open.weixin.qq.com/connect/oauth2/authorize?"
                + urllib.parse.urlencode(q) + "#wechat_redirect")
    q.update({"login_type": "CorpApp", "agentid": c["agent_id"]})
    return "https://login.work.weixin.qq.com/wwlogin/sso/login?" + urllib.parse.urlencode(q)


def code_to_user(code: str) -> dict:
    """code → {userid, name}。失败抛 RuntimeError（调用方转成登录页提示）。"""
    tok = access_token()
    q = urllib.parse.urlencode({"access_token": tok, "code": code})
    d = _http_json("https://qyapi.weixin.qq.com/cgi-bin/auth/getuserinfo?" + q)
    if int(d.get("errcode") or 0) != 0:
        raise RuntimeError(f"换取企业微信身份失败：{d.get('errmsg')}")
    uid = str(d.get("userid") or d.get("UserId") or "").strip()
    if not uid:
        raise RuntimeError("企业微信没有返回 userid（外部联系人不能登录本系统）")
    name = ""
    try:
        q2 = urllib.parse.urlencode({"access_token": tok, "userid": uid})
        u = _http_json("https://qyapi.weixin.qq.com/cgi-bin/user/get?" + q2)
        name = str(u.get("name") or "").strip()
    except Exception:
        pass                                  # 姓名拿不到不影响登录，用 userid 兜底
    return {"userid": uid, "name": name}


def ensure_user(userid: str, name: str = "") -> dict:
    """userid → 本地账号；没有就建一个（角色先给超管，status=active）。"""
    import users as U

    u = U.find_by_account(userid)
    if u:
        return u
    c = cfg()
    # 企微登录不走口令，但表里 pass_hash 是 NOT NULL —— 给一串随机值，等于"没有可用密码"
    h, salt = U.hash_password(secrets.token_urlsafe(24))
    return U.upsert({
        "account": userid,
        "name": name or userid,
        "role": U.ROLE_SUPER,                  # 用户口径：先都给超管，后续手工调整
        "status": U.ST_ACTIVE,
        "company_id": str(c.get("default_company") or "").strip(),
        "owner_key": name or userid,
        "pass_hash": h,
        "salt": salt,
    })
