"""设置页的纯逻辑（不碰 NiceGUI、不碰网络）：把 ``GET /config`` 的条目整理成分组的行，并解析输入框里的文字。

内核的配置描述不带取值类型，这里按值与可选项推断：有可选项 → choice；布尔 → bool；列表 → symbols；整数 → int；其余（金额是字符串）→ decimal。
第二阶段（约定 C-1）：引擎模式的 ``/config`` 每项带 ``kind``，认得的就用它；字典 → symbol_amounts（单币种单笔金额）。
解析只做「形状」检查（整数、数字、合约代码拆分）；范围、冲突与部署级开关一律由内核校验并给出中文原因。

国际化（v3）：控制台自己的文字按当前语言（``tr``）；内核给的名称、组名、说明、生效方式与可选项原样透传。
``READONLY_GROUPS`` 是内核的组名（代码值），按原文比较，不翻译。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from dmr_console.fmt import DASH
from dmr_console.i18n import N_, tr

READONLY_GROUPS = frozenset({"模型3"})  # 内核 /config 的组名原文（代码值），不翻译
READONLY_NOTE = N_("改档需要部署级开关")
OTHER_GROUP = N_("其他")  # 条目没给组名时归入的组（源文作分组键；显示时按当前语言）
SYMBOL_SPLIT = re.compile(r"[,，\s]+")
# 第二阶段（C-1）：单币种单笔金额（symbol_amounts）与可空的布尔项
KINDS = ("int", "decimal", "bool", "choice", "symbols", "symbol_amounts")
AMOUNT_ITEM_SPLIT = re.compile(r"[\r\n,;，；]+")  # 按换行、逗号、分号拆
AMOUNT_ITEM = re.compile(r"^\s*([0-9A-Za-z\u3400-\u9fff\uf900-\ufaff]+)\s*=\s*([0-9]+(?:\.[0-9]+)?)\s*$")
AMOUNTS_EMPTY = N_("（空：所有币用全局单笔金额）")
NOT_SET_RECORD_ONLY = N_("未设（只记录）")
AMOUNT_LINE_BAD = N_("第 {n} 行写法不对：{line}")
AMOUNT_DUPLICATE = N_("合约代码重复：{code}")
AMOUNT_CODE_BAD = N_("{code} 不是交易所合约代码（要以 USDT 结尾，例如 LTCUSDT）")


@dataclass(frozen=True)
class ConfigRow:
    key: str
    label: str
    kind: str  # symbols / bool / choice / int / decimal；第二阶段加 symbol_amounts
    value: Any
    value_text: str
    input_text: str
    default_text: str
    range_text: str
    unit: str
    apply_text: str
    affects_text: str
    choices: tuple[str, ...]
    editable: bool
    readonly_note: str
    note: str
    required_for_live: bool
    # 引擎模式（P4，engineviews.engine_config_groups 填写）；缺省模式一律是这些缺省值
    engine_used: bool = False
    editable_by: tuple[str, ...] = ()
    nullable: bool = False
    effective_text: str = ""
    differs: bool = False


@dataclass(frozen=True)
class ConfigGroup:
    name: str
    rows: tuple[ConfigRow, ...]


def _kind(value: Any, choices: tuple[str, ...]) -> str:
    if choices:
        return "choice"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, list):
        return "symbols"
    if isinstance(value, Mapping):
        return "symbol_amounts"
    if isinstance(value, int):
        return "int"
    return "decimal"


def format_value(value: Any, *, nullable_bool: bool = False) -> str:
    """值的显示文字。``nullable_bool``：可空的布尔项（引擎模式的 ``engine_expected_multi_assets``），空值写「未设（只记录）」，
    与「否」区分（C-1 第 5 条）。单币种金额表按键排序写成「LTCUSDT=20, ETHUSDT=15」，空表写「（空：所有币用全局单笔金额）」。"""
    if value is None:
        return tr(NOT_SET_RECORD_ONLY) if nullable_bool else tr("未设置")
    if isinstance(value, bool):
        return tr("是") if value else tr("否")
    if isinstance(value, list):
        return ", ".join(str(v) for v in value) if value else tr("（空）")
    if isinstance(value, Mapping):
        return ", ".join(f"{k}={value[k]}" for k in sorted(value, key=str)) if value else tr(AMOUNTS_EMPTY)
    return str(value)


def format_row_value(row: Any, value: Any) -> str:
    """按这一行的类型显示值（确认框的原值、新值，保存之后的现值）：可空的布尔项空值写「未设（只记录）」，其余同 ``format_value``。"""
    return format_value(value, nullable_bool=getattr(row, "kind", None) == "bool" and getattr(row, "nullable", False) is True)


def _range_text(low: Any, high: Any) -> str:
    if low is not None and high is not None:
        return f"{low} – {high}"
    if low is not None:
        return f"≥ {low}"
    if high is not None:
        return f"≤ {high}"
    return DASH


def _input_text(kind: str, value: Any) -> str:
    if value is None:
        return ""
    if kind == "symbols":
        return ", ".join(str(v) for v in value) if isinstance(value, list) else ""
    if kind == "symbol_amounts":  # 每行一个「代码=金额」，按键排序
        return "\n".join(f"{k}={value[k]}" for k in sorted(value, key=str)) if isinstance(value, Mapping) else ""
    return str(value)


def deploy_switch_on(state: Any) -> bool:
    """内核在 ``/state`` 的 ``model3.deploy_switch`` 里说部署级开关是开的才算开；没有这个字段按关（只读）。"""
    model3 = state.get("model3") if isinstance(state, Mapping) else None
    return isinstance(model3, Mapping) and model3.get("deploy_switch") is True


def _group_of(raw: Mapping[str, Any]) -> tuple[str, bool]:
    """（组名, 是否用了缺省组）。组名是内核原文；缺省组是源文 ``OTHER_GROUP``。"""
    group = raw.get("group")
    return (group, False) if isinstance(group, str) else (OTHER_GROUP, True)


def _row(raw: Mapping[str, Any], deploy_switch: bool = False) -> ConfigRow | None:
    key = raw.get("key")
    if not isinstance(key, str) or not key:
        return None
    value = raw.get("value")
    raw_choices = raw.get("choices")
    choices = tuple(str(c) for c in raw_choices) if isinstance(raw_choices, list) else ()
    given_kind = raw.get("kind")  # 引擎模式的内核给出（第二阶段）；旧内核、缺省模式没有，照旧推断
    kind = given_kind if given_kind in KINDS else _kind(value if value is not None else raw.get("default"), choices)
    group, _ = _group_of(raw)
    readonly = (group in READONLY_GROUPS or raw.get("requires_deploy_switch") is True) and not deploy_switch
    note = raw.get("note")
    apply_text = raw.get("apply")
    return ConfigRow(
        key=key, label=raw["label"] if isinstance(raw.get("label"), str) and raw["label"] else key, kind=kind, value=value,
        value_text=format_value(value), input_text=_input_text(kind, value),
        default_text=format_value(raw.get("default")), range_text=_range_text(raw.get("min"), raw.get("max")),
        unit=raw["unit"] if isinstance(raw.get("unit"), str) else "",
        apply_text=apply_text if isinstance(apply_text, str) and apply_text else DASH,
        affects_text=tr("影响已有持仓") if raw.get("affects_existing") is True else tr("不影响已有持仓"),
        choices=choices, editable=not readonly, readonly_note=tr(READONLY_NOTE) if readonly else "",
        note=note if isinstance(note, str) else "", required_for_live=raw.get("required_for_live") is True)


def config_groups(items: Any, *, deploy_switch: bool = False) -> list[ConfigGroup]:
    """按内核给的顺序分组（组按第一次出现的顺序）。坏条目忽略。部署级开关关着（默认）时模型 3 的项一律只读。"""
    order: list[str] = []
    buckets: dict[str, list[ConfigRow]] = {}
    fallback = False
    if not isinstance(items, (list, tuple)):
        return []
    for raw in items:
        if not isinstance(raw, Mapping):
            continue
        row = _row(raw, deploy_switch)
        if row is None:
            continue
        group, missing = _group_of(raw)
        fallback = fallback or missing
        if group not in buckets:
            order.append(group)
            buckets[group] = []
        buckets[group].append(row)
    # 分组按源文（与原来一样：内核恰好也叫「其他」的组与缺省组合在一起）；只有用到了缺省组时才把这个组名换成当前语言
    return [ConfigGroup(tr(name) if fallback and name == OTHER_GROUP else name, tuple(buckets[name])) for name in order]


def parse_input(row: ConfigRow, raw: Any) -> tuple[Any, str]:
    """输入框的内容 → 要提交的值。返回 ``(值, 错误)``；错误非空时不提交。"""
    if row.kind == "bool":
        if row.nullable and raw is None:  # 可空的布尔项（只在引擎模式出现）：「未设（只记录）」就是提交 null（C-1 第 5 条）
            return None, ""
        return (raw, "") if isinstance(raw, bool) else (None, tr("需要选择是或否"))
    text = raw.strip() if isinstance(raw, str) else ""
    if row.kind == "symbols":
        return [s.upper() for s in SYMBOL_SPLIT.split(text) if s], ""
    if row.kind == "symbol_amounts":
        return parse_symbol_amounts(text)
    if not text and row.nullable:  # 可空项（只在引擎模式出现）：空文本就是提交 null（清空）
        return None, ""
    if not text:
        return None, tr("不能为空")
    if row.kind == "choice":
        return (text, "") if text in row.choices else (None, tr("只能取 {choices}").format(choices=tr("、").join(row.choices)))
    if row.kind == "int":
        return (int(text), "") if re.fullmatch(r"[+-]?\d+", text) else (None, tr("需要整数"))
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None, tr("需要数字")
    return (text, "") if number.is_finite() else (None, tr("需要数字"))


def _exchange_code_ok(code: str) -> bool:
    """合约代码要以 USDT 结尾、前半段非空且都是字母数字（与内核 K-1、引擎 ``to_ccxt_symbol`` 同一规则；内核还会再判一次）。"""
    head = code[:-4] if code.endswith("USDT") else ""
    return bool(head) and head.isalnum()


def parse_symbol_amounts(text: str) -> tuple[Any, str]:
    """单币种单笔金额的输入（C-1 第 3 条）：按换行、逗号、分号拆，空项跳过；每项 ``代码=金额``，代码转大写。返回
    ``({代码: 金额文字}, "")`` 或 ``(None, 错误)``；全空 → ``{}``。金额范围（6 到单笔金额上限）由内核判，422 原文显示。"""
    out: dict[str, str] = {}
    items = [item.strip() for item in AMOUNT_ITEM_SPLIT.split(text or "") if item.strip()]
    for number, item in enumerate(items, start=1):
        found = AMOUNT_ITEM.match(item)
        if found is None:
            return None, tr(AMOUNT_LINE_BAD).format(n=number, line=item)
        code, amount = found.group(1).upper(), found.group(2)
        if not _exchange_code_ok(code):
            return None, tr(AMOUNT_CODE_BAD).format(code=code)
        try:
            value = Decimal(amount)
        except InvalidOperation:
            return None, tr(AMOUNT_LINE_BAD).format(n=number, line=item)
        if not value.is_finite() or value <= 0:
            return None, tr(AMOUNT_LINE_BAD).format(n=number, line=item)
        if code in out:
            return None, tr(AMOUNT_DUPLICATE).format(code=code)
        out[code] = amount
    return out, ""
