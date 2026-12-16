"""全局配置：环境变量与常量集中管理

所有模块统一 from config import ...，避免常量散落各处。
环境变量在模块加载时读取一次（load_dotenv 唯一入口）。
"""

import datetime
import hashlib
import os
import re

from dotenv import load_dotenv

# 加载环境变量（全项目唯一入口；容器部署由 docker --env-file 注入，
# 本地开发读取工作目录 .env 文件）
load_dotenv()

# ---------------------------------------------------------------- 时区
# GMT+8 时区：所有日期/定时/EPG 时间戳均按此处理，不依赖容器时区
GMT8 = datetime.timezone(datetime.timedelta(hours=8))

# ---------------------------------------------------------------- 版本
# 服务版本标识：/health 会返回，用于快速确认「线上跑的到底是哪一版镜像」
# （浏览器页面比后端新时 API 会 404，页面表现为一直加载）
APP_VERSION = os.environ.get("APP_VERSION", "2026.12.16-iptv")
# 已上线的功能清单（/health 返回，便于确认部署是否包含音乐等新模块）
# multiline：/api/live.m3u8 同名频道输出多线路（客户端自动换线），2026-12-16 起
APP_FEATURES = ["music", "bilibili", "admin", "custom", "multiline"]

# ---------------------------------------------------------------- 认证
# API 令牌（弱默认值兜底，生产必须显式覆盖）
API_TOKEN = os.environ.get("API_TOKEN", "hntv-secret-token-2025")
# 上游 HNTV API 签名密钥（弱默认值兜底；main.py 旧硬编码已迁至此处）
SECRET_KEY = os.environ.get("HNTV_SECRET_KEY", "6ca114a836ac7d73")

# 上游 HNTV 请求超时（秒）：全部 hntv_client 外呼必须带超时。
# 无超时的 requests 在对端黑洞（连接后不回包）时会无限挂起——这些调用
# 位于聚合锁内与 EPG 每频道循环里，一次挂起会冻死整个聚合/EPG 刷新。
HNTV_REQUEST_TIMEOUT = int(os.environ.get("HNTV_REQUEST_TIMEOUT", "15"))

# Flask session 签名密钥：从 SECRET_KEY 派生，与上游 HNTV 签名密钥职责分离。
# 不能直接用 SECRET_KEY 当 session 密钥：其弱默认值写在仓库里是公开的，
# 一旦 .env 注入失败，任何人都能用公开值伪造管理后台的登录 cookie。
# 注意：SECRET_KEY 变更会使派生密钥随之变化，已有登录会话失效（重新登录即可）。
SESSION_SECRET_KEY = hashlib.sha256(
    ("hntv-api-session-sign:" + SECRET_KEY).encode("utf-8")
).hexdigest()

# ---------------------------------------------------------------- 路径
# 磁盘缓存目录与文件（全部自动创建）
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
XML_DATA_DIR = os.path.join(BASE_DIR, "xml_data")
XML_FILE_PATH = os.path.join(XML_DATA_DIR, "live.xml")
GZ_FILE_PATH = os.path.join(XML_DATA_DIR, "live.xml.gz")
AGGREGATED_M3U_PATH = os.path.join(XML_DATA_DIR, "aggregated.m3u")
STREAM_FAILURES_PATH = os.path.join(XML_DATA_DIR, "stream_failures.json")
# 调度单实例锁文件：保证 XML/聚合/监控线程全容器只跑一份（core/proc_lock.py，
# 进程退出锁自动释放；文件内容仅为持有者 PID 信息，可随时删）
SCHEDULER_LOCK_PATH = os.path.join(XML_DATA_DIR, "scheduler.lock")
# 聚合缓存版本标记：APP_VERSION 变化时启动自动清除聚合缓存三件套
# （aggregated.m3u / public_channels.json / stream_failures.json），
# 替代「改完逻辑手动删缓存」的运维约定
CACHE_VERSION_PATH = os.path.join(XML_DATA_DIR, "cache_version.txt")
# 公开源过滤+探测后的频道缓存（官方源 1h 高频刷新时复用，避免频繁拉公开源与重复探测）
PUBLIC_CHANNELS_CACHE_PATH = os.path.join(XML_DATA_DIR, "public_channels.json")
# 邮件告警模板路径；发送实现已移入 mail_assistant/ 包（原 email/ 目录
# 与标准库同名冲突，已改名拆雷），可正常 import，无需路径加载
EMAIL_TEMPLATE_PATH = os.path.join(BASE_DIR, "templates", "email_alert.html")

