"""池名硬编码自检 —— 代码里不许把 `pool.name` 写死。

为什么要这道闸
--------------
池名是**数据**（`pool` 表一行，用户可在「池设置」里随时改名），不是常量。
代码里一旦写死中文池名，用户改完名界面就跟不上：
2026-11-27 实际踩过 —— 首页「统计口径」写「晨越池」、`pool` 表里却叫「金泽池」，
同一个池两个名字，排查了两轮才发现根因。

正确写法：
  · 前端 → `poolName(key)` / `poolShort(key)`（来源 `/api/pools`）
  · 后端 → `_pool_label(key)`（来源 `pool` 表，带缓存）

本脚本做什么
------------
读 `pool` 表的**全部现存池名**，去 `web/*.js`、`web/*.html`、`server.py` 里找这些名字：
  · JS    —— 剥掉 `//` 行注释与 `/* */` 块注释后仍命中 → 报
  · HTML  —— 剥掉 `<!-- -->` 后仍命中 → 报
  · Python—— 用 tokenize，只看**代码里的字符串常量**，注释与 docstring 放过
行尾带 `# noqa: POOLNAME` 的行显式放行（目前只有 `_norm_pool` 的旧名兼容别名需要）。

用法
----
    python scripts/check_pool_names.py        # 0=干净，1=有硬编码
发版前必跑（与 `scripts/check_single_source.py` 一起）。
"""
import io
import os
import re
import sys
import tokenize

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
# 2026-12-03：本脚本从 备份/retired_scripts 移进 tools。`db` 在 core/ 下，原来指向 HERE
# 会 `No module named db`（移动前就是坏的，只是没人跑）。
if HERE not in sys.path:
    sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "core"))

# 2026-12-03：server.py 已按职责拆到 api/*.py，只扫 server.py 会漏掉全部后端实现。
# 目标 = 后端全部 py + 前端两个文件。
TARGETS = ["server.py"] + ["api/" + os.path.basename(p) for p in
           sorted(__import__("glob").glob(os.path.join(ROOT, "api", "*.py")))] + \
          ["web/app.js", "web/index.html"]
NOQA = "noqa: POOLNAME"

# 除了库里现存的池名，这几个「历史 / 占位」名字也永远不许写进代码。
# 为什么：本地库只有一家企业（池叫「润达池 / 晨越池」），而线上还有一家企业的池
# 就叫「池1 / 池2」—— 只按库里现名扫，这类占位文案在本地是**扫不出来**的
# （2026-11-27 实测：本地干净、线上 `docker exec` 一跑就报 index.html 和自建池卡片）。
HISTORIC = ["池1", "池2", "池3", "池4", "池5", "池6", "池7", "池8", "池9",
            "金泽池", "晨越池", "润达池"]


def pool_names():
    """pool 表里的全部池名（去重）。"""
    import db
    rows = db.rows("SELECT DISTINCT name FROM pool WHERE name IS NOT NULL AND name <> ''")
    return sorted({str(r["name"]).strip() for r in rows if str(r["name"]).strip()})


def _strip_block_comments(js: str) -> str:
    return re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), js, flags=re.S)


def _cut_line_comment(line: str) -> str:
    """去掉行尾 `//` 注释；引号（含反引号）里的 `//` 不算注释。"""
    quote = None
    i = 0
    while i < len(line) - 1:
        ch = line[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in "\"'`":
            quote = ch
        elif ch == "/" and line[i + 1] == "/":
            return line[:i]
        i += 1
    return line


def scan_js(path: str, names: list[str]) -> list[tuple[int, str, str]]:
    text = io.open(path, encoding="utf-8", errors="ignore").read()
    text = _strip_block_comments(text)
    out = []
    for no, line in enumerate(text.splitlines(), 1):
        if NOQA in line:
            continue
        code = _cut_line_comment(line)
        for n in names:
            if n in code:
                out.append((no, n, code.strip()[:110]))
                break
    return out


def scan_html(path: str, names: list[str]) -> list[tuple[int, str, str]]:
    text = io.open(path, encoding="utf-8", errors="ignore").read()
    # 注释整体删掉（保留换行以便行号仍对得上）
    text = re.sub(r"<!--.*?-->", lambda m: "\n" * m.group(0).count("\n"), text, flags=re.S)
    out = []
    for no, line in enumerate(text.splitlines(), 1):
        if NOQA in line:
            continue
        for n in names:
            if n in line:
                out.append((no, n, line.strip()[:110]))
                break
    return out


def scan_py(path: str, names: list[str]) -> list[tuple[int, str, str]]:
    """只看代码里的字符串常量；注释与三引号 docstring 放过。"""
    raw = io.open(path, "rb")
    src_lines = io.open(path, encoding="utf-8", errors="ignore").read().splitlines()
    out = []
    try:
        for tok in tokenize.tokenize(raw.readline):
            if tok.type != tokenize.STRING:
                continue
            s = tok.string
            if s.startswith('"""') or s.startswith("'''"):
                continue          # docstring / 多行说明
            if NOQA in src_lines[tok.start[0] - 1]:
                continue
            for n in names:
                if n in s:
                    out.append((tok.start[0], n, s[:110].replace("\n", " ")))
                    break
    finally:
        raw.close()
    return out


def main() -> int:
    try:
        names = sorted(set(pool_names()) | set(HISTORIC))
    except Exception as e:
        print(f"✗ 读不到 pool 表，无法自检（{e}）")
        return 2
    print(f"池名（pool 表现存 + 历史占位）：{' / '.join(names)}")

    hits = []
    for rel in TARGETS:
        path = os.path.join(ROOT, rel)
        if not os.path.exists(path):
            continue
        if rel.endswith(".py"):
            found = scan_py(path, names)
        elif rel.endswith(".html"):
            found = scan_html(path, names)
        else:
            found = scan_js(path, names)
        hits += [(rel, no, n, ctx) for no, n, ctx in found]

    if not hits:
        print(f"✓ 干净：{len(TARGETS)} 个文件里没有写死的池名")
        return 0

    print(f"\n✗ 发现 {len(hits)} 处写死的池名（应改用 poolName() / _pool_label()）：")
    for rel, no, n, ctx in hits:
        print(f"  {rel}:{no}  「{n}」  {ctx}")
    print("\n提示：确实需要保留旧名兼容的，行尾加 `# noqa: POOLNAME` 并写明原因。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
