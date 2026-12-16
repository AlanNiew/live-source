"""聚合测试：两轮淘汰语义、官方源跳过、403 口径统一（严格）、失败记录读写与裁剪"""

import json
import os
import tempfile
import unittest
from unittest import mock

from config import (
    BUILTIN_CHANNELS,
    PUBLIC_SELECT_PROBE_TRIES,
    STREAM_LINE_MAX,
    STREAM_LINE_PROBE_MAX,
    XML_DATA_DIR,
)
from core.aggregator import AggregatorUtils
from core.sources import SourceUtils


class AggregatorFilterTest(unittest.TestCase):
    """探测过滤逻辑测试（mock probe_stream 控制结果，失败记录用临时文件）"""

    def setUp(self):
        # 隔离失败记录文件
        self.tmp_dir = tempfile.mkdtemp()
        self.fail_path = os.path.join(self.tmp_dir, "failures.json")
        patcher_load = mock.patch.object(
            AggregatorUtils,
            "_load_failures",
            side_effect=lambda: json.load(open(self.fail_path, encoding="utf-8"))
            if os.path.exists(self.fail_path)
            else {},
        )
        patcher_save = mock.patch.object(
            AggregatorUtils,
            "_save_failures",
            side_effect=lambda f: json.dump(
                f, open(self.fail_path, "w", encoding="utf-8")
            ),
        )
        patcher_load.start()
        patcher_save.start()
        self.addCleanup(patcher_load.stop)
        self.addCleanup(patcher_save.stop)

        # 探测结果控制：url -> 可达
        self.results = {}

        def fake_probe(url, accept_403=False, user_agent=None):
            return self.results.get(url, True)

        patcher_probe = mock.patch(
            "core.aggregator.probe_stream", side_effect=fake_probe
        )
        self.probe_mock = patcher_probe.start()
        self.addCleanup(patcher_probe.stop)

    def _build(self):
        """公开频道列表（新签名：filter_unreachable 只接收公开频道）"""
        return [
            {
                "name": "CCTV-1 综合",
                "url": "http://good/cctv1.m3u8",
                "group_title": "央视",
            },
            {"name": "北京卫视", "url": "http://bad/bjws.m3u8", "group_title": "卫视"},
        ]

    def test_first_fail_kept(self):
        """第一轮失败：保留，失败计数=1"""
        channels = self._build()
        self.results = {"http://bad/bjws.m3u8": False}
        self.probe_mock.reset_mock()
        kept = AggregatorUtils.filter_unreachable(channels)
        self.assertEqual(len(kept), 2, "第一轮失败应保留")
        rec = json.load(open(self.fail_path, encoding="utf-8"))
        self.assertEqual(rec.get("http://bad/bjws.m3u8"), 1)
        probed_urls = [c.args[0] for c in self.probe_mock.call_args_list]
        self.assertIn("http://bad/bjws.m3u8", probed_urls)

    def test_second_fail_dropped(self):
        """连续两轮失败：丢弃（预置第一轮失败计数=1）"""
        json.dump(
            {"http://bad/bjws.m3u8": 1}, open(self.fail_path, "w", encoding="utf-8")
        )
        channels = self._build()
        self.results = {"http://bad/bjws.m3u8": False}
        kept = AggregatorUtils.filter_unreachable(channels)
        self.assertEqual([c["name"] for c in kept], ["CCTV-1 综合"])
        rec = json.load(open(self.fail_path, encoding="utf-8"))
        self.assertEqual(rec.get("http://bad/bjws.m3u8"), 2)

    def test_recover_clears_count(self):
        """恢复可达：保留并清空计数"""
        json.dump(
            {"http://bad/bjws.m3u8": 1}, open(self.fail_path, "w", encoding="utf-8")
        )
        channels = self._build()
        self.results = {"http://bad/bjws.m3u8": True}
        kept = AggregatorUtils.filter_unreachable(channels)
        self.assertEqual(len(kept), 2)
        rec = json.load(open(self.fail_path, encoding="utf-8"))
        self.assertNotIn("http://bad/bjws.m3u8", rec)

    def test_stale_record_pruned(self):
        """源里不再出现的 URL 失败记录被裁剪"""
        json.dump(
            {"http://old/gone.m3u8": 2}, open(self.fail_path, "w", encoding="utf-8")
        )
        channels = self._build()
        self.results = {"http://bad/bjws.m3u8": True}
        AggregatorUtils.filter_unreachable(channels)
        rec = json.load(open(self.fail_path, encoding="utf-8"))
        self.assertNotIn("http://old/gone.m3u8", rec)

    def test_filter_probe_is_strict(self):
        """过滤探测必须走严格口径（与择优/监控一致）：403 计入失败、走向淘汰，
        消除「择优回退的 403 地址永远留在列表、监控却每轮判红」的错位"""
        channels = self._build()
        self.results = {
            "http://good/cctv1.m3u8": True,
            "http://bad/bjws.m3u8": False,
        }
        self.probe_mock.reset_mock()
        AggregatorUtils.filter_unreachable(channels)
        self.assertTrue(self.probe_mock.call_args_list)
        for call in self.probe_mock.call_args_list:
            self.assertFalse(
                call.kwargs.get("accept_403", False),
                "filter_unreachable 的探测必须 accept_403=False",
            )

    def test_db_stream_fail_limit_override(self):
        """stream_fail_limit 动态读取：DB=1 时第一轮失败即丢弃"""
        with mock.patch(
            "admin.db.ADMIN_DB_PATH", os.path.join(tempfile.mkdtemp(), "t.db")
        ) as _:
            from admin import db as admin_db

            admin_db.init_db()
            admin_db.set_setting("stream_fail_limit", "1")
            channels = self._build()
            self.results = {"http://bad/bjws.m3u8": False}
            kept = AggregatorUtils.filter_unreachable(channels)
        self.assertEqual([c["name"] for c in kept], ["CCTV-1 综合"])


