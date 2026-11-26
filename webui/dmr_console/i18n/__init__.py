"""界面文字的翻译层（v3，gettext 约定）。

- 源语言是简体中文（zh-CN）：代码里的界面文字就是源文（msgid）。
  - 调用时翻译：``tr("…")``。
  - 模块级常量只做标记：``N_("…")``，用到的地方再 ``tr(常量)``。
  - 带参数的文字先翻译再填参数：``tr("租约还剩 {n} 秒").format(n=n)``。
  - 英文需要分单复数的用 ``trn("…{n}…", n)``，目录里的译文写成 ``(单数, 复数)``。
- 当前语言放在 contextvar 里（``use_locale`` / ``locale_scope``）。外壳在建页、定时刷新与界面事件入口设置它，
  纯逻辑模块不用改签名；在这些入口之外调用时按默认语言（zh-CN）。
- zh-CN 下 ``tr()`` 原样返回源文，所以中文界面逐字节不变。
- en-US 查 ``dmr_console.i18n.en_US`` 的合并目录；查不到就返回源文。测试保证代码里出现的每个字面源文都有译文。
- 本模块是纯逻辑：不导入 nicegui，不读写文件以外的任何状态（目录模块随包导入）。
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from functools import lru_cache
from typing import Union

ZH_CN = "zh-CN"
EN_US = "en-US"
LOCALES = (ZH_CN, EN_US)
DEFAULT_LOCALE = ZH_CN
# 语言切换按钮上的文字：各用本语言书写，任何界面语言下都不翻译（国际惯例）
LOCALE_NAMES = {ZH_CN: "中文", EN_US: "English"}
# <html lang> 的取值（BCP 47）
HTML_LANG = {ZH_CN: "zh-CN", EN_US: "en-US"}

Entry = Union[str, tuple[str, str]]

_current: ContextVar[str] = ContextVar("dmr_locale", default=DEFAULT_LOCALE)


def normalize(locale: object) -> str:
    """受支持的语言原样返回；其余（None、空串、未知值）一律按默认语言。大小写与下划线写法也认（en_us → en-US）。"""
    if isinstance(locale, str):
        wanted = locale.strip().replace("_", "-").lower()
        for code in LOCALES:
            if code.lower() == wanted:
                return code
    return DEFAULT_LOCALE


def current_locale() -> str:
    return _current.get()


def use_locale(locale: object) -> Token[str]:
    """设当前语言（本协程上下文及其后创建的任务都会继承），返回可用于 ``reset_locale`` 的令牌。"""
    return _current.set(normalize(locale))


def reset_locale(token: Token[str]) -> None:
    _current.reset(token)


@contextmanager
def locale_scope(locale: object) -> Iterator[str]:
    token = use_locale(locale)
    try:
        yield _current.get()
    finally:
        _current.reset(token)


def N_(msgid: str) -> str:  # noqa: N802 - gettext 惯用名
    """只做标记（供抽取与测试），原样返回源文。模块级常量用它，使用处再 ``tr()``。"""
    return msgid


@lru_cache(maxsize=None)
def catalog(locale: str) -> dict[str, Entry]:
    """某语言的目录（源文 → 译文）。zh-CN 是源语言，没有目录。"""
    if normalize(locale) == EN_US:
        from dmr_console.i18n import en_US  # 延迟导入：目录较大，只在真的需要英文时加载

        return en_US.load()
    return {}


def tr(msgid: str, locale: object = None) -> str:
    """把源文翻译成当前语言（或指定语言）。不是字符串的值原样返回；查不到译文返回源文。"""
    if not isinstance(msgid, str):
        return msgid
    code = normalize(locale) if locale is not None else _current.get()
    if code == ZH_CN:
        return msgid
    entry = catalog(code).get(msgid)
    if entry is None:
        return msgid
    return entry if isinstance(entry, str) else entry[0]


def trn(msgid: str, n: object, locale: object = None) -> str:
    """分单复数的翻译：译文是 ``(单数, 复数)`` 时按 n 选（n == 1 用单数）；其余同 ``tr``。返回的仍是模板，调用方再 ``format``。"""
    if not isinstance(msgid, str):
        return msgid
    code = normalize(locale) if locale is not None else _current.get()
    if code == ZH_CN:
        return msgid
    entry = catalog(code).get(msgid)
    if entry is None:
        return msgid
    if isinstance(entry, str):
        return entry
    return entry[0] if n == 1 else entry[1]
