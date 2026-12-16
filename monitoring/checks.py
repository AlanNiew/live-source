"""健康检测项：服务存活/直播列表/EPG/流探测，含常规与流探测两套状态机"""
import datetime
import os
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

import requests
from config import (ALERT_GROUPS, DEFAULT_GROUP_NAME, DEFAULT_GROUP_RATIO,
                    EPG_STALE_HOURS, EPG_URL, GMT8, GZ_FILE_PATH,
                    GROUP_HEALTH_RATIOS, HEALTH_URL, M3U_URL,
                    MIN_CHANNEL_COUNT, STREAM_CHECK_CONCURRENCY)
from core.logger import get_logger
from core.probing import probe_stream
from core.sources import SourceUtils
from monitoring.alerts import AlertUtils


_logger = get_logger('checks')


class CheckUtils:
    """健康检测工具类"""

    # 记录上次检测结果，用于状态翻转判断（OK / FAIL）。模块级变量，
    # 单进程内有效（GUNICORN_WORKERS=1 保证线程唯一）
    _last_status = "OK"
    # 连续失败计数，仅用于日志，不影响发邮件逻辑
    _fail_count = 0
    # 流探测独立状态机（低频全量探测，30 分钟一轮）
    _stream_last_status = "OK"
    _stream_fail_count = 0

    # ------------------------------------------------------------ 检测项

    @staticmethod
    def _min_channel_count():
        """监控频道数阈值：DB 设置优先；未设置时沿用 config 自动联动（测试模式低阈值 1）"""
        from admin import db
        value = db.get_effective_int('min_channel_count', None)
        if value is not None:
            return value
        from core.aggregator import AggregatorUtils
        if AggregatorUtils.is_bilibili_only_mode():
            return 1
        return MIN_CHANNEL_COUNT

    @staticmethod
    def _group_health_ratios():
        """分组健康率阈值：DB 设置（JSON）优先，config 兜底"""
        from admin import db
        ratios = db.get_effective_json('group_health_ratios', None)
        if ratios:
            return ratios
        return GROUP_HEALTH_RATIOS

    @staticmethod
    def _stream_concurrency():
        """流探测并发数：settings 优先，config 兜底"""
        from admin import db
        return db.get_effective_int('stream_check_concurrency', STREAM_CHECK_CONCURRENCY)

    @staticmethod
    def check_health():
        """
        检测服务存活：/health 返回 200 且 status=healthy
        :return: True 健康 / False 异常
        """
        try:
            r = requests.get(HEALTH_URL, timeout=5)
            if r.status_code != 200:
                return False
            data = r.json()
            return data.get('status') == 'healthy'
        except Exception as e:
            _logger.warning(f"健康检测请求失败: {str(e)}")
            return False

    @staticmethod
    def check_m3u():
        """
        检测核心功能：/api/live.m3u8 返回 200 且频道数 ≥ 阈值（DB 设置优先，config 兜底）
        多线路输出时同一频道有多行 #EXTINF，按频道名去重计数（不能按行数算）
        :return: (正常bool, 频道数int)
        """
        try:
            r = requests.get(M3U_URL, timeout=10)
            if r.status_code != 200:
                return False, 0
            count = SourceUtils.count_channels(r.text)
            return count >= CheckUtils._min_channel_count(), count
        except Exception as e:
            _logger.warning(f"m3u 检测请求失败: {str(e)}")
            return False, 0

    @staticmethod
    def check_epg():
        """
        检测 EPG 节目单：/api/live.xml.gz 返回 200 且内容非空，
        且本地缓存未超过 EPG_STALE_HOURS 小时（每天 02:30 刷新，
        拉取失败时旧文件被保留，超龄说明连续一天以上没有成功刷新）
        :return: (正常bool, 大小KBint)
        """
        try:
            r = requests.get(EPG_URL, timeout=15)
            if r.status_code != 200:
                return False, 0
            size_kb = len(r.content) // 1024
            if size_kb <= 0:
                return False, 0
            # 新鲜度：陈旧的 EPG 对用户等于没有节目单，不能只查「非空」。
            # 只在本机缓存文件存在时校验（反代/远端部署本地无文件则跳过）
            try:
                age_h = (time.time() - os.path.getmtime(GZ_FILE_PATH)) / 3600
                if age_h > EPG_STALE_HOURS:
                    _logger.warning(
                        f"EPG 缓存已 {age_h:.0f} 小时未刷新"
                        f"（阈值 {EPG_STALE_HOURS}h），判定节目单异常"
                    )
                    return False, size_kb
            except OSError:
                pass
            return True, size_kb
        except Exception as e:
            _logger.warning(f"epg 检测请求失败: {str(e)}")
            return False, 0

    @staticmethod
    def fetch_m3u_groups():
        """
        拉取聚合 m3u 文本并解析出 (url, group, name) 列表
        只统计 http(s) 流：rtmp 等非 HTTP 协议 requests 无法探测，跳过不计入分母
        行级状态机语义（与旧版逐行等价）：EXTINF 行更新当前 group/name（缺 group-title
        则沿用上一组）；任何裸 http(s) 行都收集并归属当前 group/name
        多线路输出时同一频道会有多行（每路一行），这里按行返回全部线路，
        由 run_stream_check_once 按 (group, name) 合并：任一路可达即频道可达
        :return: (url, group, name) 列表；拉取失败返回空列表
        """
        try:
            r = requests.get(M3U_URL, timeout=10)
            if r.status_code != 200:
                return []
            items = []
            cur_group = DEFAULT_GROUP_NAME
            cur_name = "未知频道"
            for line in r.text.splitlines():
                line = line.strip()
                if line.startswith('#EXTINF'):
                    group = SourceUtils.extract_group_title(line)
                    if group is not None:
                        cur_group = group
                    # 频道名取 EXTINF 行末尾逗号后的部分
                    cur_name = line.split(',')[-1].strip() if ',' in line else "未知频道"
                elif line.startswith(('http://', 'https://')):
                    items.append((line, cur_group, cur_name))
            return items
        except Exception as e:
            _logger.warning(f"流地址解析请求失败: {str(e)}")
            return []

    # ------------------------------------------------------------ 常规状态机

    @staticmethod
    def run_check_once():
        """
        执行一次完整检测（health/m3u 列表/epg），按状态机决定是否发邮件：
        - OK → FAIL：发故障告警
        - FAIL → OK：发恢复通知
        - FAIL → FAIL / OK → OK：不发（避免轰炸）
        """
        health_ok = CheckUtils.check_health()
        m3u_ok, channel_count = CheckUtils.check_m3u()
        epg_ok, epg_size = CheckUtils.check_epg()
        min_count = CheckUtils._min_channel_count()
        current = "OK" if (health_ok and m3u_ok and epg_ok) else "FAIL"

        if current == "OK":
            CheckUtils._fail_count = 0
            _logger.info(f"健康检测正常（频道数 {channel_count}，节目单 {epg_size}KB）")
        else:
            CheckUtils._fail_count += 1
            reason = []
            if not health_ok:
                reason.append("/health 不可达")
            if not m3u_ok:
                reason.append(f"频道数 {channel_count} < {min_count}")
            if not epg_ok:
                reason.append("节目单不可用")
            _logger.info(f"健康检测异常（连续第 {CheckUtils._fail_count} 次）：{', '.join(reason)}")

        # 状态翻转时才发邮件
        if current == "FAIL" and CheckUtils._last_status == "OK":
            checks = [
                {
                    "name": "服务存活 (/health)",
                    "status": health_ok,
                    "detail": "响应正常" if health_ok else "不可达或状态异常",
                },
                {
                    "name": "直播源 (频道数)",
                    "status": m3u_ok,
                    "detail": f"{channel_count} 个频道" if m3u_ok
                              else f"{channel_count} 个，低于阈值 {min_count}",
                },
                {
                    "name": "节目单 (EPG)",
                    "status": epg_ok,
                    "detail": f"{epg_size} KB" if epg_ok else "不可用、为空或已过期",
                },
            ]
            AlertUtils.send_alert(
                subject="直播服务异常",
                checks=checks,
                level='error',
                extra_info={"连续失败次数": f"第 {CheckUtils._fail_count} 次"},
            )
        elif current == "OK" and CheckUtils._last_status == "FAIL":
            checks = [
                {"name": "服务存活 (/health)", "status": True, "detail": "响应正常"},
                {"name": "直播源 (频道数)", "status": True, "detail": f"{channel_count} 个频道"},
                {"name": "节目单 (EPG)", "status": True, "detail": f"{epg_size} KB"},
            ]
            AlertUtils.send_alert(
                subject="直播服务已恢复",
                checks=checks,
                level='info',
            )

        CheckUtils._last_status = current

        # 落库：常规健康检测历史（失败不影响检测）
        try:
            from admin import db
            db.save_monitor_history(
                health_ok, m3u_ok, epg_ok, channel_count, epg_size,
                current == "OK")
        except Exception:
            pass

    # ------------------------------------------------------------ 流探测状态机

    @staticmethod
    def run_stream_check_once():
        """
        执行一次全量流探测，按分组可达率阈值判定（河南卫视 90% / 央视 80% / 卫视 20%）：
        任一组低于其阈值即整体 FAIL，按独立状态机决定是否发邮件（翻转才发）：
        - OK → FAIL：发"直播流可达性异常"告警（邮件列出各组明细）
        - FAIL → OK：发恢复通知
        - 持续同态：不发（避免轰炸）
        独立于 run_check_once 的常规状态机，低频运行（30 分钟一轮）
        """
        items = CheckUtils.fetch_m3u_groups()
        bad_names = defaultdict(list)  # group -> 不可达频道名列表（供日志与邮件明细）
        # 并发数动态化：settings 优先，config 兜底（下一轮生效）
        concurrency = CheckUtils._stream_concurrency()
        if not items:
            current = "FAIL"
            _logger.info("流探测异常：聚合列表拉取失败或无流地址")
            checks = [{
                "name": "流地址可达性",
                "status": False,
                "detail": "聚合列表拉取失败或无流地址",
            }]
        else:
            # 并发探测所有线路（严格判定：仅 200/206 可达，与聚合过滤的宽松口径区分）
            with ThreadPoolExecutor(max_workers=concurrency) as executor:
                results = list(executor.map(probe_stream, [u for u, _, _ in items]))
            # 落库：本轮流探测明细（每频道一条，整轮批量写入，失败静默不影响检测）
            try:
                from admin import db
                now = datetime.datetime.now(tz=GMT8)
                round_id = now.strftime('%Y%m%d%H%M')
                rows = [
                    (now.strftime('%Y-%m-%d %H:%M:%S'), group, name, url, ok, round_id)
                    for (url, group, name), ok in zip(items, results)
                ]
                db.save_stream_history_batch(rows)
            except Exception:
                pass
            # 同一频道多线路：按 (group, name) 合并，任一路可达即该频道可达
            # （客户端会自动换线，监控口径必须与用户实际观感一致，避免首路抖动误报）
            channel_lines = {}
            for idx, (_url, group, name) in enumerate(items):
                channel_lines.setdefault((group, name), []).append(idx)
            # 按分组统计（频道粒度，不是线路粒度）
            groups = defaultdict(lambda: [0, 0])  # group -> [可达数, 总数]
            for (group, name), idxs in channel_lines.items():
                ok = any(results[i] for i in idxs)
                groups[group][1] += 1
                if ok:
                    groups[group][0] += 1
                else:
                    bad_names[group].append(name)
            # 逐组判定：低于分组阈值即不达标（卫视组只展示不参与告警）
            checks = []
            all_ok = True
            for group, (ok_count, total) in groups.items():
                ratio = ok_count / total
                threshold = CheckUtils._group_health_ratios().get(group, DEFAULT_GROUP_RATIO)
                group_ok = ratio >= threshold
                if group in ALERT_GROUPS and not group_ok:
                    all_ok = False
                checks.append({
                    "name": f"{group}（阈值 {threshold:.0%}）",
                    "status": group_ok,
                    "detail": f"{ok_count}/{total} 可达（{ratio:.0%}）",
                })
            current = "OK" if all_ok else "FAIL"
            for c in checks:
                _logger.info(f"流探测 [{c['name']}]: {'达标' if c['status'] else '不达标'} - {c['detail']}")
            # 日志明细：各组不可达频道列表，便于排查
            for group, names in bad_names.items():
                if names:
                    _logger.info(f"  不可达频道 [{group}]: {'、'.join(names)}")

        if current == "FAIL":
            CheckUtils._stream_fail_count += 1
            _logger.info(f"流探测异常（连续第 {CheckUtils._stream_fail_count} 次）")
        else:
            CheckUtils._stream_fail_count = 0

        # 状态翻转时才发邮件
        if current == "FAIL" and CheckUtils._stream_last_status == "OK":
            extra_info = {"连续失败次数": f"第 {CheckUtils._stream_fail_count} 次"}
            bad_lines = [f"{g}: {'、'.join(ns)}" for g, ns in bad_names.items() if ns]
            if bad_lines:
                extra_info["不可达频道"] = "；".join(bad_lines)
            AlertUtils.send_alert(
                subject="直播流可达性异常",
                checks=checks,
                level='error',
                extra_info=extra_info,
            )
        elif current == "OK" and CheckUtils._stream_last_status == "FAIL":
            AlertUtils.send_alert(
                subject="直播流可达性已恢复",
                checks=checks,
                level='info',
            )
        CheckUtils._stream_last_status = current
