"""定时调度统一入口：XML 每日更新 + 聚合刷新 + 健康监控

三个 daemon 线程在 start_all() 时启动（main.py 导入即触发，含 WSGI 部署）。
调度单实例由**文件锁**保证（core/proc_lock.py）：拿不到锁的进程只提供
HTTP 服务并等待接管——即使 GUNICORN_WORKERS>1 或 worker 被回收，
调度线程也只会有一份，不再单纯依赖部署配置的口头约定。
"""
import datetime
import os
import threading
import time

from config import (AGGREGATED_M3U_PATH, AGGREGATE_REFRESH_INTERVAL, APP_VERSION,
                    BILIBILI_ONLY_MODE, CACHE_VERSION_PATH, GMT8,
                    OFFICIAL_REFRESH_INTERVAL, PUBLIC_CHANNELS_CACHE_PATH,
                    SCHEDULER_LOCK_PATH, STREAM_FAILURES_PATH)
from core import proc_lock
from core.aggregator import AggregatorUtils
from core.epg import XmlUtils
from core.logger import get_logger
from monitoring.scheduler import MonitorScheduler

_logger = get_logger('scheduling')

# start_all 是否已执行（进程内幂等，防重复导入时双跑）
_started = False


def schedule_daily_xml_update():
    """每天 GMT+8 02:30 刷新 EPG XML 数据"""

    def update_xml_daily():
        while True:
            try:
                # 计算到明天 02:30 的时间间隔（秒），使用GMT+8时区
                now = datetime.datetime.now(tz=GMT8)
                tomorrow = now + datetime.timedelta(days=1)
                next_update = tomorrow.replace(hour=2, minute=30, second=0, microsecond=0)
                time_to_wait = int((next_update - now).total_seconds())

                _logger.info(f"等待 {time_to_wait} 秒后更新XML数据...")
                time.sleep(time_to_wait)

                XmlUtils.get_and_save_xml_data()
                _logger.info("XML数据已更新")
                # 关键事件入库（管理页日志可查）
                try:
                    from admin import db
                    db.record_event('INFO', 'scheduling', "EPG XML 每日更新完成")
                except Exception:
                    pass
            except Exception:
                _logger.exception("定时更新XML数据时出错")

    scheduler_thread = threading.Thread(target=update_xml_daily, daemon=True)
    scheduler_thread.start()


def schedule_aggregate_refresh():
    """
    聚合刷新（双频率）：
    - 公开源线程：启动立即 + 每 6h 拉公开源/探测过滤/合并（get_aggregated_m3u）
    - 官方源线程：启动立即 + 每 3h 只拉 hntv 官方源刷新签名地址（refresh_official_only）
    - B 站测试模式（BILIBILI_ONLY_MODE=true）：聚合里只有 B 站频道、没有 hntv 签名要刷新，
      官方源线程与公开源线程做的是同一件事，跳过官方源线程避免重复采集
    """
    def public_loop():
        while True:
            try:
                # 首次启动立即刷新一次，之后按间隔刷新；锁被占/失败返回 None，区分日志
                if AggregatorUtils.get_aggregated_m3u():
                    _logger.info("聚合 m3u 已刷新（公开源）")
                else:
                    _logger.info("公开源聚合跳过或失败（详见上方聚合日志）")
                # 周期动态化：每轮睡前重读 settings（下一轮生效，无需重启）
                from admin import db
                interval = db.get_effective_int(
                    'aggregate_refresh_interval', AGGREGATE_REFRESH_INTERVAL)
                time.sleep(interval)
            except Exception:
                _logger.exception("定时刷新聚合 m3u 出错")
                time.sleep(60)  # 出错后等 1 分钟再试，避免狂跑

    public_thread = threading.Thread(target=public_loop, daemon=True, name='聚合-公开源')
    public_thread.start()

    if BILIBILI_ONLY_MODE:
        _logger.info("测试模式（BILIBILI_ONLY_MODE）：跳过官方源刷新线程（无 hntv 签名需刷新）")
        return

    def official_loop():
        # 稍等公开源线程完成首次聚合（公开缓存未就绪时 refresh_official_only 会自动回退全量）
        time.sleep(10)
        while True:
            try:
                # 锁被占/失败返回 None，区分日志避免误导
                if AggregatorUtils.refresh_official_only():
                    _logger.info("官方源已刷新")
                else:
                    _logger.info("官方源刷新跳过或失败（详见上方聚合日志）")
                # 周期动态化：每轮睡前重读 settings（下一轮生效）
                from admin import db
                interval = db.get_effective_int(
                    'official_refresh_interval', OFFICIAL_REFRESH_INTERVAL)
                time.sleep(interval)
            except Exception:
                _logger.exception("官方源刷新出错")
                time.sleep(60)

    official_thread = threading.Thread(target=official_loop, daemon=True, name='聚合-官方源')
    official_thread.start()


