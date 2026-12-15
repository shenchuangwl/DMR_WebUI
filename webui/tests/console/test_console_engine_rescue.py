"""应急平仓通道的控制台一侧（P4 补充约定 X1 §5、§8.3、§11 V2 / V4；层 X1c）。

五种状态（甲、甲′、乙、丙、丁）由 ``engineviews.rescue_view`` 给出：横幅、状态条「引擎心跳」一格、各页正文顶上那一行、三个平仓
弹窗的顶部提示、「进行中」的文字和轮询上限、终态文字的前缀、平完之后的提醒、两种止损单警告的中文。``/state.engine`` 里没有
``rescue`` 键（内核没开通道开关）时一律照 P4，一个字不加。

前半是纯逻辑（不起任何服务）；后半在 NiceGUI 的用户模拟里跑（无浏览器、无网络），内核换成 ``console_kit`` 的假客户端。
本文件不改 ``console_kit``、``ui_kit``，要用的假 ``/state`` 都在这里拼。
"""
from __future__ import annotations

import asyncio
from datetime import timezone

import pytest
from console_kit import START_MS, EngineFakeKernelClient, make_engine_state, make_position
from ui_kit import running_console

from dmr_console import engineviews as EV
from dmr_console.i18n import EN_US, locale_scope
from dmr_console.link import LinkStatus

UTC = timezone.utc
OK_LINK = LinkStatus(last_ok_ms=START_MS - 1_000)
PHASES = ("engine", "engine_starting", "available", "manual", "starting", "active", "stuck", "unavailable")
LINKS = ("ok", "lost", "missing")

# ------------------------------------------------------------------ 约定里的原文（X1 §5.1、§5.2；逐字）

STUCK_BANNER = "引擎进程在，但没有响应：网页上的平仓可能不会被执行。请联系项目总开发师；需要马上平仓请在 Binance 页面上操作"
AVAILABLE_BANNER = "引擎没在运行。平掉此仓、部分平仓、一键全平仍然可用：会启动应急平仓通道来执行，它只能平仓、不会开仓"
ENGINE_STARTING_BANNER = ("引擎正在启动，还没有开始执行指令。平掉此仓、部分平仓、一键全平仍然可用：会启动应急平仓通道来执行，"
                          "它只能平仓、不会开仓（会先等引擎最多 45 秒）")
MANUAL_BANNER = "引擎没在运行，应急平仓通道需要项目总开发师在主机上手动启动；在那之前网页上平不了仓"
UNAVAILABLE_BANNER = "引擎没在运行，应急平仓通道用不了（读不到引擎的指向文件，应急平仓通道用不了）：需要平仓请联系项目总开发师，或在 Binance 页面上操作"
STUCK_CHANNEL_BANNER = "应急平仓通道在运行但没有响应：请联系项目总开发师，或在 Binance 页面上操作"
INVESTOR_TAIL = "。平仓之后引擎需要项目总开发师重新启动"
NOTICE_B = "引擎没在运行，以下是最后一次记录；平仓仍可用（应急平仓通道）"
NOTICE_C = "应急平仓通道运行中：持仓以下表为准，价格和浮动盈亏是引擎最后一次记录"
NOTICE_D = "引擎没在运行，以下是最后一次记录"
NOTE_B = "引擎没在运行：这次平仓由应急平仓通道执行。启动它可能要 10 到 90 秒；开仓闸会被关上。下面的数量和价格是引擎最后一次记录的，实际以回执为准"
NOTE_B_STARTING = ("引擎正在启动：会先等它最多 45 秒，等不到就由应急平仓通道执行。启动它可能要 10 到 90 秒；开仓闸会被关上。"
                   "下面的数量和价格是引擎最后一次记录的，实际以回执为准")
NOTE_C = "引擎没在运行：这次平仓由应急平仓通道执行。开仓闸会被关上。下面的数量和价格是引擎最后一次记录的，实际以回执为准"
DRY_LINE = "演练模式：不发真实订单"
WAIT_ENGINE = "引擎刚停止或正在启动：正在等它恢复（最多 45 秒）……"
START_CHANNEL = "正在启动应急平仓通道……"
HANDED = "指令已交给应急平仓通道，进行中……"
P4_RUNNING = "指令已交给引擎，进行中……"
P4_STILL_RUNNING = "还在等引擎处理，请稍后到操作日志看结果"
RESCUE_STILL_RUNNING = "仍在进行，请到操作日志查看结果"  # X1 §11 V4、V7 (1)
P4_UNKNOWN = "结果未知：请到持仓页和 Binance 页面核对"
HELD_UNLOADED = "请到持仓页核对剩下的仓；引擎重新启动之前，这些仓没有引擎管理"  # X1 §11 V7 (6)、V9 X1c-3 (3)：持仓列表还没加载时代替「还有 N 笔」
HELD_UNLOADED_EN = ("Check the remaining positions on the Positions page; until the engine is restarted, "
                    "no engine manages them")
PREFIX = "（应急平仓通道）"
STOP_ADVICE = "引擎不在，没有程序会补挂止损。建议马上对这笔仓再按一次『平掉此仓』"

# 内核的失败原文（X1 §3.4 R1–R6）：控制台原样显示，不翻译、不换字
R_MESSAGES = {
    "R1": "引擎没在运行，应急平仓通道启动失败（Failed to start dmr-engine-rescue.service: Unit not found.），指令没有发出。"
          "请联系项目总开发师；需要马上平仓请在 Binance 页面上操作",
    "R2": "引擎没在运行，应急平仓通道 90 秒内没有就绪（starting），指令没有发出。请稍后重试或联系项目总开发师；需要马上平仓请在 Binance 页面上操作",
    "R3": "引擎没在运行，应急平仓通道也没有在运行（本机设为手动启动），指令没有发出。请项目总开发师在主机上启动应急平仓通道后重试；"
          "需要马上平仓请在 Binance 页面上操作",
    "R4": "引擎没在运行，应急平仓通道启动后退出：连不上交易所，指令没有发出。需要马上平仓请在 Binance 页面上操作",
    "R5": "引擎没在运行，应急平仓通道在运行但没有响应，指令没有发出。请联系项目总开发师（停掉通道单元后重试）；需要马上平仓请在 Binance 页面上操作",
    "R6": "引擎进程占着锁，但还没有开始执行指令（正在启动或卡住），应急平仓通道拿不到锁，指令没有发出。请一两分钟后重试；"
          "一直这样请联系项目总开发师，需要马上平仓请在 Binance 页面上操作",
}
STOP_NOT_REPLACED = ("BTC/USDT: stop_order_not_replaced old_id=778899 (old order may still be live with the old quantity, "
                     "or no stop order exists)")
STOP_CANCEL_PENDING = "BTC/USDT: stop_cancel_pending 111,222"
STOP_NOT_REPLACED_ZH = "BTC/USDT 剩余的仓可能没有交易所止损单（旧单号 778899）"
STOP_CANCEL_PENDING_ZH = "BTC/USDT 的旧止损单没撤掉，单号 111,222"
DETAIL = {"unit": "dmr-engine-rescue.service", "launched": True, "launches": 1, "engine_waited_ms": 0, "start_waited_ms": 12_000,
          "mode": "dry", "pid": 31337, "gate_closed": True, "problem": None}


def rescue(phase: str, **over) -> dict:
    """``/state.engine.rescue``（X1 §3.10 的 13 个键）。"""
    messages = {"engine": "", "engine_starting": "引擎正在启动，还没有开始执行指令", "available": "引擎没在运行：平仓时会启动应急平仓通道",
                "manual": "引擎没在运行：应急平仓通道需要在主机上手动启动", "starting": "应急平仓通道启动中",
                "active": "应急平仓通道运行中", "stuck": "应急平仓通道在运行但没有响应",
                "unavailable": "读不到引擎的指向文件，应急平仓通道用不了"}
    running = phase in ("starting", "active", "stuck")
    base = {"configured": "manual" if phase == "manual" else "unit",
            "unit": None if phase == "manual" else "dmr-engine-rescue.service",
            "engine_state": {"engine": "alive", "engine_starting": "starting", "unavailable": "unknown"}.get(phase, "dead"),
            "phase": phase, "stage": None, "mode": "dry" if running else None, "pid": 31337 if running else None,
            "started_ms": START_MS - 20_000 if running else None, "heartbeat_ms": START_MS - 2_000 if running else None,
            "commands_done": 2 if running else None, "idle_deadline_ms": START_MS + 180_000 if running else None,
            "last": None, "message": messages[phase]}
    base.update(over)
    return base


def state_of(phase: str | None, link: str = "ok", *, role: str = "developer", **rescue_over) -> dict:
    engine: dict = {"link": link, "heartbeat_ms": START_MS - 75_000 if link == "lost" else START_MS - 5_000,
                    "heartbeat_age_ms": 75_000 if link == "lost" else 5_000}
    if link == "missing":
        engine["reason"] = "引擎账本文件不存在：/tmp/x.db"
    if phase is not None:
        engine["rescue"] = rescue(phase, **rescue_over)
    me = {"operator": "inv1" if role == "investor" else "dev1", "principal": "session", "reauth_valid_until_ms": None,
          "role": role, "role_label": "投资人" if role == "investor" else "项目总开发师", "role_stored": role}
    return make_engine_state(engine=engine, me=me)


def banners(state) -> list[tuple]:
    return [(b.key, b.tone, b.text, b.detail) for b in EV.engine_banners(state, START_MS, tz=UTC)]


def link_chip(state) -> tuple:
    bar = EV.build_engine_status_bar(state, OK_LINK, now_ms=START_MS, fetched_ms=START_MS - 500, tz=UTC, env_hint="engine")
    chip = next(c for c in bar.chips if c.key == "engine_link")
    return chip.text, chip.tone, chip.detail


# ------------------------------------------------------------------ rescue_view：八种 phase × 三种 link，没有 rescue 键

EXPECTED_STATE = {  # (phase, link) -> RescueView.phase
    **{("engine", link): EV.RV_ENGINE for link in ("ok", "missing")}, ("engine", "lost"): EV.RV_ENGINE_STUCK,
    **{(p, link): EV.RV_AVAILABLE for p in ("available", "engine_starting") for link in LINKS},
    **{(p, link): EV.RV_ACTIVE for p in ("starting", "active") for link in LINKS},
    **{(p, link): EV.RV_IMPOSSIBLE for p in ("manual", "unavailable", "stuck") for link in LINKS},
}


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("link", LINKS)
def test_rescue_view_maps_every_phase_and_link_to_one_of_the_five_states(phase, link):
    view = EV.rescue_view(state_of(phase, link))
    assert view.phase == EXPECTED_STATE[(phase, link)]
    assert view.rescue_phase == phase and view.enabled is True
    assert view.via_rescue is (view.phase in (EV.RV_AVAILABLE, EV.RV_ACTIVE))
    assert view.poll_limit_s == (300.0 if view.via_rescue else 90.0)  # X1 §11 V4：乙、丙 300 秒；其余照 P4 的 90 秒
    assert view.result_prefix == PREFIX


