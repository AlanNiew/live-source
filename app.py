"""Flask 应用工厂与全部路由（薄层，业务逻辑在 core/ 与 monitoring/）"""

import datetime
import os
import time
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, Response, abort, jsonify, request as flask_request, send_file
from flask_caching import Cache

from config import (
    ADMIN_SESSION_HOURS,
    APP_FEATURES,
    APP_VERSION,
    GZ_FILE_PATH,
    SECRET_KEY,
    SESSION_COOKIE_SECURE,
    SESSION_SECRET_KEY,
)
from core.aggregator import AggregatorUtils, register_refresh_callback
from core.bilibili import BilibiliUtils
from core.epg import XmlUtils
from core.hntv_client import CryptoUtils, TokenUtils
from core.music import MusicUtils


def create_app():
    """创建 Flask 应用（含缓存配置与路由）"""
    app = Flask(__name__)
    # session 签名密钥（管理后台登录态）：从 SECRET_KEY 派生的独立密钥，
    # 不与上游 HNTV 签名密钥共用（见 config.SESSION_SECRET_KEY 注释）
    app.secret_key = SESSION_SECRET_KEY
    # 会话 cookie 加固：禁 JS 读取 + SameSite=Lax（防跨站请求携带登录态）
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    # HTTPS 反代上线后设 SESSION_COOKIE_SECURE=true（.env），Cookie 仅经 TLS 传输
    app.config["SESSION_COOKIE_SECURE"] = SESSION_COOKIE_SECURE
    # 管理会话有效期（登录时 session.permanent=True 生效）
    app.permanent_session_lifetime = datetime.timedelta(hours=ADMIN_SESSION_HOURS)

    # 简单内存缓存（默认 10 分钟）
    app.config["CACHE_TYPE"] = "simple"
    app.config["CACHE_DEFAULT_TIMEOUT"] = 600
    cache = Cache(app)

    # 管理 API（session 鉴权）；注入缓存实例供配置变更后清播放列表缓存
    from admin.api import admin_api as admin_api_bp

    admin_api_bp.cache = cache
    app.register_blueprint(admin_api_bp, url_prefix="/api/admin")

    # 每次聚合落盘后清播放列表缓存（定时/手动刷新统一），
    # 避免配置变更后聚合完成前被请求重新缓存旧内容、再挡 10 分钟
    if not getattr(admin_api_bp, "_refresh_cb_registered", False):
        register_refresh_callback(lambda: cache.delete("transList2M3U"))
        admin_api_bp._refresh_cb_registered = True

    # 管理后台页面（/admin/*，与 API 共用 session）
    from admin.web import admin_web as admin_web_bp

    app.register_blueprint(admin_web_bp, url_prefix="/admin")

    @cache.cached(timeout=600, key_prefix="transList2M3U")
    def trans_list_to_m3u_cached():
        """直播列表（带 10 分钟缓存；底层已读磁盘聚合缓存，开销极小）"""
        return AggregatorUtils.trans_list_to_m3u()

    @app.route("/api/proxy", methods=["GET"])
    def proxy_api():
        """API 代理端点（需 Bearer token），封装 HNTV 官方直播列表"""
        token = _extract_token()
        if not token or not TokenUtils.verify_token(token):
            abort(401, description="Missing or invalid token")

        try:
            from core.hntv_client import ApiUtils

            response = ApiUtils.get_hntv_live_list()
            return jsonify(
                {
                    "status": "success",
                    "data": response.json(),
                    "status_code": response.status_code,
                }
            )
        except Exception as e:
            return jsonify({"status": "error", "message": str(e)}), 500

    @app.route("/api/generate-sign", methods=["GET"])
    def generate_sign():
        """生成上游签名端点（需 Bearer token）"""
        token = _extract_token()
        if not token or not TokenUtils.verify_token(token):
            abort(401, description="Missing or invalid token")

        try:
            timestamp = str(int(time.time()))
            sign = CryptoUtils.calculate_sha256_with_timestamp(SECRET_KEY, timestamp)
            return jsonify({"timestamp": timestamp, "sign": sign})
        except Exception as e:
            return jsonify({"status": "error", "message": str(e)}), 500

    @app.route("/api/live.m3u8", methods=["GET"])
    def generate_m3u():
        """生成 M3U 格式的直播列表（多源聚合结果）"""
        try:
            m3u_content = trans_list_to_m3u_cached()
            return m3u_content, 200, {"Content-Type": "application/x-mpegURL"}
        except Exception as e:
            return (
                f"#EXTM3U\n# Error: {str(e)}",
                500,
                {"Content-Type": "application/x-mpegURL"},
            )

    @app.route("/api/live.xml", methods=["GET"])
    def generate_xml():
        """生成 EPG XML 节目单（读磁盘缓存，每天 02:30 刷新）"""
        try:
            xml_content = XmlUtils.trans_list_to_xml()
            return xml_content, 200, {"Content-Type": "application/xml"}
        except Exception as e:
            return (
                f'<?xml version="1.0" encoding="UTF-8"?>\n<error>{str(e)}</error>',
                500,
                {"Content-Type": "application/xml"},
            )

    @app.route("/api/live.xml.gz", methods=["GET"])
    def generate_compressed_xml():
        """生成压缩的 EPG XML（文件不存在才现场生成）"""
        try:
            if not os.path.exists(GZ_FILE_PATH):
                XmlUtils.get_and_save_xml_data()
            return send_file(
                GZ_FILE_PATH,
                as_attachment=True,
                download_name="live.xml.gz",
                mimetype="application/gzip",
            )
        except Exception as e:
            return (
                f'<?xml version="1.0" encoding="UTF-8"?>\n<error>{str(e)}</error>',
                500,
                {"Content-Type": "application/xml"},
            )

    # ------------------------------------------------------------ B站直播

    @app.route("/api/bilibili/<int:room_id>/live.m3u8", methods=["GET"])
    def bilibili_live_m3u8(room_id):
        """
        B 站直播代理 m3u8：解析房间流地址并把分片重写为本服务代理地址
        （播放器只认本服务，直连原始地址会因防盗链 403）
        """
        try:
            # 用当前请求的 Host 生成代理基础地址（自动适配任意部署方式）
            public_base = flask_request.host_url.rstrip("/")
            content = BilibiliUtils.build_proxied_m3u8(room_id, public_base)
            if content is None:
                return (
                    "#EXTM3U\n# Error: 解析B站流地址失败（房间不存在或未开播）\n",
                    404,
                    {"Content-Type": "application/x-mpegURL"},
                )
            return content, 200, {"Content-Type": "application/x-mpegURL"}
        except Exception as e:
            return (
                f"#EXTM3U\n# Error: {str(e)}\n",
                500,
                {"Content-Type": "application/x-mpegURL"},
            )

    @app.route("/api/bilibili/<int:room_id>/seg/<path:seg_path>", methods=["GET"])
    def bilibili_segment(room_id, seg_path):
        """B 站直播分片反代：带 Referer/UA 向 B 站 CDN 即时转拉（HLS 滑动窗口）"""
        status, headers, stream = BilibiliUtils.proxy_segment(room_id, seg_path)
        if headers is None:
            return (
                f"Error: 分片拉取失败（HTTP {status}）",
                404 if status == 404 else 500,
            )
        return Response(stream, status=status, headers=headers)

    @app.route("/api/bilibili/<int:room_id>/status", methods=["GET"])
    def bilibili_status(room_id):
        """
        B 站直播房间状态（聚合/探测判断用，无鉴权）：
        playUrl 解析出的地址不代表在播（未开播房间也会返回），
        以实测拉取 m3u8 主清单 200 为"在播"判定
        """
        try:
            live = BilibiliUtils.is_live(room_id)
            return jsonify(
                {
                    "room_id": room_id,
                    "live": live,
                    "playable": live,
                }
            )
        except Exception as e:
            return jsonify({"room_id": room_id, "live": False, "error": str(e)})

    @app.route("/api/bilibili/rooms", methods=["GET", "POST"])
    def bilibili_rooms():
        """
        B 站直播频道管理：
        - GET（无鉴权）：列出全部频道（静态+动态），默认附带实时开播状态（并发探测）
        - POST（需 token）：动态添加频道 body={"name":"XX","room_id":123}，立即异步刷新
        """
        if flask_request.method == "GET":
            rooms = AggregatorUtils.list_bilibili_rooms()
            if rooms:
                # 并发实测开播状态（is_live 内部有 playUrl 缓存，主清单请求很小）
                with ThreadPoolExecutor(max_workers=min(5, len(rooms))) as executor:
                    lives = list(
                        executor.map(
                            lambda r: BilibiliUtils.is_live(r["room_id"]), rooms
                        )
                    )
                for item, live in zip(rooms, lives):
                    item["live"] = live
            return jsonify({"rooms": rooms})

        # POST：需鉴权
        token = _extract_token()
        if not token or not TokenUtils.verify_token(token):
            abort(401, description="Missing or invalid token")

        data = flask_request.get_json(silent=True) or {}
        room_id = data.get("room_id")
        name = (data.get("name") or "").strip()

        # 校验：room_id 必须正整数
        if not isinstance(room_id, int) or room_id <= 0:
            return jsonify({"error": "room_id 必须为正整数"}), 400
        if not name:
            name = f"房间{room_id}"

        # 写入动态列表 + 触发异步刷新 + 清 10 分钟缓存
        try:
            rooms = BilibiliUtils.add_custom_room(name, room_id)
            AggregatorUtils.request_async_refresh()
            cache.delete("transList2M3U")
            return jsonify(
                {
                    "status": "success",
                    "message": f"已添加频道 {name}（room={room_id}），正在后台刷新列表",
                    "rooms": rooms,
                }
            )
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.route("/api/bilibili/rooms/<int:room_id>", methods=["DELETE"])
    def bilibili_delete_room(room_id):
        """删除动态添加的频道（需 token），立即异步刷新"""
        token = _extract_token()
        if not token or not TokenUtils.verify_token(token):
            abort(401, description="Missing or invalid token")

        try:
            removed, rooms = BilibiliUtils.remove_custom_room(room_id)
            if not removed:
                return jsonify({"error": f"房间 {room_id} 不在动态列表中"}), 404
            AggregatorUtils.request_async_refresh()
            cache.delete("transList2M3U")
            return jsonify(
                {
                    "status": "success",
                    "message": f"已删除房间 {room_id}",
                    "rooms": rooms,
                }
            )
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    # ------------------------------------------------------------ 音乐

    @app.route("/api/music/playlists", methods=["GET"])
    def music_playlists():
        """歌单列表（无鉴权）：后台维护的歌单 + 缓存的封面/曲目数/简介/创建者"""
        return jsonify({"playlists": MusicUtils.list_playlists_detailed()})

    @app.route("/api/music/playlist", methods=["GET"])
    def music_playlist_detail():
        """歌单详情（无鉴权）：?id=&pageNum=&pageSize= 转发上游，返回歌单信息+歌曲分页"""
        playlist_id = flask_request.args.get("id", "").strip()
        if not playlist_id:
            return jsonify({"error": "缺少歌单 id 参数"}), 400
        try:
            page_num = int(flask_request.args.get("pageNum", 1))
            page_size = int(flask_request.args.get("pageSize", 50))
        except ValueError:
            return jsonify({"error": "pageNum/pageSize 必须为整数"}), 400
        page_num = max(1, page_num)
        page_size = min(max(1, page_size), 100)

        code, message, data = MusicUtils.playlist_detail(
            playlist_id, page_num, page_size
        )
        if code != 200 or data is None:
            return jsonify({"error": f"获取歌单失败（code={code} {message}）"}), 502
        return jsonify({"data": data})

    @app.route("/api/music/search", methods=["GET"])
    def music_search():
        """搜索歌曲（无鉴权）：?keyword=&limit= 转发上游"""
        keyword = (flask_request.args.get("keyword") or "").strip()
        if not keyword:
            return jsonify({"error": "缺少 keyword 参数"}), 400
        try:
            limit = int(flask_request.args.get("limit", 10))
        except ValueError:
            return jsonify({"error": "limit 必须为整数"}), 400
        limit = min(max(1, limit), 50)

        code, message, data = MusicUtils.search(keyword, limit)
        if code != 200 or data is None:
            return jsonify({"error": f"搜索失败（code={code} {message}）"}), 502
        return jsonify({"tracks": data})

    @app.route("/api/music/play", methods=["GET"])
    def music_play():
        """获取歌曲播放地址（无鉴权）：?id=&level= 转发上游，data.url 为网易 CDN 直链"""
        music_id = flask_request.args.get("id", "").strip()
        if not music_id:
            return jsonify({"error": "缺少歌曲 id 参数"}), 400
        level = flask_request.args.get("level", "exhigh")

        code, message, data = MusicUtils.player_url(music_id, level)
        if code != 200 or not data or not data.get("url"):
            return jsonify({"error": f"获取播放地址失败（code={code} {message}）"}), 502
        return jsonify({"url": data["url"], "level": level})

    @app.route("/api/music/lyrics", methods=["GET"])
    def music_lyrics():
        """获取歌词（无鉴权）：?id= 转发上游（第一期客户端未展示，预留）"""
        music_id = flask_request.args.get("id", "").strip()
        if not music_id:
            return jsonify({"error": "缺少歌曲 id 参数"}), 400

        code, message, data = MusicUtils.lyrics(music_id)
        if code != 200 or data is None:
            return jsonify({"error": f"获取歌词失败（code={code} {message}）"}), 502
        return jsonify({"data": data})

    @app.route("/api/music/playlists", methods=["POST"])
    def music_add_playlist():
        """动态添加歌单（需 token）：body={"id":"123456","name":"可选"}，立即生效"""
        token = _extract_token()
        if not token or not TokenUtils.verify_token(token):
            abort(401, description="Missing or invalid token")

        data = flask_request.get_json(silent=True) or {}
        playlist_id = (data.get("id") or "").strip()
        name = (data.get("name") or "").strip()

        if not playlist_id.isdigit():
            return jsonify({"error": "歌单 id 必须为纯数字"}), 400

        try:
            playlists = MusicUtils.add_playlist(playlist_id, name or None)
            return jsonify(
                {
                    "status": "success",
                    "message": f"已添加歌单（id={playlist_id}）",
                    "playlists": playlists,
                }
            )
        except ValueError as e:
            return jsonify({"error": str(e)}), 404
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.route("/api/music/playlists/<playlist_id>", methods=["DELETE"])
    def music_delete_playlist(playlist_id):
        """删除动态歌单（需 token）；静态配置里的歌单不受影响"""
        token = _extract_token()
        if not token or not TokenUtils.verify_token(token):
            abort(401, description="Missing or invalid token")

        try:
            removed, playlists = MusicUtils.remove_playlist(playlist_id)
            if not removed:
                return jsonify({"error": f"歌单 {playlist_id} 不在动态列表中"}), 404
            return jsonify(
                {
                    "status": "success",
                    "message": f"已删除歌单 {playlist_id}",
                    "playlists": playlists,
                }
            )
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.route("/health", methods=["GET"])
    def health_check():
        """健康检查端点（无认证）；带版本与功能清单，便于核对线上镜像是否为最新"""
        return jsonify(
            {"status": "healthy", "version": APP_VERSION, "features": APP_FEATURES}
        )

    return app


def _extract_token():
    """从请求头或查询参数中提取 Bearer token"""
    token = flask_request.headers.get("Authorization") or flask_request.args.get(
        "token"
    )
    if token:
        token = token.replace("Bearer ", "")
    return token or None
