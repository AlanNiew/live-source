"""聚合编排：多源合并去重择优、探测过滤、缓存落盘、跨轮失败记录"""

import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from config import (
    AGGREGATED_M3U_PATH,
    BILIBILI_GROUP_NAME,
    BILIBILI_ONLY_MODE,
    BILIBILI_ROOMS,
    BUILTIN_CHANNELS,
    CHANNEL_OVERRIDE_CACHE_TTL,
    CUSTOM_GROUP_NAME,
    FILTER_UNREACHABLE,
    GROUP_ORDER,
    HNTV_GROUP_NAME,
    PUBLIC_BASE_URL,
    PUBLIC_CHANNELS_CACHE_PATH,
    PUBLIC_SELECT_PROBE_TRIES,
    SATELLITE_ORDER,
    STREAM_CHECK_CONCURRENCY,
    STREAM_FAILURES_PATH,
    STREAM_FAIL_LIMIT,
    STREAM_LINE_MAX,
    STREAM_LINE_PROBE_MAX,
    STREAM_LINE_PROBE_TIMEOUT,
    STREAM_PROBE_UA_LOOSE,
)
from core.atomic_io import atomic_write_text
from core.bilibili import BilibiliUtils
from core.hntv_client import ApiUtils
from core.logger import get_logger
from core.probing import probe_stream
from core.sources import SourceUtils

_logger = get_logger("aggregator")


def _log(msg):
    """聚合日志统一走 logger（线程名由 logger format 自动带上）"""
    _logger.info(msg)


# 异步刷新协调：POST 添加/删除房间后请求立即聚合刷新。
# _refresh_pending 标志用于合并多次请求（只保留一个 worker），
# worker 阻塞获取 _aggregate_lock 保证与定时任务不并发。
_refresh_pending = False
_refresh_flag_lock = threading.Lock()

# 聚合完成回调（app 层注册：刷新完成后清播放列表缓存）。
# 定时/手动刷新统一走这里，避免配置变更后旧缓存再被请求缓存 10 分钟
_refresh_callbacks = []


def register_refresh_callback(cb):
    """注册聚合完成回调（create_app 注册 flask 缓存清理；回调异常不阻断聚合）"""
    if cb not in _refresh_callbacks:
        _refresh_callbacks.append(cb)


def _fire_refresh_callbacks():
    """聚合结果已落盘后触发全部回调（尽力而为，异常吞掉）"""
    for cb in list(_refresh_callbacks):
        try:
            cb()
        except Exception:
            pass


# 频道覆盖层内存缓存（管理后台配置的禁用/改分组/改名）：
# {channel_key: {enabled, display_name, group_title}}，TTL 见 CHANNEL_OVERRIDE_CACHE_TTL。
# 聚合与频道列表共享；查询失败回退空 dict（不阻断聚合）
_override_cache = {"expire": 0.0, "data": {}}


def _get_channel_overrides():
    """频道覆盖配置 {channel_key: row}，带 TTL 内存缓存（未初始化库直接回退空）"""
    now = time.time()
    if now >= _override_cache["expire"]:
        try:
            from admin import db

            _override_cache["data"] = (
                db.get_channel_overrides() if db.db_ready() else {}
            )
        except Exception:
            _override_cache["data"] = {}
        _override_cache["expire"] = now + CHANNEL_OVERRIDE_CACHE_TTL
    return _override_cache["data"]