class AggregateLockTest(unittest.TestCase):
    """聚合互斥锁与首请求降级测试"""

    def tearDown(self):
        # 确保锁不残留，避免影响其他测试
        try:
            AggregatorUtils._aggregate_lock.release()
        except RuntimeError:
            pass

    def test_get_aggregated_locked_returns_none(self):
        """锁被占用时 get_aggregated_m3u 立即返回 None，不重复执行"""
        AggregatorUtils._aggregate_lock.acquire()
        try:
            with mock.patch.object(AggregatorUtils, "_get_aggregated_m3u_locked") as m:
                self.assertIsNone(AggregatorUtils.get_aggregated_m3u())
                m.assert_not_called()
        finally:
            AggregatorUtils._aggregate_lock.release()

    def test_get_aggregated_releases_lock_on_exception(self):
        """内部实现抛异常时锁必须释放，且返回 None"""
        with mock.patch.object(
            AggregatorUtils,
            "_get_aggregated_m3u_locked",
            side_effect=RuntimeError("boom"),
        ):
            self.assertIsNone(AggregatorUtils.get_aggregated_m3u())
        # 锁应已释放，可再次获取
        self.assertTrue(AggregatorUtils._aggregate_lock.acquire(blocking=False))
        AggregatorUtils._aggregate_lock.release()

    def test_load_degrades_when_aggregating(self):
        """无缓存且后台聚合进行中（锁被占）：load 降级返回官方源列表，不阻塞（正式模式）"""
        AggregatorUtils._aggregate_lock.acquire()
        try:
            with (
                mock.patch("core.aggregator.BILIBILI_ONLY_MODE", False),
                mock.patch("core.aggregator.os.path.exists", return_value=False),
                mock.patch.object(
                    AggregatorUtils,
                    "get_hntv_only_m3u",
                    return_value="#EXTM3U\n# 降级测试\n",
                ),
            ):
                content = AggregatorUtils.load_aggregated_m3u()
            self.assertEqual(content, "#EXTM3U\n# 降级测试\n")
        finally:
            AggregatorUtils._aggregate_lock.release()

    def test_load_full_aggregate_when_idle(self):
        """无缓存且无聚合在跑：现场完整聚合"""
        with (
            mock.patch("core.aggregator.os.path.exists", return_value=False),
            mock.patch.object(
                AggregatorUtils,
                "get_aggregated_m3u",
                return_value="#EXTM3U\n# 完整聚合\n",
            ),
        ):
            content = AggregatorUtils.load_aggregated_m3u()
        self.assertEqual(content, "#EXTM3U\n# 完整聚合\n")


