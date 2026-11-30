# -*- coding: utf-8 -*-
"""config_loader.py —— YAML 子集解析器（零第三方依赖）。

支持：注释(#)、嵌套映射(缩进)、块列表(- 标量)、行内列表([a, b])、
标量(str/int/float/bool/null)、引号字符串。不支持 list-of-dicts（providers.yaml
已设计为嵌套映射规避）。加载 config.yaml / providers.yaml 统一走 load_config()。
"""
from __future__ import annotations
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_NUM = re.compile(r"^-?\d+(\.\d+)?$")
_LIST = re.compile(r"^\[(.*)\]$")


def _scalar(tok: str):
    tok = tok.strip()
    if tok == "" or tok == "~" or tok.lower() == "null":
        return None
    if (tok[0] == tok[-1] == '"') or (tok[0] == tok[-1] == "'"):
        return tok[1:-1]
    if tok.lower() in ("true", "yes", "on"):
        return True
    if tok.lower() in ("false", "no", "off"):
        return False
    if _NUM.match(tok):
        return float(tok) if "." in tok else int(tok)
    m = _LIST.match(tok)
    if m:
        inner = m.group(1).strip()
        if not inner:
            return []
        return [_scalar(p) for p in _split_top(inner)]
    return tok


def _split_top(s: str) -> list[str]:
    """按逗号切分，忽略括号/引号内逗号。"""
    parts, buf, depth, quote = [], [], 0, None
    for ch in s:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            buf.append(ch)
        elif ch in "[(":
            depth += 1
            buf.append(ch)
        elif ch in "])":
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf))
    return [p for p in (x.strip() for x in parts) if p != ""]


def _strip_comment(line: str) -> str:
    out, quote = [], None
    for i, ch in enumerate(line):
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            out.append(ch)
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            break
        else:
            out.append(ch)
    return "".join(out).rstrip()


def _parse_block(lines: list[tuple[int, str]], pos: int, indent: int) -> tuple[object, int]:
    """递归解析一个映射/列表块。lines: [(缩进, 内容)], 返回(值, 下一位置)。"""
    # 列表块？
    if pos < len(lines) and lines[pos][1].startswith("- ") and lines[pos][0] == indent:
        items = []
        while pos < len(lines) and lines[pos][0] == indent and lines[pos][1].startswith("- "):
            items.append(_scalar(lines[pos][1][2:]))
            pos += 1
        return items, pos
    mapping = {}
    while pos < len(lines):
        ind, text = lines[pos]
        if ind < indent:
            break
        if ind > indent:
            raise ValueError(f"意外缩进: '{text}'")
        if ":" not in text:
            raise ValueError(f"缺冒号: '{text}'")
        key, _, rest = text.partition(":")
        key = _scalar(key)
        pos += 1
        if rest.strip():
            mapping[key] = _scalar(rest)
        else:
            if pos < len(lines) and lines[pos][0] > indent:
                val, pos = _parse_block(lines, pos, lines[pos][0])
                mapping[key] = val
            elif pos < len(lines) and lines[pos][0] == indent and lines[pos][1].startswith("- "):
                # 列表项与键同级（YAML 允许），且同级不可能是兄弟键（兄弟键不以 - 开头）
                val, pos = _parse_block(lines, pos, indent)
                mapping[key] = val
            else:
                mapping[key] = None
    return mapping, pos


def load_yaml(path: Path) -> dict:
    lines = []
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        text = _strip_comment(raw)
        if not text.strip():
            continue
        if text.strip() in ("---", "..."):
            continue
        indent = len(text) - len(text.lstrip(" "))
        lines.append((indent, text.strip()))
    if not lines:
        return {}
    val, _ = _parse_block(lines, 0, lines[0][0])
    return val if isinstance(val, dict) else {"_root": val}


def load_config(root: Path | None = None) -> dict:
    root = root or ROOT
    cfg = load_yaml(root / "config.yaml")
    providers_file = cfg.get("providers_file", "providers.yaml")
    ppath = root / providers_file
    if ppath.exists():
        pcfg = load_yaml(ppath)
        cfg["_providers"] = pcfg.get("providers", {})
    else:
        cfg["_providers"] = {}
    return cfg


if __name__ == "__main__":
    import json, sys
    cfg = load_config()
    print(json.dumps(cfg, ensure_ascii=False, indent=2, default=str))
    sys.exit(0)
