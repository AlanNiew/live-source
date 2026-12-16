# AGENTS.md

HNTV（河南电视台）直播 API 服务：Flask 封装 HNTV 官方接口 + 多源 m3u 聚合 + EPG XML + 健康监控邮件告警。全部代码为中文注释，交互与文档用中文。

## 常用命令

- 启动（开发）：`python main.py` —— 监听 `0.0.0.0:5002`
- 生产：`gunicorn -c gunicorn.conf.py main:app`
- 测试：`python -m unittest discover -s tests -t .`（标准库 unittest，无外部依赖；探测类测试起本地 HTTP 服务，不碰真实直播源）
  - **命令必须带 `-t .`**：`tests/__init__.py` 会把 `config` 的全部落盘路径重定向到一次性临时目录（测试结束自动删除），但只有按包导入（`tests.test_*`）才会先执行包 `__init__`；用老的 `discover tests` 会绕过隔离、污染真实 `xml_data/`（app.log / admin.db / bilibili_rooms.json）
- 依赖安装走清华镜像：`pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt`
- 无 lint/format 配置。改完验证：跑 unittest + 起服务 curl `/health`、`/api/live.m3u8`、`/api/live.xml`、`/api/live.xml.gz`

## 项目结构（模块职责）

- `main.py`：入口薄层（`create_app()` + `scheduling.start_all()`）；`app.py`：Flask 工厂与全部路由
- `config.py`：**全部常量/环境变量集中**（token/密钥/路径/阈值/源列表/时区），`load_dotenv` 唯一入口
- `core/`（业务核心，零 Flask 依赖）：`hntv_client.py`（HNTV 官方 API 鉴权与请求，**全部请求带超时** `HNTV_REQUEST_TIMEOUT`）、`epg.py`（EPG XML；拉取失败**不覆盖旧缓存**）、`sources.py`（公开源拉取/解析/评分/过滤）、`aggregator.py`（聚合编排/探测过滤/缓存/降级 + B 站频道合并）、`probing.py`（流探测单实现）、`bilibili.py`（B 站直播：房间解析/流解析/m3u8 重写/分片反代/动态房间管理，动态列表读写有 `_rooms_lock`）、`atomic_io.py`（原子写：临时文件 + `os.replace`，崩溃不留半文件）、`logger.py`（统一日志：stdout + 滚动文件 + SQLite WARNING+）、`proc_lock.py`（跨进程文件锁：调度单实例防护）、`music.py`（ge-whale-music 网易云接口代理 + 歌单管理，仅元数据转发不做流反代）
- `admin/`（管理后台）：`db.py`（SQLite 数据层，零依赖，被 core/monitoring 单向引用；含 get_effective_* 运行时设置读取）、`api.py`（/api/admin/* Blueprint，session 鉴权）、`web.py`（/admin/* 页面路由）；页面模板在 `templates/admin/`（Bootstrap CDN + 原生 fetch，数据全部走管理 API，含「设置」页管理运行时配置）
- `monitoring/`：`checks.py`（检测项+两套状态机）、`alerts.py`（邮件 HTML+发送）、`scheduler.py`（检测循环+时段窗口）
- `scheduling.py`：三个 daemon 线程统一入口 `start_all()`；**调度单实例由文件锁保证**（`core/proc_lock.py`，锁文件 `xml_data/scheduler.lock`）
- `scripts/`：运维脚本（`seed_admin_settings.py` 初始化运行时设置、`add_bili_room.py`、`test_email.py`）
- `tests/`：unittest（探测判据/两轮淘汰/状态机/时段窗口）

## 环境变量（.env）

键：`API_TOKEN`、`HNTV_SECRET_KEY`、`ADMIN_PASSWORD`（管理后台登录密码，**默认空 = 管理功能整体禁用**）、`email`、`password`（QQ/163 邮箱授权码）、`BILIBILI_COOKIE`、`BILIBILI_ONLY_MODE`、`BILIBILI_DIRECT_SEGMENTS`、`PUBLIC_BASE_URL`、`MUSIC_API_BASE`、`MUSIC_COOKIE_SECRET`（音乐后台必需，缺失则无法加密保存公用会员 cookie）。`.env` 已被 git 移除跟踪（历史中已清除，见 `.env.example` 打码模板），**不要提交或打印其内容**。

- `API_TOKEN` / `HNTV_SECRET_KEY` 在 `config.py` 有弱默认值兜底（`hntv-secret-token-2025` / `6ca114a836ac7d73`），生产必须显式覆盖
- **管理后台 session 密钥不用 SECRET_KEY 裸值**：Flask `app.secret_key` 用 `config.SESSION_SECRET_KEY`（由 SECRET_KEY 派生）。原因是 SECRET_KEY 的弱默认值在仓库里公开，直接当 session 密钥时 .env 注入失败即可被伪造登录 cookie；派生密钥随 SECRET_KEY 变化，改 SECRET_KEY 后已有登录会话失效（重新登录即可）
- 上游 HNTV API 鉴权 = `timestamp` + `sign` 两个请求头，`sign = sha256(SECRET_KEY + timestamp)`（`core/hntv_client.py:CryptoUtils`）
- 容器部署：`.dockerignore` 排除 `.env`（密钥不进镜像），`docker/build.sh` 用 `--env-file` 注入；**格式必须 `KEY=VALUE`（键名后无空格、值不带引号、无行内注释）**，否则 docker 解析失败或值带引号导致 SMTP 认证失败
- `docker/build.sh` 与 `docker/docker-compose.prod.yml` 均挂载 `xml_data:/app/xml_data` 持久卷（admin.db 管理数据 / app.log / 聚合缓存重建不丢）；compose 端口 15002:5002 与文档一致

## 架构与运行关键点

- `app.py` 路由：`/api/proxy`、`/api/generate-sign`（需 Bearer token）、`/api/live.m3u8`、`/api/live.xml`、`/api/live.xml.gz`、`/health`、`/api/bilibili/*`（`<room_id>/live.m3u8` 代理主清单、`<room_id>/seg/<path>` 分片反代、`<room_id>/status` 开播状态、`rooms` GET 列全部/POST 添加、`rooms/<room_id>` DELETE 删除，写操作需 Bearer token）、`/api/music/*`（歌单列表/详情/搜索/播放地址/歌词 + 歌单增删，POST/DELETE 需 Bearer token）、`/api/admin/*`（管理 API，session 鉴权，`ADMIN_PASSWORD` 空则整体 403）、`/admin/*`（管理页面，未登录 302 跳登录页）
- **调度线程在导入时启动**：`main.py` 模块顶层调 `start_all()`，gunicorn 导入 `main:app` 即触发。**调度单实例由文件锁保证**（`core/proc_lock.py`）：拿不到调度锁的进程只提供 HTTP 服务并起看护线程，原持有进程退出后自动接管——`GUNICORN_WORKERS` 不再是正确性的硬前提（仍建议保持默认 1，避免无谓的看护线程与 worker 回收时的状态重置）。worker 类型是 `gthread`（`GUNICORN_THREADS` 默认 8）：音乐/B 站等阻塞式上游调用只占一个线程，不会把管理页和播放列表请求全排在后面（sync 单 worker 时表现为页面一直「加载中」）
- `/health` 返回 `{status, version, features}`：部署后用 `curl /health` 核对 `features` 是否含 `music`，即可确认线上镜像是否为最新（旧镜像缺新接口时，管理页会一直「读取中」，前端现已提示「接口不存在 HTTP 404，后端版本过旧」）
- **`gunicorn.conf.py` 不要开 `preload_app`**：preload 会在 master fork worker 时复制 daemon 线程，导致 worker 锁死（120s 超时被 SIGKILL，健康检测全超时）——踩过的坑，见 commit fd5d9ca
- 三个后台 daemon 线程（`scheduling.py:start_all`）：XML 每日更新（每天 GMT+8 02:30 刷 EPG）、聚合刷新（**双频率**：公开源每 6h + 官方源每 2h）、健康监控（常规 10 分钟一轮 + 流探测 30 分钟一轮，状态翻转才发邮件）

## 磁盘缓存（聚合缓存随 APP_VERSION 自动失效）

`xml_data/` 目录，全部 `os.makedirs(... exist_ok=True)` 自动创建：

- `live.xml` / `live.xml.gz`：EPG 数据，**每天仅 02:30 刷新一次**。`/api/live.xml` 直接读缓存文件（优先 gz）；`/api/live.xml.gz` 文件不存在才现场生成。**EPG 拉取失败时旧文件不覆盖**（`epg.py`），陈旧由监控 `EPG_STALE_HOURS`（默认 26h）检测告警
- `aggregated.m3u`：多源聚合结果（hntv 官方 + 5 个公开源）；`/api/live.m3u8` 读它，无缓存才触发首次生成。**官方源每 2h 刷新（签名有效期约 4h），公开源每 6h 刷新（含探测过滤）**
- `public_channels.json`：公开源过滤+探测后的频道缓存（官方源刷新（2h）时复用，避免频繁拉公开源）
- `stream_failures.json`：聚合探测的跨轮失败记录（连续两轮失败才丢弃频道）
- `bilibili_rooms.json`：B 站 uid→room_id 的解析结果磁盘缓存（**不是**频道列表；流地址签名约 4h 过期，内存另有 30 分钟 TTL）
- `bilibili_custom_rooms.json`：运行时动态添加的 B 站频道（POST/DELETE `/api/bilibili/rooms` 写入，重启不丢；**与上面的解析缓存语义不同，勿混用**）
- `music_playlists.json`：音乐动态歌单（POST /api/music/playlists 写入，与 config.MUSIC_PLAYLISTS 静态配置合并去重）
- `scheduler.lock`：调度单实例文件锁（进程退出自动释放，内容仅为持有者 PID 信息，可删）
- `cache_version.txt`：**聚合缓存版本标记**——启动时（持调度锁的进程）比对 `APP_VERSION`，版本变化自动清除 `aggregated.m3u` / `public_channels.json` / `stream_failures.json`；**改了聚合/过滤逻辑只需 bump `APP_VERSION` 再部署，无需手动删缓存**（手动删也仍有效）

## 聚合逻辑（core/sources.py + core/aggregator.py）

- `PUBLIC_M3U_SOURCES` 五个公开源（iptv-org / hujingguang / wwb521-jsdelivr / vbskycn 直连 / vbskycn-jsdelivr 镜像）；`filter_and_translate` 只保留央视开路频道（`CCTV_NAME_MAP`）+ 含"卫视"的频道，其余全过滤；CCTV 名称先经 `cctv_std_name` 归一化（`CCTV5`/`CCTV5+`/`CCTV4K`/`中央电视台13套` 等变体都能识别，不在白名单的频道仍丢弃）
- 同名多来源按地址质量择优：**内置可信优先级(`_priority`) > 无签名域名(3) > 公网IP/签名域名(2) > 疑似运营商内网 IP(1)（`score_url` / `CARRIER_IP_PREFIXES`）> 分辨率**；`112./120./218.` 前缀含公网可达 CDN，已从内网前缀剔除。`BUILTIN_CHANNELS` 条目可带 `priority`（3=首选可信 / 2=已验证 / 1=保底 / 公开源默认 0），经 `_builtin_channels` 注入 `_priority` + `_curated`；排序见 `rank_public`
- **多线路输出（2026-12-16 起，客户端自动换线）**：`/api/live.m3u8` 对同一频道输出**多行同名 `#EXTINF`**（每路一行，属性/分组/显示名完全一致），播放端 mytv-android 的 `M3uIptvParser` 会把同名合并为 `urlList`，`LineSwitchingPolicy` 在播放错误/二次断流时自动切下一路并记忆可播域名。`prepare_public_channels` 在择优后调用 `_build_line_candidates` + `_probe_line_candidates`：选中地址居首（`choose_reachable` 已探测通过，不再重复探测），其余候选最多 `STREAM_LINE_PROBE_MAX`(6) 路、每路 4s 严格探测，**只输出本轮可达线路**（最多 `STREAM_LINE_MAX`(5) 路），全部不可达保留首路兜底；内置候选优先探测且失败重试一次（防止并发瞬时超时误杀 CCTV 首选/备选），公开源候选不重试；`_lines` 随频道缓存进 `public_channels.json`。**选中地址来自内置池时线路表只用内置候选，不混入公开源旧域名**（客户端可播域名记忆会优先命中旧域名，哪怕它已慢/将死）。**同台同 URL 去重时保留内置副本**（`rank_public`：公开源与内置池重复 URL 若保留先出现的公开副本，会丢 `_priority`/`_curated`，cztv/hebtv/gmxw/bfgd 133/204/246 曾因此被挤出线路表）。线路数≠频道数：日志/事件/监控/`check_m3u` 一律用 `SourceUtils.count_channels()` 按频道名去重计数
- **探测择优**（`rank_public` + `choose_reachable`）：同台多路候选按上述规则排序后逐路探测（同 URL 先去重，镜像源不浪费探测次数），最多试 `PUBLIC_SELECT_PROBE_TRIES`（**默认 7**，环境变量可覆盖、线上调参不必重建镜像）路，首个可达即用；全部不可达才回退静态最优。深度 7 的依据：2026-12-11 生产实测死链会占满 top-3（tvbox6 停靠域名拿满 3 分、尸链带分辨率标注压位），活链最深被压到 #7——只按静态评分选会让「首选地址已失效、备选还能播」的频道整台丢失（CCTV-5/5+ 曾长期缺台）
- 实测收益（2026-12，同一份三源数据）：旧逻辑产出 43 个公开频道（央视 11 + 卫视 32），新逻辑 57 个（央视 19 全量 + 卫视 38）；另有候选源 Guovin/iptv-api 实测**零新增**，故未接入（旧 gd/output 链接已停更勿用；Pages 新地址 https://guovin.github.io/iptv-api/result.m3u 可达但仅央视 18 个、与现有源高度重叠，需冗余备选时手动添加）
- **内置兜底 + 首选链路**（`config.BUILTIN_CHANNELS` + `aggregator._builtin_channels`）：CCTV-1..17 每台固化抓帧核实内容、生产机测速后的可信地址，与公开源候选**同池**参与择优/去重/两轮淘汰，但内置带 `_priority` 排前面。2026-12-16 生产排查后换血（**107.150 / 63.141 / 124.165 / 222.169 / 223.78 等抖动/慢中转全部移出央视候选**，避免客户端可播域名记忆继续选中；旧注释里"境外接力类兜底"已淘汰；仅 CCTV-16 暂留慢源 38.75 作备选）：
  - **cmsrict CDN** `shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-{N}-HQ/G_CCTV-{N}-HQ.m3u8`：CCTV-1..15、17 全量（5+/16 返回空列表不可用）；10s 分片 ~4MB、生产机 3.5~4.8MB/s；抓帧核对 1/2/5/6/7/10/13/17 等
  - **bfgd 歌华** `120.76.248.139/live/bfgd/4200000{ID}.m3u8`：CCTV-2..15/17/5+（**无 CCTV-1/16**），10 天 356/356 可达、4.8MB/s；ID 经抓帧确认：61=2、62=3、63=4、64=5、65=6、66=8、67=13、127=7、128=9、129=10、130=11、131=12、132=14、133=15、204=17、246=5+
  - **txiptv** `112.27.5.218:9901` 槽位 `0001..0015`=CCTV-1..15、`0016`=CCTV-5+（0005/0006/0013/0014 该节点 404，不列入）；`221.7.175.154:8445` 的 `1000`=CCTV-1（10 天 46/46 可达）
  - **CCTV-1 专用备选**：cmsrict、221.7(1000)、112.27(0001)、`45.192.97.170:8880/play/265867.m3u8`、`122.136.195.178:8085/hls/1/index.m3u8`（均抓帧确认是 CCTV-1）
  - **CCTV-13/14**：另保留 `ali-m-l.cztv.com/channels/lantian/channel21/1080p.m3u8`（CCTV-13，7~8MB/s）与 `event.pull.hebtv.com/jishi/cp2.m3u8`（CCTV-14，4.5~18MB/s）
  - **CCTV-16**：暂无更快来源，保留 `gmxw.7766.org:808/hls/169` + `38.75...cctv16hd` 双路
  - **央视组告警时**：先按上面的方法抓帧确认内容 + 生产机测速，再更新 `BUILTIN_CHANNELS`（不要直接删列表；也不要信公开 m3u 的频道名——见已知坑）
- hntv 官方频道优先级最高，公开源只补充官方没有的频道；分组输出顺序固定 河南卫视 -> 央视 -> 卫视 -> 自定义 -> B站直播
- **组内顺序是强制规则**（`channel_sort_rank`，聚合输出最后一步统一排序，覆盖层改名/改分组后仍生效）：央视按频道号 CCTV-1..17 升序（5+ 紧随 5，CCTV-4K 殿后，`CCTV-4K 超高清` 不会被误解析成频道 4）；卫视按 `config.SATELLITE_ORDER` 名录（一线台在前），名录外按名称码点殿后；河南卫视/自定义/B站保持写入顺序（官方接口/管理库 sort_order/配置顺序）。任何来源、任何轮次、任何降级路径输出的节目单顺序都必须一致
- **自定义流**（sources 表 type=custom，外部工具转流如抖音，见 `DOUYIN_LIVE.md`）：不参与探测，按名去重补充进聚合，分组「自定义」
- **聚合时探测过滤**（`prepare_public_channels` 阶段）：公开源频道**严格探测**（仅 200/206 可达，与择优/监控同口径；200/206 还要求响应不是网页/JSON——200+text/html 落地页属假可达，`probing.py` 会拦），连续两轮失败才丢弃。2026-12-12 起三处口径统一为严格：此前的宽松口径（403 也算可达）会让「择优全挂回退的 403 型地址」永远通过过滤、留在列表里，而监控每 30 分钟判它 FAIL，形成永久错位；hntv 官方源永不探测；失败记录跨轮持久化；过滤后的公开频道缓存到 `public_channels.json` 供官方源高频刷新复用
- **聚合互斥锁 + 首请求降级**：`_aggregate_lock` 保证同一时刻只有一个完整聚合；启动窗口期无缓存且后台聚合进行中时，`/api/live.m3u8` 秒级降级返回官方源列表（不重复全量聚合、不阻塞），后台完成自动切回完整列表

## 监控告警（monitoring/）

- 默认自检地址 `localhost:5002`（monitor 跑在容器内部，用 gunicorn 监听端口；宿主机映射端口 `15002` 在容器内连不上）。若未来加 nginx 反代，需设 `MONITOR_HEALTH_URL` 等环境变量指向反代入口
- `MIN_CHANNEL_COUNT=30`：正常聚合约 70 频道，若公开源全挂只剩 hntv 约 15，会触发告警
- 常规检测 10 分钟一轮（health/m3u 列表/epg）；EPG 检测除「可下载且非空」外还校验**本地缓存新鲜度**（`EPG_STALE_HOURS` 默认 26h，超龄判异常——EPG 拉取失败时旧文件被保留，不能只看非空）；**低频全量流探测**每 30 分钟并发探测列表里所有线路（GET+Range 读少量字节，200/206 算可达，网页/JSON 响应不算——同 probing.py 的假可达甄别），独立状态机。**多线路口径**：`fetch_m3u_groups` 仍按行返回全部线路；`run_stream_check_once` 按 `(group, name)` 合并，**任一路可达即频道可达**（与客户端自动换线后的实际观感一致；`stream_check_history` 仍逐线路落库），分组可达率/不可达明细按频道粒度；`check_m3u` 频道数用 `SourceUtils.count_channels` 去重
- **分组分级阈值**：河南卫视 90% / 央视 80% / 卫视 20%（`GROUP_HEALTH_RATIOS`）；邮件告警只看重要组（`ALERT_GROUPS`），卫视不达标仅日志展示；聚合列表拉取失败视为系统性故障仍告警
- **检测时段**：仅 GMT+8 8:00-24:00 检测，0:00-7:59 两个循环都休眠到下一个 8:00（`_window_wait_seconds`，按 GMT+8 判断，不依赖容器时区）
- 邮件模板在 `templates/email_alert.html`（占位符填充，`monitoring/alerts.py:build_html`）
- 告警开关 `alert_enabled`（settings 表，管理后台设置页可关）：false 时 `send_alert` 整体静默只记日志，测试/维护期避免误报骚扰
- 日志体系：三路输出（stdout / `xml_data/app.log` 滚动 10MB×3 / SQLite logs 表）；**logs 表默认仅 WARNING+**，
  INFO 级为白名单关键事件（`admin/db.py:record_event`：服务启停/聚合完成/告警结果/EPG 更新/管理操作审计）；
  异常用 `logger.exception`（自带堆栈入库）；数据层失败日志经 SqliteHandler 回写有防递归守卫（`_down_until` 冷却）

## B 站直播接入（core/bilibili.py）

- 频道来源：静态 `config.BILIBILI_ROOMS`（`{"name","room_id"}` 推荐，`{"name","uid"}` 走 uid→房间号解析）+ 动态 `bilibili_custom_rooms.json`（POST/DELETE `/api/bilibili/rooms`，需 Bearer token）；聚合时**实测开播才入列表**——`is_live` 实拉 m3u8 主清单 HTTP 200 才算，未开播房间 playUrl 也会返回带签名地址，只看解析结果会误判
- 流解析顺序：新接口（带 `BILIBILI_COOKIE` 拿高清）→ 旧接口（游客 720P 兜底）→ None；多线路（主→备用）依次尝试，全失败强制重解析（拿新签名）再试一轮；结果内存缓存 `BILIBILI_PLAY_CACHE_TTL=1800` 秒，另有 `bilibili_rooms.json` 磁盘缓存
- **防盗链**：B 站 CDN 校验 Referer/UA，播放器直连主清单必 403，必须走本服务 `/api/bilibili/<room_id>/live.m3u8` 拉主清单并重写分片地址；分片默认直连 CDN（`BILIBILI_DIRECT_SEGMENTS=true`，实测分片不校验 Referer，省服务器带宽），设 false 回退全代理 `/seg/<path>`（注入 Referer/UA 转拉，B 站收紧防盗链时的兼容兜底）
- 频道分组固定 `B站直播`（`GROUP_ORDER` 排最后）；`BILIBILI_ONLY_MODE=true` 时只输出 B 站频道且 `MIN_CHANNEL_COUNT` 自动降到 1
- 详细文档：`BILIBILI_LIVE.md`（实现原理与坑）、`BILIBILI_ROOMS_API.md`（房间管理 API 请求/响应/错误码）

## 音乐接入（core/music.py）

- 上游是用户自建 ge-whale-music 网易云接口（`MUSIC_API_BASE`，默认 `http://60.204.147.98:15001`）；本层用 `Authorization` 头把**公用会员 token**注入上游，`/login` 得到的 `MUSIC_U` cookie 由 `MUSIC_COOKIE_SECRET` 派生 Fernet key 加密后存 `music_account` 表（只存密文，页面仅露尾4位），每 12 小时自动重登，401/403 强制重登重试一次。App 只调 `/api/music/*`，**不下发任何会员凭证**
- 字段以实测为准（与 ge-whale-music 文档示例有出入）：歌曲对象封面是 `pic_url`、`duration` 是**秒**（float）；歌单详情封面是 `coverImgUrl`、列表接口返回 `coverUrl`、`music_id` 为数字（App 用 FlexibleStringSerializer 兼容）
- 歌单唯一数据源是 `music_playlists` 表（`/admin/music` 维护）；首次启动 `migrate_legacy_playlists()` 导入旧静态配置/json；旧 POST/DELETE `/api/music/playlists`（Bearer token）仍兼容。`/api/music/playlists` 返回 `{playlists:[{id,name,coverUrl,trackCount,description,creator}]}`
- 上游 100 次/分钟/IP 限流：本层加内存 TTL 缓存（search 300s / music 600s / playlist 600s / player 30s / lyrics 86400s，仅缓存成功，key 含账号 stamp，上限 500）。上游非 200 code 由路由转 502 带原因
- 管理 API 自带表自愈：`/api/admin/music/*` 进入时检查 `music_account`/`music_playlists` 是否存在，缺失就重跑 `db.init_db()`（老库升级、只读卷导致启动建表失败时，读接口会静默返回空列表，看起来像配置全丢）。GET 响应带 `db_ready`/`music_tables_ready` 供页面提示

## 已知坑

- **公开 m3u 的频道名不可信，央视链路必须抓帧核实**：2026-12-16 实测 `yoursmile66/TVBox`、`mcp2016/TVBox` 等列表把 bfgd `4200000489/484/488` 标成 CCTV-1，抓帧分别是**西藏卫视 / 凤凰卫视资讯台 / …**；`223.78.65.165:9901/tsfile/live/0006` 被 vbskycn/Guovin 标成 CCTV-5+，而 txiptv 124.165 的 `0006` 抓帧是 CCTV-6（5+ 在 112.27 是 `0016`）。换源前按 `ffmpeg -i <m3u8> -frames:v 1 frame.jpg` 抽帧看台标，并在生产机上测 512KB 实际下载速度（5.5MB/5s 的 txiptv 流需 ~1.1MB/s；124.165 实测仅 0.25~0.29MB/s 会卡顿，不能只看 1KB 探测可达）
- **mytv-android 的「可播域名记忆」**：客户端把播放成功线路的 host 记入 `iptvPlayableHostList`，同频道多线路时 `selectUrlIdx` 会**优先选第一个 host 命中的线路**（不是永远选第 1 路），失败/二次断流才拉黑并切下一路。因此一个频道线路表里如果混入旧的抖动域名（107.150、63.141、74.91）或慢域名（124.165），客户端反而会优先选中它；多线路候选必须只放当前可信/可达线路，且 `_build_line_candidates` 对内置池频道不混入公开源旧域名

- 历史坑已拆：项目内曾有 `email/` 目录与 Python 标准库 `email` 同名（靠 PEP 420「正则包优先」侥幸共存，只能 `importlib` 绝对路径加载）。**2026-12-12 已改名为 `mail_assistant/`**，`monitoring/alerts.py` 现正常 `from mail_assistant.send_assistant import EmailNotifier`；新代码禁止再创建与标准库同名的顶层目录
- 所有日期/定时/EPG 时间戳均按 **GMT+8** 处理（`config.py:GMT8`），不要用本地时区
- `git status` 显示 `xml_data/` 未跟踪：`.gitignore` 已排除 `.env`、`__pycache__/`、`*.pyc`、`/.idea/`，**不要把缓存与密钥提交**
- 容器内无 `.env` 文件是正常的（`.dockerignore` 排除 + `--env-file` 注入），进容器排查用 `env | cut -d= -f1` 看键名
- `BILIBILI_ONLY_MODE` **默认 true（B 站测试模式）**：聚合跳过 hntv 官方源与公开源、只出 B 站频道，且监控阈值自动降到 1。**正式使用必须显式设 `BILIBILI_ONLY_MODE=false`**，否则列表只有 1-2 个 B 站频道（排查「频道怎么只剩几个」先看它）
- `api_usage.md`（调用方端点参考）与 README 已按当前代码同步；如再出现冲突，以代码为准。B 站/音乐/自定义流细节以 `BILIBILI_LIVE.md`、`BILIBILI_ROOMS_API.md`、`DOUYIN_LIVE.md`、本文件为准
