# -*- coding: utf-8 -*-
"""版本号唯一源 → 传播（2026-11-16）

问题：版本号以前手写在 6 个地方（server.py / 页面标题 / 页脚 / compose / deploy.sh /
安装脚本），发一版要挨个改，漏一个就漂。已实测踩过：镜像 1.2.14 了，deploy.sh 还在找
`htcc-1.2.0.tar`，一跑就报「找不到包」。

现在只有一个源：根目录 `version.txt`（内容就一行，如 `1.2.16`）。
其他位置全部由本脚本写入，**不要手改**。

用法：
    python tools/set_version.py 1.2.17     # 改源并传播
    python tools/set_version.py --check    # 只检查是否一致，不改（退出码 1 = 不一致）
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = ROOT / "version.txt"


def read_version() -> str:
    try:
        text = VERSION_FILE.read_text(encoding="utf-8").strip()
    except Exception:
        return ""
    return text if re.fullmatch(r"\d+\.\d+\.\d+", text) else ""


def target_files(version: str) -> list[tuple[Path, str, str]]:
    """[(文件, 旧内容正则, 新内容)] —— 每处只替换版本号本身，不碰其他内容。"""
    return [
        # 2026-12-10：server.py 的 APP_VERSION 已改成 `APP_VERSION = version`（启动时读 version.txt），
        # 不再需要本脚本写死 —— 写进去反而破坏「只有一个源」的约定。
        (ROOT / "web" / "index.html",
         r"合同催收管理系统 \d+\.\d+\.\d+",
         f"合同催收管理系统 {version}"),
        (ROOT / "web" / "index.html",
         r'id="foot-version">v\d+\.\d+\.\d+<',
         f'id="foot-version">v{version}<'),
        (ROOT / "deploy" / "docker-compose.yml",
         r"\$\{APP_IMAGE:-htcs:\d+\.\d+\.\d+\}",
         f"${{APP_IMAGE:-htcs:{version}}}"),
        (ROOT / "deploy" / "deploy.sh",
         r'APP_IMAGE="\$\{APP_IMAGE:-htcs:\d+\.\d+\.\d+\}"',
         f'APP_IMAGE="${{APP_IMAGE:-htcs:{version}}}"'),
    ]


def current_in(path: Path, pattern: str) -> str:
    try:
        m = re.search(pattern, path.read_text(encoding="utf-8"))
    except Exception:
        return ""
    return m.group(0) if m else ""


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    check_only = "--check" in sys.argv

    if args:
        new_version = args[0].strip()
        if not re.fullmatch(r"\d+\.\d+\.\d+", new_version):
            print(f"版本号格式不对：{new_version}（应为 x.y.z）")
            return 2
        VERSION_FILE.write_text(new_version + "\n", encoding="utf-8")
    version = read_version()
    if not version:
        print("version.txt 缺失或格式不对")
        return 2

    bad = 0
    for path, pattern, _new in target_files(version):
        # 镜像里不含 deploy/（.dockerignore 排除），容器内检查时跳过而不是报错
        if not path.exists():
            print(f"  - {path.name}：不在当前环境，跳过")
            continue
        hit = current_in(path, pattern)
        if not hit:
            print(f"  ✗ {path.relative_to(ROOT)}：找不到版本号位置（正则不匹配）")
            bad += 1
        elif check_only:
            ok = version in hit
            print(f"  {'✓' if ok else '✗'} {path.relative_to(ROOT)}：{hit}")
            bad += 0 if ok else 1
        else:
            if version in hit:
                print(f"  = {path.relative_to(ROOT)}：已是最新")
                continue
            text = path.read_text(encoding="utf-8")
            path.write_text(re.sub(pattern, _new, text), encoding="utf-8")
            print(f"  → {path.relative_to(ROOT)}：已更新")

    if bad:
        print(f"\n{bad} 处不一致")
        return 1
    print(f"\n版本一致：{version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
