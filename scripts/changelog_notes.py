#!/usr/bin/env python3
"""从 CHANGELOG.md 提取指定版本段落，供 GitHub Release 复用。

目的：让「发布说明」只有 CHANGELOG.md 一个事实来源。此前发版是手工把
变更记录复制到 Release 页面，两处必然漂移。

提取规则：
- 段落从 `## [<版本>]` 行开始，到下一个 `## ` 级标题或文件结尾结束；
- 段内的 `### 发布物` 小节会被丢弃：其中的文件名与 SHA-256 由 CI 现场计算，
  写死在 CHANGELOG 里只会过期（见 CHANGELOG 0.3.0 的历史遗留写法）；
- 段首尾的空行会被裁掉。

用法：
    python scripts/changelog_notes.py --version 0.3.0
    python scripts/changelog_notes.py --version Unreleased --file docs/CHANGELOG.md
"""

from __future__ import annotations

import argparse
import os
import re
import sys

# 由 CI 现场生成，不参与提取
DROPPED_SUBSECTIONS = ("发布物",)


def extract_section(text: str, version: str) -> str | None:
    """返回 `## [version]` 段落的正文（不含标题行），找不到返回 None。"""
    lines = text.splitlines()
    pattern = re.compile(r"^##\s*\[" + re.escape(version) + r"\]")
    start = None
    for index, line in enumerate(lines):
        if pattern.match(line):
            start = index + 1
            break
    if start is None:
        return None

    end = len(lines)
    for index in range(start, len(lines)):
        if lines[index].startswith("## "):
            end = index
            break

    return "\n".join(lines[start:end])


def strip_subsections(section: str, names: tuple[str, ...]) -> str:
    """删除指定的 `### <name>` 小节（含其正文），其余内容原样保留。"""
    kept: list[str] = []
    skipping = False
    for line in section.splitlines():
        if line.startswith("### "):
            title = line[4:].strip()
            skipping = any(title == name for name in names)
            if skipping:
                continue
        if not skipping:
            kept.append(line)
    return "\n".join(kept)


def notes_for(version: str, text: str) -> str:
    """提取并清理指定版本的发布说明；版本不存在时抛 LookupError。"""
    section = extract_section(text, version)
    if section is None:
        raise LookupError(f"CHANGELOG 中没有版本 {version}")
    cleaned = strip_subsections(section, DROPPED_SUBSECTIONS)
    return cleaned.strip("\n")


def default_changelog() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.normpath(os.path.join(here, "..", "CHANGELOG.md"))


def main(argv: list[str] | None = None) -> int:
    # Windows 控制台默认 GBK，输出中文与符号前先切到 UTF-8，避免脚本自身崩掉
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="从 CHANGELOG.md 提取指定版本的发布说明")
    parser.add_argument("--version", required=True, help="版本号，不含前缀 v（如 0.3.0 / Unreleased）")
    parser.add_argument("--file", default=default_changelog(), help="CHANGELOG 路径")
    args = parser.parse_args(argv)

    try:
        with open(args.file, encoding="utf-8") as handle:
            text = handle.read()
    except OSError as exc:
        print(f"读取失败：{exc}", file=sys.stderr)
        return 2

    try:
        notes = notes_for(args.version, text)
    except LookupError as exc:
        print(f"{exc}（文件：{args.file}）", file=sys.stderr)
        return 2

    if not notes.strip():
        print(f"版本 {args.version} 的段落为空", file=sys.stderr)
        return 2

    sys.stdout.write(notes + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