# ---------------------------------------------------------------- 聚合
# 公开 m3u 源列表（五个源互补）：
# - iptv-org：央视全（17个），但卫视多为运营商内网IP，公网可达性差
# - hujingguang：卫视用电视台自有域名，但多为短时效防盗链签名
# - wwb521：卫视大台齐全（cztv 阿里云/bestv 百视通/mgtv 芒果 CDN），
#   实测公网可达率约 38%；走 jsdelivr CDN 拉取（raw.githubusercontent 国内不稳定）
# - vbskycn：每天 ~6h 自动更新、国内自有域名直连；实测（2026-12-10）经本项目过滤
#   产出 22 个去重频道（19 卫视为主），全量探测 16/22 真流可达，
#   不可达者由两轮淘汰自动丢弃；CCTV 主流台基本没有，价值在卫视补充。
#   直连域名有间歇抖动（SSL EOF，重试 1~2 次即恢复），故直连与 jsdelivr 镜像
#   双路互补；rank_public 会把两路的同 URL 频道去重，不浪费探测次数
# 注：另评估过 Guovin/iptv-api——旧输出链接（gd 分支 output/，jsdelivr 396KB/1619 条目）
# 已于 2026-08-27 停更勿用；Pages 新地址 https://guovin.github.io/iptv-api/result.m3u
# 实测可达但只有央视 18 个频道（多路备选，卫视 0 个），与现有三源高度重叠、无独家频道（57 -> 57），
# 故不默认接入；需要冗余备选时在管理后台「源管理」手动添加，且必须用 Pages 新地址。
PUBLIC_M3U_SOURCES = [
    "https://iptv-org.github.io/iptv/countries/cn.m3u",
    "https://raw.githubusercontent.com/hujingguang/ChinaIPTV/main/cnTV_AutoUpdate.m3u8",
    "https://cdn.jsdelivr.net/gh/wwb521/live@main/tv.m3u",
    "https://live.zbds.top/tv/iptv4.m3u",
    "https://cdn.jsdelivr.net/gh/vbskycn/iptv@master/tv/iptv4.m3u",
]

# 同台多来源择优时，静态评分最高的地址不可达则继续试下一路（最多 N 路）；
# 全部不可达才退回静态最优，交给 filter_unreachable 的两轮淘汰兜底。
# 实测（2026-12）三源合并后 170 条候选里有 14 台「首选地址已失效、备选还能播」，
# 只按地址评分选会让这些频道整台消失（CCTV-5/5+ 就是因此长期缺台）。
# 深度定为 7：2026-12-11 生产实测死链会占满 top-3（tvbox6 停靠域名拿 3 分、
# 74.91 尸链带分辨率标注压位），活链最深压到 #7（CCTV-6）；窗口加深后聚合
# 单轮耗时增幅可控（命不中的多为死链，每条至多 STREAM_PROBE_TIMEOUT 秒）。
# 支持环境变量覆盖，线上调参不必重建镜像。
PUBLIC_SELECT_PROBE_TRIES = int(os.environ.get("PUBLIC_SELECT_PROBE_TRIES", "7"))

# ---------------------------------------------------------------- 多线路（客户端自动换线）
# 播放端 mytv-android 的 M3U 解析会把「同名 #EXTINF」合并成一个频道的 urlList，
# 播放错误/二次断流时自动切换到下一路，并记忆可播域名（见客户端
# M3uIptvParser / LineSwitchingPolicy）。旧版 /api/live.m3u8 每台只输出一条地址，
# 客户端多线路能力形同虚设：一旦选中的是死链/抖动链（CCTV-1 的 107.150 中转），
# 就会一直报 ERROR_CODE_IO_NETWORK_CONNECTION_FAILED(2001) 直到下一轮聚合。
# 现在每个公开频道输出多行：选中地址在首位，其余为聚合时实测可达的备选线路。
STREAM_LINE_MAX = int(os.environ.get("STREAM_LINE_MAX", "5"))  # 每台最多输出 N 路
STREAM_LINE_PROBE_MAX = int(os.environ.get("STREAM_LINE_PROBE_MAX", "6"))  # 每台最多探测 N 路候选
STREAM_LINE_PROBE_TIMEOUT = float(os.environ.get("STREAM_LINE_PROBE_TIMEOUT", "4"))  # 备选线路探测超时（秒）