class AggregatorUtils:
    """多源直播源聚合工具类"""

    # 聚合互斥锁：同一时刻只允许一个完整聚合在跑。
    # 启动时后台聚合进行中，首请求触发 get_aggregated_m3u 会拿不到锁，
    # 由 load_aggregated_m3u 降级返回官方源列表（秒级响应），避免重复全量聚合与长阻塞
    _aggregate_lock = threading.Lock()

    @staticmethod
    def _extract_hntv_item(item):
        """
        从 HNTV 官方频道条目提取聚合字段
        :param item: 官方接口返回的单个频道 dict
        :return: 聚合频道 dict（无可用流地址返回 None）
        """
        name = item.get("name", "Unknown")
        cid = item.get("cid")
        streams = item.get("video_streams") or item.get("streams", [])
        if not streams:
            return None
        # 数据层只保留原始 cid；tvg-id 的显示值（str(cid) 兜底 name 或直拼）由各输出点决定
        return {
            "name": name,
            "cid": cid,
            "group_title": HNTV_GROUP_NAME,
            "url": streams[0],
        }

    @staticmethod
    def fetch_hntv_channels():
        """
        拉取 hntv 官方频道（优先级最高）
        :return: 频道 dict 列表（空列表表示拉取失败）
        """
        hntv_channels = []
        try:
            response = ApiUtils.get_hntv_live_list()
            if response.status_code == 200:
                data = response.json()
                if isinstance(data, list):
                    for item in data:
                        ch = AggregatorUtils._extract_hntv_item(item)
                        if ch:
                            hntv_channels.append(ch)
        except Exception as e:
            _log(f"拉取 hntv 官方源出错: {str(e)}")
        return hntv_channels

    @staticmethod
    def is_bilibili_only_mode():
        """
        B 站测试模式开关（聚合时实时判定）：
        - 管理 DB settings 表有 bilibili_only_mode 值 → 以 DB 为准（管理后台可切换）
        - 未设置/库未初始化 → 回退 env BILIBILI_ONLY_MODE
        调度线程布局在启动时按 env 定死，本开关只影响聚合轮次内容
        """
        from admin import db

        return db.get_effective_bool("bilibili_only_mode", BILIBILI_ONLY_MODE)

    @staticmethod
    def _stream_fail_limit():
        """聚合探测连续失败轮数：DB 设置优先，config 兜底"""
        from admin import db

        return db.get_effective_int("stream_fail_limit", STREAM_FAIL_LIMIT)

    @staticmethod
    def _public_base_url():
        """本服务对外基础地址（B 站频道 URL 生成用）：DB 设置优先，config/env 兜底。
        可在管理后台「设置」页改，无需重启"""
        from admin import db

        return db.get_effective_str("public_base_url", PUBLIC_BASE_URL)

    @staticmethod
    def _get_bilibili_static_rooms():
        """
        B 站静态房间配置来源：管理 DB（sources 表 type=bilibili）优先，
        空表/未初始化/异常回退 config.BILIBILI_ROOMS 种子值（行为与旧版一致）
        :return: [{name, room_id} 或 {name, uid}] 列表
        """
        try:
            from admin import db

            if db.db_ready():
                rooms = db.get_enabled_bilibili_rooms()
                if rooms:
                    return rooms
        except Exception:
            pass
        return BILIBILI_ROOMS

    @staticmethod
    def list_bilibili_rooms():
        """
        列出全部 B 站频道（静态配置 + 动态列表合并）：
        - 以 room_id 为唯一 key 去重，静态配置优先
        - 静态条目支持 room_id 直填或 uid（uid 走 get_room_id 解析，磁盘缓存兜底）
        :return: [{name, room_id, source}]，source 为 static/custom
        """
        result = []
        seen = set()

        for item in AggregatorUtils._get_bilibili_static_rooms():
            room_id = item.get("room_id")
            if room_id is None and item.get("uid") is not None:
                room_id = BilibiliUtils.get_room_id(item["uid"])
            if room_id is None or room_id in seen:
                continue
            seen.add(room_id)
            result.append(
                {"name": item["name"], "room_id": room_id, "source": "static"}
            )

        for item in BilibiliUtils.load_custom_rooms():
            room_id = item.get("room_id")
            if room_id is not None and room_id not in seen:
                seen.add(room_id)
                result.append(
                    {
                        "name": item.get("name") or f"房间{room_id}",
                        "room_id": room_id,
                        "source": "custom",
                    }
                )
        return result

    @staticmethod
    def fetch_bilibili_channels():
        """
        拉取 B 站直播频道（开播的才加入，未开播自动跳过）：
        - 数据源 = 静态配置 + 动态列表（room_id 去重，静态优先）
        - 实测主清单判定在播（playUrl 解析结果不可信，未开播也返回地址）
        - 地址为本服务代理 URL（播放器直连原始地址会 403 防盗链）
        :return: B 站直播频道 dict 列表（可能为空）
        """
        channels = []
        for item in AggregatorUtils.list_bilibili_rooms():
            room_id = item["room_id"]
            name = item["name"]
            if not BilibiliUtils.is_live(room_id):
                _log(f"B站直播跳过（未开播）: {name} (room={room_id})")
                continue
            channels.append(
                {
                    "name": name,
                    "url": f"{AggregatorUtils._public_base_url().rstrip('/')}/api/bilibili/{room_id}/live.m3u8",
                    "group_title": BILIBILI_GROUP_NAME,
                    "tvg_name": name,
                }
            )
            _log(f"B站直播已加入: {name} (room={room_id})")
        return channels

    @staticmethod
    def rank_public(public_channels):
        """
        公开源同台多来源排序（按地址质量、分辨率降序），保留全部备选地址
        :param public_channels: 已过滤+中文化的公开源频道
        :return: key -> [(频道, 地址质量分, 分辨率), ...] 的 dict（同台多路候选）
        """
        ranked = {}
        for ch in public_channels:
            key = SourceUtils.normalize_name(ch["name"])
            bucket = ranked.setdefault(key, [])
            # 多源同一地址（如 vbskycn 直连与 jsdelivr 镜像内容完全相同）只保留
            # 一份，避免探测择优把有限的尝试次数浪费在重复地址上。
            # 同一 URL 同时出现在公开源与内置池时保留内置那份：内置带 _priority /
            # _curated，若保留先出现的公开源副本，会丢掉首选优先级与多线路资格
            # （2026-12-16 实测 cztv/hebtv/gmxw/bfgd 133/204/246 就因此被挤出线路表）。
            dup_idx = next(
                (i for i, c in enumerate(bucket) if c[0]["url"] == ch["url"]), None
            )
            if dup_idx is not None:
                existing = bucket[dup_idx][0]
                if ch.get("_priority", 0) > existing.get("_priority", 0):
                    bucket[dup_idx] = (
                        ch,
                        SourceUtils.score_url(ch["url"]),
                        ch.get("_resolution", 0),
                    )
                continue
            bucket.append(
                (ch, SourceUtils.score_url(ch["url"]), ch.get("_resolution", 0))
            )
        # 优先级（内置可信链路）> 地址质量 > 分辨率；同分保持源内原始顺序（稳定）。
        # 内置链路带 _priority（见 config.BUILTIN_CHANNELS），公开源候选默认 0；
        # 这样「抓帧核实过内容 + 生产机测过速」的 CCTV 首选链路会排在公开源前，
        # 避免死链/抖动中转（74.91、107.150、63.141 等）压过可信源。
        for cands in ranked.values():
            cands.sort(
                key=lambda item: (
                    item[0].get("_priority", 0),
                    item[1],
                    item[2],
                ),
                reverse=True,
            )
        return ranked

    @staticmethod
    def channel_sort_rank(group_title, name):
        """
        频道组内固定排序值（强制规则：节目单顺序任何来源、任何轮次都一致）
        - 央视：按频道号升序 CCTV-1..17（CCTV-5+ 紧随 CCTV-5），CCTV-4K 殿后；
          解析不出的名称（改名覆盖等）兜底按名称码点排
        - 卫视：config.SATELLITE_ORDER 名录优先（一线台在前），
          名录外的按名称码点排在名录之后
        - 河南卫视/自定义/B站直播：返回恒等值，稳定排序保持写入顺序
          （官方接口顺序 / 管理库 sort_order / 配置顺序，本身就是稳定的）
        :param group_title: 频道分组
        :param name: 频道名（已过覆盖层，是最终显示名）
        :return: (主序, 序号, 加号标记, 兜底名) 元组
        """
        if group_title == "央视":
            # 数字后必须紧跟空白/加号/结尾，避免 "CCTV-4K 超高清" 被当成频道 4
            match = re.match(r"^CCTV-(\d{1,2})(\+)?(?:\s|$)", name)
            if match:
                return (0, int(match.group(1)), 1 if match.group(2) else 0, "")
            if name.upper().startswith("CCTV-4K"):
                return (0, 99, 0, "")
            return (1, 0, 0, name)
        if group_title == "卫视":
            try:
                return (0, SATELLITE_ORDER.index(name), 0, "")
            except ValueError:
                return (1, 0, 0, name)
        if group_title in (HNTV_GROUP_NAME, CUSTOM_GROUP_NAME, BILIBILI_GROUP_NAME):
            return (0, 0, 0, "")
        return (1, 0, 0, name)  # 未登记分组：按名称，保证确定性

    @staticmethod
    def pick_best_public(public_channels):
        """
        公开源同台多来源择优（按地址质量、分辨率）
        :param public_channels: 已过滤+中文化的公开源频道
        :return: key -> (频道, 地址质量分, 分辨率) 的 dict
        """
        return {
            key: cands[0]
            for key, cands in AggregatorUtils.rank_public(public_channels).items()
        }

    @staticmethod
    def choose_reachable(ranked, probe=None):
        """
        同台多来源时优先选「实测可达」的地址：
        按评分依次探测，最多试 PUBLIC_SELECT_PROBE_TRIES 路，首个可达即选；
        全部不可达则退回静态最优（交给 filter_unreachable 的两轮淘汰兜底）。
        探测用严格口径（200/206，与监控 30 分钟全量流探测一致）——择优选进
        列表的地址必须监控也认可达，否则出现「列表里有但监控一直 FAIL」的错位
        （2026-12-11 生产实测：宽松口径选入 403/HTML 地址，监控整轮报不可达）
        :param ranked: rank_public 的结果
        :param probe: 探测函数（测试可注入），默认真实探测
        :return: key -> (频道, 地址质量分, 分辨率) 的 dict
        """
        probe = probe or (
            lambda url: probe_stream(
                url, accept_403=False, user_agent=STREAM_PROBE_UA_LOOSE
            )
        )
        tries = max(1, PUBLIC_SELECT_PROBE_TRIES)
        keys = list(ranked)

        def pick(key):
            cands = ranked[key][:tries]
            for idx, cand in enumerate(cands):
                if probe(cand[0]["url"]):
                    if idx > 0:
                        _log(
                            f"公开源择优切换: {key} 首选地址不可达，改用第 {idx + 1} 路"
                        )
                    return cand
            # 全不可达：回退静态最优，保留跨轮失败计数由 filter_unreachable 处理
            return cands[0]

        # 频道间并发探测（每个频道内部仍按评分顺序串行，命中即停）
        with ThreadPoolExecutor(max_workers=STREAM_CHECK_CONCURRENCY) as ex:
            chosen = list(ex.map(pick, keys))
        return dict(zip(keys, chosen))

    @staticmethod
    def _build_line_candidates(ranked, best):
        """
        为多线路输出构造每台候选线路（选中地址在首位，最多 STREAM_LINE_PROBE_MAX 路）。

        规则（配合客户端 mytv-android 的「同名 #EXTINF 合并多线路 + 可播域名记忆」）：
        - 选中地址来自内置可信池（_curated）时，只用内置候选，不混入公开源候选：
          公开源里同一台的旧域名（如 74.91/69.30/tvbox6）可能仍留在客户端可播域名
          记忆里，一旦混入线路表，客户端会优先选中它们（哪怕当前已变慢/将死）。
        - 选中地址来自公开源（说明内置候选本轮全不可达）时，才用公开源候选补线路。
        - 返回 key -> [url, ...]（按排名顺序、选中地址优先、去重）。
        """
        lines = {}
        for key, (ch, _score, _res) in best.items():
            cands = ranked.get(key, [])
            chosen_url = ch["url"]
            curated = [c[0]["url"] for c in cands if c[0].get("_curated")]
            if curated and chosen_url in curated:
                urls = curated
            else:
                urls = [c[0]["url"] for c in cands]
            ordered = []
            for url in [chosen_url] + urls:
                if url and url not in ordered:
                    ordered.append(url)
            lines[key] = ordered[:STREAM_LINE_PROBE_MAX]
        return lines

    @staticmethod
    def _probe_line_candidates(line_candidates, probe=None):
        """
        并发探测多线路候选，只保留本轮实测可达的线路（选中地址优先、保持顺序）。
        客户端会自动切换线路，所以绝不把死链写进线路表（否则每次换线都要等
        客户端 15s 加载超时）；全部不可达时保留首路作为静态兜底，交给两轮淘汰。

        细节：
        - 每台首路是 `choose_reachable` 刚探测通过的选中地址，不再重复探测
          （并发探测偶发超时会把刚验证过的首路误杀，导致 CCTV-5+/17 等失去首选）；
        - 内置候选（config.BUILTIN_CHANNELS）优先探测，失败后再重试一次
          （它们是抓帧核实过的可信链路，偶发超时不应直接被剔除；公开源死链不重试）；
        - 公开源候选数量多，放在内置候选之后探测，避免挤占关键线路的探测窗口。
        :param line_candidates: key -> [url, ...]
        :param probe: 探测函数（测试可注入），默认严格口径 + 多线路探测超时
        :return: key -> [可达 url, ...]（至少一路）
        """
        probe = probe or (
            lambda url: probe_stream(
                url,
                accept_403=False,
                user_agent=STREAM_PROBE_UA_LOOSE,
                timeout=STREAM_LINE_PROBE_TIMEOUT,
            )
        )
        curated_urls = {item["url"] for item in BUILTIN_CHANNELS}
        # 每台首路=选中地址（已由 choose_reachable 探测通过），只探测其余备选
        flat = [
            (key, url)
            for key, urls in line_candidates.items()
            for url in urls[1:]
        ]
        if not flat:
            return {key: urls[:1] for key, urls in line_candidates.items()}
        # 内置可信候选优先探测
        flat.sort(key=lambda item: 0 if item[1] in curated_urls else 1)

        def _run(items):
            with ThreadPoolExecutor(max_workers=STREAM_CHECK_CONCURRENCY) as ex:
                oks = list(ex.map(lambda item: probe(item[1]), items))
            return {item: bool(ok) for item, ok in zip(items, oks)}

        res_map = _run(flat)
        # 内置候选第一次失败：再给一次机会（并发抖动/瞬时超时）
        retry = [
            item for item in flat if item[1] in curated_urls and not res_map.get(item)
        ]
        if retry:
            res_map.update(_run(retry))

        lines = {}
        for key, urls in line_candidates.items():
            reachable = [urls[0]]
            for url in urls[1:]:
                if res_map.get((key, url)):
                    reachable.append(url)
            lines[key] = reachable[:STREAM_LINE_MAX]
        return lines

    @staticmethod
    def _get_custom_channels():
        """
        自定义流频道（sources 表 type=custom，启用且 url 非空）：
        外部工具转流后的稳定地址（如抖音经 streamlink/ffmpeg 转出的本地 HLS），
        由管理员添加，不做可达性探测；按名去重补充进聚合
        :return: 频道 dict 列表（name/url/group_title=tvg_name）
        """
        try:
            from admin import db

            if db.db_ready():
                return [
                    {
                        "name": r["name"],
                        "url": r["url"],
                        "group_title": CUSTOM_GROUP_NAME,
                        "tvg_name": r["name"],
                    }
                    for r in db.get_sources("custom")
                    if r["enabled"] and r["url"]
                ]
        except Exception:
            pass
        return []

    @staticmethod
    def aggregate_m3u(
        hntv_channels, public_channels, bilibili_channels=None, custom_channels=None
    ):
        """
        合并 hntv 官方频道、公开源频道、自定义流频道与 B 站直播频道：
        - 按频道名去重，hntv 官方源优先（同名保留官方地址）
        - 公开源只补充 hntv 没有的频道
        - 公开源内同台多个分辨率时，保留清晰度最高的一个
        - 自定义流（外部转流，如抖音）独立分组「自定义」，按名去重补充
        - B 站直播频道独立分组，不参与同台去重（频道名不冲突）
        注：可达性探测过滤已在 prepare_public_channels 阶段完成（官方源/自定义流不探测）
        :param hntv_channels: hntv 官方频道列表（优先级最高）
        :param public_channels: 公开源频道列表（已过滤+中文化+探测过滤）
        :param bilibili_channels: B 站直播频道列表（已判定开播，可选）
        :param custom_channels: 自定义流频道列表（可选）
        :return: 合并后的 m3u 文本
        """
        bilibili_channels = bilibili_channels or []
        custom_channels = custom_channels or []
        merged = {}
        order = []  # 保持频道出现顺序，便于结果可读

        # hntv 官方源先入（优先级最高，同名时官方地址始终保留）
        for ch in hntv_channels:
            key = SourceUtils.normalize_name(ch["name"])
            if key not in merged:
                merged[key] = ch
                order.append(key)

        # 公开源补充 hntv 没有的频道（同台按地址质量/分辨率择优）
        public_best = AggregatorUtils.pick_best_public(public_channels)
        for key, (ch, _score, _res) in public_best.items():
            if key not in merged:
                merged[key] = ch
                order.append(key)

        # 自定义流频道（外部转流，不探测；按名去重补充）
        for ch in custom_channels:
            key = SourceUtils.normalize_name(ch["name"])
            if key not in merged:
                merged[key] = ch
                order.append(key)

        # B 站直播频道（独立分组，直接追加；不参与去重）
        for ch in bilibili_channels:
            key = SourceUtils.normalize_name(ch["name"])
            if key not in merged:
                merged[key] = ch
                order.append(key)

        # 频道覆盖（管理后台：禁用/改分组/改名）：只在输出前应用，不改动择优/去重逻辑
        overrides = _get_channel_overrides()
        for key in list(order):
            ov = overrides.get(key)
            if not ov:
                continue
            if ov.get("enabled") == 0:
                merged.pop(key, None)
                order.remove(key)
                continue
            if ov.get("display_name"):
                merged[key] = dict(merged[key], name=ov["display_name"])
            if ov.get("group_title"):
                merged[key] = dict(merged[key], group_title=ov["group_title"])

        # 分组顺序：河南卫视（hntv官方）-> 央视 -> 卫视 -> 自定义 -> B站直播，其余兜底；
        # 组内顺序是强制固定规则（见 channel_sort_rank）：任何来源、任何轮次输出一致
        order.sort(
            key=lambda k: (
                GROUP_ORDER.get(merged[k]["group_title"], 10),
                AggregatorUtils.channel_sort_rank(
                    merged[k]["group_title"], merged[k]["name"]
                ),
            )
        )

        # 生成 m3u 文本：同一频道输出多行 #EXTINF（每路一行，名称/分组/属性完全一致），
        # 播放端 mytv-android 会把同名 #EXTINF 合并成多线路 urlList，失败自动换线；
        # 单线路频道（官方源/自定义流/B 站/仅一条候选）保持旧格式一行。
        m3u_content = "#EXTM3U\n\n"
        line_count = 0
        for key in order:
            ch = merged[key]
            # tvg-id/tvg-name 取值：hntv 官方频道用 cid（str 兜底 name），公开源频道用其 tvg_name
            if "cid" in ch:
                tvg_id = str(ch["cid"]) if ch["cid"] is not None else ch["name"]
            else:
                tvg_id = ch["tvg_name"]
            urls = ch.get("_lines") or [ch["url"]]
            seen = set()
            uniq_urls = []
            for url in urls:
                if url and url not in seen:
                    seen.add(url)
                    uniq_urls.append(url)
            if not uniq_urls:
                uniq_urls = [ch["url"]]
            for url in uniq_urls:
                m3u_content += (
                    f'#EXTINF:-1 tvg-id="{tvg_id}" tvg-name="{tvg_id}" '
                    f'group-title="{ch["group_title"]}",{ch["name"]}\n'
                    f"{url}\n\n"
                )
                line_count += 1

        _log(
            f"聚合完成：hntv {len(hntv_channels)} 个 + 公开补充 "
            f"{len(merged) - len(hntv_channels) - len(bilibili_channels) - len(custom_channels)} 个 + "
            f"自定义 {len(custom_channels)} 个 + B站直播 {len(bilibili_channels)} 个 = "
            f"共 {len(merged)} 个频道（多线路合计 {line_count} 路）"
        )
        return m3u_content

    # ------------------------------------------------------------ 探测过滤

    @staticmethod
    def _load_failures():
        """读取跨轮失败记录 {url: 连续失败次数}；文件不存在或损坏返回空 dict"""
        try:
            if os.path.exists(STREAM_FAILURES_PATH):
                with open(STREAM_FAILURES_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return data if isinstance(data, dict) else {}
        except Exception as e:
            _log(f"读取失败记录出错: {str(e)}")
        return {}

    @staticmethod
    def _save_failures(failures):
        """保存失败记录（原子写入）"""
        try:
            atomic_write_text(
                STREAM_FAILURES_PATH, json.dumps(failures, ensure_ascii=False, indent=2)
            )
        except Exception as e:
            _log(f"保存失败记录出错: {str(e)}")

    @staticmethod
    def filter_unreachable(channels):
        """
        对公开源频道列表做可达性探测过滤（仅在 prepare_public_channels 阶段调用）：
        - 严格判定探测（仅 200/206 可达，与择优 choose_reachable / 监控同口径）；
          本轮不可达计数+1，连续 STREAM_FAIL_LIMIT 轮失败才丢弃，本轮可达清空计数
        - 官方频道不经过本方法（永不因探测被过滤）
        口径统一的原因：宽松口径（403 算可达）会让「择优全不可达回退的 403 型
        地址」永远通过过滤、永远留在列表里，而监控的严格口径每 30 分钟都判它
        FAIL——形成「列表里有、监控永远红」的永久错位；统一严格后，这类地址
        走两轮淘汰真正退出列表，三方（择优/过滤/监控）判定一致。
        :param channels: 已择优的公开频道 dict 列表
        :return: 过滤后的频道列表（连续两轮失败者被剔除，第一轮失败保留）
        """
        if not FILTER_UNREACHABLE:
            return channels

        urls = [ch["url"] for ch in channels]
        failures = AggregatorUtils._load_failures()
        probed_urls = set(urls)

        # 并发探测（严格判定：与择优/监控同口径；聚合专用 UA 保持源端视角区分）
        results = {}
        with ThreadPoolExecutor(max_workers=STREAM_CHECK_CONCURRENCY) as executor:
            for url, ok in zip(
                urls,
                executor.map(
                    lambda u: probe_stream(
                        u, accept_403=False, user_agent=STREAM_PROBE_UA_LOOSE
                    ),
                    urls,
                ),
            ):
                results[url] = ok

        kept = []
        dropped = []
        fail_limit = AggregatorUtils._stream_fail_limit()
        for ch in channels:
            url = ch["url"]
            if results[url]:
                failures.pop(url, None)
                kept.append(ch)
            else:
                failures[url] = failures.get(url, 0) + 1
                if failures[url] >= fail_limit:
                    dropped.append(ch)
                else:
                    kept.append(ch)  # 首轮失败保留，给第二次机会

        if dropped:
            _log(f"探测过滤：丢弃 {len(dropped)} 个连续 {fail_limit} 轮不可达的频道")
            for ch in dropped:
                _log(f"  丢弃: {ch['name']}")

        # 保存失败记录（只保留本轮探测过的 URL，自动裁剪过期项）
        failures = {u: c for u, c in failures.items() if u in probed_urls}
        AggregatorUtils._save_failures(failures)
        return kept

    # ------------------------------------------------------------ 缓存落盘

    @staticmethod
    def _builtin_channels():
        """
        内置兜底 + 首选链路（config.BUILTIN_CHANNELS）：CCTV 开路频道的可信候选池。
        带 _curated 标记（多线路输出只取内置候选，不混入公开源旧域名），
        带 _priority（排名压过公开源候选，避免死链/抖动中转被选中）；
        仍与公开源同池参与探测择优/两轮淘汰，死链会被自然剔除。
        :return: 频道 dict 列表（与公开源频道同构）
        """
        return [
            {
                "name": item["name"],
                "tvg_name": item["name"],
                "group_title": "央视",
                "url": item["url"],
                "_resolution": 0,
                "_priority": item.get("priority", 0),
                "_curated": True,
            }
            for item in BUILTIN_CHANNELS
        ]

    @staticmethod
    def prepare_public_channels():
        """
        准备公开源频道：拉源 -> 过滤中文化 -> 并入内置兜底 -> 同台排序 -> 探测择优
        -> 多线路候选探测 -> 探测过滤
        :return: 过滤后的公开频道 dict 列表
        """
        public_channels = SourceUtils.fetch_all_public_channels()
        public_channels = SourceUtils.filter_and_translate(public_channels)
        # 内置兜底频道并入候选池：与公开源同规则择优（探测、同URL去重、两轮淘汰）
        public_channels = public_channels + AggregatorUtils._builtin_channels()
        # 同台多路候选按质量排序，再逐路探测选出「真的能播」的那一条
        ranked = AggregatorUtils.rank_public(public_channels)
        best = AggregatorUtils.choose_reachable(ranked)
        # 多线路：为每台挑出本轮可达的备选线路（客户端按同名合并、失败自动换线）
        line_candidates = AggregatorUtils._build_line_candidates(ranked, best)
        lines_map = AggregatorUtils._probe_line_candidates(line_candidates)
        best_list = []
        for key, (ch, _score, _res) in best.items():
            urls = lines_map.get(key) or [ch["url"]]
            if urls[0] != ch["url"]:
                # 选中地址本轮探测失败、备选里存在可达线路：以首条可达线路为准，
                # 让 filter_unreachable / 监控与客户端实际首播线路保持一致
                ch = dict(ch, url=urls[0])
            best_list.append(dict(ch, _lines=urls))
        return AggregatorUtils.filter_unreachable(best_list)

    @staticmethod
    def _save_public_channels(channels):
        """保存公开源频道缓存（官方源高频刷新时复用，原子写入）"""
        try:
            atomic_write_text(
                PUBLIC_CHANNELS_CACHE_PATH,
                json.dumps(channels, ensure_ascii=False, indent=2),
            )
        except Exception as e:
            _log(f"保存公开源缓存出错: {str(e)}")

    @staticmethod
    def _load_public_channels():
        """
        读取公开源频道缓存；文件不存在或损坏返回 None
        :return: 频道列表或 None
        """
        try:
            if os.path.exists(PUBLIC_CHANNELS_CACHE_PATH):
                with open(PUBLIC_CHANNELS_CACHE_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return data if isinstance(data, list) else None
        except Exception as e:
            _log(f"读取公开源缓存出错: {str(e)}")
        return None

    @staticmethod
    def get_aggregated_m3u():
        """
        完整聚合刷新（公开源低频，6h 一轮）：拉取所有源并合并，落盘缓存。
        互斥锁防重入：已有聚合在跑（如启动时后台首刷）时立即返回 None，
        由调用方决定降级，避免重复全量聚合
        :return: 聚合后的 m3u 文本；失败或被占用返回 None
        """
        if not AggregatorUtils._aggregate_lock.acquire(blocking=False):
            _log("聚合已在运行中，跳过本次聚合")
            return None
        try:
            return AggregatorUtils._get_aggregated_m3u_locked()
        except Exception as e:
            _log(f"生成聚合 m3u 出错: {str(e)}")
            return None
        finally:
            AggregatorUtils._aggregate_lock.release()

    @staticmethod
    def request_async_refresh():
        """
        请求异步聚合刷新（POST 添加/删除房间后调用）：
        - 合并多次请求：已有 worker 待跑时直接返回，不重复开线程
        - 与定时任务不并发：worker 阻塞获取 _aggregate_lock，定时聚合进行中则等其完成
        """
        global _refresh_pending
        with _refresh_flag_lock:
            if _refresh_pending:
                return
            _refresh_pending = True
        worker = threading.Thread(
            target=AggregatorUtils._async_refresh_worker,
            daemon=True,
            name="聚合-手动刷新",
        )
        worker.start()

    @staticmethod
    def _async_refresh_worker():
        """异步刷新 worker：循环消费 _refresh_pending 标志，直到无待刷请求"""
        global _refresh_pending
        while True:
            with _refresh_flag_lock:
                if not _refresh_pending:
                    return
                _refresh_pending = False
            try:
                # 阻塞获取聚合锁：与定时聚合/官方源刷新互斥，保证同一时刻只有一个写文件
                with AggregatorUtils._aggregate_lock:
                    AggregatorUtils._get_aggregated_m3u_locked()
            except Exception as e:
                _log(f"手动刷新出错: {str(e)}")

    @staticmethod
    def _get_aggregated_m3u_locked():
        """聚合内部实现（调用方必须已持有 _aggregate_lock）"""
        try:
            # B 站测试模式：跳过 hntv 官方源与公开源拉取，只收集 B 站直播频道
            # （频繁重启测试时避免拉公开源+探测 70 频道拖慢启动）
            if AggregatorUtils.is_bilibili_only_mode():
                _log(
                    "测试模式（bilibili_only_mode）：跳过 hntv/公开源，仅聚合 B 站直播"
                )
                hntv_channels = []
                public_channels = []
            else:
                # 1. 拉取 hntv 官方频道
                hntv_channels = AggregatorUtils.fetch_hntv_channels()

                # 2. 准备公开源频道（拉源+过滤+择优+探测过滤）并缓存
                public_channels = AggregatorUtils.prepare_public_channels()
                AggregatorUtils._save_public_channels(public_channels)

            # 3. 收集 B 站直播频道（开播判定）
            bilibili_channels = AggregatorUtils.fetch_bilibili_channels()

            # 4. 自定义流频道（外部转流，不探测；测试模式同样生效）
            custom_channels = AggregatorUtils._get_custom_channels()

            # 5. 合并生成 m3u 并落盘（原子写入）
            m3u_content = AggregatorUtils.aggregate_m3u(
                hntv_channels,
                public_channels,
                bilibili_channels,
                custom_channels=custom_channels,
            )
            atomic_write_text(AGGREGATED_M3U_PATH, m3u_content)
            _log(f"聚合结果已保存到 {AGGREGATED_M3U_PATH}")
            _fire_refresh_callbacks()
            # 关键事件入库（管理页日志可查）
            try:
                from admin import db

                db.record_event(
                    "INFO",
                    "aggregator",
                    f"聚合完成: 共 {SourceUtils.count_channels(m3u_content)} 个频道已保存",
                )
            except Exception:
                pass

            return m3u_content
        except Exception as e:
            _log(f"生成聚合 m3u 出错: {str(e)}")
            return None

    @staticmethod
    def refresh_official_only():
        """
        官方源高频刷新（3h 一轮）：只拉 hntv 官方频道，复用公开源缓存重新合并。
        官方接口签名有时效，需高频刷新保持新鲜；不拉公开源、不重复探测。
        公开源缓存未就绪时回退完整聚合。
        加锁：与公开源聚合/手动刷新互斥，杜绝并发写 aggregated.m3u
        :return: 聚合后的 m3u 文本；失败时返回 None
        """
        if not AggregatorUtils._aggregate_lock.acquire(blocking=False):
            _log("聚合已在运行中，跳过官方源刷新")
            return None
        try:
            return AggregatorUtils._refresh_official_only_locked()
        except Exception as e:
            _log(f"官方源刷新出错: {str(e)}")
            return None
        finally:
            AggregatorUtils._aggregate_lock.release()

    @staticmethod
    def _refresh_official_only_locked():
        """官方源刷新内部实现（调用方必须已持有 _aggregate_lock）"""
        try:
            # B 站测试模式：跳过 hntv 官方源与公开源，仅刷新 B 站直播频道
            if AggregatorUtils.is_bilibili_only_mode():
                _log("测试模式（bilibili_only_mode）：官方源刷新跳过 hntv/公开源")
                hntv_channels = []
                public_channels = []
            else:
                hntv_channels = AggregatorUtils.fetch_hntv_channels()

                public_channels = AggregatorUtils._load_public_channels()
                if public_channels is None:
                    _log("公开源缓存未就绪，回退完整聚合")
                    # 已持锁，直接调 locked 版避免重入
                    return AggregatorUtils._get_aggregated_m3u_locked()

            bilibili_channels = AggregatorUtils.fetch_bilibili_channels()
            custom_channels = AggregatorUtils._get_custom_channels()
            m3u_content = AggregatorUtils.aggregate_m3u(
                hntv_channels,
                public_channels,
                bilibili_channels,
                custom_channels=custom_channels,
            )
            atomic_write_text(AGGREGATED_M3U_PATH, m3u_content)
            _log(
                f"官方源刷新完成，已更新 {AGGREGATED_M3U_PATH}"
                f"（hntv {len(hntv_channels)} 个 + 公开 {len(public_channels)} 个 + "
                f"自定义 {len(custom_channels)} 个 + B站直播 {len(bilibili_channels)} 个）"
            )
            _fire_refresh_callbacks()
            # 关键事件入库（管理页日志可查）
            try:
                from admin import db

                db.record_event(
                    "INFO",
                    "aggregator",
                    f"官方源刷新完成: 共 {SourceUtils.count_channels(m3u_content)} 个频道",
                )
            except Exception:
                pass
            return m3u_content
        except Exception as e:
            _log(f"官方源刷新出错: {str(e)}")
            return None

    @staticmethod
    def load_aggregated_m3u():
        """
        读取落盘的聚合结果；文件不存在则触发一次生成：
        - 无缓存且后台聚合正在进行（锁被占）→ 降级返回官方源列表（秒级响应），
          避免首请求在启动窗口期长时间阻塞
        - 无缓存且无聚合在跑 → 现场完整聚合
        :return: 聚合 m3u 文本
        """
        try:
            if os.path.exists(AGGREGATED_M3U_PATH):
                with open(AGGREGATED_M3U_PATH, "r", encoding="utf-8") as f:
                    return f.read()
            # 不存在则生成
            _log("聚合缓存文件不存在，触发首次生成")
            content = AggregatorUtils.get_aggregated_m3u()
            if content:
                return content
            # 聚合失败或被占用（后台聚合进行中）→ 降级保证有内容返回：
            # 测试模式返回 B 站列表（不碰 hntv/公开源），正式模式返回 hntv 官方源
            bili_only = AggregatorUtils.is_bilibili_only_mode()
            _log(
                "聚合不可用（生成失败或进行中），降级返回 "
                + ("B站直播" if bili_only else "hntv 官方源")
            )
            if bili_only:
                return AggregatorUtils.get_bilibili_only_m3u()
            return AggregatorUtils.get_hntv_only_m3u()
        except Exception as e:
            _log(f"读取聚合缓存出错: {str(e)}")
            return "#EXTM3U\n# 读取聚合缓存出错\n"

    # ------------------------------------------------------------ 降级路径

    @staticmethod
    def get_bilibili_only_m3u():
        """仅返回 B 站直播频道（测试模式的降级路径，不碰 hntv/公开源）"""
        m3u_content = "#EXTM3U\n\n"
        for ch in AggregatorUtils.fetch_bilibili_channels():
            m3u_content += (
                f'#EXTINF:-1 tvg-id="{ch["name"]}" tvg-name="{ch["name"]}" '
                f'group-title="{ch["group_title"]}",{ch["name"]}\n'
                f"{ch['url']}\n\n"
            )
        return m3u_content

    @staticmethod
    def get_hntv_only_m3u():
        """仅返回 hntv 官方频道（聚合失败时的降级路径，保证不比现状更差）"""
        response = ApiUtils.get_hntv_live_list()
        if response.status_code != 200:
            return "#EXTM3U\n# Error: Failed to fetch data"

        m3u_content = "#EXTM3U\n\n"
        data = response.json()
        if isinstance(data, list):
            for item in data:
                ch = AggregatorUtils._extract_hntv_item(item)
                if ch:
                    # tvg-id 直拼原始 cid（f-string 对 None 输出 "None" 字符串，
                    # 与旧版逐字节一致，tests/test_equivalence.py 已锁定）
                    m3u_content += (
                        f'#EXTINF:-1 tvg-id="{ch["cid"]}" tvg-name="{ch["name"]}" '
                        f'group-title="{HNTV_GROUP_NAME}",{ch["name"]}\n'
                        f"{ch['url']}\n\n"
                    )

        return m3u_content

    @staticmethod
    def trans_list_to_m3u():
        """
        直播列表接口主路径：优先返回多源聚合结果（hntv 官方 + 公开源央视/卫视），
        聚合为空/异常时降级为 hntv 官方源
        :return: m3u 文本
        """
        try:
            aggregated = AggregatorUtils.load_aggregated_m3u()
            if aggregated and "#EXTM3U" in aggregated:
                return aggregated
            _log("聚合结果为空，降级为 hntv 官方源")
        except Exception as e:
            _log(f"读取聚合结果失败，降级为 hntv 官方源: {str(e)}")

        return AggregatorUtils.get_hntv_only_m3u()
