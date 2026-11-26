"""v3 国际化：翻译层（dmr_console.i18n）、英文目录与偏好（dmr_console.prefs）。

目录覆盖用例静态扫描 dmr_console 的源码：每个 ``tr("…")``、``trn("…", n)``、``N_("…")`` 的字面源文都要有英文译文，
占位符一致、译文里没有汉字与全角标点；目录里也不能有代码里找不到的源文（防止目录与代码脱节）。
"""
from __future__ import annotations

import ast
import asyncio
import re
import string
from pathlib import Path

import pytest

from dmr_console import i18n, prefs
from dmr_console.i18n import EN_US, ZH_CN, N_, locale_scope, tr, trn
from dmr_console.i18n import en_US

WEBUI = Path(__file__).resolve().parents[2]
CALLS = {"tr", "trn", "N_"}
CJK = re.compile(r"[　-〿㐀-䶿一-鿿＀-￯]")


def _sources() -> dict[str, str]:
    root = WEBUI / "dmr_console"
    return {str(path.relative_to(WEBUI)): path.read_text(encoding="utf-8") for path in sorted(root.rglob("*.py"))}


def _call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def extract(sources: dict[str, str]) -> tuple[dict[str, list[str]], list[str]]:
    """返回（源文 → 出现位置列表，问题列表）。问题：首个参数不是字面字符串（f-string、拼接）就无法抽取。"""
    found: dict[str, list[str]] = {}
    problems: list[str] = []
    for name, text in sources.items():
        if "/i18n/" in name.replace("\\", "/"):
            continue  # 翻译层自身的定义与目录不算使用处
        for node in ast.walk(ast.parse(text)):
            if not isinstance(node, ast.Call) or _call_name(node) not in CALLS or not node.args:
                continue
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                found.setdefault(first.value, []).append(f"{name}:{node.lineno}")
            elif isinstance(first, (ast.JoinedStr, ast.BinOp)):
                problems.append(f"{name}:{node.lineno}: {_call_name(node)}() 的源文必须是字面字符串（先翻译模板再 format）")
    return found, problems


def fields(text: str) -> set[str]:
    return {field for _, field, _, _ in string.Formatter().parse(text) if field is not None}


def test_zh_cn_is_the_default_and_returns_the_source_text_unchanged():
    assert i18n.current_locale() == ZH_CN
    assert tr("总览") == "总览"
    assert tr("租约还剩 {n} 秒").format(n=43) == "租约还剩 43 秒"
    assert trn("{n} 笔", 2) == "{n} 笔"
    assert N_("任意文字") == "任意文字"
    assert tr(None) is None and tr(5) == 5  # 非字符串原样返回


def test_unknown_or_messy_locale_values_normalize_to_a_supported_one():
    assert i18n.normalize("en_us") == EN_US and i18n.normalize(" EN-US ") == EN_US
    assert i18n.normalize("fr-FR") == ZH_CN and i18n.normalize(None) == ZH_CN and i18n.normalize(3) == ZH_CN


def test_english_lookup_falls_back_to_the_source_text_and_handles_plurals(monkeypatch):
    fake = {"总览": "Overview", "{n} 笔": ("{n} trade", "{n} trades")}
    monkeypatch.setattr(i18n, "catalog", lambda locale: fake if locale == EN_US else {})
    with locale_scope(EN_US):
        assert tr("总览") == "Overview"
        assert tr("没有译文的源文") == "没有译文的源文"
        assert trn("{n} 笔", 1).format(n=1) == "1 trade"
        assert trn("{n} 笔", 3).format(n=3) == "3 trades"
        assert tr("{n} 笔") == "{n} trade"
    assert tr("总览") == "总览"  # 离开作用域回到默认
    assert tr("总览", EN_US) == "Overview"  # 显式指定语言


