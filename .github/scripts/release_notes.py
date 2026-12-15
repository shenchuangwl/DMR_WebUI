#!/usr/bin/env python3
"""从 CHANGELOG.md 取出某个版本的发布说明，或检查 CHANGELOG.md 的格式。只用标准库。

用法（在仓库根目录）::

    python .github/scripts/release_notes.py --check
    python .github/scripts/release_notes.py --version v1.2.0 --out release-notes.md [--repo owner/name]

格式约定（Keep a Changelog）：
- 版本小节标题是 ``## [X.Y.Z] - YYYY-MM-DD``；另有一个 ``## [未发布]``（或 ``## [Unreleased]``），放在最前面。
- 已发布的版本按版本号从新到旧排列，不重复；每个版本至少有一条以 ``- `` 开头的条目。
- 版本小节里的分类用 ``### 新增`` / ``### 优化`` / ``### 修正`` / ``### 其他``（也接受 ``移除``、``安全``、``说明``）。
- 文末的链接定义（``[1.0.0]: https://…``）不计入任何版本的说明；版本小节里的链接定义随该版本保留。
- 代码块（```` ``` ```` 或 ``~~~``）里的行不当作标题或分类。
"""
from __future__ import annotations

import argparse
import datetime as _dt
import re
import sys
from pathlib import Path

