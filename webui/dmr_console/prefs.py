"""每个浏览器会话的界面偏好（v3）：界面语言、涨跌色习惯、告警最近查看位置。

与主题偏好（``pages/shell.py`` 的 ``_THEME_PREFS``，P-92 选 A）同一做法：按浏览器会话编号只记在本进程内存里，
不进 ``app.storage``（结构规则 4）；没有记录就是默认值；控制台重启后全部回到默认。纯逻辑模块，不导入 nicegui。
"""
from __future__ import annotations

from dmr_console.i18n import DEFAULT_LOCALE, normalize

UPDOWN_GLOBAL = "global"  # 绿涨红跌（国际惯例，默认，与 v2 相同）
UPDOWN_CN = "cn"  # 红涨绿跌（中国大陆惯例）
UPDOWN_CHOICES = (UPDOWN_GLOBAL, UPDOWN_CN)

_LOCALE: dict[str, str] = {}
_UPDOWN: dict[str, str] = {}
_ALERTS_SEEN: dict[str, str] = {}


def locale_for(browser_id: str | None) -> str:
    return _LOCALE.get(browser_id, DEFAULT_LOCALE) if browser_id else DEFAULT_LOCALE


def set_locale(browser_id: str | None, locale: object) -> str:
    """记下这个浏览器会话的界面语言；选回默认语言就删掉记录。返回规范化后的语言。"""
    code = normalize(locale)
    if browser_id:
        if code == DEFAULT_LOCALE:
            _LOCALE.pop(browser_id, None)
        else:
            _LOCALE[browser_id] = code
    return code


def updown_for(browser_id: str | None) -> str:
    return _UPDOWN.get(browser_id, UPDOWN_GLOBAL) if browser_id else UPDOWN_GLOBAL


def set_updown(browser_id: str | None, value: object) -> str:
    choice = value if value in UPDOWN_CHOICES else UPDOWN_GLOBAL
    if browser_id:
        if choice == UPDOWN_GLOBAL:
            _UPDOWN.pop(browser_id, None)
        else:
            _UPDOWN[browser_id] = str(choice)
    return str(choice)


def alerts_seen(browser_id: str | None) -> str | None:
    """这个浏览器会话最近一次查看告警时，最新一条告警的标识（没看过为 None）。"""
    return _ALERTS_SEEN.get(browser_id) if browser_id else None


def mark_alerts_seen(browser_id: str | None, marker: str | None) -> None:
    if browser_id and marker:
        _ALERTS_SEEN[browser_id] = marker
