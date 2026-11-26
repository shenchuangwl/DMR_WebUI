"""英文目录（en-US）。按界面区域拆成子模块（例如 ``core.py``、``shell.py``、``overview.py``），每个子模块一个
``MESSAGES: dict[str, str | tuple[str, str]]``（源文 → 译文；需要分单复数的写成 ``(单数, 复数)``）。

这里按子模块名的字母序合并。同一源文在不同子模块里出现时译文必须相同，否则加载即报错（测试也会检查）。
新增区域只加子模块，不改本文件。术语与写法见 ``docs/国际化规范.md``。
"""
from __future__ import annotations

import pkgutil
from importlib import import_module
from typing import Union

Entry = Union[str, tuple[str, str]]


def fragments() -> list[str]:
    """全部子模块名（字母序）。"""
    return sorted(info.name for info in pkgutil.iter_modules(__path__) if not info.name.startswith("_"))


def load() -> dict[str, Entry]:
    merged: dict[str, Entry] = {}
    origin: dict[str, str] = {}
    for name in fragments():
        module = import_module(f"{__name__}.{name}")
        messages = getattr(module, "MESSAGES", None)
        if not isinstance(messages, dict):
            raise ValueError(f"en_US.{name}: 缺少 MESSAGES 字典")
        for msgid, text in messages.items():
            if msgid in merged and merged[msgid] != text:
                raise ValueError(f"en_US: 源文 {msgid!r} 在 {origin[msgid]} 与 {name} 中的译文不同")
            merged[msgid] = text
            origin.setdefault(msgid, name)
    return merged
