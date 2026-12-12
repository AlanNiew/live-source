"""调度单实例机制测试：跨进程文件锁 + 聚合缓存版本失效 + start_all 分流

- proc_lock：真实子进程验证跨进程互斥（Windows msvcrt / POSIX fcntl 双路径）
- 缓存版本失效：APP_VERSION 变化自动清聚合三件套、同版本不动
- start_all：拿不到锁不起调度线程、幂等；拿到锁才起调度并清过期缓存
"""
import os
import subprocess
import sys
import unittest
from unittest import mock

from config import (AGGREGATED_M3U_PATH, BASE_DIR, BILIBILI_CACHE_PATH,
                    CACHE_VERSION_PATH, PUBLIC_CHANNELS_CACHE_PATH,
                    SCHEDULER_LOCK_PATH, STREAM_FAILURES_PATH)
from core import proc_lock


def _touch(path, content="x"):
    """创建文件（含父目录）"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


class ProcLockTest(unittest.TestCase):
    """跨进程文件锁"""

    def setUp(self):
        # 每个用例从「本进程未持锁」状态开始
        proc_lock.release()

    def tearDown(self):
        proc_lock.release()

    def test_acquire_and_reentrant(self):
        """首次获取成功；同进程重复获取同一路径视为已持有"""
        self.assertTrue(proc_lock.try_acquire(SCHEDULER_LOCK_PATH))
        self.assertTrue(proc_lock.try_acquire(SCHEDULER_LOCK_PATH))
        # 锁文件已创建且记录持有者信息
        self.assertTrue(os.path.exists(SCHEDULER_LOCK_PATH))

    def test_cross_process_exclusion(self):
        """子进程持锁期间 acquire 失败；子进程退出后可再次获取"""
        code = (
            "import sys, time\n"
            f"sys.path.insert(0, r'{BASE_DIR}')\n"
            "from core import proc_lock\n"
            "print('LOCKED' if proc_lock.try_acquire(sys.argv[1]) else 'BUSY',"
            " flush=True)\n"
            "time.sleep(3)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", code, SCHEDULER_LOCK_PATH],
            stdout=subprocess.PIPE, text=True,
        )
        self.addCleanup(proc.wait)
        try:
            first_line = proc.stdout.readline().strip()
        finally:
            proc.stdout.close()
        self.assertEqual(first_line, "LOCKED", "子进程应成功持锁")

        # 子进程持锁中：本进程拿不到
        self.assertFalse(proc_lock.try_acquire(SCHEDULER_LOCK_PATH))

        # 子进程退出（锁随进程自动释放）：本进程可接管
        proc.wait()
        self.assertTrue(proc_lock.try_acquire(SCHEDULER_LOCK_PATH))


class CacheVersionInvalidateTest(unittest.TestCase):
    """聚合缓存版本失效：替代「改完逻辑手动删缓存」的机制"""

    def test_version_change_clears_aggregate_caches(self):
        import scheduling

        _touch(AGGREGATED_M3U_PATH, "#EXTM3U old")
        _touch(PUBLIC_CHANNELS_CACHE_PATH, "[]")
        _touch(STREAM_FAILURES_PATH, "{}")
        _touch(BILIBILI_CACHE_PATH, "{}")  # 地址缓存：不在清除范围
        _touch(CACHE_VERSION_PATH, "old-version")

        with mock.patch("scheduling.APP_VERSION", "new-version"):
            scheduling._invalidate_caches_if_version_changed()

        self.assertFalse(os.path.exists(AGGREGATED_M3U_PATH))
        self.assertFalse(os.path.exists(PUBLIC_CHANNELS_CACHE_PATH))
        self.assertFalse(os.path.exists(STREAM_FAILURES_PATH))
        # B 站地址缓存保留（随 TTL/刷新自然重建）
        self.assertTrue(os.path.exists(BILIBILI_CACHE_PATH))
        with open(CACHE_VERSION_PATH, encoding="utf-8") as f:
            self.assertEqual(f.read().strip(), "new-version")

    def test_same_version_keeps_caches(self):
        import scheduling

        _touch(AGGREGATED_M3U_PATH, "#EXTM3U keep")
        _touch(CACHE_VERSION_PATH, "same-version")

        with mock.patch("scheduling.APP_VERSION", "same-version"):
            scheduling._invalidate_caches_if_version_changed()

        self.assertTrue(os.path.exists(AGGREGATED_M3U_PATH))


class StartAllGuardTest(unittest.TestCase):
    """start_all 分流：拿不到锁只起看护线程，拿到锁才起调度"""

    def setUp(self):
        import scheduling

        scheduling._started = False
        self.addCleanup(setattr, scheduling, "_started", False)

    def test_start_all_skips_schedulers_when_lock_held(self):
        """锁被他进程持有：不起调度线程，只起看护（看护被 mock，无副作用）"""
        import scheduling

        with (mock.patch("core.proc_lock.try_acquire", return_value=False),
              mock.patch.object(scheduling, "_start_schedulers") as m_start,
              mock.patch.object(scheduling, "_watch_lock_and_take_over")):
            scheduling.start_all()
        m_start.assert_not_called()

        # 幂等：同进程第二次调用直接返回
        with mock.patch.object(scheduling, "_start_schedulers") as m_start2:
            scheduling.start_all()
        m_start2.assert_not_called()

    def test_start_all_runs_schedulers_when_lock_acquired(self):
        """拿到锁：先清过期缓存，再启动全部调度线程"""
        import scheduling

        with (mock.patch("core.proc_lock.try_acquire", return_value=True),
              mock.patch.object(scheduling, "_start_schedulers") as m_start,
              mock.patch.object(
                  scheduling, "_invalidate_caches_if_version_changed"
              ) as m_invalidate):
            scheduling.start_all()
        m_start.assert_called_once()
        m_invalidate.assert_called_once()


if __name__ == "__main__":
    unittest.main()
