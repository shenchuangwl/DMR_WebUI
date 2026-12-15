# 更新日志

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)（`主版本.次版本.修订号`）。每个版本按「新增 / 优化 / 修正 / 其他」分类记录。

发布新版本：

1. 把「未发布」下的条目移到新的版本小节 `## [X.Y.Z] - YYYY-MM-DD`。
2. 提交到 `main` 后打标签并推送：`git tag -a vX.Y.Z -m "vX.Y.Z" && git push origin vX.Y.Z`。只处理 `vX.Y.Z` 形式的标签，预发布标签（如 `v1.3.0-rc.1`）不会触发发布。
3. GitHub Actions 的「Release」工作流会自动校验本文件、取出这一版的说明、打包源码（`.tar.gz` / `.zip`）并生成 `SHA256SUMS.txt`，然后发布到 Releases 页面。补发或重新生成某个已有标签的 Release：在 Actions 页从 `main` 分支手动运行「Release」并填写标签（说明取自 `main` 上的本文件，源码包按标签打）。

## [未发布]

## [1.2.1] - 2026-12-16

### 修正
- 从 GitHub 克隆后可以直接使用。补上历次公开版本漏掉的源码与数据文件：
  - 根目录 `data/` 包（`data/__init__.py`、`data/data_fetcher.py`）：`main.py`、`execution/order_executor.py` 等要导入它，`deploy_and_run.sh` 的文件检查也要它；
  - 替身交易所的合约规则样例 `webui/dmr_standin/data/instruments_sample.json`（公共行情，由 `dmr_standin/tools/make_sample.py` 生成）：缺了它替身交易所起不来，内核、端到端和界面测试大量失败；
  - 回放与金样 K 线 `bit/data/bit_short_term/`、`bit/data/bit_long_term/` 下的 CYS、MAVIA 共 4 个 CSV（公共行情；CYS 截至 9 月 19 日、MAVIA 截至 7 月 22 日，之后不再更新）：替身回放行情和算法对拍测试要用；
  - README 要求复制的模板 `bit/data/config/model_state.example.json`（安全缺省：不自动开仓）。
- 名单同步测试和界面测试：本机有录制的选币样例时用它，否则用新增的合成夹具 `webui/tests/fixtures/onlycoin_synthetic_sample.json`（字段结构相同，分数、排名键、来源、版本以及部分成员的方向、入选时间与扫描编号均为虚构）。录制样例仍不公开。
- `webui/deploy/deploy_webui.sh --start` 原来在全新部署时走不完，现在可以完成部署、启动、确认开仓闸并创建操作员：
  - 确认开仓闸、创建操作员这几步原来用 `python -I` 调内核命令行，在 Python 3.11 及以上找不到 `dmr_kernel`；改为在 webui 目录下运行（仍不读 PYTHON* 环境变量和用户 site）；
  - 内核刚启动时开仓闸本来就是「已停止」，脚本再发停止会被内核拒绝（「已停止，无需再停止」）并因此中止部署；现在不再看停止请求的结果，以状态查询确认「已停止开仓」为准。
- 界面测试的浏览器可用环境变量 `DMR_WEBUI_CHROME` 指定；没有指定且开发机上的 Chrome 路径不存在时，改用 Playwright 自带的 Chromium。

### 其他
- `.gitignore` 放行上述模板和 4 个 K 线文件，其余运行数据仍然忽略。

## [1.2.0] - 2026-12-16

