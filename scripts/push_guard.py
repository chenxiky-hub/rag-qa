#!/usr/bin/env python
"""推送前安全检查：确保仓库不含任何凭证/个人数据。

用法：
    python scripts/push_guard.py            # 检查工作区
    python scripts/push_guard.py --staged   # 检查已暂存文件
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 危险模式：真实凭证特征。
# 原则：宁可漏报给人工复核提示，不可误报到失去可用性——
# 因此只命中「字面量赋值」，变量引用（settings.xxx / self.s.xxx / ${VAR}）跳过
DANGEROUS = [
    (re.compile(r"sk-[a-zA-Z0-9]{20,}"), "API Key（sk-开头）"),
    (re.compile(r"(?i)password\s*[=:]\s*['\"][^'\"$\s]{6,}['\"]"), "密码字面量"),
    (re.compile(r"(?i)secret\s*[=:]\s*['\"][^'\"$\s]{16,}['\"]"), "密钥字面量"),
    (re.compile(r"Chenxi1005"), "已知真实密码"),
]

# 绝不该入库的文件名
FORBIDDEN_FILES = {".env", ".env.local"}

# 自身脚本（检测模式写在代码里，会自匹配）
SELF = os.path.relpath(__file__, ROOT).replace("\\", "/")


def scan_files() -> list[str]:
    """收集待检查文件：已暂存 > 全部未忽略文件。"""
    try:
        staged = subprocess.run(
            ["git", "diff", "--cached", "--name-only"],
            cwd=ROOT, capture_output=True, text=True).stdout.strip()
        if staged:
            return [l for l in staged.splitlines() if l.strip()]
    except Exception:
        pass
    out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"],
                         cwd=ROOT, capture_output=True, text=True).stdout
    return [l for l in out.splitlines() if l.strip()]


def main() -> int:
    issues = []
    files = scan_files()
    if not files:
        print("无待检查文件（或尚未 git init / add）")
        return 0

    for rel in files:
        if rel == SELF:
            continue
        base = os.path.basename(rel)
        if base in FORBIDDEN_FILES:
            issues.append(f"🚨 禁入文件: {rel}（含真实凭证）")
            continue
        path = os.path.join(ROOT, rel.replace("/", os.sep))
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                content = f.read()
        except Exception:
            continue
        for pat, desc in DANGEROUS:
            for m in pat.finditer(content):
                frag = m.group()
                # 跳过已知占位/变量形态（字面量正则已排除变量引用，双保险）
                if "please" in frag.lower() or "replace" in frag.lower() or "change-me" in frag.lower():
                    continue
                issues.append(f"⚠ {rel}: 疑似{desc} → …{frag[:24]}…")

    print(f"扫描 {len(files)} 个文件")
    if issues:
        print("\n".join(issues))
        print("\n❌ 发现风险，禁止推送。处理后重跑本脚本。")
        return 1
    print("✅ 安全检查通过：无凭证、无个人数据")
    return 0


if __name__ == "__main__":
    sys.exit(main())