@pytest.mark.parametrize("link", LINKS)
def test_without_a_rescue_key_the_view_is_off_and_carries_nothing(link):
    view = EV.rescue_view(state_of(None, link))
    assert view == EV.RescueView()
    assert (view.phase, view.enabled, view.banner, view.link_text, view.notice, view.dialog_note, view.progress_text,
            view.poll_limit_s, view.result_prefix) == (EV.RV_OFF, False, None, None, None, None, None, 90.0, "")


def test_bad_rescue_values_count_as_off():
    for bad in ("x", 3, None, [], {"phase": "nonsense"}, {"phase": None}):
        state = make_engine_state(engine={"link": "ok", "rescue": bad})
        assert EV.rescue_view(state).phase == EV.RV_OFF, bad
    assert EV.rescue_view(None).phase == EV.RV_OFF and EV.rescue_view({"env": "standin"}).phase == EV.RV_OFF


# ------------------------------------------------------------------ 横幅：键、色调、全文；投资人多一句；不和 engine_lost 同时出

def test_banners_state_a_engine_running_is_exactly_p4():
    assert banners(state_of("engine", "ok")) == [("engine_dry", "warn", "演练：不发真实订单", "")]
    assert banners(state_of("engine", "missing")) == banners(state_of(None, "missing"))  # 甲而读不到账本：照 P4


def test_banners_state_a_prime_engine_stuck_replaces_engine_lost_and_keeps_the_heartbeat_detail():
    assert banners(state_of("engine", "lost")) == [
        ("engine_dry", "warn", "演练：不发真实订单", ""),
        ("engine_stuck", "danger", STUCK_BANNER, "最后心跳 2025-10-09 08:52:05（75 秒前）")]


@pytest.mark.parametrize("phase,key,tone,text", [
    ("available", "rescue_available", "danger", AVAILABLE_BANNER),
    ("engine_starting", "rescue_available", "danger", ENGINE_STARTING_BANNER),
    ("starting", "rescue_active", "warn", "应急平仓通道启动中（演练，已处理 2 条指令）：只能平仓。它退出之前引擎不能启动"),
    ("active", "rescue_active", "warn", "应急平仓通道运行中（演练，已处理 2 条指令）：只能平仓。它退出之前引擎不能启动"),
    ("manual", "rescue_impossible", "danger", MANUAL_BANNER),
    ("unavailable", "rescue_impossible", "danger", UNAVAILABLE_BANNER),
    ("stuck", "rescue_impossible", "danger", STUCK_CHANNEL_BANNER),
])
@pytest.mark.parametrize("link", LINKS)
def test_banners_states_b_c_d_full_text_and_no_engine_lost(phase, key, tone, text, link):
    got = banners(state_of(phase, link))
    keys = [b[0] for b in got]
    assert got[:2] == [("engine_dry", "warn", "演练：不发真实订单", ""), (key, tone, text, "")]
    assert "engine_lost" not in keys and "engine_stuck" not in keys  # 同一件事只说一遍
    assert ("engine_missing" in keys) is (link == "missing")  # 读不到账本照出
    if link == "missing":
        assert got[2] == ("engine_missing", "danger", "读不到引擎账本：持仓、订单、逐笔暂时显示不出来", "引擎账本文件不存在：/tmp/x.db")


@pytest.mark.parametrize("phase,text", [
    ("available", AVAILABLE_BANNER), ("engine_starting", ENGINE_STARTING_BANNER),
    ("active", "应急平仓通道运行中（演练，已处理 2 条指令）：只能平仓。它退出之前引擎不能启动"),
    ("manual", MANUAL_BANNER), ("stuck", STUCK_CHANNEL_BANNER), ("unavailable", UNAVAILABLE_BANNER),
])
def test_investor_gets_one_more_sentence_at_the_end_of_the_b_c_d_banners(phase, text):
    rescue_banner = banners(state_of(phase, "lost", role="investor"))[1]
    assert rescue_banner[2] == text + INVESTOR_TAIL
    assert banners(state_of(phase, "lost"))[1][2] == text  # 项目总开发师没有这一句


def test_investor_sentence_is_not_added_in_states_a_and_a_prime():
    assert banners(state_of("engine", "lost", role="investor"))[1][2] == STUCK_BANNER
    assert banners(state_of("engine", "ok", role="investor")) == [("engine_dry", "warn", "演练：不发真实订单", "")]


def test_active_banner_with_unknown_mode_and_count():
    state = state_of("starting", mode=None, commands_done=None)
    assert banners(state)[1][2] == "应急平仓通道启动中（模式未知，已处理 — 条指令）：只能平仓。它退出之前引擎不能启动"
    assert banners(state_of("active", mode="live", commands_done=0))[1][2] == \
        "应急平仓通道运行中（真实，已处理 0 条指令）：只能平仓。它退出之前引擎不能启动"


# ------------------------------------------------------------------ 状态条「引擎心跳」一格

def test_link_chip_in_each_state():
    assert link_chip(state_of("engine", "ok")) == ("5 秒前", "ok", "")  # 甲：P4
    assert link_chip(state_of("engine", "lost")) == ("失联 1 分 15 秒", "danger", "进程在，没有响应")  # 甲′：P4 + 详情
    for link in LINKS:
        assert link_chip(state_of("available", link)) == ("引擎没在运行", "danger", "可平仓：会启动应急平仓通道")
        assert link_chip(state_of("engine_starting", link)) == ("引擎启动中", "danger", "可平仓：会启动应急平仓通道")
        assert link_chip(state_of("active", link)) == ("应急平仓通道运行中", "warn", "演练 · 进程 31337 · 已处理 2 条 · 预计 08:56:20 退出")
        assert link_chip(state_of("starting", link)) == ("应急平仓通道启动中", "warn", "演练 · 进程 31337 · 已处理 2 条 · 预计 08:56:20 退出")
        assert link_chip(state_of("manual", link)) == ("引擎没在运行", "danger", MANUAL_BANNER)
        assert link_chip(state_of("stuck", link)) == ("引擎没在运行", "danger", STUCK_CHANNEL_BANNER)
        assert link_chip(state_of("unavailable", link)) == ("引擎没在运行", "danger", UNAVAILABLE_BANNER)


def test_status_bar_other_chips_and_banners_do_not_depend_on_the_rescue_key_except_the_engine_link_cell():
    for link in LINKS:
        on = EV.build_engine_status_bar(state_of("active", link), OK_LINK, now_ms=START_MS, fetched_ms=START_MS - 500, tz=UTC)
        off = EV.build_engine_status_bar(state_of(None, link), OK_LINK, now_ms=START_MS, fetched_ms=START_MS - 500, tz=UTC)
        assert [c for c in on.chips if c.key != "engine_link"] == [c for c in off.chips if c.key != "engine_link"]
        assert len(on.chips) == 16 and [c.key for c in on.chips] == list(EV.ENGINE_STATUS_BAR_FIELDS)  # 不新增格子


# ------------------------------------------------------------------ 各页正文顶上那一行

def test_body_notice_in_each_state():
    lost_p4 = "引擎失联，以下是最后一次记录（最后心跳 2025-10-09 08:52:05）"
    assert EV.engine_link_notice(state_of("engine", "ok"), tz=UTC) is None  # 甲：不显示
    assert EV.engine_link_notice(state_of("engine", "missing"), tz=UTC) == "读不到引擎账本，以下各表可能是空的"  # 甲：P4 照旧
    assert EV.engine_link_notice(state_of("engine", "lost"), tz=UTC) == lost_p4  # 甲′：P4 的那一句
    for link in LINKS:
        for phase in ("available", "engine_starting"):
            assert EV.engine_link_notice(state_of(phase, link), tz=UTC) == NOTICE_B
        for phase in ("starting", "active"):
            assert EV.engine_link_notice(state_of(phase, link), tz=UTC) == NOTICE_C
        for phase in ("manual", "unavailable", "stuck"):
            assert EV.engine_link_notice(state_of(phase, link), tz=UTC) == NOTICE_D


# ------------------------------------------------------------------ 未启用：link 三种取值下和 P4 逐项相同

P4_OFF = {  # P4 层（C1、C2）测试里钉住的同一批输出；开关没开时必须一个字不差
    "ok": ([("engine_dry", "warn", "演练：不发真实订单", "")], None, ("5 秒前", "ok", "")),
    "lost": ([("engine_dry", "warn", "演练：不发真实订单", ""),
              ("engine_lost", "danger", "引擎失联", "最后心跳 2025-10-09 08:52:05（75 秒前）")],
             "引擎失联，以下是最后一次记录（最后心跳 2025-10-09 08:52:05）", ("失联 1 分 15 秒", "danger", "")),
    "missing": ([("engine_dry", "warn", "演练：不发真实订单", ""),
                 ("engine_missing", "danger", "读不到引擎账本：持仓、订单、逐笔暂时显示不出来", "引擎账本文件不存在：/tmp/x.db")],
                "读不到引擎账本，以下各表可能是空的", ("读不到引擎账本", "danger", "引擎账本文件不存在：/tmp/x.db")),
}


@pytest.mark.parametrize("link", LINKS)
def test_switch_off_banners_notice_and_link_cell_are_exactly_p4(link):
    state = state_of(None, link)
    expected_banners, expected_notice, expected_chip = P4_OFF[link]
    assert banners(state) == expected_banners
    assert EV.engine_link_notice(state, tz=UTC) == expected_notice
    assert link_chip(state) == expected_chip
    # 状态 甲（开关开着、引擎在运行，link 不是 lost）同样照 P4
    if link != "lost":
        engine_on = state_of("engine", link)
        assert banners(engine_on) == expected_banners and EV.engine_link_notice(engine_on, tz=UTC) == expected_notice
        assert link_chip(engine_on) == expected_chip