class RefreshCallbackTest(unittest.TestCase):
    """聚合落盘后触发刷新回调（app 层据此清播放列表缓存）"""

    def setUp(self):
        # 隔离管理库（未初始化路径 → 关键事件落库静默失败），避免污染真实 admin.db
        self.db_patcher = mock.patch(
            "admin.db.ADMIN_DB_PATH", os.path.join(tempfile.mkdtemp(), "uninit.db")
        )
        self.db_patcher.start()
        self.addCleanup(self.db_patcher.stop)

    def tearDown(self):
        import core.aggregator as agg

        agg._refresh_callbacks.clear()

    def test_callback_fired_after_full_aggregation(self):
        """_get_aggregated_m3u_locked 成功落盘后回调触发一次"""
        import core.aggregator as agg

        calls = []
        agg.register_refresh_callback(lambda: calls.append(1))
        with (
            mock.patch("core.aggregator.BILIBILI_ONLY_MODE", False),
            mock.patch.object(AggregatorUtils, "fetch_hntv_channels", return_value=[]),
            mock.patch.object(
                AggregatorUtils, "prepare_public_channels", return_value=[]
            ),
            mock.patch.object(AggregatorUtils, "_save_public_channels"),
            mock.patch.object(
                AggregatorUtils, "fetch_bilibili_channels", return_value=[]
            ),
            mock.patch("core.aggregator.atomic_write_text"),
        ):
            AggregatorUtils._get_aggregated_m3u_locked()
        self.assertEqual(calls, [1])

    def test_callback_exception_does_not_break_aggregation(self):
        """回调抛异常：吞掉，不影响聚合返回"""
        import core.aggregator as agg

        agg.register_refresh_callback(
            lambda: (_ for _ in ()).throw(RuntimeError("boom"))
        )
        with (
            mock.patch("core.aggregator.BILIBILI_ONLY_MODE", False),
            mock.patch.object(AggregatorUtils, "fetch_hntv_channels", return_value=[]),
            mock.patch.object(
                AggregatorUtils, "prepare_public_channels", return_value=[]
            ),
            mock.patch.object(AggregatorUtils, "_save_public_channels"),
            mock.patch.object(
                AggregatorUtils, "fetch_bilibili_channels", return_value=[]
            ),
            mock.patch("core.aggregator.atomic_write_text"),
        ):
            content = AggregatorUtils._get_aggregated_m3u_locked()
        self.assertIn("#EXTM3U", content)


