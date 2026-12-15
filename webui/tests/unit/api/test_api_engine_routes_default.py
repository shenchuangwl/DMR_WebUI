"""引擎模式的三个新接口在缺省模式（替身环境的应用）下不存在：带什么参数都答同一个 404，和请求一个不存在的路径逐字相同。

三个处理函数的查询参数声明成字符串，先判有没有引擎、再解析参数；不然框架会在进函数之前就对 ``?limit=abc`` 答 422，
缺省模式的调用方就能看出多了接口。顺带钉住：缺省模式的应用上没有 ``engine``，处理只读请求时不加载桥接模块。

「不加载」的检查不看别的测试文件导入过什么：pytest 在跑第一条用例之前就把收集到的测试文件全部导入了，同一个进程里
只要有一个文件在顶部导入过桥接模块（``tests/unit/bridge/``、``test_api_engine_readonly.py`` 等），``sys.modules`` 里
就有它们。所以检查之前先把这些模块从 ``sys.modules`` 里整组拿掉，用例结束后原样放回：拿掉之后还出现，才是缺省模式
自己加载的。单独跑这个文件时本来就没有可拿的，查到的还包括导入 ``dmr_kernel`` 各模块时顺带加载的。
"""
from __future__ import annotations

import importlib
import sys
from contextlib import contextmanager

import pytest

ENGINE_PATHS = ("/engine/symbols", "/engine/symbols/BTCUSDT?cycles=abc", "/engine/fills?limit=abc",
                "/engine/fills?limit=5")
MORE_ENGINE_PATHS = ("/engine/symbols/BTCUSDT", "/engine/symbols/not-a-symbol?cycles=0", "/engine/fills",
                     "/engine/fills?symbol=BTCUSDT&limit=99999", "/engine/symbols?x=1")


# 只有引擎模式才用得到的模块；口径和 §10.4 R3 的检查命令相同
ENGINE_ONLY = ("dmr_kernel.ledger.engine_reader", "dmr_kernel.exchange.binance")
PRELOADED = ("dmr_kernel.bridge", "dmr_kernel.bridge.views", *ENGINE_ONLY)   # 别的测试文件在顶部导入的那几个


def engine_only_modules() -> list[str]:
    return sorted(name for name in sys.modules if name.startswith("dmr_kernel.bridge") or name in ENGINE_ONLY)


@contextmanager
def without_engine_only_modules():
    """这段时间里 ``sys.modules`` 没有引擎模式的模块（整组拿掉，不留半个包）；退出时原样放回，期间新加载的丢掉。"""
    saved = {name: sys.modules.pop(name) for name in engine_only_modules()}
    try:
        yield
    finally:
        for name in engine_only_modules():
            del sys.modules[name]
        sys.modules.update(saved)
        for name, module in saved.items():                     # 期间重新加载过的话，上一级包上的属性也换回原来的对象
            parent, _, child = name.rpartition(".")
            setattr(sys.modules[parent], child, module)


@pytest.fixture(params=[False, True], ids=["alone", "after_other_test_files"])
def engine_modules_unloaded(request):
    """排在 ``kit`` 前面取，装配应用也算在检查之内。第二种情况先导入一遍，等于和导入了桥接模块的测试文件同进程。"""
    if request.param:
        for name in PRELOADED:
            importlib.import_module(name)
    with without_engine_only_modules():
        yield


@pytest.fixture
def sess(kit):
    return kit.login()


@pytest.mark.parametrize("path", ENGINE_PATHS + MORE_ENGINE_PATHS)
def test_engine_routes_answer_exactly_like_an_unknown_path(sess, path):
    unknown = sess.get("/no/such/endpoint")
    assert unknown.status_code == 404
    assert unknown.json() == {"code": "not_found", "message": "没有这个接口（或不支持这种请求方法）"}
    response = sess.get(path)
    assert response.status_code == 404
    assert response.content == unknown.content                 # 响应体逐字节相同
    assert response.headers["content-type"] == unknown.headers["content-type"]


@pytest.mark.parametrize("path", ENGINE_PATHS)
def test_engine_routes_also_match_an_unknown_path_for_the_local_token_and_without_a_token(kit, path):
    cli = kit.cli()
    assert cli.get(path).content == cli.get("/no/such/endpoint").content
    assert cli.get(path).status_code == 404
    anonymous, unknown = kit.get(path), kit.get("/no/such/endpoint")      # 没有令牌：先鉴权，401
    assert anonymous.status_code == unknown.status_code == 401
    assert anonymous.content == unknown.content


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_other_methods_on_the_engine_paths_are_unknown_too(kit, sess, method):
    for path in ("/engine/symbols", "/engine/symbols/BTCUSDT", "/engine/fills"):
        response = kit.request(method, path, token=sess.token)
        unknown = kit.request(method, "/no/such/endpoint", token=sess.token)
        assert response.status_code == unknown.status_code == 404
        assert response.content == unknown.content


def test_the_default_application_has_no_engine_and_never_loads_the_bridge(engine_modules_unloaded, kit, sess):
    assert not hasattr(kit.app.state, "engine")
    for path in ("/state", "/positions", "/positions/external", "/orders", "/trades", "/stats",
                 "/candles?symbol=BTCUSDT&tf=15m", "/engine/symbols", "/engine/fills"):
        sess.get(path)
    assert sess.get("/watchlist").status_code == 501            # 缺省模式的名单页照旧：没有模型 1 答 501
    assert len(sess.get("/state").json()) == 20                 # 缺省模式的 /state 仍是 20 个顶层键
    assert engine_only_modules() == []


def test_the_check_notices_a_load_whatever_was_imported_before_and_puts_the_modules_back():
    """和别的测试文件同进程（模块早就导入过）时，检查照样看得见一次加载；看完之后进程里的模块对象和原来是同一个。"""
    for name in PRELOADED:
        importlib.import_module(name)
    before = {name: sys.modules[name] for name in engine_only_modules()}
    assert set(PRELOADED) <= set(before)
    with without_engine_only_modules():
        assert engine_only_modules() == []
        from dmr_kernel.bridge import views as engine_views     # 处理函数里的写法（V6）
        assert {"dmr_kernel.bridge", "dmr_kernel.bridge.views", "dmr_kernel.ledger.engine_reader"} <= set(
            engine_only_modules())
        assert engine_views is not before["dmr_kernel.bridge.views"]
    assert engine_only_modules() == sorted(before)             # 期间新加载的没有留下
    assert all(sys.modules[name] is module for name, module in before.items())
    for name, module in before.items():
        parent, _, child = name.rpartition(".")
        assert getattr(sys.modules[parent], child) is module