def test_switch_off_close_results_are_exactly_p4():
    state = state_of(None, "lost")
    result = {"position_closed": True, "outcome": "closed", "warnings": [STOP_NOT_REPLACED]}
    for op in ("close_one", "partial_close"):
        for status, data in (("succeeded", result), ("failed", {"message": R_MESSAGES["R1"]}), ("running", {}),
                             ("unknown", {"reason": "回执超时"})):
            got = EV.rescue_close_result(op, status, data, state, positions=[make_position(id=2)], position_id=1)
            assert got == EV.RescueEnding(EV.close_result(op, status, data))  # 警告原文，不加任何段
    assert EV.rescue_close_result("close_one", "succeeded", result, state).ending.warnings == (STOP_NOT_REPLACED,)
    for status, data in (("succeeded", {"warnings": ["account_positions_unreadable", STOP_CANCEL_PENDING]}),
                         ("succeeded", {}), ("failed", {"message": "x"})):
        assert EV.rescue_close_all_ending(status, data, state) == EV.close_all_ending(status, data)


# ------------------------------------------------------------------ 弹窗：顶部提示、「进行中」文字、轮询上限

def test_dialog_note_in_each_state():
    assert EV.rescue_view(state_of("available")).dialog_note == NOTE_B
    assert EV.rescue_view(state_of("engine_starting")).dialog_note == NOTE_B_STARTING
    assert EV.rescue_view(state_of("active")).dialog_note == NOTE_C + "\n" + DRY_LINE  # 演练：照 P4 写「演练模式：不发真实订单」
    assert EV.rescue_view(state_of("starting", mode="live")).dialog_note == NOTE_C
    assert EV.rescue_view(state_of("manual")).dialog_note == MANUAL_BANNER  # 丁：横幅的同一句话
    assert EV.rescue_view(state_of("stuck")).dialog_note == STUCK_CHANNEL_BANNER
    assert EV.rescue_view(state_of("unavailable")).dialog_note == UNAVAILABLE_BANNER
    assert EV.rescue_view(state_of("engine")).dialog_note is None
    assert EV.rescue_view(state_of("engine", "lost")).dialog_note is None
    assert EV.rescue_view(state_of(None)).dialog_note is None


@pytest.mark.parametrize("phase", ("available", "engine_starting", "starting", "active"))
def test_running_text_follows_the_three_stage_values(phase):
    assert EV.rescue_view(state_of(phase, stage="wait_engine")).progress_text == WAIT_ENGINE
    assert EV.rescue_view(state_of(phase, stage="start_channel")).progress_text == START_CHANNEL
    expected_null = {"active": HANDED, "starting": START_CHANNEL, "engine_starting": WAIT_ENGINE, "available": START_CHANNEL}
    assert EV.rescue_view(state_of(phase, stage=None)).progress_text == expected_null[phase]
    assert EV.rescue_view(state_of(phase, stage="bogus")).progress_text == expected_null[phase]


def test_running_text_is_p4_outside_states_b_and_c():
    # X1 §11 V16 (1)（D1）：不论哪种状态，有 rescue.stage 就按 stage 显示；没有 stage（或不认得）时才照 P4（None）
    for phase, link in (("engine", "ok"), ("engine", "lost"), ("manual", "ok"), ("stuck", "ok"), ("unavailable", "ok")):
        assert EV.rescue_view(state_of(phase, link, stage="wait_engine")).progress_text == WAIT_ENGINE
        assert EV.rescue_view(state_of(phase, link, stage="start_channel")).progress_text == START_CHANNEL
        assert EV.rescue_view(state_of(phase, link, stage=None)).progress_text is None
        assert EV.rescue_view(state_of(phase, link, stage="bogus")).progress_text is None
    assert EV.rescue_view(state_of(None)).progress_text is None


def test_poll_limit_constants_and_close_all_formula():
    assert EV.RESCUE_POLL_LIMIT_S == 300.0  # X1 §11 V4（§5.2 原写 240）
    assert EV.ENGINE_POLL_LIMIT_S == 90.0  # P4 不变
    # max(300, 45 + 90 + max(60, close_all_timeout_s) + 15)
    assert EV.rescue_close_all_poll_limit_s([{"key": "close_all_timeout_s", "value": 120}]) == 300.0
    assert EV.rescue_close_all_poll_limit_s([{"key": "close_all_timeout_s", "value": 151}]) == 301.0
    assert EV.rescue_close_all_poll_limit_s([{"key": "close_all_timeout_s", "value": 600}]) == 750.0
    assert EV.rescue_close_all_poll_limit_s([{"key": "close_all_timeout_s", "value": 30}]) == 300.0
    assert EV.rescue_close_all_poll_limit_s(None) == 300.0
    assert EV.rescue_close_all_poll_limit_s([{"key": "close_all_timeout_s", "value": "abc"}, "junk"]) == 300.0


# ------------------------------------------------------------------ 终态：前缀、平完之后的提醒、止损单警告、R1–R6 原样

def test_via_rescue_success_gets_the_prefix_and_the_after_close_note_with_the_right_count():
    state = state_of("active")
    positions = [make_position(id=1), make_position(id=2, symbol="ETHUSDT"), make_position(id=3, symbol="SOLUSDT", status="closed")]
    closed = EV.rescue_close_result("close_one", "succeeded", {"position_closed": True, "outcome": "closed", "rescue": DETAIL},
                                    state, positions=positions, position_id=1)
    assert closed.ending == EV.OpEnding(PREFIX + "已平仓", "ok", ())
    assert closed.after_close == ("引擎仍未运行：还有 1 笔持仓在引擎重新启动之前没有引擎管理（已挂在交易所上的止损单仍有效）。"
                                  "请联系项目总开发师启动引擎，或用一键全平全部平掉")
    assert closed.stop_advice == "" and closed.dry_note == DRY_LINE
    partial = EV.rescue_close_result("partial_close", "succeeded",
                                     {"position_closed": False, "remaining_amount": "0.005", "rescue": DETAIL},
                                     state, positions=positions, position_id=1)
    assert partial.ending.text == PREFIX + "已部分平仓，剩余 0.005"
    assert "还有 2 笔持仓" in partial.after_close  # 部分平仓：这一笔还在，算进去


def test_no_after_close_note_when_no_position_is_left():
    state = state_of("active")
    got = EV.rescue_close_result("close_one", "succeeded", {"position_closed": True, "rescue": DETAIL}, state,
                                 positions=[make_position(id=1)], position_id=1)
    assert got.after_close == "" and got.ending.text == PREFIX + "已平仓"
    assert EV.rescue_close_result("close_one", "succeeded", {"position_closed": True, "rescue": DETAIL}, state,
                                  positions=[], position_id=1).after_close == ""


def test_stop_warnings_in_chinese_danger_and_press_again_via_rescue():
    state = state_of("active")
    result = {"position_closed": False, "remaining_amount": "0.005", "rescue": dict(DETAIL, mode="live"),
              "warnings": [STOP_NOT_REPLACED, STOP_CANCEL_PENDING, "BTC/USDT: something_else"]}
    got = EV.rescue_close_result("partial_close", "succeeded", result, state, positions=[make_position(id=1)], position_id=1)
    assert got.ending.warnings == (STOP_NOT_REPLACED_ZH, STOP_CANCEL_PENDING_ZH, "BTC/USDT: something_else")
    assert got.ending.tone == "danger" and got.stop_advice == STOP_ADVICE
    assert got.dry_note == ""  # 真实模式没有演练那一句


def test_stop_warnings_with_the_engine_running_only_get_the_translation():
    state = state_of("engine")
    got = EV.rescue_close_result("partial_close", "succeeded",
                                 {"position_closed": False, "remaining_amount": "0.005", "warnings": [STOP_NOT_REPLACED]},
                                 state, positions=[make_position(id=1)], position_id=1)
    assert got.ending == EV.OpEnding("已部分平仓，剩余 0.005", "warn", (STOP_NOT_REPLACED_ZH,))
    assert (got.stop_advice, got.after_close, got.dry_note) == ("", "", "")


def test_stop_warning_text_and_unknown_shapes():
    assert EV.stop_warning_text(STOP_NOT_REPLACED) == STOP_NOT_REPLACED_ZH
    assert EV.stop_warning_text(STOP_CANCEL_PENDING) == STOP_CANCEL_PENDING_ZH
    assert EV.stop_warning_text("ETH/USDT: stop_order_not_replaced") == "ETH/USDT 剩余的仓可能没有交易所止损单（旧单号 —）"
    assert EV.stop_warning_text("stop_cancel_pending 5") == "stop_cancel_pending 5"  # 没有币种：原样
    assert EV.stop_warning_text("account_positions_unreadable") == "account_positions_unreadable"
    assert EV.is_stop_warning(STOP_NOT_REPLACED) and EV.is_stop_warning(STOP_CANCEL_PENDING)
    assert not EV.is_stop_warning("BTC/USDT: exchange_remainder_untracked 0.1")


@pytest.mark.parametrize("code", sorted(R_MESSAGES))
def test_r1_to_r6_messages_are_shown_as_given_after_the_prefix(code):
    state = state_of("available")
    for op in ("close_one", "partial_close"):
        got = EV.rescue_close_result(op, "failed", {"message": R_MESSAGES[code], "rescue": dict(DETAIL, problem="x")}, state)
        assert got.ending == EV.OpEnding(PREFIX + R_MESSAGES[code], "danger")
        assert (got.stop_advice, got.after_close) == ("", "")
    ca = EV.rescue_close_all_ending("failed", {"message": R_MESSAGES[code], "rescue": DETAIL, "per_position": []}, state)
    assert ca == EV.OpEnding(PREFIX + R_MESSAGES[code], "danger")


def test_close_all_ending_via_rescue_translates_and_prefixes():
    state = state_of("active")
    result = {"status": "ok", "rescue": DETAIL, "warnings": ["account_positions_unreadable", STOP_CANCEL_PENDING,
                                                             "BTC/USDT: exchange_remainder_untracked 0.001"]}
    got = EV.rescue_close_all_ending("succeeded", result, state)
    assert got == EV.OpEnding(PREFIX + "已执行，但带有警告，请到持仓页和 Binance 页面核对", "warn",
                              ("平完之后没能读到账户持仓：账户里有没有引擎没记录的仓，不知道", STOP_CANCEL_PENDING_ZH,
                               "BTC/USDT 下了平仓单，交易所上还剩 0.001"))
    assert EV.rescue_close_all_ending("succeeded", {"status": "ok", "rescue": DETAIL}, state) is None  # 没有警告：照旧
    assert EV.rescue_finish_text("完成：succeeded", result) == PREFIX + "完成：succeeded"
    assert EV.rescue_finish_text("完成：succeeded", {"status": "ok"}) == "完成：succeeded"
    # 引擎执行的（甲，开关开着）：只多止损单译文
    engine = EV.rescue_close_all_ending("succeeded", {"warnings": [STOP_CANCEL_PENDING]}, state_of("engine"))
    assert engine == EV.OpEnding("引擎已执行，但带有警告，请到持仓页和 Binance 页面核对", "warn", (STOP_CANCEL_PENDING_ZH,))
    assert EV.rescue_close_all_ending("failed", {"message": "引擎回执：failed"}, state_of("engine")) is None


