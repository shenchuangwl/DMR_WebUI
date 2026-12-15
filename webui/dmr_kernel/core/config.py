"""配置读写（第 2 层）：把 ``core.configdefs`` 的定义落到账本的 ``config_item`` 表。

- ``load``：读账本；缺的键写入本环境的初始值（「待你定」的项存空值）；账本里已有但定义里没有的键忽略；
  已有的值不合法（被人手改坏）就拒绝加载，说明是哪一项——宁可不启动，也不带着错误的风控参数运行。
  只有一项例外（引擎模式）：真实模式确认 ``engine_live_confirm`` 存的不是 JSON 布尔值时按「否」加载并记警告，绝不按真。
- ``get`` / ``snapshot``：同步取缓存（给其它模块当 ``config_get`` 用）；取到的都是副本。
- ``set``：校验取值 → 需要部署级开关的项在开关没开时拒绝 → 用「改后的整份配置」做跨字段校验 → 同一事务写
  ``config_item`` 与 ``audit_log`` → 缓存更新 → 发布 ``ConfigChanged``。校验失败抛 ``configdefs.ConfigError``（中文原因），
  什么都不改。改动串行执行，所以两个各自合法、合起来冲突的修改同时到达时，后到的会按新状态重新校验。
- ``describe``：给界面和接口用的每项说明（含当前值、默认值、范围、生效方式的中文说明）。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from dmr_kernel.core import configdefs
from dmr_kernel.core.clock import Clock
from dmr_kernel.core.configdefs import APPLY_MODES, ConfigError
from dmr_kernel.core.events import ConfigChanged, EventBus
from dmr_kernel.core.types import Environment
from dmr_kernel.ledger import repo_config
from dmr_kernel.ledger.writer import Ledger

log = logging.getLogger(__name__)

__all__ = ["ConfigChange", "ConfigError", "ConfigStore"]


@dataclass(frozen=True)
class ConfigChange:
    key: str
    old: Any
    new: Any
    applies: str  # APPLY_MODES 里的中文说明
    affects_existing: bool


def _copy(value: Any) -> Any:
    """列表（接管清单）、字典（第二阶段的单币种金额表）给出副本；其余值（数、字符串、布尔、Decimal）本身不可变。"""
    if isinstance(value, list):
        return list(value)
    if isinstance(value, dict):
        return dict(value)
    return value


class ConfigStore:
    def __init__(self, ledger: Ledger, bus: EventBus, clock: Clock, environment: Environment, *,
                 deploy_switch: bool):
        self._ledger = ledger
        self._bus = bus
        self._clock = clock
        self._environment = environment
        self._deploy_switch = bool(deploy_switch)
        self._values: dict[str, Any] = {}
        self._loaded = False
        self._lock = asyncio.Lock()  # 改动串行：跨字段校验必须基于最新状态

    # ------------------------------------------------------------ 读

    async def load(self) -> None:
        """读账本，补上缺的键，解码成带类型的值放进缓存。"""
        async with self._lock:
            initial = configdefs.initial_values(self._environment)
            added = await self._ledger.write(repo_config.init_missing, initial, at_ms=self._clock.now_ms())
            if added:
                log.info("配置项首次写入初始值：%d 项（环境 %s）", len(added), self._environment.value)
            values: dict[str, Any] = {}
            for record in await self._ledger.read(repo_config.load_all):
                defn = configdefs.DEFINITIONS.get(record.key)
                if defn is None:
                    log.warning("账本里有未定义的配置项 %s，已忽略（行原样保留）", record.key)
                    continue
                if self._hidden(defn):
                    log.warning("账本里有只在引擎模式使用的配置项 %s，已忽略（行原样保留）", record.key)
                    continue
                values[record.key] = self._decode(defn, record.value)
            self._values = values
            self._loaded = True

    @staticmethod
    def _decode(defn: configdefs.ConfigDef, stored: Any) -> Any:
        if defn.key == "engine_live_confirm" and not isinstance(stored, bool):
            # 真实模式确认：账本里存的不是 JSON 布尔值（被人手改成 "yes"、1、空……）一律按「否」，绝不按真。
            # 只有引擎模式会走到这里（缺省模式下这一行在解码之前就被跳过）；set() 的换算不变。
            log.warning("账本里的配置项 %s（%s）存的不是布尔值（%.40r），按「否」处理；要打开请在设置页重新确认",
                        defn.key, defn.label, stored)
            return False
        if stored is None:
            if defn.default is None or defn.nullable:  # 「待你定」的项：还没定；可空的项：空就是它的一种取值
                return None
            raise ConfigError(f"账本里的配置项 {defn.key}（{defn.label}）为空，但它必须有值；请修正账本后再启动")
        try:
            return configdefs.validate_value(defn.key, stored)
        except ConfigError as exc:
            raise ConfigError(f"账本里的配置项 {defn.key}（{defn.label}）取值不合法：{exc}；请修正账本后再启动") from exc

    def _require_loaded(self) -> None:
        if not self._loaded:
            raise RuntimeError("配置尚未加载：先调用 load()")

    def _hidden(self, defn: configdefs.ConfigDef) -> bool:
        """这一项在本环境不存在：只在引擎模式存在的键，而环境不是引擎。"""
        if self._environment is Environment.ENGINE:
            return False
        return defn.engine_only

    def get(self, key: str) -> Any:
        """同步取当前值。未知键抛 KeyError（缺省模式下，只在引擎模式存在的键也算未知）；「待你定」且还没定的项是 None。"""
        if key not in configdefs.DEFINITIONS or self._hidden(configdefs.DEFINITIONS[key]):
            raise KeyError(key)
        self._require_loaded()
        return _copy(self._values[key])

    def snapshot(self) -> dict[str, Any]:
        self._require_loaded()
        return {key: _copy(value) for key, value in self._values.items()}

    def missing_for_live(self) -> list[str]:
        self._require_loaded()
        return configdefs.missing_for_live(self._values)

    def describe(self) -> list[dict]:
        """每项：key group label value default min max choices unit apply(中文) affects_existing
        required_for_live requires_deploy_switch note。default 是本环境的初始值。

        缺省模式：不列只在引擎模式存在的键，每项恰好上面 14 个键。引擎模式：列出全部键，每项在 14 个键之后多 6 个：
        engine_used、editable_by、nullable、engine_only、effective（引擎实际拿到的值，由接口层填，这里一律是 None）、
        kind（第二阶段 K-1：配置项的类型）；并且 min / max 是引擎模式的范围（单笔金额、单币种金额的 max 是「单笔金额上限」
        的现值）、apply 和 note 是引擎模式的文字。"""
        self._require_loaded()
        if self._environment is Environment.ENGINE:
            return [self._describe_engine(key, defn) for key, defn in configdefs.DEFINITIONS.items()]
        return [
            {
                "key": key,
                "group": defn.group,
                "label": defn.label,
                "value": _copy(self._values[key]),
                "default": _copy(defn.initial(self._environment)),
                "min": defn.min,
                "max": defn.max,
                "choices": list(defn.choices),
                "unit": defn.unit,
                "apply": APPLY_MODES[defn.apply],
                "affects_existing": defn.affects_existing,
                "required_for_live": defn.required_for_live,
                "requires_deploy_switch": defn.requires_deploy_switch,
                "note": defn.note,
            }
            for key, defn in configdefs.DEFINITIONS.items() if not defn.engine_only
        ]

    def _describe_engine(self, key: str, defn: configdefs.ConfigDef) -> dict:
        """引擎模式下一项的说明：20 个键，前 14 个的名字和顺序同缺省模式。"""
        low, high = configdefs.engine_range(defn)
        if key in ("trade_notional_usdt", "trade_notional_by_symbol"):   # 上限是另一项的现值（跨项校验用的就是它）
            limit = self._values.get("trade_notional_max_usdt")
            high = high if limit is None else limit
        return {
            "key": key,
            "group": defn.group,
            "label": defn.label,
            "value": _copy(self._values[key]),
            "default": _copy(defn.initial(self._environment)),
            "min": low,
            "max": high,
            "choices": list(defn.choices),
            "unit": defn.unit,
            "apply": self._applies(defn),
            "affects_existing": defn.affects_existing,
            "required_for_live": defn.required_for_live,
            "requires_deploy_switch": defn.requires_deploy_switch,
            "note": configdefs.ENGINE_NOTES.get(key, defn.note),
            "engine_used": defn.engine_used,
            "editable_by": list(defn.editable_by),
            "nullable": defn.nullable,
            "engine_only": defn.engine_only,
            "effective": None,
            "kind": defn.kind,                  # 第二阶段 K-1：第 20 个键
        }

    def _applies(self, defn: configdefs.ConfigDef) -> str:
        """「何时生效」的中文说明：引擎模式下有 engine_apply 的项用引擎模式的文字，其余沿用 apply。"""
        if self._environment is Environment.ENGINE and defn.engine_apply is not None:
            return configdefs.ENGINE_APPLY_MODES[defn.engine_apply]
        return APPLY_MODES[defn.apply]

    # ------------------------------------------------------------ 写

    async def set(self, key: str, value: Any, *, operator: str) -> ConfigChange:
        if not isinstance(operator, str) or not operator.strip():
            raise ValueError("operator 不能为空：配置改动必须留下是谁改的")
        self._require_loaded()
        engine = self._environment is Environment.ENGINE
        async with self._lock:
            if key in configdefs.DEFINITIONS and self._hidden(configdefs.DEFINITIONS[key]):
                raise ConfigError(f"未知的配置项：{key}")  # 最后一道保险：接口层已经按未知键拒绝过
            if engine:
                new = configdefs.validate_engine_value(key, value)  # 另加：引擎模式不使用的项、可空、收紧的范围
            else:
                new = configdefs.validate_value(key, value)  # 未知键、类型、范围、可选项
            defn = configdefs.DEFINITIONS[key]
            if defn.requires_deploy_switch and not self._deploy_switch:
                raise ConfigError(f"{defn.label} 需要部署级开关（环境变量 DMR_MODEL3_DEPLOY_SWITCH=1）才能修改，当前未开启")
            old = self._values[key]
            change = ConfigChange(key=key, old=_copy(old), new=_copy(new), applies=self._applies(defn),
                                  affects_existing=defn.affects_existing)
            if new == old:
                return change  # 没有变化：不写账本、不留审计、不发事件
            if engine:
                after = {**self._values, key: new}
                problems = (configdefs.cross_field_problems(after, engine=True)
                            + configdefs.engine_problems(after, changed=key))
            else:
                problems = configdefs.cross_field_problems({**self._values, key: new})
            if problems:
                raise ConfigError(f"{defn.label} 的新值与其它配置冲突：{'；'.join(problems)}")
            # 提交一旦开始就做完（即使调用方被取消）：账本、缓存、事件三者不能只做一半
            await asyncio.shield(self._commit(key, new, operator, old))
            return change

    async def _commit(self, key: str, new: Any, operator: str, old: Any) -> None:
        now = self._clock.now_ms()
        await self._ledger.write(repo_config.set_item, key, new, operator=operator, at_ms=now)
        self._values[key] = new
        log.info("配置项 %s 已由 %s 修改：%r -> %r", key, operator, old, new)
        self._bus.publish(ConfigChanged(key=key, at_ms=now))