# ---------------------------------------------------------------- 内置兜底频道 + 首选链路
# 2026-12-16 生产排查（用户反馈 CCTV-1 播放失败/卡住/网络超时）：
# 部署列表把 CCTV-1 指向 107.150.60.122 境外中转，该中转连接被重置（开发机 0/5、
# 上海生产机 0/3）；107.150/63.141/74.91 等免费中转存在分钟级抖动，124.165 等
# txiptv 节点虽可达但吞吐不足（5.5MB/5s 的 1080p 流需 ~1.1MB/s，实测 0.25~0.29MB/s
# 会卡顿）。同日逐路「抓帧核实内容 + 生产机测速」后改为下述首选链路：
# - bfgd（120.76.248.139/live/bfgd/ID.m3u8，歌华源，生产机实测 4.8MB/s，
#   近 10 天 356/356 可达）：CCTV-2..15/17/5+ 全量，编号已逐台抓帧确认：
#   61=CCTV2、62=CCTV3、63=CCTV4、64=CCTV5、65=CCTV6、66=CCTV8、67=CCTV13、
#   127=CCTV7、128=CCTV9、129=CCTV10、130=CCTV11、131=CCTV12、132=CCTV14、
#   133=CCTV15、204=CCTV17、246=CCTV5+。
#   ⚠ 公开 m3u 标注为 CCTV1 的 489/484/488 实测分别是 西藏卫视/凤凰资讯/…（抓帧确认），
#   不是 CCTV-1，严禁再当 CCTV-1 使用；bfgd 当前无 CCTV-1/CCTV-16。
# - cmsrict CDN（shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-{N}-HQ/...，
#   2026-12-16 抓帧确认 1/2/5/6/7/10/13/17 内容正确，其余按同规则命名；
#   生产机实测 3.5~4.8MB/s，10s 分片 ~4MB，带宽需求低）：CCTV-1..15、17；
#   5+/16 返回空播放列表（不可用）。
# - txiptv 112.27.5.218:9901（生产机 4.7~5.3MB/s）：槽位 0001..0015=CCTV-1..15、
#   0016=CCTV-5+（抓帧确认 1/2/3/4/7/8/9/10/11/12/15/16；0005/0006/0013/0014
#   当前 404，故不列入）；txiptv 221.7.175.154:8445（10 天 46/46 可达，
#   2.6~2.9MB/s）1000 经抓帧确认 = CCTV-1。
# - cztv channel21=CCTV-13（7~8MB/s）、hebtv cp2=CCTV-14（4.5~18MB/s）保留为首选/备选。
# - CCTV-1 另备 45.192.97.170:8880/play/265867.m3u8 与 122.136.195.178:8085/hls/1，
#   均经抓帧确认是 CCTV-1（生产机 4.7MB/s / 1.85MB/s）。
# - CCTV-16 暂无更快来源，保留 gmxw 169 与 38.75 双路（历史 8/8、23/23 可达）。
# priority：3=首选可信（cmsrict/txiptv/bfgd/cztv/hebtv 等）；2=已验证可用；1=保底；
# 公开源候选默认 0。客户端会优先选择「可播域名记忆」命中的线路，所以抖动/慢源
# （107.150/63.141/124.165/222.169/223.78/38.75 等）不再进入央视线路表，避免被选中。
BUILTIN_CHANNELS = [
    # CCTV-1：cmsrict + 221.7(1000) + 112.27(0001) + 45.192 + 122.136，全部抓帧确认
    {"name": "CCTV-1 综合", "priority": 3,
     "url": "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-1-HQ/G_CCTV-1-HQ.m3u8"},
    {"name": "CCTV-1 综合", "priority": 3,
     "url": "http://221.7.175.154:8445/tsfile/live/1000_1.m3u8?key=txiptv&playlive=1&authid=0"},
    {"name": "CCTV-1 综合", "priority": 3,
     "url": "http://112.27.5.218:9901/tsfile/live/0001_1.m3u8?key=txiptv&playlive=1&authid=0"},
    {"name": "CCTV-1 综合", "priority": 2,
     "url": "http://45.192.97.170:8880/play/265867.m3u8"},
    {"name": "CCTV-1 综合", "priority": 2,
     "url": "http://122.136.195.178:8085/hls/1/index.m3u8"},
    # CCTV-2..15、17：cmsrict 首选 + bfgd / txiptv / 台网直链备选
    {"name": "CCTV-2 财经", "priority": 3,
     "url": "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-2-HQ/G_CCTV-2-HQ.m3u8"},
    {"name": "CCTV-2 财经", "priority": 3,
     "url": "http://120.76.248.139/live/bfgd/4200000061.m3u8"},
    {"name": "CCTV-2 财经", "priority": 3,
     "url": "http://112.27.5.218:9901/tsfile/live/0002_1.m3u8?key=txiptv&playlive=1&authid=0"},
    {"name": "CCTV-3 综艺", "priority": 3,
     "url": "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-3-HQ/G_CCTV-3-HQ.m3u8"},
    {"name": "CCTV-3 综艺", "priority": 3,
     "url": "http://120.76.248.139/live/bfgd/4200000062.m3u8"},
    {"name": "CCTV-3 综艺", "priority": 3,
     "url": "http://112.27.5.218:9901/tsfile/live/0003_1.m3u8?key=txiptv&playlive=1&authid=0"},
    {"name": "CCTV-4 中文国际", "priority": 3,
     "url": "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-4-HQ/G_CCTV-4-HQ.m3u8"},
    {"name": "CCTV-4 中文国际", "priority": 3,
     "url": "http://120.76.248.139/live/bfgd/4200000063.m3u8"},
    {"name": "CCTV-4 中文国际", "priority": 3,
     "url": "http://112.27.5.218:9901/tsfile/live/0004_1.m3u8?key=txiptv&playlive=1&authid=0"},
    {"name": "CCTV-5 体育", "priority": 3,
     "url": "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-5-HQ/G_CCTV-5-HQ.m3u8"},
    {"name": "CCTV-5 体育", "priority": 3,
     "url": "http://120.76.248.139/live/bfgd/4200000064.m3u8"},
    {"name": "CCTV-5+ 体育赛事", "priority": 3,
     "url": "http://120.76.248.139/live/bfgd/4200000246.m3u8"},
    {"name": "CCTV-5+ 体育赛事", "priority": 3,
     "url": "http://112.27.5.218:9901/tsfile/live/0016_1.m3u8?key=txiptv&playlive=1&authid=0"},
    {"name": "CCTV-6 电影", "priority": 3,
     "url": "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-6-HQ/G_CCTV-6-HQ.m3u8"},
    {"name": "CCTV-6 电影", "priority": 3,
     "url": "http://120.76.248.139/live/bfgd/4200000065.m3u8"},
    {"name": "CCTV-7 国防军事", "priority": 3,
     "url": "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-7-HQ/G_CCTV-7-HQ.m3u8"},
    {"name": "CCTV-7 国防军事", "priority": 3,
     "url": "http://120.76.248.139/live/bfgd/4200000127.m3u8"},
    {"name": "CCTV-7 国防军事", "priority": 3,
     "url": "http://112.27.5.218:9901/tsfile/live/0007_1.m3u8?key=txiptv&playlive=1&authid=0"},
    {"name": "CCTV-8 电视剧", "priority": 3,
     "url": "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-8-HQ/G_CCTV-8-HQ.m3u8"},
    {"name": "CCTV-8 电视剧", "priority": 3,
     "url": "http://120.76.248.139/live/bfgd/4200000066.m3u8"},
    {"name": "CCTV-8 电视剧", "priority": 3,
     "url": "http://112.27.5.218:9901/tsfile/live/0008_1.m3u8?key=txiptv&playlive=1&authid=0"},
    {"name": "CCTV-9 纪录", "priority": 3,
     "url": "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-9-HQ/G_CCTV-9-HQ.m3u8"},
    {"name": "CCTV-9 纪录", "priority": 3,
     "url": "http://120.76.248.139/live/bfgd/4200000128.m3u8"},
    {"name": "CCTV-9 纪录", "priority": 3,
     "url": "http://112.27.5.218:9901/tsfile/live/0009_1.m3u8?key=txiptv&playlive=1&authid=0"},
    {"name": "CCTV-10 科教", "priority": 3,
     "url": "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-10-HQ/G_CCTV-10-HQ.m3u8"},
    {"name": "CCTV-10 科教", "priority": 3,
     "url": "http://120.76.248.139/live/bfgd/4200000129.m3u8"},
    {"name": "CCTV-10 科教", "priority": 3,
     "url": "http://112.27.5.218:9901/tsfile/live/0010_1.m3u8?key=txiptv&playlive=1&authid=0"},
    {"name": "CCTV-11 戏曲", "priority": 3,
     "url": "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-11-HQ/G_CCTV-11-HQ.m3u8"},
    {"name": "CCTV-11 戏曲", "priority": 3,
     "url": "http://120.76.248.139/live/bfgd/4200000130.m3u8"},
    {"name": "CCTV-11 戏曲", "priority": 3,
     "url": "http://112.27.5.218:9901/tsfile/live/0011_1.m3u8?key=txiptv&playlive=1&authid=0"},
    {"name": "CCTV-12 社会与法", "priority": 3,
     "url": "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-12-HQ/G_CCTV-12-HQ.m3u8"},
    {"name": "CCTV-12 社会与法", "priority": 3,
     "url": "http://120.76.248.139/live/bfgd/4200000131.m3u8"},
    {"name": "CCTV-12 社会与法", "priority": 3,
     "url": "http://112.27.5.218:9901/tsfile/live/0012_1.m3u8?key=txiptv&playlive=1&authid=0"},
    {"name": "CCTV-13 新闻", "priority": 3,
     "url": "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-13-HQ/G_CCTV-13-HQ.m3u8"},
    {"name": "CCTV-13 新闻", "priority": 3,
     "url": "http://ali-m-l.cztv.com/channels/lantian/channel21/1080p.m3u8"},
    {"name": "CCTV-13 新闻", "priority": 3,
     "url": "http://120.76.248.139/live/bfgd/4200000067.m3u8"},
    {"name": "CCTV-14 少儿", "priority": 3,
     "url": "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-14-HQ/G_CCTV-14-HQ.m3u8"},
    {"name": "CCTV-14 少儿", "priority": 3,
     "url": "https://event.pull.hebtv.com/jishi/cp2.m3u8"},
    {"name": "CCTV-14 少儿", "priority": 3,
     "url": "http://120.76.248.139/live/bfgd/4200000132.m3u8"},
    {"name": "CCTV-15 音乐", "priority": 3,
     "url": "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-15-HQ/G_CCTV-15-HQ.m3u8"},
    {"name": "CCTV-15 音乐", "priority": 3,
     "url": "http://120.76.248.139/live/bfgd/4200000133.m3u8"},
    {"name": "CCTV-15 音乐", "priority": 3,
     "url": "http://112.27.5.218:9901/tsfile/live/0015_1.m3u8?key=txiptv&playlive=1&authid=0"},
    # CCTV-16 暂无更快来源，保留现有两路（历史可达性 8/8、23/23）
    {"name": "CCTV-16 奥林匹克", "priority": 2,
     "url": "http://gmxw.7766.org:808/hls/169/index.m3u8"},
    {"name": "CCTV-16 奥林匹克", "priority": 2,
     "url": "http://38.75.136.137:98/gslb/dsdqbv/cctv16hd.m3u8?auth=test20251009"},
    {"name": "CCTV-17 农业农村", "priority": 3,
     "url": "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-17-HQ/G_CCTV-17-HQ.m3u8"},
    {"name": "CCTV-17 农业农村", "priority": 3,
     "url": "http://120.76.248.139/live/bfgd/4200000204.m3u8"},
]