def test_every_new_text_has_an_english_translation():
    with locale_scope(EN_US):
        view = EV.rescue_view(state_of("active", role="investor"))
        assert view.banner.text == ("Rescue close channel running (Dry run, 2 commands handled): close only. The engine cannot "
                                    "start until it exits. After closing, the lead developer has to restart the engine")
        assert EV.stop_warning_text(STOP_CANCEL_PENDING) == "BTC/USDT: the old stop order was not cancelled, order id 111,222"


# ------------------------------------------------------------------ 页面（假内核）

ENGINE_HEALTH = {"status": "ok", "env": "engine", "version": "0.1.0", "time_ms": START_MS}
SEAT_MINE = {"holder_session_id": "sess-1", "holder_operator": "admin", "lease_until_ms": None, "mine": True}
ALL_OPS = ("start", "stop", "switch", "switch_confirm", "switch_cancel", "partial_close", "close_one", "close_all", "abort")
PREVIEW = {"position_id": 1, "position_version": 3, "live_qty": "0.010", "close_qty": "0.005", "remaining_qty": "0.005",
           "remaining_notional": "300", "min_notional": "100", "mark_price": "60100", "warnings": []}
RUNNING = {"op_id": "x", "status": "running", "result": {"status": "running"}}
CA_PREVIEW = {"scope": "all_managed", "model_version": 12,
              "included": [{"id": 1, "symbol": "BTCUSDT", "side": "LONG", "qty": "0.010"}], "excluded": [], "mixed_included": []}


def page_state(phase: str | None, link: str = "ok", **rescue_over) -> dict:
    allowed = {k: {"allowed": True, "reason": "", "needs_live_read": False, "note": ""} for k in ALL_OPS}
    state = state_of(phase, link, **rescue_over)
    state.update(seat=SEAT_MINE, allowed=allowed)
    return state


def engine_api(holder: dict) -> EngineFakeKernelClient:
    """``holder["state"]`` 可以在测试途中换掉（假内核每次 GET /state 现取）。"""
    api = EngineFakeKernelClient()
    api.set("health", ENGINE_HEALTH)
    api.set("state", lambda token: holder["state"])
    api.set("positions", [make_position(id=1), make_position(id=2, symbol="ETHUSDT", version=5)])
    api.set("POST /ops/partial_close/preview", {"op_id": None, "status": "succeeded", "result": PREVIEW})
    api.set("POST /ops/close_all/preview", {"op_id": None, "status": "succeeded", "result": CA_PREVIEW})
    return api


def script_operation(api, final: dict, *, running_polls: int = 2) -> None:
    seen = {"n": 0}

    def answer(op_id):
        seen["n"] += 1
        if seen["n"] <= running_polls:
            return {"op_id": op_id, "status": "running", "result": None}
        return {"op_id": op_id, **final}

    api.set("GET /operations", answer)


async def open_positions(h) -> None:
    await h.login()
    await h.wait_until(lambda: h.has("chip-engine_mode") and h.text("chip-engine_mode") == "演练", "引擎模式的外壳")
    await h.goto("/positions", "group-strategy")
    await h.wait_until(lambda: h.has("btn-closeone-1") and h.enabled("btn-closeone-1"), "行内按钮可点")


def in_alert_area(h, marker: str) -> bool:
    return any(e.id == h.element(marker).id for e in h.element("banners").descendants())


async def test_state_b_page_banner_cell_notice_and_close_one_through_the_channel():
    holder = {"state": page_state("available", "lost")}
    api = engine_api(holder)
    api.set("POST /ops/close_one", RUNNING)
    script_operation(api, {"status": "succeeded",
                           "result": {"position_closed": True, "outcome": "closed", "rescue": DETAIL, "warnings": []}},
                     running_polls=8)
    async with running_console(api) as h:
        await open_positions(h)
        await h.wait_until(lambda: h.has("banner-rescue_available"), "乙状态的横幅")
        assert h.text("banner-text-rescue_available") == AVAILABLE_BANNER
        assert in_alert_area(h, "banner-rescue_available")  # 和 engine_lost 同一个容器（通栏告警区）
        assert "dmr-banner-danger" in h.element("banner-rescue_available").classes
        assert not h.has("banner-engine_lost")
        assert h.text("chip-engine_link") == "引擎没在运行"
        await h.wait_until(lambda: h.visible("engine-notice"), "正文顶上那一行")
        assert h.text("engine-notice") == NOTICE_B
        assert "dmr-eng-lost" in h.element("statusbar").classes  # link 不是 ok：状态条标红照旧
        assert h.enabled("btn-closeone-1") and h.enabled("btn-partial-1")  # 乙：平仓按钮可用
        h.click("btn-closeone-1")
        await h.wait_until(lambda: h.has("closeone-confirm"), "平掉此仓弹窗")
        assert h.text("closeone-rescue-note") == NOTE_B
        assert "dmr-eng-note--warn" in h.element("closeone-rescue-note").classes
        h.click("closeone-confirm")
        await h.wait_text("closeone-message", START_CHANNEL)  # 乙、stage 还没给出：先说正在启动通道
        holder["state"] = page_state("available", "lost", stage="start_channel")
        h.advance(1)  # 假时钟不走就不会再拉 /state
        await h.wait_text("closeone-message", PREFIX + "已平仓")
        assert "dmr-result-ok" in h.element("closeone-message").classes
        assert h.text("closeone-rescue-after") == ("引擎仍未运行：还有 1 笔持仓在引擎重新启动之前没有引擎管理（已挂在交易所上的止损单仍有效）。"
                                                   "请联系项目总开发师启动引擎，或用一键全平全部平掉")
        assert h.text("closeone-rescue-dry") == DRY_LINE
        assert not h.has("closeone-rescue-advice")


async def test_state_c_partial_close_running_text_follows_stage_and_polls_up_to_300_seconds():
    holder = {"state": page_state("engine_starting", "lost")}
    api = engine_api(holder)
    api.set("POST /ops/partial_close/confirm", RUNNING)
    script_operation(api, {"status": "succeeded", "result": {}}, running_polls=10_000)
    async with running_console(api) as h:
        await open_positions(h)
        h.click("btn-partial-1")
        await h.wait_until(lambda: h.has("partial-ratio-50"), "部分平仓弹窗")
        assert h.text("partial-rescue-note") == NOTE_B_STARTING
        h.click("partial-ratio-50")
        await h.wait_until(lambda: h.enabled("partial-confirm"), "可确认")
        h.click("partial-confirm")
        await h.wait_text("partial-message", WAIT_ENGINE)
        holder["state"] = page_state("available", "lost", stage="start_channel")
        h.advance(1)  # 假时钟不走就不会再拉 /state
        await h.wait_text("partial-message", START_CHANNEL)
        holder["state"] = page_state("active", "lost")
        h.advance(1)  # 假时钟不走就不会再拉 /state
        await h.wait_text("partial-message", HANDED)
        h.advance(91)  # 过了 P4 的 90 秒：乙、丙状态下还在轮询
        await asyncio.sleep(0.3)
        assert h.text("partial-message") == HANDED
        calls = len(api.calls_of("GET /operations"))
        await h.wait_until(lambda: len(api.calls_of("GET /operations")) > calls, "仍在轮询")
        h.advance(210)  # 共 303 秒
        await h.wait_text("partial-message", RESCUE_STILL_RUNNING)  # X1 §11 V7 (1)：走通道时到时限不用 P4 的「还在等引擎处理」
        calls = len(api.calls_of("GET /operations"))
        await asyncio.sleep(0.3)
        assert len(api.calls_of("GET /operations")) == calls  # 到时限就停


async def test_state_c_partial_close_success_with_stop_warning_is_danger_and_says_press_close_again():
    holder = {"state": page_state("active", "lost")}
    api = engine_api(holder)
    api.set("POST /ops/partial_close/confirm", {"op_id": "x", "status": "succeeded", "result": {
        "position_closed": False, "remaining_amount": "0.005", "rescue": DETAIL, "warnings": [STOP_NOT_REPLACED]}})
    async with running_console(api) as h:
        await open_positions(h)
        h.click("btn-partial-1")
        await h.wait_until(lambda: h.has("partial-ratio-50"), "部分平仓弹窗")
        assert h.text("partial-rescue-note") == NOTE_C + "\n" + DRY_LINE
        h.click("partial-ratio-50")
        await h.wait_until(lambda: h.enabled("partial-confirm"), "可确认")
        h.click("partial-confirm")
        await h.wait_text("partial-message", PREFIX + "已部分平仓，剩余 0.005")
        assert "dmr-result-refused" in h.element("partial-message").classes  # 危险色
        items = [e.text for e in h.element("partial-warnings").descendants() if getattr(e, "tag", "") == "li"]
        assert items == [STOP_NOT_REPLACED_ZH]
        assert h.text("partial-rescue-advice") == STOP_ADVICE
        assert "dmr-eng-live-warning" in h.element("partial-rescue-advice").classes
        assert "还有 2 笔持仓" in h.text("partial-rescue-after")


@pytest.mark.parametrize("phase,code", [("manual", "R3"), ("stuck", "R5")])
async def test_state_d_buttons_stay_enabled_and_the_kernel_failure_text_is_shown_as_given(phase, code):
    holder = {"state": page_state(phase, "lost")}
    api = engine_api(holder)
    api.set("POST /ops/close_one", {"op_id": "x", "status": "failed",
                                    "result": {"message": R_MESSAGES[code], "rescue": dict(DETAIL, launched=False)}})
    async with running_console(api) as h:
        await open_positions(h)
        await h.wait_until(lambda: h.has("banner-rescue_impossible"), "丁状态的横幅")
        assert not h.has("banner-engine_lost")
        assert h.enabled("btn-closeone-1") and h.enabled("btn-partial-1")  # 丁：不置灰（通道可能刚被人手动起来）
        assert h.text("chip-engine_link") == "引擎没在运行"
        h.click("btn-closeone-1")
        await h.wait_until(lambda: h.has("closeone-confirm"), "平掉此仓弹窗")
        assert h.text("closeone-rescue-note") == (MANUAL_BANNER if phase == "manual" else STUCK_CHANNEL_BANNER)
        h.click("closeone-confirm")
        await h.wait_text("closeone-message", PREFIX + R_MESSAGES[code])
        assert "dmr-result-refused" in h.element("closeone-message").classes


