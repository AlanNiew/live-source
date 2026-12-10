"""流地址可达性探测（monitor 严格版与聚合宽松版共用单实现）"""
import re

import requests

from config import STREAM_PROBE_TIMEOUT, STREAM_USER_AGENT


# 网页/JSON 类响应的 Content-Type：200 却返回落地页属于「假可达」
# （tvbox6.icu 这类中转域名失效后实测返回 text/html 落地页，旧判定把死频道当可达
#  混进聚合列表）。只拦截明确的非流类型，不扩大到 text/*——m3u8 也有被误配成
#  text/plain 的源，一刀切会造成误杀
_FAKE_STREAM_CTYPE_PAT = re.compile(
    r"text/html|application/xhtml|application/json", re.I
)


def _is_web_page_response(content_type):
    """响应头是否为网页/JSON（播放器拿不到流的假可达响应）"""
    return bool(content_type and _FAKE_STREAM_CTYPE_PAT.search(content_type))


def _probe_timeout():
    """单流探测超时（秒）：settings 优先，config 兜底"""
    try:
        from admin import db
        return db.get_effective_int('stream_probe_timeout', STREAM_PROBE_TIMEOUT)
    except Exception:
        return STREAM_PROBE_TIMEOUT


def probe_stream(url, accept_403=False, user_agent=None, timeout=None):
    """
    探测单个流地址可达性：GET + Range 请求读少量字节即断开
    （HEAD 对直播源不可靠，很多返回 404；Range 206 也算成功；
     200/206 还要求响应不是网页/JSON——200+text/html 落地页属假可达）
    :param url: 流地址
    :param accept_403: True 时 403 也视为可达（聚合过滤用宽松判定——
                      403 可能是探测特征被拒但播放器能放）；
                      False 时仅 200/206 算可达（监控告警口径）
    :param user_agent: 探测 UA，默认监控 UA；聚合过滤传聚合 UA（保持历史行为，
                      不同 UA 可能影响源端 403/拒答判定）
    :param timeout: 覆盖超时（默认动态读 settings）
    :return: True 可达 / False 不可达
    """
    timeout = timeout if timeout is not None else _probe_timeout()
    r = None
    try:
        r = requests.get(
            url, timeout=timeout, stream=True,
            headers={'Range': 'bytes=0-1024',
                     'User-Agent': user_agent or STREAM_USER_AGENT},
        )
        if r.status_code in (200, 206):
            try:
                first = next(r.iter_content(1024))
            except StopIteration:
                return False
            if not first:
                return False
            # 假可达甄别：200 但返回网页/JSON 时，播放器拿到的不是流（tvbox6.icu
            # 落地页实测如此）。播放列表可能被误配成 text/html，故首字节是
            # #EXTM3U 等仍按可达处理；其余按响应头拦截。
            # 403 宽松例外保持旧口径：可能只是探测特征被拒，不看内容类型
            if (
                not first.lstrip(b"\xef\xbb\xbf\r\n \t").startswith(b"#EXT")
                and _is_web_page_response(r.headers.get("Content-Type"))
            ):
                return False
            return True
        if accept_403 and r.status_code == 403:
            try:
                return bool(next(r.iter_content(1024)))
            except StopIteration:
                return False
        return False
    except Exception:
        return False
    finally:
        if r is not None:
            try:
                r.close()
            except Exception:
                pass