async def test_tasks_created_inside_a_locale_scope_inherit_it_and_others_do_not():
    seen: dict[str, str] = {}

    async def probe(key: str) -> None:
        await asyncio.sleep(0)
        seen[key] = i18n.current_locale()

    outside = asyncio.ensure_future(probe("outside"))
    with locale_scope(EN_US):
        inside = asyncio.ensure_future(probe("inside"))
    await asyncio.gather(outside, inside)
    assert seen == {"outside": ZH_CN, "inside": EN_US}


def test_every_literal_source_text_in_the_code_has_a_clean_english_translation():
    found, problems = extract(_sources())
    assert problems == [], "\n".join(problems)
    catalog = en_US.load()
    missing = sorted(f"{msgid!r} @ {where[0]}" for msgid, where in found.items() if msgid not in catalog)
    assert missing == [], "缺少英文译文：\n" + "\n".join(missing)
    bad: list[str] = []
    for msgid, entry in catalog.items():
        texts = [entry] if isinstance(entry, str) else list(entry)
        if not isinstance(entry, str) and not (isinstance(entry, tuple) and len(entry) == 2):
            bad.append(f"{msgid!r}: 译文只能是字符串或 (单数, 复数)")
            continue
        for text in texts:
            if not isinstance(text, str) or not text.strip():
                bad.append(f"{msgid!r}: 空译文")
            elif CJK.search(text):
                bad.append(f"{msgid!r}: 译文含汉字或全角标点：{text!r}")
            elif fields(text) != fields(msgid):
                bad.append(f"{msgid!r}: 占位符不一致 {sorted(fields(msgid))} ≠ {sorted(fields(text))}")
    assert bad == [], "\n".join(bad)


def test_the_catalog_has_no_entries_that_the_code_never_uses():
    found, _ = extract(_sources())
    orphans = sorted(set(en_US.load()) - set(found))
    assert orphans == [], "目录里有代码中找不到的源文（删掉或在代码里用 N_ 标记）：\n" + "\n".join(map(repr, orphans))


def test_conflicting_translations_across_fragments_are_rejected(monkeypatch):
    import types

    a = types.SimpleNamespace(MESSAGES={"总览": "Overview"})
    b = types.SimpleNamespace(MESSAGES={"总览": "Dashboard"})
    monkeypatch.setattr(en_US, "fragments", lambda: ["a", "b"])
    monkeypatch.setattr(en_US, "import_module", lambda name: a if name.endswith(".a") else b)
    with pytest.raises(ValueError, match="译文不同"):
        en_US.load()


def test_preferences_are_per_browser_session_and_default_when_absent():
    assert prefs.locale_for(None) == ZH_CN and prefs.locale_for("b-1") == ZH_CN
    assert prefs.set_locale("b-1", "en_US") == EN_US and prefs.locale_for("b-1") == EN_US
    assert prefs.locale_for("b-2") == ZH_CN
    prefs.set_locale("b-1", ZH_CN)
    assert "b-1" not in prefs._LOCALE  # noqa: SLF001 - 选回默认就不留记录
    assert prefs.updown_for("b-1") == prefs.UPDOWN_GLOBAL
    assert prefs.set_updown("b-1", "cn") == prefs.UPDOWN_CN and prefs.updown_for("b-1") == prefs.UPDOWN_CN
    assert prefs.set_updown("b-1", "nonsense") == prefs.UPDOWN_GLOBAL and prefs.updown_for("b-1") == prefs.UPDOWN_GLOBAL
    assert prefs.alerts_seen("b-1") is None
    prefs.mark_alerts_seen("b-1", "a-9")
    assert prefs.alerts_seen("b-1") == "a-9" and prefs.alerts_seen("b-2") is None


def test_the_i18n_and_prefs_modules_are_pure_logic():
    for name in ("dmr_console/i18n/__init__.py", "dmr_console/i18n/en_US/__init__.py", "dmr_console/prefs.py"):
        tree = ast.parse((WEBUI / name).read_text(encoding="utf-8"))
        imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        imported |= {(node.module or "").split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        assert "nicegui" not in imported, name