def _invalidate_caches_if_version_changed():
    """
    代码版本变更时自动清除聚合缓存（替代「改完逻辑手动删缓存」的运维约定）。

    aggregated.m3u / public_channels.json / stream_failures.json 存的不是
    数据而是「历史决策」（择优结果、跨轮淘汰计数），代码升级后旧决策不会
    自动失效——此前只能靠人工删除。这里以 APP_VERSION 为准：版本变化 →
    启动时自动清空三件套并记录新版本（由持有调度锁的进程执行，无并发竞争）。
    B 站/音乐等地址缓存不受影响（会随 TTL/刷新自然重建）。
    """
    try:
        recorded = None
        if os.path.exists(CACHE_VERSION_PATH):
            try:
                with open(CACHE_VERSION_PATH, "r", encoding="utf-8") as f:
                    recorded = f.read().strip()
            except Exception:
                recorded = None
        if recorded == APP_VERSION:
            return
        removed = []
        for path in (AGGREGATED_M3U_PATH, PUBLIC_CHANNELS_CACHE_PATH,
                     STREAM_FAILURES_PATH):
            if os.path.exists(path):
                os.remove(path)
                removed.append(os.path.basename(path))
        os.makedirs(os.path.dirname(CACHE_VERSION_PATH), exist_ok=True)
        with open(CACHE_VERSION_PATH, "w", encoding="utf-8") as f:
            f.write(APP_VERSION)
        if removed:
            _logger.info(
                f"代码版本变更（{recorded} -> {APP_VERSION}），"
                f"已自动清除聚合缓存: {', '.join(removed)}"
            )
        else:
            _logger.info(f"已记录当前聚合缓存版本: {APP_VERSION}")
    except Exception:
        _logger.exception("清除过期聚合缓存出错（不阻断启动）")


def _start_schedulers():
    """启动三个调度线程（调用方必须已持有调度锁）"""
    schedule_daily_xml_update()
    _logger.info("定时XML更新任务已启动")

    schedule_aggregate_refresh()
    _logger.info("定时聚合刷新任务已启动")

    MonitorScheduler.schedule_monitor()
    _logger.info("健康监控任务已启动")


def _watch_lock_and_take_over():
    """
    调度锁看护线程：本进程未持锁时周期性重试。
    原持有进程退出（崩溃/gunicorn worker 回收）后自动接管，
    避免出现「无人调度」的空窗；异常吞掉、线程永不退出。
    """
    while True:
        time.sleep(30)
        try:
            if proc_lock.try_acquire(SCHEDULER_LOCK_PATH):
                _logger.warning("已接管后台调度（原持有进程已退出）")
                _start_schedulers()
                return
        except Exception:
            pass  # 看护线程绝不退出，下一轮继续重试


def start_all():
    """
    统一启动全部后台调度（main.py 导入时调用一次）。

    多进程防护：调度线程（XML/聚合/监控）全实例仅允许一份——
    拿到调度锁的进程启动全部线程；拿不到的只提供 HTTP 服务并起看护线程，
    持锁进程退出后自动接管。gunicorn 多 worker / worker 回收场景自动收敛，
    不再依赖「GUNICORN_WORKERS 必须为 1」的隐式约定（仍推荐保持 1）。
    """
    global _started
    if _started:
        return
    _started = True

    # 初始化管理数据库（建表；失败不阻断服务，落库静默降级）
    try:
        from admin import db
        db.init_db()
    except Exception:
        pass

    if proc_lock.try_acquire(SCHEDULER_LOCK_PATH):
        # 持锁进程：清一次过期聚合缓存（版本变化时），再启动全部调度
        _invalidate_caches_if_version_changed()
        _start_schedulers()
        return

    _logger.warning(
        "调度锁已被其他进程持有（多 worker / 重复导入），"
        "本进程仅提供 HTTP 服务；原持有进程退出后将自动接管调度"
    )
    watcher = threading.Thread(
        target=_watch_lock_and_take_over, daemon=True, name="调度锁看护")
    watcher.start()