class SourceUtilsTest(unittest.TestCase):
    """公开源解析/评分/过滤逻辑测试"""

    def test_parse_m3u_with_line_suffix(self):
        """多线路后缀（$ 线路标记 / ; 备选地址）清洗"""
        m3u = (
            "#EXTM3U\n"
            '#EXTINF:-1 tvg-name="北京卫视" group-title="卫视",北京卫视\n'
            "http://a.com/1.m3u8$LR•IPV4『线路1』\n"
            '#EXTINF:-1 tvg-name="CCTV-1" group-title="央视",CCTV-1综合\n'
            "http://b.com/2.m3u8;http://c.com/backup.m3u8\n"
        )
        channels = SourceUtils.parse_m3u_channels(m3u)
        self.assertEqual(channels[0]["url"], "http://a.com/1.m3u8")
        self.assertEqual(channels[1]["url"], "http://b.com/2.m3u8")

    def test_score_url_signed_domain_penalty(self):
        """带时效签名的域名源降 1 分"""
        self.assertEqual(SourceUtils.score_url("http://ali-m-l.cztv.com/1.m3u8"), 3)
        self.assertEqual(
            SourceUtils.score_url("http://zwebl02.cztv.com/1.m3u8?auth_key=abc"), 2
        )
        self.assertEqual(SourceUtils.score_url("http://8.138.7.223/tv/hxws.m3u8"), 2)
        self.assertEqual(
            SourceUtils.score_url("http://39.134.115.163:8080/PLTV/1.m3u8"), 1
        )

    def test_filter_and_translate(self):
        """只保留央视开路 + 卫视，并中文化"""
        channels = [
            {
                "name": "CCTV-1 (1080p)",
                "tvg_name": "CCTV1",
                "group_title": "央视",
                "url": "u1",
            },
            {
                "name": "BRTV 北京卫视",
                "tvg_name": "BRTV",
                "group_title": "卫视",
                "url": "u2",
            },
            {"name": "CNBC", "tvg_name": "CNBC", "group_title": "财经", "url": "u3"},
        ]
        result = SourceUtils.filter_and_translate(channels)
        self.assertEqual([c["name"] for c in result], ["CCTV-1 综合", "北京卫视"])
        self.assertEqual(result[1]["group_title"], "卫视")

    def test_cctv_name_variants_normalized(self):
        """各公开源的 CCTV 变体写法（无横杠/加号/4K/中文）都要能认出来"""
        self.assertEqual(SourceUtils.cctv_std_name("CCTV3"), "CCTV-3")
        self.assertEqual(SourceUtils.cctv_std_name("CCTV5+"), "CCTV-5+")
        self.assertEqual(SourceUtils.cctv_std_name("CCTV-5+ 体育赛事"), "CCTV-5+")
        self.assertEqual(SourceUtils.cctv_std_name("CCTV4K"), "CCTV-4K")
        self.assertEqual(SourceUtils.cctv_std_name("CCTV4K 超高清"), "CCTV-4K")
        self.assertEqual(SourceUtils.cctv_std_name("cctv1综合HD"), "CCTV-1")
        self.assertEqual(SourceUtils.cctv_std_name("中央电视台13套"), "CCTV-13")
        # 未收录频道/非央视台
        self.assertIsNone(SourceUtils.cctv_std_name("CCTV-8K"))
        self.assertIsNone(SourceUtils.cctv_std_name("BRTV 北京卫视"))

        channels = [
            {"name": "CCTV3", "tvg_name": "CCTV3", "group_title": "央视", "url": "u1"},
            {
                "name": "CCTV13 新闻",
                "tvg_name": "CCTV13",
                "group_title": "央视",
                "url": "u2",
            },
        ]
        result = SourceUtils.filter_and_translate(channels)
        self.assertEqual([c["name"] for c in result], ["CCTV-3 综艺", "CCTV-13 新闻"])
        self.assertEqual([c["group_title"] for c in result], ["央视", "央视"])


