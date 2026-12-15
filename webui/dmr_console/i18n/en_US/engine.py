"""英文目录：引擎模式（P4，dmr_console/engineviews.py 与 labels 的环境名）。页面文件（tasks、orders）的文字在各自的片段里。"""
from __future__ import annotations

MESSAGES: dict[str, str | tuple[str, str]] = {
    # 环境名、横幅、失联提示
    "引擎模式": "Engine mode",
    "演练：不发真实订单": "Dry run: no real orders are sent",
    "真实交易": "Live trading",
    "引擎模式未知：还没有连上引擎": "Engine mode unknown: not connected to the engine yet",
    "引擎模式：登录后显示演练还是真实交易": "Engine mode: dry run or live is shown after sign-in",
    "引擎失联": "Engine lost",
    "读不到引擎账本：持仓、订单、逐笔暂时显示不出来": "Engine ledger unreadable: positions, orders and trades cannot be shown for now",
    "最后心跳 {time}（{n} 秒前）": "Last heartbeat {time} ({n} s ago)",
    "没有心跳记录": "No heartbeat recorded",
    "引擎失联，以下是最后一次记录": "Engine lost; below is the last record",
    "{text}（最后心跳 {time}）": "{text} (last heartbeat {time})",
    "读不到引擎账本，以下各表可能是空的": "Engine ledger unreadable; the tables below may be empty",
    # 状态条
    "引擎心跳": "Engine heartbeat",
    "最近一轮": "Last cycle",
    "已用名额": "Slots used",
    "总杠杆": "Total leverage",
    "引擎自检": "Engine self-check",
    "账户有、引擎没记录": "In account, not in engine",
    "当前账号": "Current account",
    "演练": "Dry run",
    "真实": "Live",
    "引擎的模型是 {model}，和内核不一致": "The engine's model is {model}, which differs from the kernel",
    "设置文件有不合格项": "The settings file has invalid items",
    "引擎还没有解锁": "The engine has not unlocked yet",
    "失联 {span}": "Lost for {span}",
    "失联": "Lost",
    "读不到引擎账本": "Engine ledger unreadable",
    "还没有跑过一轮": "No cycle has run yet",
    "{time} · 耗时 {duration} · {symbols} 个币 · 出错 {errors}": "{time} · took {duration} · {symbols} symbols · {errors} errors",
    "轮次 {cycle} · 周期 {timeframe}": "Cycle {cycle} · timeframe {timeframe}",
    "{n} 秒": "{n} s",
    "名单仍有效，最近一次没拉到（{reason}）": "The list is still valid, but the latest fetch failed ({reason})",
    "名额已用满：不再新开仓": "All slots used: no new entries",
    "这是最后一次记录，可能不是当前的": "This is the last record and may not be current",
    "引擎还没有算过": "The engine has not computed it yet",
    "{leverage} / {cap} 倍": "{leverage} / {cap}x",
    "正在拦截新开仓": "Blocking new entries",
    "引擎刚启动，自检还没做完": "The engine has just started; the self-check is not finished",
    "{n} 项没过": "{n} failed",
    "没过的项：{names}": "Failed items: {names}",
    "一键全平不会动它，请在 Binance 页面上处理": "Close all will not touch it; handle it on the Binance website",
    "这是最后一次记录（{age}）": "This is the last record ({age})",
    "{operator} · {role}": "{operator} · {role}",
    # 风险中心、总览
    "日亏损、回撤、连续亏损限额：未启用（原策略 KB-01）。账户级的限制是总杠杆和名额；系统保护只拦新开仓，不平仓、不撤单":
        "Daily loss, drawdown and consecutive-loss limits: not enabled (original strategy, KB-01). Account-level limits are "
        "total leverage and slots; system protections only block new entries and never close positions or cancel orders",
    "快照时间": "Snapshot time",
    "是，正在拦截新开仓": "Yes, blocking new entries",
    "现值 / 上限": "Current / cap",
    "持仓总市值": "Gross position value",
    "总资金口径": "Capital basis",
    "是否在拦截": "Blocking",
    "已用 / 上限": "Used / cap",
    "当日开仓": "Entries today",
    "当日拦截": "Denials today",
    "自检": "Self-check",
    "：{detail}": ": {detail}",
    "账户": "Account",
    "名额": "Slots",
    "当日拦截 {n} 次": "Denials today: {n}",
    "引擎还没有记录": "No engine record yet",
    "上限 {cap} 倍": "Cap {cap}x",
    "同时持仓币数上限": "Max concurrent symbols",
    "引擎状态": "Engine status",
    "心跳 {text}": "Heartbeat {text}",
    # K 线
    "引擎还没有这个币在这个周期上的记录": "The engine has no record for this symbol on this timeframe yet",
    "短周期 {tf}": "Short timeframe {tf}",
    "长周期 {tf}": "Long timeframe {tf}",
    # 原因码
    "开仓闸已停止": "Entry gate stopped",
    "设置文件过期或不合格": "Settings file stale or invalid",
    "引擎自检没通过": "Engine self-check failed",
    "真实模式没有确认": "Live mode not confirmed",
    "名单无效或已过期": "List invalid or expired",
    "不在当日名单里": "Not in today's list",
    "交易所限频中": "Exchange rate limit in effect",
    "没有空余名额": "No free slot",
    "总杠杆到上限": "Total leverage at cap",
    "算不出总杠杆": "Total leverage cannot be computed",
    "周期改过，这笔仓平掉之前不新开": "Timeframe changed; no new entry until this position is closed",
    "交易所没有这个合约": "The exchange has no such contract",
    "这一轮没取到 K 线": "No candles fetched in this cycle",
    "原策略内部出错（看引擎日志）": "Internal error in the original strategy (see the engine log)",
    # 名单页、逐笔页
    "只反映最近完成的那一轮": "Reflects only the most recently completed cycle",
    "带（估）的盈亏是按平仓时的参考价估算的；真实模式下引擎在下一轮按真实成交补记后变成实际值；演练模式下全部是估算":
        "PnL marked (est.) is estimated from the reference price at close; in live mode the engine replaces it with the actual "
        "value from real fills in the next cycle; in dry-run mode all values are estimates",
    "（估）": " (est.)",
    # 持仓页
    "策略开仓": "Strategy entries",
    "账户里有、引擎没有记录": "In the account, not recorded by the engine",
    "其他引擎持仓": "Other engine positions",
    "模型一按 DMR 信号开的仓，由引擎管理和止损": "Opened by Model 1 on DMR signals; managed and stop-protected by the engine",
    "账户里手动开的仓，已由引擎接管并挂止损": "Opened manually in the account; taken over by the engine with a stop placed",
    "引擎记录的持仓，归属不在已知取值内，原样列出": "Positions recorded by the engine whose ownership is not a known value; listed as is",
    "止损单已挂": "Stop order placed",
    "未挂": "Not placed",
    "未挂（开仓满 6 根 K 线后才挂）": "Not placed (placed after 6 candles from entry)",
    "持仓已变化，已刷新": "The position has changed; refreshed",
    "引擎持仓": "Engine positions",
    "引擎账本里记录的持仓": "Positions recorded in the engine ledger",
    "未挂止损": "Without stop",
    "开仓满 6 根 K 线后才挂": "Placed after 6 candles from entry",
    # 策略页
    "按 DMR 信号自动开仓": "Automatic entries on DMR signals",
    "接管手动开的仓": "Takes over manual positions",
    "引擎模式不支持": "Not supported in engine mode",
    "对名单里的币按原策略的 DMR 信号自动开仓、止损、平仓":
        "Opens, stops and closes listed symbols automatically on the original strategy's DMR signals",
    "不自动开仓，接管账户里手动开的仓并挂止损": "No automatic entries; takes over manual positions in the account and places stops",
    "设置还没有写给引擎": "Settings not yet written to the engine",
    "长周期用 DMR {long}（判断趋势），短周期用 DMR {short}（出信号）":
        "DMR {long} on the long timeframe (trend), DMR {short} on the short timeframe (signals)",
    "这一组周期不在原策略的纠错序列表里，阈值由原策略按最接近的序列折算（基准 0.0005），具体数值以 bit/config/bit_config.py 为准":
        "This timeframe pair is not in the original strategy's correction sequence table; the strategy derives the threshold "
        "from the closest sequence (base 0.0005); see bit/config/bit_config.py for the exact value",
    "DMR 周期、纠错阈值、止损参数在 bit/config/bit_config.py 里定档，网页上不能改":
        "DMR periods, correction thresholds and stop parameters are fixed in bit/config/bit_config.py and cannot be changed here",
    "长周期": "Long timeframe",
    "单笔金额": "Order amount",
    "DMR 周期": "DMR periods",
    "纠错阈值": "Correction threshold",
    # 设置页
    "只有项目总开发师能改": "Only the lead developer can change this",
    "不要把它当暂停开关：要暂停新开仓请按『停止』": "Do not use this as a pause switch: to pause new entries, press Stop",
    # 多币种任务页
    "做多": "Long",
    "做空": "Short",
    "平多": "Close long",
    "平空": "Close short",
    "过零": "Zero cross",
    "纠错": "Correction",
    "偏多": "Bullish",
    "偏空": "Bearish",
    "止损平仓": "Stop close",
    "出错": "Error",
    "本轮跳过": "Skipped this cycle",
    "多": "Long",
    "空": "Short",
    "持仓中（{side}）": "Holding ({side})",
    "已出名单仍持仓": "Out of the list, still holding",
    "本轮出错": "Error in this cycle",
    "等待信号": "Waiting for a signal",
    "还没有处理过": "Not processed yet",
    "一个币两个方向都有持仓时，这一行只显示其中一笔；以持仓页为准":
        "When a symbol holds both sides, this row shows only one of them; see the Positions page",
    "{signal} · {source}": "{signal} · {source}",
    "{action}：{reason}": "{action}: {reason}",
    "{dmr} · {trend}": "{dmr} · {trend}",
    "第 {n} 轮的记录": "Record from cycle {n}",
    "最近一轮 {time} · 周期 {timeframe} · 耗时 {duration} · {symbols} 个币（正常 {ok} / 出错 {errors} / 跳过 {skipped}）"
    " · 开仓 {opens} · 平仓 {closes} · 设置版本 {version}":
        "Last cycle {time} · timeframe {timeframe} · took {duration} · {symbols} symbols ({ok} ok / {errors} errors / "
        "{skipped} skipped) · {opens} entries · {closes} closes · settings version {version}",
    # 订单成交
    "挂止损": "Place stop",
    "撤止损": "Cancel stop",
    "已执行": "Executed",
    "已挂": "Placed",
    "已撤": "Cancelled",
    "演练模式不查成交；真实模式下引擎在下单后的下一轮补记": "Fills are not queried in dry-run mode; in live mode the engine records them in the cycle after the order",
    # 操作结果
    "指令已交给引擎，进行中……": "Command handed to the engine; in progress…",
    "还在等引擎处理，请稍后到操作日志看结果": "Still waiting for the engine; check the result in the Operation log later",
    "结果未知：请到持仓页和 Binance 页面核对": "Result unknown: check the Positions page and the Binance website",
    "{text}（{tail}）": "{text} ({tail})",
    "已部分平仓，剩余 {qty}": "Partially closed, {qty} remaining",
    "已全部平掉": "Fully closed",
    "这笔仓已经不在了": "This position no longer exists",
    "已平仓": "Closed",
    "已执行，请到持仓页核对": "Executed; check the Positions page",
    "引擎已执行，但带有警告，请到持仓页和 Binance 页面核对":
        "The engine executed it with warnings; check the Positions page and the Binance website",
    "平完之后没能读到账户持仓：账户里有没有引擎没记录的仓，不知道":
        "Account positions could not be read after closing: it is unknown whether positions not recorded by the engine remain",
    "{symbol} 下了平仓单，交易所上还剩 {qty}": "{symbol}: close order sent, {qty} still on the exchange",
    "账户里有、引擎没有记录：没有动它，请在 Binance 页面处理":
        "In the account, not recorded by the engine: left untouched; handle it on the Binance website",
    "交易所上还剩 {qty}": "{qty} still on the exchange",
    "切换进行中：等引擎回执": "Switching: waiting for the engine's acknowledgement",
    "切换结果未知：引擎的模型可能已经变了，请看状态条的『生效模型』一格和操作日志":
        "Switch result unknown: the engine's model may have changed; check Active model in the status bar and the Operation log",
    # C2 层：页面、外壳、设置页（P4 §6.2–§6.6）
    "最后心跳 {n} 秒前": "Last heartbeat {n} s ago",
    "自检没过": "Self-check failed",
    "引擎记录的持仓和账户里引擎没有记录的仓；行内操作是否可用以内核判定为准":
        "Positions recorded by the engine and positions in the account it has no record of; the kernel decides whether row actions are allowed",
    "账户、总杠杆、名额与引擎自检（只读）": "Account, total leverage, slots and engine self-check (read-only)",
    "当前参数": "Current parameters",
    "按首次入选时间排序（内核给的顺序）；「没开仓的原因」只反映最近完成的那一轮，标黄的行有原因":
        "Ordered by first selection time (as given by the kernel); \"Why not opened\" reflects the last completed cycle only; highlighted rows have a reason",
    "没开仓的原因": "Why not opened",
    "项目总开发师": "Lead developer",
    "投资人": "Investor",
    "已写给引擎的值：{value}": "Value written to the engine: {value}",
    "（和现值不同，引擎还没用上）": " (differs from the current value; not yet used by the engine)",
    "谁能改：{roles}": "Who can change it: {roles}",
    "确认真实模式：请再输入一次口令": "Confirm live mode: enter your password again",
    "把「真实模式确认」改成是之前，内核要求刚输过口令；口令只用于这一次校验。":
        "Before Live mode confirmation is set to yes, the kernel requires a fresh password entry; it is used for this check only.",
    "清空": "Clear",
    "确认": "Confirm",
    "请输入口令": "Enter your password",
    "没有提交：需要先重新输入口令": "Not submitted: re-enter your password first",
    # 应急平仓通道（P4 补充约定 X1 §5，层 X1c）：横幅
    "引擎进程在，但没有响应：网页上的平仓可能不会被执行。请联系项目总开发师；需要马上平仓请在 Binance 页面上操作":
        "The engine process is there but not responding: closing from the web page may not be carried out. "
        "Contact the lead developer; to close right away, use the Binance page",
    "引擎没在运行。平掉此仓、部分平仓、一键全平仍然可用：会启动应急平仓通道来执行，它只能平仓、不会开仓":
        "The engine is not running. Close position, partial close and close all still work: the rescue close channel "
        "will be started to carry them out; it can only close, never open",
    "引擎正在启动，还没有开始执行指令。平掉此仓、部分平仓、一键全平仍然可用：会启动应急平仓通道来执行，它只能平仓、不会开仓（会先等引擎最多 45 秒）":
        "The engine is starting and does not take commands yet. Close position, partial close and close all still work: "
        "the rescue close channel will be started to carry them out; it can only close, never open (waits for the engine up to 45 s first)",
    "应急平仓通道运行中（{mode}，已处理 {n} 条指令）：只能平仓。它退出之前引擎不能启动":
        "Rescue close channel running ({mode}, {n} commands handled): close only. The engine cannot start until it exits",
    "应急平仓通道启动中（{mode}，已处理 {n} 条指令）：只能平仓。它退出之前引擎不能启动":
        "Rescue close channel starting ({mode}, {n} commands handled): close only. The engine cannot start until it exits",
    "模式未知": "mode unknown",
    "引擎没在运行，应急平仓通道需要项目总开发师在主机上手动启动；在那之前网页上平不了仓":
        "The engine is not running and the rescue close channel must be started on the host by the lead developer; "
        "until then positions cannot be closed from the web page",
    "引擎没在运行，应急平仓通道用不了（{message}）：需要平仓请联系项目总开发师，或在 Binance 页面上操作":
        "The engine is not running and the rescue close channel cannot be used ({message}): to close, contact the lead developer "
        "or use the Binance page",
    "应急平仓通道在运行但没有响应：请联系项目总开发师，或在 Binance 页面上操作":
        "The rescue close channel is running but not responding: contact the lead developer or use the Binance page",
    "平仓之后引擎需要项目总开发师重新启动": "After closing, the lead developer has to restart the engine",
    "{text}。{extra}": "{text}. {extra}",
    # 应急平仓通道：状态条「引擎心跳」一格
    "进程在，没有响应": "Process is there, not responding",
    "引擎没在运行": "Engine not running",
    "引擎启动中": "Engine starting",
    "可平仓：会启动应急平仓通道": "Closing works: the rescue close channel will be started",
    "应急平仓通道运行中": "Rescue close channel running",
    "应急平仓通道启动中": "Rescue close channel starting",
    "{mode} · 进程 {pid} · 已处理 {n} 条 · 预计 {time} 退出": "{mode} · process {pid} · {n} handled · expected to exit at {time}",
    "{a}；{b}": "{a}; {b}",
    # 应急平仓通道：各页正文顶上那一行
    "引擎没在运行，以下是最后一次记录；平仓仍可用（应急平仓通道）":
        "The engine is not running; below is the last record. Closing still works (rescue close channel)",
    "应急平仓通道运行中：持仓以下表为准，价格和浮动盈亏是引擎最后一次记录":
        "Rescue close channel running: positions are as in the table below; prices and unrealized PnL are the engine's last record",
    "引擎没在运行，以下是最后一次记录": "The engine is not running; below is the last record",
    # 应急平仓通道：三个平仓弹窗
    "引擎没在运行：这次平仓由应急平仓通道执行。": "The engine is not running: this close is carried out by the rescue close channel. ",
    "引擎正在启动：会先等它最多 45 秒，等不到就由应急平仓通道执行。":
        "The engine is starting: it is waited for up to 45 s first; otherwise the rescue close channel carries this out. ",
    "启动它可能要 10 到 90 秒；": "Starting it may take 10 to 90 s; ",
    "开仓闸会被关上。下面的数量和价格是引擎最后一次记录的，实际以回执为准":
        "the opening gate will be closed. The quantities and prices below are the engine's last record; the receipt is what counts",
    "演练模式：不发真实订单": "Dry-run mode: no real orders are sent",
    "引擎刚停止或正在启动：正在等它恢复（最多 45 秒）……":
        "The engine just stopped or is starting: waiting for it to come back (up to 45 s)...",
    "正在启动应急平仓通道……": "Starting the rescue close channel...",
    "指令已交给应急平仓通道，进行中……": "Command handed to the rescue close channel, in progress...",
    "（应急平仓通道）": "(Rescue close channel) ",
    "{prefix}{text}": "{prefix}{text}",
    "引擎仍未运行：还有 {n} 笔持仓在引擎重新启动之前没有引擎管理（已挂在交易所上的止损单仍有效）。请联系项目总开发师启动引擎，或用一键全平全部平掉":
        "The engine is still not running: {n} positions have no engine managing them until it restarts (stop orders already on "
        "the exchange stay in effect). Contact the lead developer to start the engine, or close them all with Close all",
    "引擎不在，没有程序会补挂止损。建议马上对这笔仓再按一次『平掉此仓』":
        "The engine is not running, so nothing will place a new stop order. Press \"Close position\" for this position again right away",
    "已执行，但带有警告，请到持仓页和 Binance 页面核对": "Done, but with warnings; check the Positions page and the Binance page",
    "仍在进行，请到操作日志查看结果": "Still in progress; see the operation log for the result",
    "{symbol} 剩余的仓可能没有交易所止损单（旧单号 {old_id}）":
        "{symbol}: the remaining position may have no stop order on the exchange (old order id {old_id})",
    "{symbol} 的旧止损单没撤掉，单号 {ids}": "{symbol}: the old stop order was not cancelled, order id {ids}",
    # 应急平仓通道补做（X1 §11 V7，层 X1c-2）
    # 文字改过（X1 §11 V9，层 X1c-3）
    "请到持仓页核对剩下的仓；引擎重新启动之前，这些仓没有引擎管理":
        "Check the remaining positions on the Positions page; until the engine is restarted, no engine manages them",
    # ---------------------------------------------------------------- 第二阶段（stage 2，约定 §2.8）
    # 原因码
    "不满足交易所下单规则（最小金额、数量或精度）": "Fails exchange order rules (minimum notional, quantity or precision)",
    "账户里有引擎没记录的同币仓位": "The account holds a position in this symbol that the engine has not recorded",
    "该币已暂停新开（见风险中心的暂停表）": "New entries paused for this symbol (see the hold list in the risk centre)",
    "这一轮的 K 线过期": "Klines for this cycle are stale",
    "可用保证金不足": "Insufficient available margin",
    "交易所杠杆或保证金模式不符合期望值": "Exchange leverage or margin mode does not match the expected value",
    "系统保护检查出错（看引擎日志）": "System protection check failed (see the engine log)",
    "交易所拒绝了开仓单": "The exchange rejected the entry order",
    # 风险中心：块标题、行、说明
    "保证金与敞口": "Margin and exposure",
    "暂停新开的币": "Symbols paused for new entries",
    "交易所核对": "Exchange reconciliation",
    "账户设置（只读）": "Account settings (read-only)",
    "已用保证金（估）": "Margin in use (est.)",
    "保证金占用率": "Margin usage",
    "多头名义合计": "Long notional",
    "空头名义合计": "Short notional",
    "净名义": "Net notional",
    "单笔金额 × 名额上限（估）": "Notional per entry × slot cap (est.)",
    "总资金 × 总杠杆上限（估）": "Capital × total leverage cap (est.)",
    "止损单缺失": "Stop orders missing",
    "不是引擎的挂单": "Orders not placed by the engine",
    "核对时间": "Checked at",
    "联合保证金": "Multi-assets margin",
    "期望值": "Expected value",
    "读取状态": "Read status",
    "总杠杆 = 全账户名义 ÷ 总资金，不是交易所杠杆": "Total leverage = account notional ÷ capital; it is not the exchange leverage",
    "演练不模拟保证金（恒为 0）": "Dry run does not simulate margin (always 0)",
    "演练不查": "Not checked in dry run",
    "演练：止损单由演练账簿模拟，只记录、不进暂停表":
        "Dry run: stop orders are simulated by the dry book; recorded only, never added to the hold list",
    "由项目总开发师在服务器上解除：python -m dmr_kernel.cli clear-open-hold --symbol 合约代码":
        "Cleared by the lead developer on the server: python -m dmr_kernel.cli clear-open-hold --symbol SYMBOL",
    "引擎版本还不支持（需要第二阶段的引擎）": "Not supported by this engine version (needs the stage-2 engine)",
    "还没核对（引擎启动后第一轮结束才有）": "Not checked yet (available after the engine's first cycle)",
    "止损单号对应关系": "Stop order id mapping",
    "已核实（{time}）": "Verified ({time})",
    "已核实（演练账簿，不代表真实交易所）（{time}）": "Verified (dry book only; says nothing about the real exchange) ({time})",
    "未核实：引擎还没在交易所条件单里见过自己的止损单号，止损单缺失和条件单类外来单只记录、不暂停":
        "Not verified: the engine has not yet seen its own stop order id among the exchange's conditional orders; "
        "missing stops and foreign conditional orders are recorded only, not paused",
    "（含单号对应关系未核实的 {n} 条）": " (including {n} with the order-id mapping not yet verified)",
    "待撤的旧止损单": "Old stop orders awaiting cancellation",
    "引擎在途单": "Engine orders in flight",
    "账本扩展列迁移失败：{error}（扩展信息不显示；交易、平仓不受影响）":
        "Ledger extension migration failed: {error} (extra details are hidden; trading and closing are not affected)",
    "暂停原因：{reason}，自 {time}": "Reason: {reason}, since {time}",
    "开仓结果不明": "Entry outcome unknown",
    "成交数量不符": "Fill quantity mismatch",
    "有不是引擎的挂单": "Order not placed by the engine",
    "数量与交易所不一致": "Quantity differs from the exchange",
    "账本错误次数": "Ledger errors",
    "上一轮读取失败": "Last read failed",
    "读取失败": "Read failed",
    "{n} 条：{items}": "{n}: {items}",
    "杠杆上限 {leverage} · 保证金模式 {margin} · 联合保证金 {multi}":
        "Leverage cap {leverage} · margin mode {margin} · multi-assets {multi}",
    # 持仓页、名单页、任务页、订单页、逐笔页、总览
    "行情是引擎上一轮 {time} 的值": "Prices are from the engine's last cycle at {time}",
    "合约已不可交易：{symbols}（只提示，持仓照常由原策略管理）":
        "Contract no longer tradable: {symbols} (notice only; the position is still managed by the strategy)",
    "交易所数量": "Exchange quantity",
    "本币金额": "Notional",
    "交易所杠杆": "Exchange leverage",
    "暂停": "Paused",
    "合约清单更新于 {time}": "Contract list updated at {time}",
    "单币种金额要第二阶段的引擎才生效，现在按全局金额": "Per-symbol notional needs the stage-2 engine; the global notional applies for now",
    "未生效，按全局": "Not in effect; global applies",
    "下单参考价": "Order ref. price",
    "成交均价": "Average fill",
    "手续费、资金费「—」= 还不知道，不是 0": "\"—\" for fees or funding means not known yet, not zero",
    "暂停新开仓 = 按「停止」：已有持仓照常止损和平仓（不要用改「真实模式确认」来暂停）":
        "Pause new entries = press Stop: existing positions keep their stops and exits (do not pause by changing live confirmation)",
    "停止并清仓 = 「停止」并勾选同时全部平仓": "Stop and flatten = Stop with \"close all positions\" ticked",
    "紧急停止 = 一键全部平仓（引擎不在时走应急平仓通道）；只平引擎记录的仓，账户里引擎没记录的仓不在内":
        "Emergency stop = Close all (via the rescue channel if the engine is down); only positions recorded by the engine are closed",
    "停引擎进程只由项目负责人在服务器上做；引擎停着时，持仓只剩交易所上已挂的止损单在保护":
        "Only the project owner stops the engine process on the server; while it is stopped, positions are protected only by "
        "stop orders already on the exchange",
    # 设置页
    "设置版本：已写 {written}，引擎已读 {seen}": "Settings version: written {written}, read by engine {seen}",
    "每行一个：合约代码=金额，例如 LTCUSDT=20；留空 = 所有币用全局单笔金额":
        "One per line: symbol=amount, e.g. LTCUSDT=20; leave empty to use the global notional for every symbol",
    # 确认框
    "确认修改 {label}": "Confirm change: {label}",
    "原值 {old} → 新值 {new}": "{old} → {new}",
    "生效：{applies}": "Takes effect: {applies}",
    "引擎当前模式：{mode}": "Engine mode now: {mode}",
    "估算：{text}": "Estimate: {text}",
    "确认保存": "Save",
    "确认清空": "Clear",
    "已取消，没有提交": "Cancelled; nothing was submitted",
    "每笔新开仓名义 {n} USDT；按名额上限 {slots} 个满额约 {total} USDT 名义":
        "Each new entry {n} USDT notional; about {total} USDT at the {slots}-slot cap",
    "共 {count} 个币单独设置，最高 {max} USDT": "{count} symbols set individually, highest {max} USDT",
    "单独设置了金额的 {count} 个币不跟着变（最高 {max} USDT）":
        "The {count} symbols with their own notional are not affected (highest {max} USDT)",
    "按名额上限 {slots} 个、取生效金额最大的 {slots} 个币，满额约 {total} USDT 名义":
        "At the {slots}-slot cap, taking the {slots} largest effective notionals, about {total} USDT notional",
    "满额约 {total} USDT 名义": "About {total} USDT notional when all slots are used",
    "总资金取权益和 {capital} 里较小的一个；按总杠杆上限 {cap} 倍最多约 {total} USDT 名义":
        "Capital is the lower of equity and {capital}; at the {cap}× total leverage cap about {total} USDT notional",
    "总资金 {capital} × {cap} 倍 ≈ {total} USDT 名义上限": "Capital {capital} × {cap} ≈ {total} USDT notional cap",
    "单笔金额（含单币种金额）都不能超过 {n} USDT": "No notional (including per-symbol) may exceed {n} USDT",
    "填了以后，交易所设置不符或读不到的币不再新开仓；留空只记录展示":
        "Once set, symbols whose exchange settings differ or cannot be read stop opening new positions; empty means record only",
    "没有持仓的币下一轮起用新周期，有持仓的币平仓后才换":
        "Symbols without positions use the new timeframe from the next cycle; held symbols switch after closing",
    # 真实模式确认框、启动框
    "将用真实资金按原策略自动下单": "Real funds will be traded automatically by the original strategy",
    "参数：单笔 {notional} USDT · 投入资金 {capital} · 总杠杆上限 {cap} 倍 · 名额 {slots} · 模型 {model}":
        "Parameters: {notional} USDT per entry · capital {capital} · total leverage cap {cap}× · {slots} slots · model {model}",
    "我已知晓": "I understand",
    "确认之后，还要项目负责人在服务器上把引擎改成真实模式启动、重启引擎，再按「启动」":
        "After confirming, the project owner still has to restart the engine in live mode on the server and then press Start",
    "全部权益": "Full equity",
    "演练不需要口令": "No password needed in dry run",
    "真实模式确认现在是「否」：每一笔开仓都会被拒绝（live_not_confirmed）":
        "Live confirmation is currently \"No\": every entry will be refused (live_not_confirmed)",
}
