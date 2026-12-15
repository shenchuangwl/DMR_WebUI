"""P4（引擎模式）之后缺省模式不变的凭据：RC1、RC4、RC5（P4 接口约定 §1.3）。

- RC1：凡是引擎模式才有的行为，入口都经过 ``dmr_console.engineviews.is_engine``。机器规则只对 ``engineviews.py`` 以外的文件查：
  ① 任何比较表达式的操作数里不许有字符串常量 ``"engine"``；② 不许用 ``"engine"`` 做下标或 ``.get(...)`` 的键。
  字典字面量里的键不算（``labels.ENV_LABELS`` 要有 ``"engine"`` 一项）。
- RC4：用缺省模式的假 ``/state``（``console_kit.make_state``）生成状态条、按钮状态、持仓分组、设置页分组的视图对象，
  和 P4 动手之前用现行代码（``LIVE/dmr_console``）生成的夹具 ``fixtures/p4_default_views.json`` 逐项比对。
- RC5：样式片段 ``components/styles/engine.py``（C2 层交付）里每条规则的选择器都带 ``dmr-eng-`` 开头的类名；
  ``dmr_console`` 里给元素加 ``dmr-eng-`` 类的语句都在引擎分支里（入口经 ``is_engine``）。

夹具的生成：本文件可以当脚本运行（``python -B 本文件 --write <输出路径>``），``PYTHONPATH`` 指向哪一份 ``dmr_console``
就用哪一份代码生成。夹具是 P4 动手之前用 ``LIVE`` 的代码生成的，之后不重新生成。
"""
from __future__ import annotations

import ast
import dataclasses
import json
import re
import sys
from datetime import timezone
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:  # 当脚本运行时也能找到 console_kit
    sys.path.insert(0, str(HERE))

from console_kit import START_MS, make_position, make_state  # noqa: E402

FIXTURE = HERE / "fixtures" / "p4_default_views.json"
CONSOLE = HERE.parents[1] / "dmr_console"
UTC = timezone.utc

# 设置页分组用的 /config 条目（缺省模式 14 个键的形状；值覆盖 choice / bool / symbols / int / decimal / 空值 / 只读组）
CONFIG_ITEMS: list[dict[str, Any]] = [
    {"key": "leverage", "label": "杠杆倍数", "group": "交易", "value": 5, "default": 5, "min": 1, "max": 20, "unit": "倍",
     "apply": "立即生效", "affects_existing": False, "choices": None, "note": "只影响新开仓", "required_for_live": True,
     "requires_deploy_switch": False},
    {"key": "margin_mode", "label": "保证金模式", "group": "交易", "value": "cross", "default": "cross", "min": None, "max": None,
     "unit": "", "apply": "下一笔开仓起", "affects_existing": False, "choices": ["cross", "isolated"], "note": "",
     "required_for_live": False, "requires_deploy_switch": False},
    {"key": "trade_notional_usdt", "label": "单笔金额", "group": "交易", "value": None, "default": None, "min": "1",
     "max": "10000", "unit": "USDT", "apply": "下一笔开仓起", "affects_existing": False, "choices": None, "note": "",
     "required_for_live": True, "requires_deploy_switch": False},
    {"key": "require_direction_match", "label": "方向必须一致", "group": "风控", "value": True, "default": True, "min": None,
     "max": None, "unit": "", "apply": "立即生效", "affects_existing": True, "choices": None, "note": "",
     "required_for_live": False, "requires_deploy_switch": False},
    {"key": "daily_loss_limit", "label": "日亏损限额", "group": "风控", "value": "50", "default": "50", "min": "0",
     "max": None, "unit": "USDT", "apply": "立即生效", "affects_existing": False, "choices": None, "note": "",
     "required_for_live": True, "requires_deploy_switch": False},
    {"key": "m3_symbols", "label": "模型 3 合约", "group": "模型3", "value": ["BTCUSDT", "ETHUSDT"], "default": [],
     "min": None, "max": None, "unit": "", "apply": "重启后生效", "affects_existing": False, "choices": None, "note": "",
     "required_for_live": False, "requires_deploy_switch": True},
    {"key": "no_group_key", "label": "", "value": 3, "default": 3, "min": None, "max": 10, "unit": "", "apply": "",
     "affects_existing": None, "choices": None, "note": None, "required_for_live": None},
]