# 聚合刷新间隔（秒）——公开源部分每 6 小时刷新一次（含探测过滤）
AGGREGATE_REFRESH_INTERVAL = 6 * 60 * 60
# HNTV 官方源刷新间隔（秒）——官方接口签名有效期约 4h，2h 刷新留 2h 余量，保持签名新鲜
OFFICIAL_REFRESH_INTERVAL = 2 * 60 * 60

# 聚合时探测过滤不可达源（连续两轮失败才丢弃，避免源瞬时抖动被误杀）
FILTER_UNREACHABLE = True
STREAM_FAIL_LIMIT = 2  # 连续失败 N 轮才丢弃

# hntv 官方频道的分组名（降级路径与聚合路径共用，避免魔法字符串）
HNTV_GROUP_NAME = "河南卫视"
# 未识别分组时的默认组名
DEFAULT_GROUP_NAME = "其他"

# CCTV 开路频道中文标准名映射（编号 -> 中文副名）
# 依据央视官方频道名；付费/专业频道（台球/高尔夫/风暴等）不在此表，会被过滤掉
CCTV_NAME_MAP = {
    "CCTV-1": "CCTV-1 综合",
    "CCTV-2": "CCTV-2 财经",
    "CCTV-3": "CCTV-3 综艺",
    "CCTV-4": "CCTV-4 中文国际",
    "CCTV-5+": "CCTV-5+ 体育赛事",
    "CCTV-5": "CCTV-5 体育",
    "CCTV-6": "CCTV-6 电影",
    "CCTV-7": "CCTV-7 国防军事",
    "CCTV-8": "CCTV-8 电视剧",
    "CCTV-9": "CCTV-9 纪录",
    "CCTV-10": "CCTV-10 科教",
    "CCTV-11": "CCTV-11 戏曲",
    "CCTV-12": "CCTV-12 社会与法",
    "CCTV-13": "CCTV-13 新闻",
    "CCTV-14": "CCTV-14 少儿",
    "CCTV-15": "CCTV-15 音乐",
    "CCTV-16": "CCTV-16 奥林匹克",
    "CCTV-17": "CCTV-17 农业农村",
    "CCTV-4K": "CCTV-4K 超高清",
}