async def test_close_all_in_state_b_follows_stage_stops_at_the_config_based_limit_and_prefixes_the_ending():
    holder = {"state": page_state("available", "lost")}
    api = engine_api(holder)
    api.set("config", [{"key": "close_all_timeout_s", "value": 600}])
    api.set("POST /ops/close_all/confirm", RUNNING)
    script_operation(api, {"status": "running", "result": None}, running_polls=10_000)
    async with running_console(api) as h:
        await h.login()
        await h.wait_until(lambda: h.has("chip-engine_mode") and h.text("chip-engine_mode") == "演练", "引擎模式的外壳")
        await h.wait_until(lambda: h.enabled("btn-close_all"), "一键全平可点")
        h.click("btn-close_all")
        await h.wait_until(lambda: h.has("dlg-close-all"), "一键全平弹窗")
        assert h.text("ca-rescue-note") == NOTE_B
        h.click("ca-scope-all_managed")
        await h.wait_until(lambda: "BTCUSDT" in [r["symbol"] for r in h.rows_of_table("ca-included-table")], "包含列表")
        h.type("ca-password", "pw-admin")
        await h.wait_until(lambda: h.enabled("ca-confirm"), "可确认")
        h.click("ca-confirm")
        await h.wait_text("ca-progress", START_CHANNEL)
        await h.wait_until(lambda: len(api.calls_of("config")) >= 1, "取一键全平时限")
        holder["state"] = page_state("active", "lost")
        h.advance(1)  # 假时钟不走就不会再拉 /state
        await h.wait_text("ca-progress", HANDED)
        h.advance(301)  # 共 302 秒；时限是 max(300, 45 + 90 + 600 + 15) = 750 秒：还没到
        await asyncio.sleep(0.3)
        assert h.text("ca-progress") == HANDED
        h.advance(450)  # 共 752 秒
        await h.wait_text("ca-progress", "仍在进行，请到操作日志查看结果")
        calls = len(api.calls_of("GET /operations"))
        await asyncio.sleep(0.3)
        assert len(api.calls_of("GET /operations")) == calls


async def test_close_all_through_the_channel_with_a_stop_warning_prefixes_and_translates():
    holder = {"state": page_state("active", "lost")}
    api = engine_api(holder)
    result = {"status": "ok", "rescue": DETAIL, "warnings": [STOP_CANCEL_PENDING],
              "per_position": [{"position_id": 1, "symbol": "BTCUSDT", "side": "LONG", "result": "closed", "detail": ""}]}
    api.set("POST /ops/close_all/confirm", {"op_id": "x", "status": "succeeded", "result": result})
    async with running_console(api) as h:
        await h.login()
        await h.wait_until(lambda: h.has("chip-engine_mode") and h.text("chip-engine_mode") == "演练", "引擎模式的外壳")
        await h.wait_until(lambda: h.enabled("btn-close_all"), "一键全平可点")
        h.click("btn-close_all")
        await h.wait_until(lambda: h.has("dlg-close-all"), "一键全平弹窗")
        assert h.text("ca-rescue-note") == NOTE_C + "\n" + DRY_LINE
        h.click("ca-scope-all_managed")
        await h.wait_until(lambda: "BTCUSDT" in [r["symbol"] for r in h.rows_of_table("ca-included-table")], "包含列表")
        h.type("ca-password", "pw-admin")
        await h.wait_until(lambda: h.enabled("ca-confirm"), "可确认")
        h.click("ca-confirm")
        await h.wait_text("ca-message", PREFIX + "已执行，但带有警告，请到持仓页和 Binance 页面核对")
        assert h.text("ca-progress") == PREFIX + "完成：succeeded"
        items = [e.text for e in h.element("ca-warnings").descendants() if getattr(e, "tag", "") == "li"]
        assert items == [STOP_CANCEL_PENDING_ZH]


async def test_engine_running_with_the_switch_on_close_one_only_translates_the_stop_warning():
    holder = {"state": page_state("engine", "ok")}
    api = engine_api(holder)
    api.set("POST /ops/close_one", {"op_id": "x", "status": "succeeded",
                                    "result": {"position_closed": True, "outcome": "closed", "warnings": [STOP_CANCEL_PENDING]}})
    async with running_console(api) as h:
        await open_positions(h)
        for key in EV.RESCUE_BANNER_KEYS:
            assert not h.has(f"banner-{key}"), key
        h.click("btn-closeone-1")
        await h.wait_until(lambda: h.has("closeone-confirm"), "平掉此仓弹窗")
        assert not h.has("closeone-rescue-note")  # 甲：没有顶部提示
        h.click("closeone-confirm")
        await h.wait_text("closeone-message", "已平仓")  # 没有前缀
        assert "dmr-eng-result-warn" in h.element("closeone-message").classes  # 照 P4：成功带警告是警示色
        items = [e.text for e in h.element("closeone-warnings").descendants() if getattr(e, "tag", "") == "li"]
        assert items == [STOP_CANCEL_PENDING_ZH]
        assert not h.has("closeone-rescue-advice") and not h.has("closeone-rescue-after")


async def test_switch_off_page_is_p4_lost_banner_no_rescue_note_raw_warning_and_90_seconds():
    holder = {"state": page_state(None, "lost")}
    api = engine_api(holder)
    api.set("POST /ops/close_one", RUNNING)
    script_operation(api, {"status": "succeeded", "result": {}}, running_polls=10_000)
    async with running_console(api) as h:
        await open_positions(h)
        await h.wait_until(lambda: h.has("banner-engine_lost"), "P4 的失联横幅")
        for key in EV.RESCUE_BANNER_KEYS:
            assert not h.has(f"banner-{key}"), key
        assert h.text("chip-engine_link").startswith("失联")
        assert h.text("engine-notice") == "引擎失联，以下是最后一次记录（最后心跳 2025-10-09 15:52:05）"
        h.click("btn-closeone-1")
        await h.wait_until(lambda: h.has("closeone-confirm"), "平掉此仓弹窗")
        assert not h.has("closeone-rescue-note")
        h.click("closeone-confirm")
        await h.wait_text("closeone-message", P4_RUNNING)
        await h.wait_until(lambda: len(api.calls_of("GET /operations")) >= 2, "在轮询")
        h.advance(91)
        await h.wait_text("closeone-message", P4_STILL_RUNNING)  # 照 P4：90 秒


async def test_switch_off_close_one_warning_stays_raw():
    holder = {"state": page_state(None, "ok")}
    api = engine_api(holder)
    api.set("POST /ops/close_one", {"op_id": "x", "status": "succeeded",
                                    "result": {"position_closed": True, "outcome": "closed", "warnings": [STOP_NOT_REPLACED]}})
    async with running_console(api) as h:
        await open_positions(h)
        h.click("btn-closeone-1")
        await h.wait_until(lambda: h.has("closeone-confirm"), "平掉此仓弹窗")
        h.click("closeone-confirm")
        await h.wait_text("closeone-message", "已平仓")
        items = [e.text for e in h.element("closeone-warnings").descendants() if getattr(e, "tag", "") == "li"]
        assert items == [STOP_NOT_REPLACED]  # 开关没开：引擎原文，不翻译（P4 原样）


# ------------------------------------------------------------------ X1 §11 V7（层 X1c-2）：评审 X1c-R1 … R6 的补做

def test_v7_1_still_running_text_after_the_limit_via_rescue_and_p4_otherwise():
    assert EV.rescue_still_running(True) == EV.OpEnding(RESCUE_STILL_RUNNING, "unknown")
    assert EV.rescue_still_running(False) == EV.close_still_running() == EV.OpEnding(P4_STILL_RUNNING, "unknown")
    with locale_scope(EN_US):
        assert EV.rescue_still_running(True).text == "Still in progress; see the operation log for the result"


@pytest.mark.parametrize("op,text", [("close_one", "已平仓"), ("partial_close", "已全部平掉")])
def test_v7_2_full_close_with_stop_cancel_pending_shows_the_warning_but_no_press_again_advice(op, text):
    state = state_of("active")
    got = EV.rescue_close_result(op, "succeeded", {"position_closed": True, "outcome": "closed", "rescue": DETAIL,
                                                   "warnings": [STOP_CANCEL_PENDING]},
                                 state, positions=[make_position(id=1), make_position(id=2)], position_id=1)
    assert got.ending == EV.OpEnding(PREFIX + text, "warn", (STOP_CANCEL_PENDING_ZH,))  # 只显示警告，照 P4 的警示色
    assert got.stop_advice == ""
    assert "还有 1 笔持仓" in got.after_close and got.dry_note == DRY_LINE


def test_v7_2_press_again_advice_only_with_stop_not_replaced_or_when_not_fully_closed():
    state = state_of("active")
    positions = [make_position(id=1), make_position(id=2)]

    def run(op, data):
        return EV.rescue_close_result(op, "succeeded", dict(data, rescue=DETAIL), state, positions=positions, position_id=1)

    # 整笔平掉 + stop_order_not_replaced：仍给建议（V7 (2) 的第一种）
    got = run("close_one", {"position_closed": True, "outcome": "closed", "warnings": [STOP_NOT_REPLACED]})
    assert (got.ending.tone, got.stop_advice, got.ending.warnings) == ("danger", STOP_ADVICE, (STOP_NOT_REPLACED_ZH,))
    # 没有整笔平掉（部分平仓剩余）+ stop_cancel_pending：给建议（第二种）
    got = run("partial_close", {"position_closed": False, "remaining_amount": "0.005", "warnings": [STOP_CANCEL_PENDING]})
    assert (got.ending.tone, got.stop_advice) == ("danger", STOP_ADVICE)
    # position_closed 没给（不为真）+ stop_cancel_pending：给建议
    got = run("close_one", {"warnings": [STOP_CANCEL_PENDING]})
    assert (got.ending.text, got.ending.tone, got.stop_advice) == (PREFIX + "已执行，请到持仓页核对", "danger", STOP_ADVICE)
    # 整笔平掉 + 两种都有：有 stop_order_not_replaced 就给
    got = run("close_one", {"position_closed": True, "warnings": [STOP_CANCEL_PENDING, STOP_NOT_REPLACED]})
    assert (got.ending.tone, got.stop_advice) == ("danger", STOP_ADVICE)
    # 没有止损单警告：不给
    got = run("partial_close", {"position_closed": False, "remaining_amount": "0.005", "warnings": ["BTC/USDT: something_else"]})
    assert (got.ending.tone, got.stop_advice) == ("warn", "")