def _positions() -> tuple[list[dict], list[dict]]:
    registered = [
        make_position(),
        make_position(id=2, symbol="ETHUSDT", side="SHORT", ownership="takeover", protection_state="none", stop_price=None,
                      stop_note="交易所拒绝了止损单", origin_note="手动开仓"),
        make_position(id=3, symbol="SOLUSDT", is_mixed=True, consistent=False, exchange_qty="0.020", status="taking_over"),
        make_position(id=4, symbol="XRPUSDT", ownership="weird", has_unconfirmed_orders=True),
        make_position(id=5, symbol="ADAUSDT", status="pending", pending_reason="unknown_origin", pending_flags=["new"]),
    ]
    external = [
        make_position(id=11, symbol="DOGEUSDT", status="pending", ownership=None, pending_reason="unknown_origin",
                      origin_note="账户里的仓"),
        make_position(id=12, symbol="LTCUSDT", status="ignored", ownership=None),
        make_position(id=13, symbol="BTCUSDT", status="closed"),
    ]
    return registered, external


def _states() -> dict[str, Any]:
    return {
        "default": make_state(),
        "running_seat": make_state(model={"gate": "running", "op_locks": [{"code": "switch_preview", "label": "切换预览中",
                                                                          "owner": "admin", "expires_ms": START_MS + 30_000}]},
                                   seat={"holder_session_id": "sess-1", "holder_operator": "admin",
                                         "lease_until_ms": START_MS + 60_000, "mine": True},
                                   counts={"managed": 2, "unprotected": 1, "pending": 1, "external": 2},
                                   allowed={"stop": {"allowed": True, "reason": "", "needs_live_read": False, "note": ""}},
                                   list={"known": True, "valid": True, "reason": "", "member_count": 12,
                                         "valid_until_ms": START_MS + 3_600_000}),
        "live_env": make_state(env="mainnet_live", standin=False,
                               risk={"daily_loss_tripped": True, "reasons": ["日亏损达到限额"]},
                               position_mode={"dual_side": False}, account={"at_ms": START_MS - 120_000}),
        "no_env": {k: v for k, v in make_state(standin=False).items() if k != "env"},
    }


def _plain(value: Any) -> Any:
    return json.loads(json.dumps(dataclasses.asdict(value) if dataclasses.is_dataclass(value) else value, ensure_ascii=False))


def default_views() -> dict[str, Any]:
    """用当前导入的 ``dmr_console`` 生成缺省模式的视图对象（JSON 形状）。"""
    from dmr_console.configview import config_groups
    from dmr_console.i18n import EN_US, ZH_CN, locale_scope
    from dmr_console.link import LinkStatus
    from dmr_console.state import build_status_bar, button_states, position_action_states, row_action_states
    from dmr_console.views import group_positions

    links = {
        "ok": LinkStatus(last_ok_ms=START_MS - 1_000),
        "lost": LinkStatus(lost=True, reason="无法连接内核", kind="connect", lost_since_ms=START_MS - 30_000, failures=3),
    }
    states = _states()
    registered, external = _positions()
    out: dict[str, Any] = {"status_bar": {}, "buttons": {}, "row_actions": {}, "position_actions": {}}
    for locale in (ZH_CN, EN_US):
        with locale_scope(locale):
            for state_name, state in [*states.items(), ("none", None)]:
                for link_name, link in links.items():
                    for hint in (None, "standin"):
                        key = f"{locale}|{state_name}|{link_name}|{hint}"
                        bar = build_status_bar(state, link, now_ms=START_MS, fetched_ms=START_MS - 500, tz=UTC, env_hint=hint)
                        out["status_bar"][key] = _plain(bar)
                    for enabled in (False, True):
                        key = f"{locale}|{state_name}|{link_name}|{enabled}"
                        out["buttons"][key] = {k: _plain(v) for k, v in button_states(state, link, operations_enabled=enabled).items()}
                        out["row_actions"][key] = {k: _plain(v) for k, v in
                                                   row_action_states(state, link, operations_enabled=enabled).items()}
                        out["position_actions"][key] = {k: _plain(v) for k, v in
                                                        position_action_states(state, link, operations_enabled=enabled).items()}
            out[f"position_groups|{locale}"] = [_plain(g) for g in group_positions(registered, external, tz=UTC)]
            out[f"position_groups_empty|{locale}"] = [_plain(g) for g in group_positions(None, None, tz=UTC)]
            for switch in (False, True):
                out[f"config_groups|{locale}|{switch}"] = [_plain(g) for g in config_groups(CONFIG_ITEMS, deploy_switch=switch)]
    out["inputs"] = {"states": states, "registered": registered, "external": external, "config_items": CONFIG_ITEMS}
    return out