# 疑似运营商 IPTV 内网 IP 段前缀（公网环境通常不可达），用于地址质量评分。
# 注：112./120./218. 开头实测含公网可达 CDN（112.27.235.94 吉林/120.76.248.139 阿里云/218.84.12.186），
# 已从前缀中移除，避免误伤
CARRIER_IP_PREFIXES = (
    "118.",
    "111.",
    "117.",
    "183.",
    "39.",
    "27.",
    "125.",
    "61.",
    "211.",
    "60.",
    "175.",
)

# 带时效防盗链签名参数的地址（公开源抓取后缓存期间会过期），域名源降 1 分
# 注意：hntv 官方源不参与公开源择优，不受影响
SIGN_PARAM_PAT = re.compile(
    r"[?&](auth_key|authKey|sign|token|wsSecret|wsTime|expire|expires|txSecret|GuardEncType|accountinfo)=",
    re.I,
)

# ---------------------------------------------------------------- B站直播
# B 站直播间列表（默认频道：央视新闻 / 河南卫视 / 中国应急管理）。
# 新增频道格式（两种写法二选一）：
#   {"name": "频道名", "room_id": 房间号}   # 推荐：房间号即直播间网址 live.bilibili.com/<房间号> 的数字
#   {"name": "频道名", "uid": UP主UID}       # 兼容：通过 uid 解析房间号（需查 uid）
# 聚合时判断开播，开播的频道才加入 m3u 列表（地址为本服务的代理 URL，播放器只认本服务）。
# 更推荐用运行时 API 动态添加（POST /api/bilibili/rooms），无需改配置重启。
BILIBILI_ROOMS = [
    {"name": "央视新闻", "uid": 222103174},
]

