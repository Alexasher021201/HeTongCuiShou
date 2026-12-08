# -*- coding: utf-8 -*-
"""入参校验（2026-12-07）

为什么不用 jsonschema 库：本系统零第三方依赖是硬约束（`Dockerfile` 只装标准库）。
为什么必须校验：模型的输出是**不可信输入**。不校验的典型事故是
「多传了一个 `override_amount` 字段 → 恰好和既有接口某个可选参数同名 → 静默生效」。
所以这里比"能跑"多走一步：**多余字段一律报错，不忽略**。

支持的关键字（够用就停，不追求完备）
----------------------------------
type(object/string/integer/number/boolean/array) · required · properties
enum · minimum · maximum · minLength · maxLength · pattern · minItems · maxItems
items(type) · default（缺省填入，写进返回的 value）
"""
from __future__ import annotations

import re

_TYPES = {"object", "string", "integer", "number", "boolean", "array"}


def validate(schema: dict, args: dict, *, path: str = "") -> tuple[dict, list[str]]:
    """校验并归一。返回 (清洗后的参数, 错误列表)。错误非空时不要执行。"""
    errs: list[str] = []
    if not isinstance(args, dict):
        return {}, [f"{path or 'args'} 必须是对象"]
    if (schema or {}).get("type") != "object":
        return dict(args), []
    props: dict = schema.get("properties") or {}
    out: dict = {}

    # ① 多余字段：报错而不是忽略。模型多半是记错了参数名，忽略等于让它以为自己成功了。
    for k in args:
        if k not in props:
            errs.append(f"不认识的参数：{k}（可用：{', '.join(sorted(props)) or '无'}）")

    # ② 必填
    for k in schema.get("required") or []:
        v = args.get(k)
        if v is None or (isinstance(v, str) and not v.strip()):
            errs.append(f"缺少必填参数：{k}")

    # ③ 逐字段
    for k, spec in props.items():
        if k not in args:
            if "default" in spec:
                out[k] = spec["default"]
            continue
        v = args[k]
        if v is None:
            continue
        if isinstance(v, str):
            v = v.strip()
            if not v:
                continue
        out[k] = _one(k, spec, v, errs)
    return out, errs


def _one(name: str, spec: dict, v, errs: list[str]):
    t = spec.get("type")
    if t and t not in _TYPES:
        return v
    if t == "string":
        if not isinstance(v, str):
            v = str(v)
        if "maxLength" in spec and len(v) > int(spec["maxLength"]):
            errs.append(f"{name} 太长（上限 {spec['maxLength']} 字）")
            return v[: int(spec["maxLength"])]
        if "minLength" in spec and len(v) < int(spec["minLength"]):
            errs.append(f"{name} 太短（至少 {spec['minLength']} 字）")
        pat = spec.get("pattern")
        if pat and not re.search(pat, v):
            errs.append(f"{name} 格式不对（应匹配 {pat}）")
    elif t in ("integer", "number"):
        try:
            fv = float(v)
        except (TypeError, ValueError):
            errs.append(f"{name} 必须是数字")
            return v
        if t == "integer":
            if fv != int(fv):
                errs.append(f"{name} 必须是整数")
            v = int(fv)
        else:
            v = fv
        if "minimum" in spec and v < spec["minimum"]:
            errs.append(f"{name} 不能小于 {spec['minimum']}")
        if "maximum" in spec and v > spec["maximum"]:
            errs.append(f"{name} 不能大于 {spec['maximum']}")
    elif t == "boolean":
        if isinstance(v, str):
            v = v.strip().lower() in ("1", "true", "yes", "y", "是")
        else:
            v = bool(v)
    elif t == "array":
        if not isinstance(v, list):
            errs.append(f"{name} 必须是数组")
            return v
        if "minItems" in spec and len(v) < int(spec["minItems"]):
            errs.append(f"{name} 至少 {spec['minItems']} 项")
        if "maxItems" in spec and len(v) > int(spec["maxItems"]):
            errs.append(f"{name} 最多 {spec['maxItems']} 项")
            v = v[: int(spec["maxItems"])]
        it = (spec.get("items") or {}).get("type")
        if it == "string":
            v = [str(x).strip() for x in v]
        elif it == "integer":
            v = [int(float(x)) for x in v if str(x).strip() != ""]
    if spec.get("enum") is not None and v not in spec["enum"]:
        errs.append(f"{name} 只能是 {spec['enum']} 之一（收到 {v}）")
    return v