class AggregatorSelectReachableTest(unittest.TestCase):
    """同台多来源探测择优：首选挂了要换备选，全挂回退静态最优"""

    @staticmethod
    def _ranked(urls):
        """构造 rank_public 形态的候选列表（分数递减，模拟静态排序）"""
        return {
            "CCTV-5 体育": [
                ({"name": "CCTV-5 体育", "url": u}, 3 - i, 1080)
                for i, u in enumerate(urls)
            ]
        }

    def test_pick_backup_when_primary_dead(self):
        ranked = self._ranked(["http://a/1.m3u8", "http://b/2.m3u8"])
        probed = []

        def probe(url):
            probed.append(url)
            return url == "http://b/2.m3u8"

        chosen = AggregatorUtils.choose_reachable(ranked, probe=probe)
        self.assertEqual(chosen["CCTV-5 体育"][0]["url"], "http://b/2.m3u8")
        self.assertEqual(probed, ["http://a/1.m3u8", "http://b/2.m3u8"])

    def test_fallback_to_static_best_when_all_dead(self):
        ranked = self._ranked(["http://a/1.m3u8", "http://b/2.m3u8"])
        chosen = AggregatorUtils.choose_reachable(ranked, probe=lambda url: False)
        self.assertEqual(chosen["CCTV-5 体育"][0]["url"], "http://a/1.m3u8")

    def test_probe_tries_limited(self):
        """最多试 PUBLIC_SELECT_PROBE_TRIES 路，不能把候选全探一遍"""
        urls = [f"http://h{i}/x.m3u8" for i in range(PUBLIC_SELECT_PROBE_TRIES + 3)]
        ranked = self._ranked(urls)
        probed = []
        AggregatorUtils.choose_reachable(
            ranked, probe=lambda u: probed.append(u) or False
        )
        self.assertEqual(len(probed), PUBLIC_SELECT_PROBE_TRIES)

    def test_rank_public_orders_by_score_then_resolution(self):
        ranked = AggregatorUtils.rank_public(
            [
                {
                    "name": "CCTV-5 体育",
                    "url": "http://39.134.1.1/a.m3u8",
                    "_resolution": 2160,
                },  # 内网 IP
                {
                    "name": "CCTV-5 体育",
                    "url": "http://cdn.a.com/b.m3u8",
                    "_resolution": 720,
                },  # 域名
                {
                    "name": "CCTV-5 体育",
                    "url": "http://39.134.1.1/c.m3u8",
                    "_resolution": 1080,
                },
            ]
        )
        urls = [c[0]["url"] for c in ranked["CCTV-5 体育"]]
        self.assertEqual(
            urls,
            [
                "http://cdn.a.com/b.m3u8",
                "http://39.134.1.1/a.m3u8",
                "http://39.134.1.1/c.m3u8",
            ],
        )

    def test_rank_public_dedups_same_url(self):
        """多源同一地址（镜像/重复行）只保留一份，不浪费探测次数"""
        ranked = AggregatorUtils.rank_public(
            [
                {"name": "浙江卫视", "url": "http://a.cztv.com/1.m3u8"},
                {"name": "浙江卫视", "url": "http://a.cztv.com/1.m3u8"},
                {"name": "浙江卫视", "url": "http://b.cztv.com/2.m3u8"},
            ]
        )
        self.assertEqual(
            [c[0]["url"] for c in ranked["浙江卫视"]],
            ["http://a.cztv.com/1.m3u8", "http://b.cztv.com/2.m3u8"],
        )


class AggregateOrderTest(unittest.TestCase):
    """聚合输出强制固定排序：分组顺序 + 组内顺序（任何来源、任何轮次一致）"""

    @staticmethod
    def _ch(name, group, url="http://x/1.m3u8"):
        return {"name": name, "url": url, "group_title": group, "tvg_name": name}

    @staticmethod
    def _names(m3u):
        out = []
        for line in m3u.splitlines():
            if line.startswith("#EXTINF"):
                out.append(line.split(",", 1)[1].strip())
        return out

    def test_cctv_sorted_by_channel_number(self):
        """央视组内按频道号升序（5+ 紧随 5，4K 殿后），不受来源顺序影响"""
        chans = [
            self._ch(n, "央视")
            for n in [
                "CCTV-13 新闻",
                "CCTV-1 综合",
                "CCTV-5+ 体育赛事",
                "CCTV-5 体育",
                "CCTV-17 农业农村",
                "CCTV-4K 超高清",
                "CCTV-2 财经",
            ]
        ]
        names = self._names(AggregatorUtils.aggregate_m3u([], chans))
        self.assertEqual(
            names,
            [
                "CCTV-1 综合",
                "CCTV-2 财经",
                "CCTV-5 体育",
                "CCTV-5+ 体育赛事",
                "CCTV-13 新闻",
                "CCTV-17 农业农村",
                "CCTV-4K 超高清",
            ],
        )

    def test_satellite_curated_order_then_fallback_by_name(self):
        """卫视组内按 SATELLITE_ORDER 名录排，名录外的按名称码点殿后"""
        chans = [
            self._ch("浙江卫视", "卫视"),
            self._ch("湖南卫视", "卫视"),
            self._ch("旅游卫视", "卫视"),  # 名录外
            self._ch("东方卫视", "卫视"),
        ]
        names = self._names(AggregatorUtils.aggregate_m3u([], chans))
        self.assertEqual(names, ["湖南卫视", "浙江卫视", "东方卫视", "旅游卫视"])

    def test_hntv_group_keeps_official_order(self):
        """河南卫视组保持官方接口传入顺序（稳定，不重排）"""
        hntv = [
            self._ch("民生频道", "河南卫视"),
            self._ch("河南卫视", "河南卫视"),
            self._ch("都市频道", "河南卫视"),
        ]
        names = self._names(AggregatorUtils.aggregate_m3u(hntv, []))
        self.assertEqual(names, ["民生频道", "河南卫视", "都市频道"])

    def test_group_order_always_hntv_cctv_sat_custom_bili(self):
        """跨分组顺序恒定：河南卫视 -> 央视 -> 卫视 -> 自定义 -> B站直播"""
        chans = [
            self._ch("某B站频道", "B站直播"),
            self._ch("CCTV-1 综合", "央视"),
            self._ch("某自定义流", "自定义"),
            self._ch("湖南卫视", "卫视"),
            self._ch("河南卫视", "河南卫视"),
        ]
        names = self._names(AggregatorUtils.aggregate_m3u([chans[4]], chans[:4]))
        self.assertEqual(
            names, ["河南卫视", "CCTV-1 综合", "湖南卫视", "某自定义流", "某B站频道"]
        )