# B 站直播防盗链：CDN 校验 Referer 与 UA，代理转拉时必须注入
BILIBILI_REFERER = "https://live.bilibili.com/"
BILIBILI_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"

# B 站登录 Cookie（解锁蓝光/原画；留空 = 游客仅 720P）。
# 只需 SESSDATA（实测仅 SESSDATA 即可解锁原画，HttpOnly 需从 DevTools/Network 抓取）。
# 配置在 .env：BILIBILI_COOKIE=SESSDATA=xxx; buvid3=yyy
# 安全：与 API_TOKEN 同等敏感（账号凭据），勿提交、勿打印；cookie 失效自动降级游客画质
BILIBILI_COOKIE = os.environ.get("BILIBILI_COOKIE", "").strip()

# 房间信息/流地址解析的磁盘缓存路径（流地址签名约 4h 过期，缓存设短 TTL 兜底）
BILIBILI_CACHE_PATH = os.path.join(XML_DATA_DIR, "bilibili_rooms.json")
# 运行时动态添加的频道列表（POST /api/bilibili/rooms 写入，重启不丢）。
# 注意：与 BILIBILI_CACHE_PATH 语义不同——那是 uid→room_id 的解析缓存，不要混用
BILIBILI_CUSTOM_ROOMS_PATH = os.path.join(XML_DATA_DIR, "bilibili_custom_rooms.json")
# 流地址解析结果的内存缓存 TTL（秒）：地址带时效签名，过期必须重新解析
BILIBILI_PLAY_CACHE_TTL = 1800

# B 站直播频道所在分组（输出顺序放最后，见 GROUP_ORDER）
BILIBILI_GROUP_NAME = "B站直播"

# 本服务对外基础地址（聚合生成 B 站代理频道 URL 时用）：
# 播放器/盒子必须能访问该地址。容器内默认 localhost 仅开发用，
# 生产部署需通过环境变量覆盖为宿主机映射地址（如 http://服务器IP:15002）
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "http://localhost:5002")

# B 站分片直连模式：True 时主清单由本服务代理重写、分片指向 B 站 CDN 直连
# （省服务器带宽，实测分片无 Referer 也可访问，防盗链只卡主清单）；
# False 时回退全代理（分片也经本服务转发，兼容性兜底，B 站收紧分片防盗链时用）
BILIBILI_DIRECT_SEGMENTS = (
    os.environ.get("BILIBILI_DIRECT_SEGMENTS", "true").lower() == "true"
)

# 自定义流分组名：sources 表 type=custom 的频道（外部工具转流进聚合，如抖音经 streamlink 转 HLS）
CUSTOM_GROUP_NAME = "自定义"
# 分组顺序：河南卫视（hntv官方）-> 央视 -> 卫视 -> 自定义（外部转流）-> B站直播，其余兜底
GROUP_ORDER = {
    HNTV_GROUP_NAME: 0,
    "央视": 1,
    "卫视": 2,
    CUSTOM_GROUP_NAME: 3,
    BILIBILI_GROUP_NAME: 4,
}