def test_v7_6_after_close_note_when_the_positions_list_is_not_loaded_yet():
    state = state_of("active")
    for op, data in (("close_one", {"position_closed": True, "outcome": "closed"}),
                     ("partial_close", {"position_closed": False, "remaining_amount": "0.005"})):
        got = EV.rescue_close_result(op, "succeeded", dict(data, rescue=DETAIL), state, positions=None, position_id=1)
        assert got.after_close == HELD_UNLOADED, op
        assert "还有" not in got.after_close
    # 列表已加载而为空：仍然不出这一段（N = 0）
    assert EV.rescue_close_result("close_one", "succeeded", {"position_closed": True, "rescue": DETAIL}, state,
                                  positions=[], position_id=1).after_close == ""
    # 失败、拒绝：不出
    assert EV.rescue_close_result("close_one", "failed", {"message": R_MESSAGES["R1"], "rescue": DETAIL}, state,
                                  positions=None).after_close == ""
    # 不走通道（甲，开关开着）：不出
    assert EV.rescue_close_result("close_one", "succeeded", {"position_closed": True}, state_of("engine"),
                                  positions=None).after_close == ""
    with locale_scope(EN_US):
        got = EV.rescue_close_result("close_one", "succeeded", {"position_closed": True, "rescue": DETAIL}, state, positions=None)
        assert got.after_close == HELD_UNLOADED_EN


async def test_v7_4_state_b_close_one_page_shows_wait_engine_from_the_stage_then_still_running_after_300_seconds():
    holder = {"state": page_state("available", "lost", stage="wait_engine")}  # 乙而 stage 为空时是「正在启动通道」：这一句只能来自 stage
    api = engine_api(holder)
    api.set("POST /ops/close_one", RUNNING)
    script_operation(api, {"status": "succeeded", "result": {}}, running_polls=10_000)
    async with running_console(api) as h:
        await open_positions(h)
        h.click("btn-closeone-1")
        await h.wait_until(lambda: h.has("closeone-confirm"), "平掉此仓弹窗")
        assert h.text("closeone-rescue-note") == NOTE_B
        h.click("closeone-confirm")
        await h.wait_text("closeone-message", WAIT_ENGINE)
        assert "正在等它恢复" in h.text("closeone-message")
        holder["state"] = page_state("available", "lost", stage="start_channel")
        h.advance(1)  # 假时钟不走就不会再拉 /state
        await h.wait_text("closeone-message", START_CHANNEL)
        holder["state"] = page_state("active", "lost")
        h.advance(1)
        await h.wait_text("closeone-message", HANDED)
        h.advance(91)  # 过了 P4 的 90 秒：还在轮询
        await asyncio.sleep(0.3)
        assert h.text("closeone-message") == HANDED
        h.advance(210)  # 共 303 秒
        await h.wait_text("closeone-message", RESCUE_STILL_RUNNING)  # V7 (1)：平掉此仓到时限也用这一句
        calls = len(api.calls_of("GET /operations"))
        await asyncio.sleep(0.3)
        assert len(api.calls_of("GET /operations")) == calls  # 到时限就停


async def test_v7_2_page_close_one_fully_closed_through_the_channel_with_stop_cancel_pending_has_no_advice():
    holder = {"state": page_state("active", "lost")}
    api = engine_api(holder)
    api.set("POST /ops/close_one", {"op_id": "x", "status": "succeeded", "result": {
        "position_closed": True, "outcome": "closed", "rescue": DETAIL, "warnings": [STOP_CANCEL_PENDING]}})
    async with running_console(api) as h:
        await open_positions(h)
        h.click("btn-closeone-1")
        await h.wait_until(lambda: h.has("closeone-confirm"), "平掉此仓弹窗")
        h.click("closeone-confirm")
        await h.wait_text("closeone-message", PREFIX + "已平仓")
        assert "dmr-eng-result-warn" in h.element("closeone-message").classes  # 警示色，不是危险色
        assert "dmr-result-refused" not in h.element("closeone-message").classes
        items = [e.text for e in h.element("closeone-warnings").descendants() if getattr(e, "tag", "") == "li"]
        assert items == [STOP_CANCEL_PENDING_ZH]
        assert not h.has("closeone-rescue-advice")
        assert "还有 1 笔持仓" in h.text("closeone-rescue-after")


@pytest.mark.parametrize("ends", ["unknown", "limit"])
async def test_v7_5_state_d_unavailable_dialog_is_p4_unknown_without_prefix_90_seconds_and_overview_buttons_work(ends):
    holder = {"state": page_state("unavailable", "lost")}
    api = engine_api(holder)
    api.set("POST /ops/close_one", RUNNING)
    waited = "等了 60 秒没有收到引擎回执"  # X1 §11 V2：内核照 P4 的路写指令，回来的是没有 rescue 键的「结果未知」
    if ends == "unknown":
        script_operation(api, {"status": "unknown", "result": {"status": "unknown", "message": waited}}, running_polls=2)
    else:
        script_operation(api, {"status": "succeeded", "result": {}}, running_polls=10_000)
    async with running_console(api) as h:
        await h.login()
        await h.wait_until(lambda: h.has("chip-engine_mode") and h.text("chip-engine_mode") == "演练", "引擎模式的外壳")
        await h.wait_until(lambda: h.has("banner-rescue_impossible"), "丁状态的横幅")
        assert h.text("banner-text-rescue_impossible") == UNAVAILABLE_BANNER
        await h.wait_until(lambda: h.has("btn-stop") and h.has("btn-close_all"), "总览的按钮")
        assert h.enabled("btn-stop") and h.enabled("btn-close_all")  # 丁：「停止」「一键全平」可用
        await h.goto("/positions", "group-strategy")
        await h.wait_until(lambda: h.has("btn-closeone-1") and h.enabled("btn-closeone-1"), "行内按钮可点")
        h.click("btn-closeone-1")
        await h.wait_until(lambda: h.has("closeone-confirm"), "平掉此仓弹窗")
        assert h.text("closeone-rescue-note") == UNAVAILABLE_BANNER  # 丁：顶部提示是横幅那句
        h.click("closeone-confirm")
        await h.wait_text("closeone-message", P4_RUNNING)  # 不是乙、丙：「进行中」照 P4
        if ends == "unknown":
            await h.wait_text("closeone-message", P4_UNKNOWN + "（" + waited + "）")
            assert not h.text("closeone-message").startswith(PREFIX)
        else:
            await h.wait_until(lambda: len(api.calls_of("GET /operations")) >= 2, "在轮询")
            h.advance(85)  # V9 X1c-3 (2)：85 秒时仍是 P4 的「进行中」，还在轮询
            await asyncio.sleep(0.3)
            assert h.text("closeone-message") == P4_RUNNING
            calls = len(api.calls_of("GET /operations"))
            await h.wait_until(lambda: len(api.calls_of("GET /operations")) > calls, "85 秒时仍在轮询")
            h.advance(6)  # 共 91 秒：过了 P4 的 90 秒上限
            await h.wait_text("closeone-message", P4_STILL_RUNNING)
            calls = len(api.calls_of("GET /operations"))
            await asyncio.sleep(0.3)
            assert len(api.calls_of("GET /operations")) == calls  # 过了上限不再轮询
            assert h.text("closeone-message") == P4_STILL_RUNNING
        for part in ("advice", "after", "dry"):
            assert not h.has(f"closeone-rescue-{part}"), part


# ------------------------------------------------------------------ X1 §11 V9（层 X1c-3）：评审 X1c-2-R1、R2、R4、R5 的补做
# R2（丁状态 90 秒上限：85 秒仍在进行、过了上限不再轮询）补在上面 v7_5 的 limit 参数里；R4 改的是 HELD_UNLOADED 和译文。


def test_v9_4_the_press_again_condition_names_stop_order_not_replaced_and_does_not_depend_on_tuple_order(monkeypatch):
    assert EV.STOP_NOT_REPLACED_CODE == "stop_order_not_replaced"
    assert EV.STOP_NOT_REPLACED_CODE in EV.STOP_WARNING_CODES
    state = state_of("active")
    positions = [make_position(id=1), make_position(id=2)]
    # 元组顺序反过来（以前靠 STOP_WARNING_CODES[0] 取，会悄悄变成 stop_cancel_pending）：结论不变
    monkeypatch.setattr(EV, "STOP_WARNING_CODES", tuple(reversed(EV.STOP_WARNING_CODES)))
    full_pending = EV.rescue_close_result("close_one", "succeeded", {"position_closed": True, "outcome": "closed",
                                                                      "rescue": DETAIL, "warnings": [STOP_CANCEL_PENDING]},
                                          state, positions=positions, position_id=1)
    assert (full_pending.ending.tone, full_pending.stop_advice) == ("warn", "")
    full_not_replaced = EV.rescue_close_result("close_one", "succeeded", {"position_closed": True, "outcome": "closed",
                                                                           "rescue": DETAIL, "warnings": [STOP_NOT_REPLACED]},
                                               state, positions=positions, position_id=1)
    assert (full_not_replaced.ending.tone, full_not_replaced.stop_advice) == ("danger", STOP_ADVICE)


def test_v9_3_unloaded_sentence_says_the_remaining_positions_have_no_engine_managing_them():
    state = state_of("active")
    got = EV.rescue_close_result("partial_close", "succeeded", {"position_closed": False, "remaining_amount": "0.005",
                                                                "rescue": DETAIL}, state, positions=None, position_id=1)
    assert got.after_close == "请到持仓页核对剩下的仓；引擎重新启动之前，这些仓没有引擎管理"
    assert EV.RESCUE_AFTER_CLOSE_UNLOADED == "请到持仓页核对剩下的仓；引擎重新启动之前，这些仓没有引擎管理"
    with locale_scope(EN_US):
        got = EV.rescue_close_result("partial_close", "succeeded", {"position_closed": False, "remaining_amount": "0.005",
                                                                    "rescue": DETAIL}, state, positions=None, position_id=1)
        assert got.after_close == ("Check the remaining positions on the Positions page; until the engine is restarted, "
                                   "no engine manages them")


