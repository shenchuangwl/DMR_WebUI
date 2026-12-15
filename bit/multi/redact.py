# -*- coding: utf-8 -*-
"""WP-11 签名打码（第二阶段约定 §3 E1-2）。

把文字里的签名、密钥类查询参数（signature= / apiKey= / api_key= / listenKey= / secret=）和
API Key 请求头（X-MBX-APIKEY）的值换成 ***。timestamp= 不打码（不是秘密，排查时有用）。

- 只导入 re：不导入 bit.config（导入本模块不会载入 .env），也不导入 bit.multi 的任何其他模块。
- 导入时不写文件、不起线程、不发网络请求。
- 正则照内核 dmr_kernel/exchange/transport.py 的写法（引擎在另一个虚拟环境里，复制而不是导入），
  另加 secret= 与 X-MBX-APIKEY 请求头两种。
- 引擎各处（exchange_pool、engine_ledger、open_guard、dispatcher、bit_multi_main、tools/readonly_check）
  一律 `from bit.multi.redact import redact_text`，不另写一份。
"""
import re

_SECRET_QUERY = re.compile(r"((?:signature|api_?key|listen_?key|secret)=)[^&\s'\"]+", re.IGNORECASE)
_APIKEY_HEADER = re.compile(r"(X-MBX-APIKEY['\"]?\s*[:=]\s*['\"]?)[A-Za-z0-9]+", re.IGNORECASE)


def redact_text(text) -> str:
    """把签名、密钥类查询参数和 API Key 请求头的值换成 ***。不抛异常（出错原样返回 str(text)）。"""
    try:
        value = text if isinstance(text, str) else str(text)
        value = _SECRET_QUERY.sub(r'\1***', value)
        return _APIKEY_HEADER.sub(r'\1***', value)
    except Exception:
        try:
            return str(text)
        except Exception:
            return ''