# 卫视频道组内固定排序名录（一线台在前，名录外的按名称码点排在名录之后）。
# 这是输出顺序的强制规则：聚合输出的分组顺序用 GROUP_ORDER、组内顺序用
# aggregator:channel_sort_rank，任何来源、任何刷新轮次都必须一致，
# 否则播放器里的节目单看起来杂乱无章
SATELLITE_ORDER = [
    "湖南卫视", "浙江卫视", "东方卫视", "江苏卫视", "北京卫视", "广东卫视",
    "山东卫视", "深圳卫视", "天津卫视", "安徽卫视", "江西卫视", "湖北卫视",
    "河南卫视", "重庆卫视", "四川卫视", "贵州卫视", "云南卫视", "辽宁卫视",
    "吉林卫视", "黑龙江卫视", "陕西卫视", "甘肃卫视", "青海卫视", "新疆卫视",
    "宁夏卫视", "内蒙古卫视", "广西卫视", "海南卫视", "河北卫视", "山西卫视",
    "东南卫视", "海峡卫视", "三沙卫视", "延边卫视", "安多卫视", "大湾区卫视",
    "西藏卫视", "康巴卫视", "兵团卫视",
]

# B 站直播测试模式：开启时聚合跳过 hntv 官方源与公开源拉取，只收集 B 站直播频道
# （测试 B 站接入期间启用，避免每次启动拉公开源+探测 70 频道拖慢重启；
# 正式使用设 BILIBILI_ONLY_MODE=false 恢复完整聚合）
BILIBILI_ONLY_MODE = os.environ.get("BILIBILI_ONLY_MODE", "true").lower() == "true"

# ---------------------------------------------------------------- 音乐
# ge-whale-music 网易云接口服务地址（自建服务，负责搜索/歌单/播放地址/歌词）。
# 生产通过 IP 访问：域名可能失效，默认走 http://60.204.147.98:15001
MUSIC_API_BASE = os.environ.get("MUSIC_API_BASE", "http://60.204.147.98:15001").rstrip(
    "/"
)
# 请求上游超时（秒）
MUSIC_REQUEST_TIMEOUT = 15

# 共用会员账号 cookie 的加密密钥（32 字节以上任意字符串，来自 .env）。
# 为空时后台不允许保存 cookie；密文落 admin.db 的 music_account 表，密钥绝不落库。
MUSIC_COOKIE_SECRET = os.environ.get("MUSIC_COOKIE_SECRET", "").strip()

# 共享账号 cookie 最长 12 小时强制重新登录一次（上游 Redis 映射 30 天过期，
# 这里更保守，避免掉登录导致会员歌大面积失败）
MUSIC_LOGIN_REFRESH_SECONDS = 12 * 3600

# 默认内置歌单（[{id, name}]；运行时可用管理 API 动态增删，存 music_playlists.json，
# 两处合并去重，与 B 站房间的"静态配置+动态 json"模式一致）
MUSIC_PLAYLISTS = []
# 运行时动态歌单列表文件（POST /api/music/playlists 写入，重启不丢）
MUSIC_PLAYLISTS_PATH = os.path.join(XML_DATA_DIR, "music_playlists.json")

# ---------------------------------------------------------------- 管理后台
# 管理界面/管理 API 的登录密码（session 鉴权；留空 = 禁用管理功能，安全默认）
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "").strip()
# 管理会话安全（上线加固）：
# - SESSION_COOKIE_SECURE：nginx 反代 + HTTPS 后设为 true，会话 Cookie 仅经 TLS 传输
# - ADMIN_SESSION_HOURS：登录会话有效期（小时，登录时 session.permanent=True 生效）
# - 登录防爆破：连续失败 ADMIN_LOGIN_MAX_FAILURES 次锁定 ADMIN_LOGIN_LOCKOUT_SECONDS 秒
SESSION_COOKIE_SECURE = (
    os.environ.get("SESSION_COOKIE_SECURE", "false").lower() == "true"
)
ADMIN_SESSION_HOURS = int(os.environ.get("ADMIN_SESSION_HOURS", "12"))
ADMIN_LOGIN_MAX_FAILURES = int(os.environ.get("ADMIN_LOGIN_MAX_FAILURES", "5"))
ADMIN_LOGIN_LOCKOUT_SECONDS = int(os.environ.get("ADMIN_LOGIN_LOCKOUT_SECONDS", "300"))
# 管理数据 SQLite 单文件（源配置/频道覆盖/监控历史/日志）
ADMIN_DB_PATH = os.environ.get("ADMIN_DB_PATH", os.path.join(XML_DATA_DIR, "admin.db"))
# 滚动日志文件路径（logging 双 handler：文件 + SQLite logs 表）
LOG_FILE_PATH = os.environ.get("LOG_FILE_PATH", os.path.join(XML_DATA_DIR, "app.log"))
# 历史数据保留上限（清理策略，防 DB 无限膨胀）
MONITOR_HISTORY_KEEP = int(
    os.environ.get("MONITOR_HISTORY_KEEP", "500")
)  # 常规检测轮数
# 流探测条数：30 分钟一轮 × 约 70 频道 ≈ 3400 条/天，20000 约保留 6 天
STREAM_HISTORY_KEEP = int(os.environ.get("STREAM_HISTORY_KEEP", "20000"))
LOG_KEEP_DAYS = int(os.environ.get("LOG_KEEP_DAYS", "7"))  # 日志保留天数
# 管理 API 列表分页：每页条数上限（超出截断）
MAX_PAGE_SIZE = 200
# 频道覆盖层内存缓存 TTL（秒）：聚合/频道列表查询覆盖配置的缓存时长
CHANNEL_OVERRIDE_CACHE_TTL = 60