@pytest.mark.parametrize("op", ["close_one", "partial_close"])
async def test_v9_1_page_shows_the_unloaded_sentence_when_the_positions_list_is_none_at_the_end(op):
    holder = {"state": page_state("active", "lost"), "positions": [make_position(id=1), make_position(id=2, symbol="ETHUSDT",
                                                                                                      version=5)]}
    api = engine_api(holder)
    api.set("positions", lambda token: holder["positions"])
    final = ({"position_closed": True, "outcome": "closed", "rescue": DETAIL, "warnings": []} if op == "close_one" else
             {"position_closed": False, "remaining_amount": "0.005", "rescue": DETAIL, "warnings": []})
    api.set("POST /ops/close_one", RUNNING)
    api.set("POST /ops/partial_close/confirm", RUNNING)
    api.set("GET /operations", lambda op_id: ({"op_id": op_id, "status": "succeeded", "result": final} if holder.get("finish")
                                              else {"op_id": op_id, "status": "running", "result": None}))
    prefix = "closeone" if op == "close_one" else "partial"
    async with running_console(api) as h:
        await open_positions(h)
        if op == "close_one":
            h.click("btn-closeone-1")
            await h.wait_until(lambda: h.has("closeone-confirm"), "平掉此仓弹窗")
        else:
            h.click("btn-partial-1")
            await h.wait_until(lambda: h.has("partial-ratio-50"), "部分平仓弹窗")
            h.click("partial-ratio-50")
            await h.wait_until(lambda: h.enabled("partial-confirm"), "可确认")
        # 弹窗开着时持仓列表变成「没加载」：内核以后答的也是 None，控制器手上的一份也清掉
        holder["positions"] = None
        controller = h.console.service.controller_for(h.browser_id())
        controller.positions = None
        h.click(f"{prefix}-confirm")
        await h.wait_text(f"{prefix}-message", HANDED)
        assert controller.positions is None
        holder["finish"] = True  # 内核这时才答「成功」：结果文字用的是这时控制器手上的持仓列表（None）
        h.advance(1)
        await h.wait_until(lambda: h.has(f"{prefix}-rescue-after") and h.visible(f"{prefix}-rescue-after"), "平完之后的提醒")
        assert h.text(f"{prefix}-message") == PREFIX + ("已平仓" if op == "close_one" else "已部分平仓，剩余 0.005")
        assert controller.positions is None
        assert h.text(f"{prefix}-rescue-after") == HELD_UNLOADED
        assert "还有" not in h.text(f"{prefix}-rescue-after")
        assert "dmr-eng-note--warn" in h.element(f"{prefix}-rescue-after").classes
        assert h.text(f"{prefix}-rescue-dry") == DRY_LINE
        assert not h.has(f"{prefix}-rescue-advice")


# ------------------------------------------------------------------ 修补轮 FR-C：X1 §11 V12 (2)
# 内核在执行方等回执期间没了、指令已经过期时记 unknown，``result.rescue.problem == "command_expired"``，``message`` 是 §11 V11 (1)
# 的两句之一（不经换字）。这时控制台不加「（应急平仓通道）」前缀（引擎那条路回退时通道一次都没有启动过）；别的 problem 照旧加。

EXPIRED_ENGINE = "指令已经过期；引擎在等回执期间停止，这条指令可能已经执行了一部分：请到持仓页和 Binance 页面核对"
EXPIRED_CHANNEL = "指令已经过期；应急平仓通道在等回执期间退出，这条指令可能已经执行了一部分：请到持仓页和 Binance 页面核对"
EXPIRED_DETAIL_ENGINE = dict(DETAIL, launched=False, launches=0, start_waited_ms=0, mode=None, pid=None,
                             problem="command_expired")
EXPIRED_DETAIL_CHANNEL = dict(DETAIL, problem="command_expired")


@pytest.mark.parametrize("message, detail", [(EXPIRED_ENGINE, EXPIRED_DETAIL_ENGINE), (EXPIRED_CHANNEL, EXPIRED_DETAIL_CHANNEL)])
def test_v12_2_command_expired_close_one_and_partial_close_have_no_prefix(message, detail):
    state = state_of("available")
    result = {"message": message, "rescue": detail}
    for op in ("close_one", "partial_close"):
        got = EV.rescue_close_result(op, "unknown", result, state, positions=[make_position(id=2)], position_id=1)
        assert got.ending.text == P4_UNKNOWN + "（" + message + "）"
        assert PREFIX not in got.ending.text
        assert got.ending.tone == "unknown" and got.ending.done is True
        assert (got.stop_advice, got.after_close) == ("", "")
        assert got.ending.text == EV.close_result(op, "unknown", result).text  # 和 P4 的「结果未知」那一行逐字相同


@pytest.mark.parametrize("message, detail", [(EXPIRED_ENGINE, EXPIRED_DETAIL_ENGINE), (EXPIRED_CHANNEL, EXPIRED_DETAIL_CHANNEL)])
def test_v12_2_command_expired_close_all_has_no_prefix_on_both_lines(message, detail):
    state = state_of("active")
    result = {"message": message, "rescue": detail, "per_position": []}
    got = EV.rescue_close_all_ending("unknown", result, state)
    assert got == EV.OpEnding(P4_UNKNOWN + "（" + message + "）", "unknown")
    assert EV.rescue_finish_text("结果未知：请到持仓页与操作日志核对", result) == "结果未知：请到持仓页与操作日志核对"


def test_v12_2_other_problems_still_get_the_prefix():
    state = state_of("available")
    for problem in (None, "ack_unwritten", "start_failed"):
        result = {"message": "应急平仓通道已经执行了这条指令，但回执没能写出来（桥接目录写不了）：结果请到持仓页和 Binance 页面核对",
                  "rescue": dict(DETAIL, problem=problem)}
        got = EV.rescue_close_result("close_one", "unknown", result, state)
        assert got.ending.text == PREFIX + P4_UNKNOWN + "（" + result["message"] + "）"
        ca = EV.rescue_close_all_ending("unknown", result, state)
        assert ca.text == PREFIX + P4_UNKNOWN + "（" + result["message"] + "）"
        assert EV.rescue_finish_text("完成：unknown", result) == PREFIX + "完成：unknown"


def test_v12_2_command_expired_has_no_prefix_in_english_either():
    result = {"message": EXPIRED_CHANNEL, "rescue": EXPIRED_DETAIL_CHANNEL}
    with locale_scope(EN_US):
        got = EV.rescue_close_result("close_one", "unknown", result, state_of("available"))
        assert "Rescue close channel" not in got.ending.text
        assert got.ending.text.endswith(EXPIRED_CHANNEL + ")") or got.ending.text.endswith(EXPIRED_CHANNEL + "）")
        assert EV.rescue_finish_text("Done", result) == "Done"
        assert EV.rescue_finish_text("Done", {"rescue": DETAIL}) == "(Rescue close channel) Done"


@pytest.mark.parametrize("message, detail", [(EXPIRED_ENGINE, EXPIRED_DETAIL_ENGINE), (EXPIRED_CHANNEL, EXPIRED_DETAIL_CHANNEL)])
async def test_v12_2_page_close_one_command_expired_shows_the_unknown_text_without_prefix(message, detail):
    holder = {"state": page_state("available", "lost")}
    api = engine_api(holder)
    api.set("POST /ops/close_one", RUNNING)
    script_operation(api, {"status": "unknown", "result": {"message": message, "rescue": detail}}, running_polls=2)
    async with running_console(api) as h:
        await open_positions(h)
        h.click("btn-closeone-1")
        await h.wait_until(lambda: h.has("closeone-confirm"), "平掉此仓弹窗")
        h.click("closeone-confirm")
        await h.wait_text("closeone-message", P4_UNKNOWN + "（" + message + "）")
        assert PREFIX not in h.text("closeone-message")
        assert "dmr-result-unknown" in h.element("closeone-message").classes
        assert not (h.has("closeone-rescue-after") and h.visible("closeone-rescue-after"))
        assert not (h.has("closeone-rescue-advice") and h.visible("closeone-rescue-advice"))


@pytest.mark.parametrize("message, detail", [(EXPIRED_ENGINE, EXPIRED_DETAIL_ENGINE), (EXPIRED_CHANNEL, EXPIRED_DETAIL_CHANNEL)])
async def test_v12_2_page_close_all_command_expired_has_no_prefix_on_progress_and_message(message, detail):
    # 修补轮二 FR2-C（X1 §11 V14 (7) FR-C-R3）：两句过期文字都跑（原来只跑通道那一句）
    holder = {"state": page_state("active", "lost")}
    api = engine_api(holder)
    api.set("POST /ops/close_all/confirm", RUNNING)
    script_operation(api, {"status": "unknown", "result": {"message": message, "rescue": detail},
                           "per_position": []}, running_polls=1)
    async with running_console(api) as h:
        await h.login()
        await h.wait_until(lambda: h.has("chip-engine_mode") and h.text("chip-engine_mode") == "演练", "引擎模式的外壳")
        await h.wait_until(lambda: h.enabled("btn-close_all"), "一键全平可点")
        h.click("btn-close_all")
        await h.wait_until(lambda: h.has("dlg-close-all"), "一键全平弹窗")
        h.click("ca-scope-all_managed")
        await h.wait_until(lambda: "BTCUSDT" in [r["symbol"] for r in h.rows_of_table("ca-included-table")], "包含列表")
        h.type("ca-password", "pw-admin")
        await h.wait_until(lambda: h.enabled("ca-confirm"), "可确认")
        h.click("ca-confirm")
        await h.wait_text("ca-message", P4_UNKNOWN + "（" + message + "）")
        assert h.text("ca-progress") == "结果未知：请到持仓页与操作日志核对"
        assert PREFIX not in h.text("ca-message") and PREFIX not in h.text("ca-progress")


# ------------------------------------------------------------------ 修补轮二 FR2-C：X1 §11 V14 (7) FR-C-R2
# 三个加前缀的函数，文档字符串要写明 command_expired 例外（X1 §11 V12 (2)），不能只留旧说法「result.rescue 存在时加前缀」。

@pytest.mark.parametrize("func", [EV.rescue_close_result, EV.rescue_close_all_ending, EV.rescue_finish_text])
def test_fr2c_r2_docstrings_name_the_command_expired_exception(func):
    doc = func.__doc__ or ""
    assert "「（应急平仓通道）」" in doc
    assert '``problem == "command_expired"`` 时不加（X1 §11 V12 (2)）' in doc


# ------------------------------------------------------------------ 修补轮三 FR3-C：X1 §11 V16 (1)（D1）
# 丁状态（manual 档引擎刚死）内核在等引擎、一条指令都没写时，弹窗不能说「指令已交给引擎」：有 rescue.stage 就按 stage 显示，
# 没有 stage 时才照 P4。纯逻辑的部分改在上面的 test_running_text_is_p4_outside_states_b_and_c 里。