if __name__ == "__main__":  # 生成夹具：python -B 本文件 --write <输出路径>
    if len(sys.argv) != 3 or sys.argv[1] != "--write":
        raise SystemExit("用法：python -B test_console_engine_default_unchanged.py --write <输出路径>")
    import dmr_console
    print("dmr_console 来自", Path(dmr_console.__file__).resolve().parent, file=sys.stderr)
    target = Path(sys.argv[2])
    target.write_text(json.dumps(default_views(), ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")


# ------------------------------------------------------------------ RC4：缺省模式的视图对象和 P4 之前逐项相等

NEW_CONFIG_ROW_FIELDS = {"engine_used": False, "editable_by": [], "nullable": False, "effective_text": "", "differs": False}


def _strip_new_row_fields(views: dict[str, Any]) -> dict[str, Any]:
    """``ConfigRow`` 在末尾新加的五个带缺省值的字段（P4，引擎模式才填）：缺省模式下必须恰好是缺省值，比对时去掉。"""
    out = json.loads(json.dumps(views, ensure_ascii=False))
    for key, groups in out.items():
        if not key.startswith("config_groups|"):
            continue
        for group in groups:
            for row in group["rows"]:
                extra = {name: row.pop(name) for name in list(row) if name in NEW_CONFIG_ROW_FIELDS}
                assert extra == NEW_CONFIG_ROW_FIELDS, (key, row["key"], extra)
    return out


def test_rc4_fixture_was_made_from_the_same_inputs():
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    states = _states()
    registered, external = _positions()
    assert fixture["inputs"] == json.loads(json.dumps({"states": states, "registered": registered, "external": external,
                                                       "config_items": CONFIG_ITEMS}, ensure_ascii=False))


def test_rc4_default_mode_views_equal_the_pre_p4_fixture():
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    now = _strip_new_row_fields(default_views())
    assert sorted(now) == sorted(fixture)
    for key in sorted(fixture):
        if key == "inputs":
            continue
        if isinstance(fixture[key], dict):
            assert sorted(now[key]) == sorted(fixture[key]), key
            for case in sorted(fixture[key]):
                assert now[key][case] == fixture[key][case], f"{key} / {case}"
        else:
            assert now[key] == fixture[key], key


def test_rc4_default_status_bar_is_22_fields_without_engine_banners():
    from dmr_console.link import LinkStatus
    from dmr_console.state import STATUS_BAR_FIELDS, build_status_bar

    bar = build_status_bar(make_state(), LinkStatus(), now_ms=START_MS, fetched_ms=START_MS, tz=UTC, env_hint="standin")
    assert len(STATUS_BAR_FIELDS) == 22 and [c.key for c in bar.chips] == list(STATUS_BAR_FIELDS)
    assert [b.key for b in bar.banners] == ["standin"]


# ------------------------------------------------------------------ RC1：引擎模式的入口只经 engineviews.is_engine

def _sources() -> dict[str, str]:
    return {str(path.relative_to(CONSOLE.parent)): path.read_text(encoding="utf-8") for path in sorted(CONSOLE.rglob("*.py"))}


def _is_engine_const(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value == "engine"


def rc1_problems(name: str, text: str) -> list[str]:
    """① 比较表达式的操作数里有字符串常量 "engine"；② 用 "engine" 做下标或 ``.get(...)`` 的键。字典字面量的键不算。"""
    problems: list[str] = []
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Compare):
            for operand in (node.left, *node.comparators):
                if any(_is_engine_const(sub) for sub in ast.walk(operand)):
                    problems.append(f"{name}:{node.lineno}: 比较表达式里有 \"engine\"（模式判断只许用 engineviews.is_engine）")
                    break
        elif isinstance(node, ast.Subscript) and _is_engine_const(node.slice):
            problems.append(f"{name}:{node.lineno}: 用 \"engine\" 做下标（/state.engine 只在 engineviews.py 里读）")
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args
              and _is_engine_const(node.args[0])):
            problems.append(f"{name}:{node.lineno}: 用 \"engine\" 做 .get 的键（/state.engine 只在 engineviews.py 里读）")
    return problems


def test_rc1_engine_mode_is_only_decided_in_engineviews():
    sources = _sources()
    assert "dmr_console/engineviews.py" in sources and "dmr_console/live.py" in sources  # 扫到了东西
    problems = [p for name, text in sources.items() if name != "dmr_console/engineviews.py" for p in rc1_problems(name, text)]
    assert problems == [], "\n".join(problems)


def test_rc1_checker_catches_each_forbidden_form_and_allows_dict_keys():
    assert len(rc1_problems("x.py", 'if state.get("env") == "engine":\n    pass\n')) == 1  # 比较（.get 的键是 env，不算）
    assert rc1_problems("x.py", 'ok = env in ("engine", "standin")\n') != []
    assert rc1_problems("x.py", 'e = state["engine"]\n') != []
    assert rc1_problems("x.py", 'e = state.get("engine", {})\n') != []
    assert rc1_problems("x.py", 'LABELS = {"engine": "引擎模式"}\n') == []
    assert rc1_problems("x.py", 'from dmr_console import engineviews as EV\nif EV.is_engine(s, h):\n    pass\n') == []


# ------------------------------------------------------------------ RC5：引擎样式只选得中引擎分支里加了类的元素

STYLE_FRAGMENT = CONSOLE / "components" / "styles" / "engine.py"
ENGINE_CLASS = re.compile(r"\.dmr-eng-[A-Za-z0-9_-]+")


def _css_selectors(css: str) -> list[str]:
    """CSS 文本里每条规则的选择器（逗号分开的每一个）；@media 之类的块按里面的规则算。"""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    selectors: list[str] = []
    for head in re.findall(r"([^{}]+)\{", css):
        head = head.strip()
        if not head or head.startswith("@"):
            continue
        selectors += [s.strip() for s in head.split(",") if s.strip()]
    return selectors


def test_rc5_every_engine_style_selector_carries_a_dmr_eng_class():
    if not STYLE_FRAGMENT.is_file():
        pytest.skip("components/styles/engine.py 还没有（C2 层交付）；交付后这一条必须通过")
    from importlib import import_module

    css = getattr(import_module("dmr_console.components.styles.engine"), "CSS", "")
    assert isinstance(css, str)
    selectors = _css_selectors(css)
    assert selectors, "样式片段里没有规则"
    bad = [s for s in selectors if not ENGINE_CLASS.search(s)]
    assert bad == [], "这些选择器没有 dmr-eng- 开头的类：" + "；".join(bad)


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def _calls_is_engine(node: ast.AST) -> bool:
    return any(isinstance(n, ast.Call) and ((isinstance(n.func, ast.Attribute) and n.func.attr == "is_engine")
                                           or (isinstance(n.func, ast.Name) and n.func.id == "is_engine"))
               for n in ast.walk(node))


def rc5_problems(name: str, text: str) -> list[str]:
    """给元素加 ``dmr-eng-`` 类的字符串必须在引擎分支里：某一层外层是 ``if <...is_engine(...)...>:`` 的 if 体，
    或者在名字里带 ``engine`` 的函数里（那种函数只从引擎分支调用）。"""
    tree = ast.parse(text)
    parents = _parents(tree)
    problems = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str) and "dmr-eng-" in node.value):
            continue
        child, ok = node, False
        while child in parents:
            parent = parents[child]
            if isinstance(parent, ast.If) and child in parent.body and _calls_is_engine(parent.test):
                ok = True
            elif isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)) and "engine" in parent.name:
                ok = True
            if ok:
                break
            child = parent
        if not ok:
            problems.append(f"{name}:{node.lineno}: dmr-eng- 类不在引擎分支里")
    return problems


def test_rc5_dmr_eng_classes_are_only_added_in_engine_branches():
    skip = {"dmr_console/components/styles/engine.py", "dmr_console/engineviews.py"}
    problems = [p for name, text in _sources().items() if name not in skip for p in rc5_problems(name, text)]
    assert problems == [], "\n".join(problems)


def test_rc5_checker_self_test():
    assert rc5_problems("x.py", 'el.classes("dmr-eng-lost")\n') != []
    assert rc5_problems("x.py", 'if EV.is_engine(s, h):\n    el.classes("dmr-eng-lost")\nelse:\n    pass\n') == []
    assert rc5_problems("x.py", 'if EV.is_engine(s, h):\n    pass\nelse:\n    el.classes("dmr-eng-lost")\n') != []
    assert rc5_problems("x.py", 'def _build_engine_rows():\n    el.classes("dmr-eng-row")\n') == []
    assert _css_selectors(".dmr-eng-lost{border:1px solid red}\n@media (max-width: 600px){.a .dmr-eng-x, .b{x:y}}") == [
        ".dmr-eng-lost", ".a .dmr-eng-x", ".b"]
