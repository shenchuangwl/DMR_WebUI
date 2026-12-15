"""webui 测试的公共设施。

- 协程测试：``async def test_...`` 直接写，每个测试在独立的事件循环里用 ``asyncio.run`` 执行
  （不引入 pytest-asyncio，星数不达门槛）。超时默认 60 秒，可用 ``@pytest.mark.timeout_s(秒)`` 调整。
- 禁网：除 ``tests/e2e_local`` 外，测试必须经 ``./run_tests.sh`` 在禁网包装下运行。
  包装器会设置 ``DMR_WEBUI_NO_NETWORK=1``；没有这个变量时整个会话直接报错退出。
"""
from __future__ import annotations

import asyncio
import inspect
import os
from pathlib import Path

import pytest

WEBUI_ROOT = Path(__file__).resolve().parents[1]
DMR_ROOT = WEBUI_ROOT.parent  # DMR_WebUI；只允许只读引用源码与 CSV（对拍）


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "timeout_s(seconds): 协程测试的超时秒数")
    e2e = os.environ.get("DMR_WEBUI_E2E") == "1"
    guarded = os.environ.get("DMR_WEBUI_NO_NETWORK") == "1"
    if not e2e and not guarded:
        raise pytest.UsageError(
            "webui 测试必须经 ./run_tests.sh 运行（禁网包装）；不要直接调用 pytest。"
        )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    e2e = os.environ.get("DMR_WEBUI_E2E") == "1"
    for item in items:
        in_e2e_dir = "e2e_local" in Path(str(item.fspath)).parts
        if in_e2e_dir and not e2e:
            item.add_marker(pytest.mark.skip(reason="回环端到端测试只能经 ./run_tests.sh e2e 运行"))
        if e2e and not in_e2e_dir:
            item.add_marker(pytest.mark.skip(reason="e2e 模式只运行 tests/e2e_local"))


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem: pytest.Function):
    func = pyfuncitem.obj
    if not inspect.iscoroutinefunction(func):
        return None
    marker = pyfuncitem.get_closest_marker("timeout_s")
    timeout = float(marker.args[0]) if marker else 60.0
    argnames = pyfuncitem._fixtureinfo.argnames
    kwargs = {name: pyfuncitem.funcargs[name] for name in argnames}

    async def runner():
        return await asyncio.wait_for(func(**kwargs), timeout)

    asyncio.run(runner())
    return True


@pytest.fixture
def webui_root() -> Path:
    return WEBUI_ROOT


@pytest.fixture
def dmr_root() -> Path:
    return DMR_ROOT


# ---------------------------------------------------------------- X1 §3.2 第三道保险（X1k 追加；前面的行不动）
#
# 内核里唯一能执行外部命令的是 ``dmr_kernel.bridge.rescue.real_systemctl_run``（``systemctl --user start --no-block
# <通道单元>``）。P5 之后本机装着真的通道单元，P6 之后它带真实密钥：任何一条测试都不许走到它。这个夹具对每条测试自动生效，
# 把它换成「一调就让测试失败」的函数（调的那一刻抛 ``pytest.fail``，收尾时再查一次：后台任务里吞掉的也算）。
# 原函数作为夹具的值交出去，只给测第二道保险（环境变量）的用例用。
# X1 §11 V11 (8)：不看 dmr_kernel 是否已经导入过，一律去导入并换掉（测试文件只在用例里导入内核也挡得住）。控制台的环境里
# 导入不了（没有内核的依赖）就跳过；导入到一半失败时，把这一次加载进来的 dmr_kernel 各模块拿掉，控制台的进程里不留内核。
# X1 §11 V12 (6)（X1k-2-R10）：缺的是内核的第三方依赖（控制台环境）时记下模块级标志，之后的测试不再重试导入；
# dmr_kernel 自己的模块导入出错不记标志（下一条测试照样再试，不让一次意外关掉这道保险）。
_KERNEL_DEPS_MISSING = False


@pytest.fixture(autouse=True)
def _no_real_systemctl(monkeypatch: pytest.MonkeyPatch):
    import sys

    global _KERNEL_DEPS_MISSING
    if _KERNEL_DEPS_MISSING:
        yield None
        return
    loaded_before = set(sys.modules)
    try:
        from dmr_kernel.bridge import rescue
    except ImportError as exc:
        missing = exc.name if isinstance(exc, ModuleNotFoundError) else None
        if missing and missing != "dmr_kernel" and not missing.startswith("dmr_kernel."):
            _KERNEL_DEPS_MISSING = True
        for name in set(sys.modules) - loaded_before:
            if name == "dmr_kernel" or name.startswith("dmr_kernel."):
                sys.modules.pop(name, None)
        yield None
        return
    original = rescue.real_systemctl_run
    calls: list[tuple] = []

    def refuse(*args, **kwargs):
        calls.append((args, kwargs))
        pytest.fail("测试走到了真的 real_systemctl_run（X1 §3.2：启动命令必须注入假的）")

    refuse.calls = calls   # 故意调它的那一条用例（第三道保险本身的测试）调完清掉

    monkeypatch.setattr(rescue, "real_systemctl_run", refuse)
    yield original
    if calls:
        pytest.fail(f"测试走到了真的 real_systemctl_run {len(calls)} 次（X1 §3.2：启动命令必须注入假的）")
