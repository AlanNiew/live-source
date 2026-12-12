"""跨进程互斥文件锁：调度线程单实例防护

背景：后台任务（XML 每日更新/聚合刷新/健康监控）必须在且仅在一个进程里
运行，否则任务重复执行、告警邮件重复轰炸。此前这靠「GUNICORN_WORKERS=1
+ 不开 preload」的部署约定保证，任何一次违反（扩容 worker、换部署方式、
脚本 import main）都会**静默**破坏，没有报错只有症状。

机制：start_all() 先尝试独占锁定 xml_data/scheduler.lock——
- 拿到锁 → 本进程启动全部调度线程（原行为）；
- 拿不到 → 本进程只提供 HTTP 服务，并起一个看护线程周期性重试，
  原持有进程退出（崩溃 / gunicorn worker 回收）后自动接管调度，
  避免出现无人调度的空窗。

锁随进程存活：Windows 用 msvcrt.locking、POSIX 用 fcntl.flock，
进程退出（含崩溃）由操作系统自动释放，无需陈旧锁清理。
"""
import os
import time

# 持锁文件句柄（模块级，进程存活期间保持打开；句柄不关闭 = 锁不释放）
_lock_fd = None
_lock_path = None


def try_acquire(path):
    """
    尝试独占锁定 path（非阻塞）
    :param path: 锁文件路径（自动创建父目录）
    :return: True = 拿到锁（持有到进程退出）；False = 已被其他进程持有
    """
    global _lock_fd, _lock_path
    if _lock_fd is not None:
        # 本进程已持锁（重复调用）：同路径视为成功，换路径视为失败
        return _lock_path == path
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = open(path, "a", encoding="utf-8")
    try:
        if os.name == "nt":
            import msvcrt

            fd.seek(0)
            msvcrt.locking(fd.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fd.close()
        return False
    # 锁内追加一行持有者信息（排查「谁占着锁」用；追加写不影响锁定字节 0）
    try:
        fd.write(f"pid={os.getpid()} at={time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        fd.flush()
    except Exception:
        pass
    _lock_fd = fd
    _lock_path = path
    return True


def release():
    """
    显式释放当前持有的锁。
    仅测试/特殊场景使用：正常运行路径锁随进程退出由操作系统自动释放，无需调用。
    """
    global _lock_fd, _lock_path
    if _lock_fd is None:
        return
    try:
        if os.name == "nt":
            import msvcrt

            _lock_fd.seek(0)
            msvcrt.locking(_lock_fd.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(_lock_fd.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    finally:
        try:
            _lock_fd.close()
        except Exception:
            pass
        _lock_fd = None
        _lock_path = None