### 新增
- **多币种引擎**（`bit/bit_multi_main.py`，运行参数 `bit/config/bit_multi_config.py`，启动脚本 `bit/start_bit_multi.sh`，systemd 单元模板 `webui/deploy/engine/dmr-engine.service`，其中的 `@REPO_ROOT@` 需替换为仓库路径）：按选币名单逐币调用原有的短 / 长周期策略入口，自身不做任何信号、仓位、止损判断。缺省为演练模式（dry，不向交易所发写请求）；真实模式（live）需要命令行 `--mode live`，并且设置文件新鲜、已确认真实模式。带单实例锁、启动自检（双向持仓、权益、旧入口锁等）和心跳。
- **开仓许可**（`bit/multi/open_arbiter.py`）：账户级的唯一把关点，检查设置是否新鲜、开仓闸、名单、同时持仓币数、杠杆上限和保证金。
- **开仓前系统保护**（`bit/multi/open_guard.py`）：暂停表、账户中未记录的仓位、K 线过期、交易所下单规则预检；每轮核对交易所挂单和条件单、止损缺失、持仓数量与账户设置。只拦新开仓、记录和告警，不撤单、不平仓、不改账户设置。
- **引擎账本**（`bit/multi/engine_ledger.py`，SQLite）：轮次、逐币结果、下单与成交、持仓、逐笔交易、账户快照、资金费和拦截事件。
- **交易所客户端池与演练账簿**（`bit/multi/exchange_pool.py`、`bit/multi/dry_run.py`）：统一限频和请求权重预算；演练模式下客户端不带密钥，写请求和账户读请求由演练账簿回答。
- **网页指令执行**（`bit/multi/commands.py`）：平掉单个持仓、部分平仓、一键全平、切换模型、暂停表人工解除，带回执和归档。
- **应急平仓通道**（`bit/bit_multi_rescue.py`，单元模板 `webui/deploy/engine/dmr-engine-rescue.service`）：引擎不在运行时只执行三种平仓指令。
- **只读账户检查工具**（`python -m bit.multi.tools.readonly_check`）：只放行 GET 请求，核对 API 权限、持仓模式、挂单和持仓。
- **WebUI 引擎模式**（`DMR_ENV=engine`）：内核通过桥接目录和引擎通信（写设置、名单和指令，只读引擎账本），不持密钥、不下单；引擎失联、重启和交易事件告警；每小时在线备份引擎账本。开发启停脚本（`webui/deploy/dev_start.sh` 等）支持 `DMR_ENV=engine`：不起替身交易所，只起内核和控制台。
- **控制台**：新增订单成交页、多币种任务页；总览、持仓、风险中心、统计接入引擎数据；引擎模式下的启动、停止、平仓、切换模型操作；账号角色（项目总开发师 / 投资人），真实模式下启动必须登录并重新输入口令。
- **命令行**（`python -m dmr_kernel.cli`）：`status` 显示引擎模式；引擎模式下 `emergency close` 改为向引擎下发一键全平指令并等待回执；新增 `clear-open-hold`（人工解除暂停表中的一项）和 `alerts`（只读告警列表）；`create-operator` 增加 `--role`。
- **测试**：`tests/offline/multi/`（运行 `python tests/offline/run_multi.py --out <仓库外的新目录>`；其中配置测试和引擎测试按原策略的 `bit/config/bit_config.py`（DMR 6/12 周期和纠错序列表）核对，这个文件由示例模板复制时，除只读检查工具的测试外都跳过并说明原因；文件缺失时引擎测试全部跳过并说明原因），以及 `webui/tests/` 下引擎模式的单元测试和控制台测试。

### 优化
- 原有短 / 长周期策略模块（`bit/strategy/`、`bit/bit_*_main.py`、`bit/config/`、`bit/utils/logger.py`）增加多币种所需的可选注入：逐币配置副本、共用的交易所客户端、开仓许可回调、演练模式隔离的状态文件和风控账本。不注入时沿用原有行为。
- 内核的配置项、名单同步、交易所规则和公共行情接口补充引擎模式需要的字段和校验；名单同步不再接收已排定下架或交割的永续合约。
- `bit/config/bit_config.example.py` 补充多币种引擎需要的 `SUPPORTED_TIMEFRAMES`、完整的 `TIMEFRAME_MINUTES` 和 `get_adaptive_correction_config()`，并加上示例标记 `BIT_CONFIG_IS_TEMPLATE`（按原策略配置核对的测试据此跳过）。

### 修正
- `bit/config/bit_config.example.py` 的纠错阈值原为 0，注释写「不触发纠错」，实际是 DMR 只要与持仓方向相反就触发纠错；改为原策略在没有匹配纠错序列时使用的自适应规则：阈值按长周期取（≥ 1h 为 0.0005，≥ 15m 为 0.0003，更短为 0.0001），最短纠错间隔也随周期推算（原为固定 3600 秒），`get_current_correction_config()` 与 `get_adaptive_correction_config()` 用同一规则。根目录 `config/` 下的旧版策略模板不在本次范围内。

### 其他
- `.gitignore` 放行 `bit/config/bit_multi_config.py`（只有运行参数，没有凭证），忽略引擎桥接目录 `data/bit_multi/`；`webui/.gitignore` 增加引擎模式的运行目录（`var-*/`、`backup-*/`）。
- 新增版本发布流程：本更新日志和 GitHub Actions「Release」工作流（`.github/workflows/release.yml`）。

## [1.1.0] - 2026-11-26

### 新增
- 控制台升级到 v3（ui-v3-release-3）：新的页面骨架和组件、风险中心与策略页、中英文界面（en-US 词条）。
- 浏览器断线后的页面保留时间可配置（`DMR_CONSOLE_RECONNECT_TIMEOUT_S`，3–60 秒，缺省 15）。

### 优化
- 操作弹窗和表格的可读性与无障碍改进。
- K 线：对内核不监控的合约取最新的连续一段，并在页面上说明数据截至哪一根、为什么不足请求的根数。

### 其他
- 控制台测试（`webui/tests/console/`）随之更新和扩充。

## [1.0.0] - 2026-10-17

首个公开版本。

### 新增
- 基于 DMR 指标的 Binance U 本位合约双时间框架量化策略。
- WebUI 本地验证工作台：交易内核、NiceGUI 控制台、回环替身交易所。
- 锁定依赖、部署与清理编排、离线测试。