def _switchable_operation(api, final: dict) -> dict:
    """``GET /operations`` 一直答「进行中」，直到测试把 ``box["final"]`` 填上。"""
    box: dict = {"final": None}

    def answer(op_id):
        if box["final"] is None:
            return {"op_id": op_id, "status": "running", "result": None}
        return {"op_id": op_id, **box["final"]}

    api.set("GET /operations", answer)
    box["later"] = final
    return box


async def test_v16_1_state_d_manual_close_one_shows_wait_engine_from_the_stage_then_the_r3_text():
    holder = {"state": page_state("manual", "lost")}  # 按下时内核还没开始等：stage 为空
    api = engine_api(holder)
    api.set("POST /ops/close_one", RUNNING)
    box = _switchable_operation(api, {"status": "failed",
                                      "result": {"message": R_MESSAGES["R3"], "rescue": dict(DETAIL, launched=False)}})
    async with running_console(api) as h:
        await open_positions(h)
        await h.wait_until(lambda: h.has("banner-rescue_impossible"), "丁状态的横幅")
        h.click("btn-closeone-1")
        await h.wait_until(lambda: h.has("closeone-confirm"), "平掉此仓弹窗")
        assert h.text("closeone-rescue-note") == MANUAL_BANNER
        h.click("closeone-confirm")
        await h.wait_text("closeone-message", P4_RUNNING)  # 还没有 stage：照 P4
        holder["state"] = page_state("manual", "lost", stage="wait_engine")
        h.advance(1)  # 假时钟不走就不会再拉 /state
        await h.wait_text("closeone-message", WAIT_ENGINE)
        assert "指令已交给引擎" not in h.text("closeone-message")
        h.advance(30)  # 丁的轮询上限仍是 P4 的 90 秒：30 秒时还在等，文字不变
        await asyncio.sleep(0.3)
        assert h.text("closeone-message") == WAIT_ENGINE
        holder["state"] = page_state("manual", "lost")
        box["final"] = box["later"]
        h.advance(1)
        await h.wait_text("closeone-message", PREFIX + R_MESSAGES["R3"])
        assert "dmr-result-refused" in h.element("closeone-message").classes


async def test_v16_1_state_d_manual_close_all_progress_shows_wait_engine_from_the_stage():
    holder = {"state": page_state("manual", "lost")}
    api = engine_api(holder)
    api.set("POST /ops/close_all/confirm", RUNNING)
    box = _switchable_operation(api, {"status": "failed", "per_position": [],
                                      "result": {"message": R_MESSAGES["R3"], "rescue": dict(DETAIL, launched=False)}})
    async with running_console(api) as h:
        await h.login()
        await h.wait_until(lambda: h.has("chip-engine_mode") and h.text("chip-engine_mode") == "演练", "引擎模式的外壳")
        await h.wait_until(lambda: h.enabled("btn-close_all"), "一键全平可点")
        h.click("btn-close_all")
        await h.wait_until(lambda: h.has("dlg-close-all"), "一键全平弹窗")
        h.click("ca-scope-all_managed")
        await h.wait_until(lambda: "BTCUSDT" in [r["symbol"] for r in h.rows_of_table("ca-included-table")], "包含列表")
        h.type("ca-password", "pw-admin")
        await h.wait_until(lambda: h.enabled("ca-confirm"), "可确认")
        h.click("ca-confirm")
        await h.wait_until(lambda: len(api.calls_of("GET /operations")) >= 1, "在轮询")
        await asyncio.sleep(0.3)
        assert h.text("ca-progress").startswith("进行中：")  # 还没有 stage：照 P4（「已提交」或「已有结果 0 / N」）
        assert h.text("ca-progress") != WAIT_ENGINE
        holder["state"] = page_state("manual", "lost", stage="wait_engine")
        h.advance(1)
        await h.wait_text("ca-progress", WAIT_ENGINE)
        holder["state"] = page_state("manual", "lost")
        box["final"] = box["later"]
        h.advance(1)
        await h.wait_text("ca-message", PREFIX + R_MESSAGES["R3"])


# ------------------------------------------------------------------ 修补轮三 FR3-C：X1 §11 V15 (4)（FR2-C-R1）
# command_expired 时只有结果那一行和 P4 的「结果未知」逐字相同；回执 mode 是 dry 时下面仍会多一行「演练模式：不发真实订单」。

def test_v15_4_rescue_close_result_docstring_says_only_the_result_line_equals_p4_unknown():
    doc = EV.rescue_close_result.__doc__ or ""
    assert "结果那一行和 P4 的「结果未知」逐字相同" in doc
    assert "时不加（X1 §11 V12 (2)），和 P4 的「结果未知」逐字相同" not in doc  # 旧说法太宽
    # 说明里写的事实：结果行相同，dry 时另有一行
    got = EV.rescue_close_result("close_one", "unknown", {"message": EXPIRED_CHANNEL, "rescue": EXPIRED_DETAIL_CHANNEL},
                                 state_of("available", "lost"))
    assert got.ending.text == P4_UNKNOWN + "（" + EXPIRED_CHANNEL + "）"
    assert EXPIRED_DETAIL_CHANNEL["mode"] == "dry" and got.dry_note == DRY_LINE  # 结果行之外多的那一行


# ------------------------------------------------------------------ 修补轮四 FR4-C：X1 §11 V17 (3)（FR3-C-R1、R2、R3）
# R1、R2 只改说明；R3：一键全平确认的那一刻，有 rescue.stage 就用 stage 文字（任何状态），和平掉此仓一致，不等下一次轮询。

def test_v17_3_r1_via_rescue_docstring_no_longer_says_the_running_text_is_only_in_b_and_c():
    doc = EV.RescueView.via_rescue.__doc__ or ""
    assert "「进行中」文字、" not in doc  # 旧说法：「进行中」文字只在乙、丙（V16 (1) 之后不对了）
    assert "弹窗顶部提示、轮询 300 秒只在这两种状态" in doc
    assert "「进行中」文字按 stage，见 ``progress_text``" in doc


def test_v17_3_r2_opdialogs_comments_say_by_stage_in_any_state():
    import inspect

    from dmr_console.components import opdialogs

    source = inspect.getsource(opdialogs)
    assert "乙、丙状态下「进行中」的文字随" not in source  # :395、:845 的旧说法
    assert source.count("有 stage 时（任何状态）") >= 2
    doc = opdialogs.OpDialogs._engine_close_flow.__doc__ or ""  # noqa: SLF001
    assert "有 stage 时（任何状态）「进行中」的文字随 ``rescue.stage``" in doc


def _gated_operation(api, final: dict) -> asyncio.Event:
    """``GET /operations`` 卡住不答，直到测试 ``set()`` 返回的事件；之后答 ``final``。用来看确认那一刻（第一次轮询之前）的文字。"""
    gate = asyncio.Event()

    async def answer(op_id):
        await gate.wait()
        return {"op_id": op_id, **final}

    api.set("GET /operations", answer)
    return gate


async def _confirm_close_all(h) -> None:
    await h.login()
    await h.wait_until(lambda: h.has("chip-engine_mode") and h.text("chip-engine_mode") == "演练", "引擎模式的外壳")
    await h.wait_until(lambda: h.enabled("btn-close_all"), "一键全平可点")
    h.click("btn-close_all")
    await h.wait_until(lambda: h.has("dlg-close-all"), "一键全平弹窗")
    h.click("ca-scope-all_managed")
    await h.wait_until(lambda: "BTCUSDT" in [r["symbol"] for r in h.rows_of_table("ca-included-table")], "包含列表")
    h.type("ca-password", "pw-admin")
    await h.wait_until(lambda: h.enabled("ca-confirm"), "可确认")
    h.click("ca-confirm")


@pytest.mark.parametrize(("phase", "link"), [("manual", "lost"), ("engine", "ok")])  # 丁、甲：确认时已经有 stage
async def test_v17_3_r3_close_all_confirm_shows_the_stage_text_at_once_in_states_a_and_d(phase, link):
    holder = {"state": page_state(phase, link, stage="wait_engine")}
    api = engine_api(holder)
    api.set("POST /ops/close_all/confirm", RUNNING)
    gate = _gated_operation(api, {"status": "succeeded", "per_position": [], "result": {"status": "succeeded"}})
    async with running_console(api) as h:
        await _confirm_close_all(h)
        await h.wait_until(lambda: len(api.calls_of("GET /operations")) >= 1, "第一次轮询已发出（还没有答复）")
        await asyncio.sleep(0.3)
        assert h.text("ca-progress") == WAIT_ENGINE  # 改前：「进行中：已提交，等待逐仓结果」，要等轮询答复才换
        assert not api.calls_of("config")  # 不走通道：不取一键全平时限，轮询上限照 P4
        gate.set()
        await h.wait_until(lambda: h.text("ca-progress").startswith("完成："), "收尾")


async def test_v17_3_r3_close_all_confirm_without_a_stage_in_state_d_is_still_p4():
    holder = {"state": page_state("manual", "lost")}
    api = engine_api(holder)
    api.set("POST /ops/close_all/confirm", RUNNING)
    gate = _gated_operation(api, {"status": "succeeded", "per_position": [], "result": {"status": "succeeded"}})
    async with running_console(api) as h:
        await _confirm_close_all(h)
        await h.wait_until(lambda: len(api.calls_of("GET /operations")) >= 1, "第一次轮询已发出（还没有答复）")
        await asyncio.sleep(0.3)
        assert h.text("ca-progress") == "进行中：已提交，等待逐仓结果"
        gate.set()
        await h.wait_until(lambda: h.text("ca-progress").startswith("完成："), "收尾")


async def test_v17_3_r3_close_all_confirm_in_state_b_still_shows_the_channel_text_and_takes_the_config_limit():
    holder = {"state": page_state("available", "lost")}
    api = engine_api(holder)
    api.set("config", [{"key": "close_all_timeout_s", "value": 60}])
    api.set("POST /ops/close_all/confirm", RUNNING)
    gate = _gated_operation(api, {"status": "succeeded", "per_position": [], "result": {"status": "succeeded"}})
    async with running_console(api) as h:
        await _confirm_close_all(h)
        await h.wait_until(lambda: len(api.calls_of("config")) >= 1, "取一键全平时限（只在乙、丙）")
        await asyncio.sleep(0.3)
        assert h.text("ca-progress") == START_CHANNEL
        gate.set()
        await h.wait_until(lambda: h.text("ca-progress").startswith("完成："), "收尾")