class BuiltinChannelsTest(unittest.TestCase):
    """内置兜底频道：并入候选池同规则择优、覆盖 CCTV-1..17、择优走严格口径"""

    def test_builtin_covers_all_cctv(self):
        """CCTV-1..17 每个频道至少一条兜底地址（4K 除外，暂无可靠源）"""
        names = {c["name"] for c in BUILTIN_CHANNELS}
        for n in range(1, 18):
            self.assertTrue(
                any(name.startswith(f"CCTV-{n}") for name in names),
                f"BUILTIN_CHANNELS 缺 CCTV-{n}",
            )

    def test_builtin_merged_as_same_pool_candidates(self):
        """内置频道与公开源同台候选合并：不覆盖公开源、保留多路备选；
        内置可信链路带 _priority，排在公开源旧候选之前"""
        public = [
            {
                "name": "CCTV-1 综合",
                "url": "http://pub/cctv1.m3u8",
                "tvg_name": "CCTV-1 综合",
                "group_title": "央视",
                "_resolution": 720,
            }
        ]
        chans = public + AggregatorUtils._builtin_channels()
        ranked = AggregatorUtils.rank_public(chans)
        urls = [c[0]["url"] for c in ranked["CCTV-1 综合"]]
        self.assertIn("http://pub/cctv1.m3u8", urls, "公开源候选不得被内置覆盖")
        self.assertIn(
            "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-1-HQ/G_CCTV-1-HQ.m3u8",
            urls,
            "内置首选链路应并入候选",
        )
        self.assertGreaterEqual(len(ranked["CCTV-1 综合"]), 3)
        self.assertLess(
            urls.index(
                "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-1-HQ/G_CCTV-1-HQ.m3u8"
            ),
            urls.index("http://pub/cctv1.m3u8"),
            "内置可信链路（_priority>0）应排在公开源候选之前",
        )

    def test_builtin_has_no_flaky_relays(self):
        """2026-12-16：抖动/慢中转已移出央视候选，防止客户端可播域名记忆继续选中"""
        urls = [c["url"] for c in BUILTIN_CHANNELS]
        for bad in ("107.150.", "63.141.", "74.91.", "124.165.", "222.169.", "223.78."):
            self.assertFalse(any(bad in u for u in urls), f"BUILTIN 不应再含 {bad}")

    def test_cctv1_curated_sources_are_verified(self):
        """CCTV-1 首选链路为抓帧核实的 cmsrict/221.7/112.27 等；bfgd 489 不是 CCTV-1"""
        c1 = [c for c in BUILTIN_CHANNELS if c["name"] == "CCTV-1 综合"]
        urls = [c["url"] for c in c1]
        self.assertTrue(any("cmsrict.com/gitv_live/G_CCTV-1-HQ" in u for u in urls))
        self.assertTrue(
            any("221.7.175.154:8445/tsfile/live/1000_1.m3u8" in u for u in urls)
        )
        self.assertTrue(
            any("112.27.5.218:9901/tsfile/live/0001_1.m3u8" in u for u in urls)
        )
        self.assertFalse(
            any("bfgd" in u for u in urls),
            "公开 m3u 标注为 CCTV1 的 bfgd 489/484/488 实测是别的频道",
        )
        self.assertTrue(all(c.get("priority", 0) >= 2 for c in c1))

    def test_duplicate_url_between_public_and_builtin_keeps_builtin(self):
        """公开源与内置池同一 URL 时保留内置副本（丢 _priority/_curated 会漏线路）"""
        public = [
            {
                "name": "CCTV-14 少儿",
                "url": "https://event.pull.hebtv.com/jishi/cp2.m3u8",
                "tvg_name": "CCTV-14 少儿",
                "group_title": "央视",
            }
        ]
        chans = public + AggregatorUtils._builtin_channels()
        ranked = AggregatorUtils.rank_public(chans)
        entries = [
            c
            for c in ranked["CCTV-14 少儿"]
            if c[0]["url"] == "https://event.pull.hebtv.com/jishi/cp2.m3u8"
        ]
        self.assertEqual(len(entries), 1, "同一 URL 只保留一份")
        self.assertTrue(entries[0][0].get("_curated"))
        self.assertEqual(entries[0][0].get("_priority"), 3)
        best = AggregatorUtils.choose_reachable(ranked, probe=lambda u: True)
        lines = AggregatorUtils._build_line_candidates(ranked, best)["CCTV-14 少儿"]
        self.assertIn("https://event.pull.hebtv.com/jishi/cp2.m3u8", lines)

    def test_choose_reachable_default_probe_is_strict(self):
        """择优默认探测必须走严格口径（与监控一致），403 不再被选入列表"""
        ranked = {
            "A": [({"name": "A", "url": "http://403/a.m3u8", "_resolution": 0}, 3, 0)]
        }
        with mock.patch("core.aggregator.probe_stream", return_value=False) as probe_mock:
            AggregatorUtils.choose_reachable(ranked)
        self.assertEqual(probe_mock.call_args.kwargs.get("accept_403"), False)