UNRELEASED = ("未发布", "Unreleased")
CATEGORIES = ("新增", "优化", "修正", "移除", "安全", "其他", "说明")
_HEADING = re.compile(r"^## \[(?P<name>[^\]]+)\](?:\s+-\s+(?P<date>\S+))?\s*$")
_VERSION = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_CATEGORY = re.compile(r"^### (?P<name>.+?)\s*$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_LEVEL2 = re.compile(r"^##(?!#)")  # 任何二级标题，包括漏了空格的 ##[1.0.0]
_FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
# 链接定义 [x]: 目标 ["标题"]，或目标写在下一行的 [x]:；文末的这些行不属于最后一个版本
_LINK_DEFINITION = re.compile(r"""^\[[^\]]+\]:\s*(?:(?:<[^>]*>|\S+)(?:\s+(?:"[^"]*"|'[^']*'|\([^)]*\)))?)?\s*$""")


class ChangelogError(ValueError):
    """CHANGELOG.md 不符合约定。"""


def parse(text: str) -> list[dict]:
    """按二级标题切成小节：``[{"name", "date", "line", "body", "rows"}]``，按文中顺序。标题前的引言不算小节。
    ``rows`` 是代码块以外的正文 ``(行号, 原文)``，供检查和报错指出行号；``body`` 是完整正文（含代码块）。
    代码块（``` 或 ~~~）里的行不当作标题或分类。文件末尾的链接定义不计入最后一个版本。"""
    sections: list[dict] = []
    current: dict | None = None
    fence: str | None = None
    for number, line in enumerate(text.splitlines(), start=1):
        opener = _FENCE.match(line)
        if fence is not None:
            if opener and opener.group(1)[0] == fence[0] and len(opener.group(1)) >= len(fence):
                fence = None
            if current is not None:
                current["lines"].append((number, line, True))
            continue
        if opener:
            fence = opener.group(1)
            if current is not None:
                current["lines"].append((number, line, True))
            continue
        match = _HEADING.match(line)
        if match:
            current = {"name": match.group("name").strip(), "date": match.group("date"), "line": number, "lines": []}
            sections.append(current)
        elif _LEVEL2.match(line):
            raise ChangelogError(f"第 {number} 行：二级标题必须写成 ## [版本] - 日期：{line}")
        elif current is not None:
            current["lines"].append((number, line, False))
    if sections:
        _drop_trailing_link_definitions(sections[-1]["lines"])
    for section in sections:
        lines = section.pop("lines")
        section["rows"] = [(number, line) for number, line, fenced in lines if not fenced]
        section["body"] = "\n".join(line for _, line, _ in lines).strip("\n")
    return sections


def _drop_trailing_link_definitions(lines: list) -> None:
    """去掉文件末尾的链接定义块（含空行和写在下一行的缩进 URL）；没有链接定义时不动。"""
    end, found = len(lines), False
    while end > 0:
        _, line, fenced = lines[end - 1]
        if fenced:
            break
        if not line.strip() or _LINK_DEFINITION.match(line):
            found = found or bool(line.strip())
            end -= 1
        elif (line[:1] in (" ", "\t") and end >= 2 and not lines[end - 2][2]
              and _LINK_DEFINITION.match(lines[end - 2][1])):   # 目标写在下一行的链接定义
            found, end = True, end - 2
        else:
            break
    if found:
        del lines[end:]


def _version_key(name: str) -> tuple[int, int, int]:
    return tuple(int(part) for part in name.split("."))  # type: ignore[return-value]


def check(text: str) -> list[dict]:
    """检查格式，返回已发布的版本小节（从新到旧）。不符合约定时抛 ``ChangelogError``，信息里写行号。"""
    sections = parse(text)
    if not sections:
        raise ChangelogError("没有任何版本小节")
    released: list[dict] = []
    for index, section in enumerate(sections):
        name, line = section["name"], section["line"]
        for number, row in section["rows"]:   # 「未发布」里的分类也查：移进版本小节时就不会再出错
            category = _CATEGORY.match(row)
            if category and category.group("name") not in CATEGORIES:
                raise ChangelogError(f"第 {number} 行：分类只能是 {'、'.join(CATEGORIES)}：{row}")
        if name in UNRELEASED:
            if index != 0:
                raise ChangelogError(f"第 {line} 行：「{name}」必须是第一个小节")
            if section["date"]:
                raise ChangelogError(f"第 {line} 行：「{name}」不写日期")
            continue
        if not _VERSION.match(name):
            raise ChangelogError(f"第 {line} 行：版本号必须是 X.Y.Z：{name}")
        date = section["date"]
        if not date:
            raise ChangelogError(f"第 {line} 行：版本 {name} 缺日期（## [{name}] - YYYY-MM-DD）")
        try:
            if not _DATE.match(date):   # fromisoformat 在新版 Python 里还接受 20261215、2026-W50-2 等写法
                raise ValueError(date)
            section["day"] = _dt.date.fromisoformat(date)
        except ValueError:
            raise ChangelogError(f"第 {line} 行：日期必须是 YYYY-MM-DD：{date}") from None
        if not any(row.lstrip().startswith("- ") for _, row in section["rows"]):
            raise ChangelogError(f"第 {line} 行：版本 {name} 没有任何条目")
        released.append(section)
    for newer, older in zip(released, released[1:]):
        if _version_key(newer["name"]) <= _version_key(older["name"]):
            raise ChangelogError(f"第 {older['line']} 行：版本必须从新到旧且不重复："
                                 f"{newer['name']} 之后是 {older['name']}")
        if newer["day"] < older["day"]:
            raise ChangelogError(f"第 {newer['line']} 行：{newer['name']} 的日期早于更旧的 {older['name']}")
    return released


def notes(text: str, version: str, repo: str | None = None) -> str:
    """某个版本的发布说明（Markdown）：发布日期 + 该版本小节正文 + 指向完整更新日志的链接。"""
    wanted = version[1:] if version.startswith("v") else version
    if not _VERSION.match(wanted):
        raise ChangelogError(f"版本号必须是 vX.Y.Z 或 X.Y.Z：{version}")
    for section in check(text):
        if section["name"] == wanted:
            parts = [f"发布日期：{section['date']}", "", section["body"].strip()]
            if repo:
                parts += ["", "---", f"完整更新日志：[CHANGELOG.md](https://github.com/{repo}/blob/main/CHANGELOG.md)"]
            return "\n".join(parts) + "\n"
    raise ChangelogError(f"CHANGELOG.md 里没有版本 {wanted} 的小节：发布前先把条目写进 ## [{wanted}] - YYYY-MM-DD")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="从 CHANGELOG.md 取出发布说明，或检查格式")
    parser.add_argument("--changelog", default="CHANGELOG.md", help="更新日志路径（缺省 CHANGELOG.md）")
    parser.add_argument("--check", action="store_true", help="只检查格式")
    parser.add_argument("--version", help="要取出的版本，例如 v1.2.0")
    parser.add_argument("--repo", help="owner/name，用来生成完整更新日志的链接")
    parser.add_argument("--out", help="写到这个文件（缺省打印到标准输出）")
    args = parser.parse_args(argv)
    if not args.check and not args.version:
        parser.error("要么 --check，要么 --version")
    try:
        text = Path(args.changelog).read_text(encoding="utf-8")
        if args.check:
            released = check(text)
            print(f"CHANGELOG 格式正确：{len(released)} 个已发布版本，最新 {released[0]['name'] if released else '无'}")
        if args.version:
            body = notes(text, args.version, args.repo)
            if args.out:
                Path(args.out).write_text(body, encoding="utf-8")
            else:
                sys.stdout.write(body)
    except (OSError, ChangelogError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
