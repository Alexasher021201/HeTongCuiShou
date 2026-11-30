# -*- coding: utf-8 -*-
"""附件存储抽象（2026-10-30）：本地磁盘 ↔ 腾讯云 COS

为什么要这一层
--------------
原来附件直接 `Path.write_bytes()` 落到 `附件/<合同>/`。上云后要改成对象存储，
如果散落在各处直接调，以后换存储（COS→OSS、加 CDN）要改十几处。

现在统一走这里：**配置了 COS 就走 COS，没配置自动回落本地磁盘**，
业务代码不用关心文件到底在哪。

配置（环境变量，不写进代码/仓库）
--------------------------------
    HTCS_COS_BUCKET   cuishouguanlixitong-1384488704
    HTCS_COS_REGION   ap-guangzhou
    HTCS_COS_SECRET_ID / HTCS_COS_SECRET_KEY
    HTCS_COS_PREFIX   htcs/附件        （默认值）

对象键：`<PREFIX>/<合同编号>/<文件名>`，与本地 `附件/<合同>/<文件名>` 一一对应，
所以迁移时只要「本地路径 → key」一次映射，历史文件不用改数据库。

删除语义（2026-11-24 16:09 本地实测更正）：当前密钥 **Put/Get/Head/Delete/List 五项全通**，
   `delete()` 会**真删桶内对象**（HEAD 200 → DELETE 204 → HEAD 404）。
   历史注释「密钥没有 DeleteObject 权限、只能删记录留孤儿」**已作废**，别再按它判断。
   对象仍可能因外部原因成为孤儿（直连桶上传、记录被整行删除等），
   由 check_orphans.py 扫描，人工清理。
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# 本地磁盘根目录（与 server.ATTACH_DIR 保持同一位置）
LOCAL_DIR = Path(__file__).resolve().parent.parent / "附件"


def cfg() -> dict | None:
    """COS 配置齐了返回 dict，否则 None（回落本地）。"""
    bucket = os.environ.get("HTCS_COS_BUCKET", "").strip()
    region = os.environ.get("HTCS_COS_REGION", "").strip()
    sid = os.environ.get("HTCS_COS_SECRET_ID", "").strip()
    skey = os.environ.get("HTCS_COS_SECRET_KEY", "").strip()
    if not (bucket and region and sid and skey):
        return None
    return {
        "bucket": bucket,
        "region": region,
        "sid": sid,
        "skey": skey,
        "prefix": os.environ.get("HTCS_COS_PREFIX", "htcs/附件").strip("/"),
        "host": f"{bucket}.cos.{region}.myqcloud.com",
    }


def enabled() -> bool:
    return cfg() is not None


def key_of(cid: str, fname: str, company_id: str = "") -> str:
    c = cfg()
    prefix = c["prefix"] if c else "htcs/附件"
    # 2026-11-21：目录键从「纯合同编号」改为「企业 id + 合同编号」。
    # 编号允许跨企业重复，纯编号会让两家企业同编号合同的附件互串（P1）。
    # company_id 传空时保持旧行为（纯编号），供无企业上下文的调用兜底。
    base = f"{_safe(company_id)}/{_safe(cid)}" if company_id else _safe(cid)
    return f"{prefix}/{base}/{fname}"


def _safe(s: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(s or "")).strip()
    return s or "未命名"


def local_path(cid: str, fname: str, company_id: str = "") -> Path:
    # 与 key_of 同口径：企业 id 前缀 + 合同编号（跨企业同编号不互串）。
    base = Path(_safe(company_id)) / _safe(cid) if company_id else Path(_safe(cid))
    return LOCAL_DIR / base / fname


# ---------------------------------------------------------------- COS 签名
def _auth(c: dict, method: str, path: str, ttl: int = 600) -> str:
    now = int(time.time())
    kt = f"{now - 60};{now + ttl}"
    sk = hmac.new(c["skey"].encode(), kt.encode(), hashlib.sha1).hexdigest()
    hs = f"{method.lower()}\n{path}\n\nhost={c['host']}\n"
    sts = f"sha1\n{kt}\n{hashlib.sha1(hs.encode()).hexdigest()}\n"
    sig = hmac.new(sk.encode(), sts.encode(), hashlib.sha1).hexdigest()
    return (f"q-sign-algorithm=sha1&q-ak={c['sid']}&q-sign-time={kt}&q-key-time={kt}"
            f"&q-header-list=host&q-url-param-list=&q-signature={sig}")


# ---------------------------------------------------------------- 写 / 读 / 删
def put(cid: str, fname: str, data: bytes, company_id: str = "") -> dict:
    """存一个文件。返回 {mode, key/path, bytes}。

    2026-11-23 修：server 两个写路径都传了第 4 个参数 company_id，但本函数
    一直是 3 参 → 上传直接 TypeError（附件上传功能实际是坏的）。补上参数并透传给 key_of。
    """
    c = cfg()
    if c is None:
        p = local_path(cid, fname, company_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return {"mode": "local", "path": p, "bytes": len(data)}

    key = "/" + key_of(cid, fname, company_id)
    # 2026-11-18：上传时就把 Content-Disposition 写进对象元数据。
    # 不写的话 COS 读回来默认 `attachment`，浏览器点开就变成下载，
    # 应用侧设的 inline 会被 COS 的响应头覆盖（实测 2026-11-18）。
    # 用 filename* 的 UTF-8 编码形式，中文名在保存时不会乱码。
    disp = "inline; filename*=UTF-8''" + urllib.parse.quote(fname)
    req = urllib.request.Request(
        f"https://{c['host']}{urllib.parse.quote(key)}", data=data, method="PUT",
        headers={"Host": c["host"], "Authorization": _auth(c, "PUT", key),
                 "Content-Type": "application/pdf",
                 "Content-Disposition": disp})
    with urllib.request.urlopen(req, timeout=60) as r:
        if r.status not in (200, 204):
            raise RuntimeError(f"COS 上传失败 HTTP {r.status}")
    return {"mode": "cos", "key": key_of(cid, fname, company_id), "bytes": len(data)}


def exists(cid: str, fname: str, company_id: str = "") -> bool:
    c = cfg()
    if c is None:
        return local_path(cid, fname, company_id).is_file()
    key = "/" + key_of(cid, fname, company_id)
    req = urllib.request.Request(
        f"https://{c['host']}{urllib.parse.quote(key)}", method="HEAD",
        headers={"Host": c["host"], "Authorization": _auth(c, "HEAD", key)})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status == 200
    except urllib.error.HTTPError as e:
        return False if e.code == 404 else False


def presign(cid: str, fname: str, company_id: str = "", ttl: int = 900) -> str:
    """生成一个短期下载链接（COS 桶是私有读，必须签名）。

    2026-11-23 修：server 第三个位置参数传的是 company_id（企业隔离），
    旧签名把它当 ttl → 签名过期时间变成企业 id 字符串，链接不可用。
    """
    c = cfg()
    if c is None:
        return ""
    key = "/" + key_of(cid, fname, company_id)
    return f"https://{c['host']}{urllib.parse.quote(key)}?{_auth(c, 'GET', key, ttl)}"


def fetch(cid: str, fname: str, company_id: str = "") -> bytes:
    """取回对象内容（给"应用代转"用）。

    2026-11-18：原来预览靠 302 跳预签名 URL，把响应头交给 COS —— 实测 COS 会回
    `Content-Disposition: attachment`，浏览器照样下载（用户实报「打开还是下载」）。
    现在改成服务端把字节拉回来，由我们自己发响应头，预览行为不再依赖 COS。
    """
    c = cfg()
    if c is None:
        return local_path(cid, fname, company_id).read_bytes()
    url = presign(cid, fname, company_id)
    with urllib.request.urlopen(urllib.request.Request(url), timeout=120) as r:
        return r.read()


def delete(cid: str, fname: str, company_id: str = "") -> tuple[bool, str]:
    """删文件。COS 下若密钥无删除权限 → 返回 (False, 原因)，由调用方决定是否只删记录。"""
    c = cfg()
    if c is None:
        p = local_path(cid, fname, company_id)
        try:
            if p.is_file():
                p.unlink()
            return True, ""
        except OSError as e:
            return False, f"本地删除失败：{e}"

    key = "/" + key_of(cid, fname, company_id)
    req = urllib.request.Request(
        f"https://{c['host']}{urllib.parse.quote(key)}", method="DELETE",
        headers={"Host": c["host"], "Authorization": _auth(c, "DELETE", key)})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return (r.status in (200, 204), "" if r.status in (200, 204) else f"HTTP {r.status}")
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}（密钥无删除权限时属正常，记录已删，对象留在桶里）"


def list_objects(prefix: str | None = None, max_keys: int = 1000) -> list[dict]:
    """列出桶内对象（孤儿检测用）。需要 ListBucket 权限。"""
    c = cfg()
    if c is None:
        out = []
        for p in LOCAL_DIR.rglob("*"):
            if p.is_file():
                out.append({"key": str(p.relative_to(LOCAL_DIR)).replace("\\", "/"),
                            "size": p.stat().st_size})
        return out
    pf = (prefix or c["prefix"]).rstrip("/") + "/"
    url = f"https://{c['host']}/?prefix={urllib.parse.quote(pf)}&max-keys={max_keys}"
    req = urllib.request.Request(url, headers={"Host": c["host"], "Authorization": _auth(c, "GET", "/")})
    with urllib.request.urlopen(req, timeout=30) as r:
        xml = r.read().decode("utf-8", "replace")
    keys = re.findall(r"<Key>(.*?)</Key>", xml)
    sizes = re.findall(r"<Size>(\d+)</Size>", xml)
    return [{"key": k, "size": int(s)} for k, s in zip(keys, sizes) if not k.endswith("/")]
