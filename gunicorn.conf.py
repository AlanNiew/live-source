# Gunicorn configuration file
import os

# Server socket
bind = os.getenv("GUNICORN_BIND", "0.0.0.0:5002")
backlog = 2048

# Worker processes
workers = int(os.getenv("GUNICORN_WORKERS", 1))
# 用 gthread 而不是 sync：本服务有阻塞式上游 HTTP 调用（音乐接口 15s 超时、
# B 站解析、探测），sync 单 worker 下只要有一条慢请求，后续所有请求（管理页、
# /api/live.m3u8）都会排队，前台表现就是一直「加载中」。
# 多线程不改变「进程数=1」，定时任务/告警仍然只有一份。
worker_class = "gthread"
threads = int(os.getenv("GUNICORN_THREADS", 8))
worker_connections = 1000
timeout = 120
keepalive = 5

# Restart workers after this many requests, to help prevent memory leaks.
# 注意：worker 回收会重置全部进程内状态（B 站流缓存/监控状态机/音乐登录态），
# 调度连续性已由调度锁 + 看护线程保证（scheduling.py），但回收后首轮仍会
# 重跑一次全量聚合。默认从 1000 放宽到 10000 以降低重置频率；确有内存泄漏再收紧。
max_requests = int(os.getenv("GUNICORN_MAX_REQUESTS", 10000))
max_requests_jitter = 100

# Logging
accesslog = "-"
errorlog = "-"
loglevel = "info"
access_log_format = '%(h)s %(l)s %(u)s %(t)s "%(r)s" %(s)s %(b)s "%(f)s" "%(a)s" %(D)s'

# Process naming
proc_name = "hntv_api"

# Server mechanics
# 不使用 preload_app：main.py 在 import 时启动 daemon 线程（聚合/XML/监控），
# preload 会在 master fork worker 时复制线程，导致锁死/重复执行（worker 卡死 120s 超时被 SIGKILL）。
# 默认懒加载下线程只在 worker 内启动，GUNICORN_WORKERS=1 保证线程唯一。
daemon = False
pidfile = "/tmp/hntv_api.pid"
user = None
group = None
tmp_upload_dir = None

# Security
limit_request_line = 4094
limit_request_fields = 100
limit_request_field_size = 8190