# ---------------------------------------------------------------- 监控
# 检测目标（monitor 跑在 api 容器内部，自检用容器内端口 5002；
# 宿主机映射端口 15002 在容器内连不上。若未来加 nginx 反代，用环境变量覆盖）
HEALTH_URL = os.environ.get("MONITOR_HEALTH_URL", "http://localhost:5002/health")
M3U_URL = os.environ.get("MONITOR_M3U_URL", "http://localhost:5002/api/live.m3u8")
EPG_URL = os.environ.get("MONITOR_EPG_URL", "http://localhost:5002/api/live.xml.gz")

# 频道数低于此值视为异常（正常约 70；公开源全挂只剩 hntv 时约 15，30 居中可捕获此隐蔽故障）
# B 站测试模式（BILIBILI_ONLY_MODE=true）下列表只有 1-2 个频道，自动用低阈值 1 避免误报；
# 仍可用环境变量 MIN_CHANNEL_COUNT 显式覆盖
MIN_CHANNEL_COUNT = int(
    os.environ.get("MIN_CHANNEL_COUNT", "1" if BILIBILI_ONLY_MODE else "30")
)

# 检测时段（GMT+8）：仅 8:00 - 24:00 检测，0:00-7:59 不检测（不消耗流量/不打扰）
CHECK_WINDOW_START_HOUR = 8  # 开始（含）
CHECK_WINDOW_END_HOUR = 24  # 结束（不含）

CHECK_INTERVAL = 600  # 健康检测间隔（秒），10 分钟一轮
STARTUP_DELAY = 90  # 首次检测延迟（秒）：等聚合任务跑完首次，避免启动初期误报

# EPG 缓存最大允许未刷新时长（小时）：每天 02:30 刷新一次，正常最大间隔约 24.5h，
# 阈值放宽到 26h；EPG 拉取失败时旧文件被保留（epg.py 不覆盖），超龄即视为节目单
# 失效——「陈旧的 EPG」对用户等于没有节目单，不能只查「非空」
EPG_STALE_HOURS = int(os.environ.get("EPG_STALE_HOURS", "26"))

# 流地址可达性检测（低频全量探测）配置
STREAM_CHECK_INTERVAL = 1800  # 全量流探测间隔（秒），30 分钟一轮
STREAM_CHECK_CONCURRENCY = 10  # 并发探测数
STREAM_PROBE_TIMEOUT = 8  # 单流探测超时（秒）
STREAM_USER_AGENT = "hntv-api-monitor"  # 监控探测 UA
STREAM_PROBE_UA_LOOSE = (
    "hntv-api-aggregator"  # 聚合过滤探测 UA（与监控区分，避免源端拒答差异）
)

# 分组可达率阈值（按用户对分组的重要性分级）：
# - 河南卫视（官方源，权重最高）：低于 90% 告警
# - 央视（iptv-org 源，稳定）：低于 80% 告警
# - 地方卫视（免费源，可达率天然低）：低于 20% 才告警
GROUP_HEALTH_RATIOS = {
    "河南卫视": 0.9,
    "央视": 0.8,
    "卫视": 0.2,
}
DEFAULT_GROUP_RATIO = 0.5  # 未配置分组的兜底阈值

# 参与邮件告警的分组：卫视组健康率低是常态，只检测并在日志展示，不触发告警邮件
ALERT_GROUPS = ("河南卫视", "央视")