class MultiLineTest(unittest.TestCase):
    """多线路输出：同频道多行 #EXTINF（客户端合并 urlList、失败自动换线）；
    线路候选只保留本轮可达地址，内置可信池优先且不混入公开源旧域名"""

    @staticmethod
    def _ch(name, group, url="http://x/1.m3u8", lines=None, **kw):
        ch = {"name": name, "url": url, "group_title": group, "tvg_name": name}
        if lines is not None:
            ch["_lines"] = lines
        ch.update(kw)
        return ch

    def test_aggregate_emits_multiple_lines_same_channel(self):
        ch = self._ch(
            "CCTV-1 综合",
            "央视",
            "http://a/1.m3u8",
            lines=["http://a/1.m3u8", "http://b/2.m3u8", "http://c/3.m3u8"],
        )
        m3u = AggregatorUtils.aggregate_m3u([], [ch])
        self.assertEqual(m3u.count("#EXTINF"), 3)
        self.assertEqual(m3u.count('tvg-id="CCTV-1 综合"'), 3)
        self.assertEqual(m3u.count('group-title="央视",CCTV-1 综合'), 3)
        # 三行同名 EXTINF 紧跟各自 URL，顺序与 _lines 一致（客户端按 name 合并为 urlList）
        blocks = [
            line
            for line in m3u.split("\n\n")
            if line.startswith("#EXTINF")
        ]
        self.assertEqual(
            [b.splitlines()[-1] for b in blocks],
            ["http://a/1.m3u8", "http://b/2.m3u8", "http://c/3.m3u8"],
        )

    def test_single_line_channel_keeps_single_block(self):
        m3u = AggregatorUtils.aggregate_m3u([], [self._ch("北京卫视", "卫视")])
        self.assertEqual(m3u.count("#EXTINF"), 1)

    def test_build_line_candidates_curated_only(self):
        """选中地址来自内置池时：只输出内置候选，公开源旧域名不混入"""
        ranked = AggregatorUtils.rank_public(
            [
                {
                    "name": "CCTV-1 综合",
                    "url": "http://pub/old.m3u8",
                    "tvg_name": "CCTV-1 综合",
                    "group_title": "央视",
                },
                {
                    "name": "CCTV-1 综合",
                    "url": "http://curated/a.m3u8",
                    "tvg_name": "CCTV-1 综合",
                    "group_title": "央视",
                    "_priority": 3,
                    "_curated": True,
                },
                {
                    "name": "CCTV-1 综合",
                    "url": "http://curated/b.m3u8",
                    "tvg_name": "CCTV-1 综合",
                    "group_title": "央视",
                    "_priority": 2,
                    "_curated": True,
                },
            ]
        )
        best = AggregatorUtils.choose_reachable(ranked, probe=lambda u: True)
        lines = AggregatorUtils._build_line_candidates(ranked, best)
        self.assertEqual(
            lines["CCTV-1 综合"], ["http://curated/a.m3u8", "http://curated/b.m3u8"]
        )

    def test_build_line_candidates_public_fallback_when_curated_dead(self):
        """内置候选本轮全不可达、选中公开源地址时：线路表才使用公开源候选"""
        ranked = AggregatorUtils.rank_public(
            [
                {
                    "name": "CCTV-1 综合",
                    "url": "http://pub/1.m3u8",
                    "tvg_name": "CCTV-1 综合",
                    "group_title": "央视",
                },
                {
                    "name": "CCTV-1 综合",
                    "url": "http://curated/a.m3u8",
                    "tvg_name": "CCTV-1 综合",
                    "group_title": "央视",
                    "_priority": 3,
                    "_curated": True,
                },
            ]
        )
        best = AggregatorUtils.choose_reachable(
            ranked, probe=lambda u: u == "http://pub/1.m3u8"
        )
        lines = AggregatorUtils._build_line_candidates(ranked, best)
        self.assertEqual(lines["CCTV-1 综合"][0], "http://pub/1.m3u8")
        self.assertIn("http://curated/a.m3u8", lines["CCTV-1 综合"])

    def test_probe_line_candidates_filters_unreachable(self):
        lines = AggregatorUtils._probe_line_candidates(
            {"A": ["http://a/1.m3u8", "http://dead/2.m3u8", "http://c/3.m3u8"]},
            probe=lambda u: "dead" not in u,
        )
        self.assertEqual(lines["A"], ["http://a/1.m3u8", "http://c/3.m3u8"])

    def test_probe_line_candidates_all_dead_keeps_first(self):
        lines = AggregatorUtils._probe_line_candidates(
            {"A": ["http://a/1.m3u8", "http://b/2.m3u8"]}, probe=lambda u: False
        )
        self.assertEqual(lines["A"], ["http://a/1.m3u8"])

    def test_probe_line_candidates_caps_lines(self):
        urls = [f"http://h{i}/{i}.m3u8" for i in range(STREAM_LINE_PROBE_MAX + 2)]
        lines = AggregatorUtils._probe_line_candidates(
            {"A": urls[:STREAM_LINE_PROBE_MAX]}, probe=lambda u: True
        )
        self.assertEqual(lines["A"], urls[:STREAM_LINE_MAX])

    def test_prepare_public_channels_attaches_reachable_lines(self):
        """集成：公开源旧链被排除，CCTV-1 线路表 = 本轮可达的内置候选，选中地址居首"""
        public = [
            {
                "name": "CCTV-1 综合",
                "tvg_name": "CCTV-1 综合",
                "group_title": "央视",
                "url": "http://pub/old.m3u8",
            }
        ]
        with (
            mock.patch.object(
                SourceUtils, "fetch_all_public_channels", return_value=public
            ),
            mock.patch(
                "core.aggregator.probe_stream",
                side_effect=lambda url, **kw: "old" not in url and "45.192" not in url,
            ),
            mock.patch.object(AggregatorUtils, "_load_failures", return_value={}),
            mock.patch.object(AggregatorUtils, "_save_failures"),
        ):
            chans = AggregatorUtils.prepare_public_channels()
        c1 = [c for c in chans if c["name"] == "CCTV-1 综合"][0]
        self.assertEqual(c1["_lines"][0], c1["url"])
        self.assertTrue(all("old" not in u for u in c1["_lines"]))
        self.assertFalse(any("45.192" in u for u in c1["_lines"]), "不可达候选不进线路表")
        self.assertTrue(
            any("cmsrict.com/gitv_live/G_CCTV-1-HQ" in u for u in c1["_lines"])
        )


if __name__ == "__main__":
    unittest.main()
