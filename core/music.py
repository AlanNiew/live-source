"""音乐接入：ge-whale-music 网易云接口代理 + 歌单管理 + 公用会员账号

用户自建网易云接口服务（ge-whale-music，见 MUSIC_API_BASE）提供
搜索 / 歌曲详情 / 歌单分页 / 播放地址 / 歌词 等能力。本模块把它收敛成
hntv-api 的 /api/music/* 端点，客户端（mytv-android 音乐模块）只认本服务。

设计要点：
1. 纯元数据转发：播放地址是网易 CDN 直链（.mp3），由播放器直连，
   不经过本服务，不消耗服务器带宽，也不需要流反代
2. 公用会员账号：MUSIC_U 加密落 admin.db（密钥在 .env），上游请求统一带
   Authorization: <token>；cookie/token 绝不下发到客户端
3. 歌单管理：后台 SQLite 为唯一数据源；旧 config + json 仅作首次迁移来源
4. 轻量缓存：上游限流 100 次/分钟/IP，本服务是单一出口，必须做 TTL 缓存
"""

import base64
import hashlib
import json
import os
import threading
import time
import uuid

import requests
from cryptography.fernet import Fernet, InvalidToken

from config import (
    MUSIC_API_BASE,
    MUSIC_COOKIE_SECRET,
    MUSIC_LOGIN_REFRESH_SECONDS,
    MUSIC_PLAYLISTS,
    MUSIC_PLAYLISTS_PATH,
    MUSIC_REQUEST_TIMEOUT,
)
from core.logger import get_logger

_logger = get_logger("music")

# 歌单 json 写锁（兼容未初始化管理库的场景）
_playlists_lock = threading.Lock()
# 上游调用缓存：{key: (expire_ts, (code, message, data))}
_cache = {}
_cache_lock = threading.RLock()
# 共享账号登录状态（单 worker 内存态，gunicorn workers=1）
_login_state = {"stamp": None, "at": 0.0, "ok": False}


class MusicUtils:
    """音乐接口工具类（上游转发 / 共享账号 / 歌单管理）"""

    # ------------------------------------------------------------ 加密与账号

    @staticmethod
    def _fernet():
        """cookie 加密器；未配置 MUSIC_COOKIE_SECRET 返回 None（后台禁止保存）"""
        if not MUSIC_COOKIE_SECRET:
            return None
        key = base64.urlsafe_b64encode(
            hashlib.sha256(MUSIC_COOKIE_SECRET.encode()).digest()
        )
        return Fernet(key)

    @staticmethod
    def _account_db():
        """延迟导入 admin.db（叶子模块，避免导入环）；管理库未初始化返回 None"""
        try:
            from admin import db

            return db if db.db_ready() else None
        except Exception:
            return None

    @staticmethod
    def _decrypt_cookie(cipher_text):
        """解密 MUSIC_U；密钥缺失/密文损坏时抛 ValueError（不泄漏原文）"""
        fernet = MusicUtils._fernet()
        if fernet is None:
            raise ValueError("未配置 MUSIC_COOKIE_SECRET，无法使用公用会员账号")
        try:
            return fernet.decrypt(cipher_text.encode()).decode()
        except (InvalidToken, Exception) as e:
            raise ValueError(
                "cookie 解密失败：请确认 MUSIC_COOKIE_SECRET 未变更"
            ) from e

    @staticmethod
    def _auth_headers():
        """上游请求头：带共享 token 才会应用会员 cookie（未配置账号时为空）"""
        db = MusicUtils._account_db()
        account = db.get_music_account() if db else None
        if not account or not account.get("token"):
            return None
        return {"Authorization": account["token"]}

    @staticmethod
    def _ensure_shared_login(force=False):
        """
        确保上游 Redis 存在 token → cookie 映射（30 天过期，本地 12 小时续期）。
        未配置账号/密钥时静默返回 False，不影响普通音乐请求。
        """
        db = MusicUtils._account_db()
        if db is None:
            return False
        account = db.get_music_account()
        if not account:
            return False
        stamp = account.get("updated_at")
        now = time.time()
        if (
            not force
            and _login_state["stamp"] == stamp
            and now - _login_state["at"] < MUSIC_LOGIN_REFRESH_SECONDS
        ):
            return _login_state["ok"]
        try:
            music_u = MusicUtils._decrypt_cookie(account["cookie_enc"])
            response = requests.post(
                f"{MUSIC_API_BASE}/login",
                json={"token": account["token"], "cookies": {"MUSIC_U": music_u}},
                timeout=MUSIC_REQUEST_TIMEOUT,
            )
            code = response.json().get("code", 0) if response.ok else 0
        except Exception as e:
            _logger.warning(f"公用会员账号登录失败: {str(e)}")
            code = 0
        ok = code == 200
        db.update_music_account_status("ok" if ok else "unauthorized")
        _login_state.update({"stamp": stamp, "at": now, "ok": ok})
        return ok

    @staticmethod
    def account_status():
        """管理页展示的账号状态（cookie 只露尾 4 位，token 也只露尾部）"""
        db = MusicUtils._account_db()
        account = db.get_music_account() if db else None
        masked = ""
        if account:
            try:
                music_u = MusicUtils._decrypt_cookie(account["cookie_enc"])
                masked = "****" + music_u[-4:] if len(music_u) >= 4 else "****"
            except ValueError:
                masked = "****（密钥不匹配）"
        return {
            "configured": bool(account),
            "secret_configured": bool(MUSIC_COOKIE_SECRET),
            "cookie_masked": masked,
            "token_hint": ("****" + account["token"][-4:]) if account else "",
            "status": (account or {}).get("status", "unknown"),
            "updated_at": (account or {}).get("updated_at", ""),
        }

    @staticmethod
    def set_account_cookie(music_u):
        """保存公用会员 cookie（加密落库）+ 立即登录上游验证；不写日志"""
        music_u = (music_u or "").strip()
        if not music_u:
            raise ValueError("MUSIC_U 不能为空")
        if MusicUtils._fernet() is None:
            raise ValueError("请先在 .env 配置 MUSIC_COOKIE_SECRET 并重启服务")
        db = MusicUtils._account_db()
        if db is None:
            raise ValueError("管理数据库未初始化，请重启服务")
        account = db.get_music_account() or {}
        token = account.get("token") or str(uuid.uuid4())
        cipher = MusicUtils._fernet().encrypt(music_u.encode()).decode()
        db.set_music_account(token, cipher)
        MusicUtils.clear_cache()
        ok = MusicUtils._ensure_shared_login(force=True)
        return {
            "status": (db.get_music_account() or {}).get("status", "unknown"),
            "message": "保存成功，会员账号已生效"
            if ok
            else "已保存，但上游登录失败（请检查 cookie 是否有效）",
        }

    @staticmethod
    def relogin():
        """强制重新登录（上游 Redis 丢映射时由管理页触发）"""
        if not MusicUtils._ensure_shared_login(force=True):
            raise ValueError("重新登录失败，请检查公用账号 cookie")
        return {"message": "重新登录成功"}

    @staticmethod
    def test_account(song_id):
        """用指定歌曲验证会员是否可用（返回是否拿到播放直链）"""
        if not song_id:
            raise ValueError("请先配置测试歌曲 ID")
        MusicUtils._ensure_shared_login(force=True)
        code, message, data = MusicUtils.player_url(song_id, "exhigh")
        ok = code == 200 and bool((data or {}).get("url"))
        return {
            "ok": ok,
            "message": "会员歌曲可播放" if ok else f"不可播放（code={code} {message}）",
        }

    @staticmethod
    def clear_cache():
        """账号/歌单变更后清空上游结果缓存"""
        with _cache_lock:
            _cache.clear()

    # ------------------------------------------------------------ 请求基础

    @staticmethod
    def _request_get(path, params=None, timeout=MUSIC_REQUEST_TIMEOUT, headers=None):
        """GET 上游 ge-whale-music（统一 Base URL 拼接）"""
        return requests.get(
            f"{MUSIC_API_BASE}{path}", params=params, timeout=timeout, headers=headers
        )

    @staticmethod
    def _request_post(
        path, json_body=None, timeout=MUSIC_REQUEST_TIMEOUT, headers=None
    ):
        """POST 上游 ge-whale-music（歌单详情是 POST）"""
        return requests.post(
            f"{MUSIC_API_BASE}{path}", json=json_body, timeout=timeout, headers=headers
        )

    @staticmethod
    def _parse_response(response):
        """
        解析上游统一响应 {code, message, data}。
        :return: (code, message, data)；网络异常时 code=0, message=异常信息
        """
        try:
            payload = response.json()
        except Exception as e:
            _logger.warning(f"上游 {MUSIC_API_BASE} 响应非 JSON: {str(e)}")
            return 0, "上游响应格式异常", None
        return payload.get("code", 0), payload.get("message", ""), payload.get("data")

    @staticmethod
    def _call(path, params=None, json_body=None, _retry=True):
        """
        统一调用入口：注入共享 token → 请求上游 → 解析响应，网络/JSON 异常兜底。
        :return: (code, message, data)
        """
        if path != "/login":
            MusicUtils._ensure_shared_login()
        headers = MusicUtils._auth_headers()
        try:
            if json_body is not None:
                response = MusicUtils._request_post(
                    path, json_body=json_body, headers=headers
                )
            else:
                response = MusicUtils._request_get(path, params=params, headers=headers)
        except Exception as e:
            _logger.warning(f"请求上游 {MUSIC_API_BASE}{path} 失败: {str(e)}")
            return 0, str(e), None
        code, message, data = MusicUtils._parse_response(response)
        # 会员 token 失效：强制重新登录并重试一次
        if _retry and code in (401, 403):
            MusicUtils._ensure_shared_login(force=True)
            return MusicUtils._call(
                path, params=params, json_body=json_body, _retry=False
            )
        return code, message, data

    @staticmethod
    def _cached(key, ttl, producer):
        """
        轻量 TTL 缓存（只缓存成功结果）。key 含账号 stamp，换 cookie 后自然失效。
        producer: () -> (code, message, data)
        """
        db = MusicUtils._account_db()
        account = db.get_music_account() if db else None
        stamp = (account or {}).get("updated_at") or "anon"
        cache_key = (stamp,) + key
        now = time.time()
        with _cache_lock:
            hit = _cache.get(cache_key)
            if hit and hit[0] > now:
                return hit[1]
        result = producer()
        if result[0] == 200 and result[2] is not None:
            with _cache_lock:
                _cache[cache_key] = (now + ttl, result)
                # 防止缓存无限增长（音乐端点种类很少，简单清理即可）
                if len(_cache) > 500:
                    for k in [k for k, v in _cache.items() if v[0] <= now]:
                        _cache.pop(k, None)
        return result

    # ------------------------------------------------------------ 业务转发

    @staticmethod
    def search(keyword, limit=5):
        """搜索歌曲（GET /search，缓存 5 分钟）→ data 为歌曲列表"""
        return MusicUtils._cached(
            ("search", keyword, limit),
            300,
            lambda: MusicUtils._call(
                "/search", params={"keyword": keyword, "limit": limit}
            ),
        )

    @staticmethod
    def music_detail(music_id):
        """获取单曲详情（GET /music，缓存 10 分钟）→ data 为歌曲 dict"""
        return MusicUtils._cached(
            ("music", str(music_id)),
            600,
            lambda: MusicUtils._call("/music", params={"id": music_id}),
        )

    @staticmethod
    def player_url(music_id, level="exhigh"):
        """获取播放地址（GET /player，缓存 30 秒）→ data 为 {url} 网易 CDN 直链"""
        return MusicUtils._cached(
            ("player", str(music_id), level),
            30,
            lambda: MusicUtils._call(
                "/player", params={"id": music_id, "level": level}
            ),
        )

    @staticmethod
    def playlist_detail(playlist_id, page_num=1, page_size=50):
        """
        获取歌单详情（POST /playlist，缓存 10 分钟）→ data 为
        {playlist: {id,name,coverImgUrl,...}, tracks: [...], pageNum, pageSize, total, pageCount}
        """
        return MusicUtils._cached(
            ("playlist", str(playlist_id), page_num, page_size),
            600,
            lambda: MusicUtils._call(
                "/playlist",
                json_body={
                    "id": str(playlist_id),
                    "pageNum": page_num,
                    "pageSize": page_size,
                },
            ),
        )

    @staticmethod
    def lyrics(music_id):
        """获取歌词（GET /lyrics，缓存 1 天）→ data 为 {lyrics}"""
        return MusicUtils._cached(
            ("lyrics", str(music_id)),
            86400,
            lambda: MusicUtils._call("/lyrics", params={"id": music_id}),
        )

    # ------------------------------------------------------------ 歌单管理

    @staticmethod
    def load_playlists():
        """
        读取旧版运行时动态歌单列表 [{id, name}]（管理库未初始化时的兼容路径）。
        文件不存在或损坏返回空列表
        """
        try:
            if os.path.exists(MUSIC_PLAYLISTS_PATH):
                with open(MUSIC_PLAYLISTS_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return data if isinstance(data, list) else []
        except Exception as e:
            _logger.warning(f"读取音乐动态歌单列表出错: {str(e)}")
        return []

    @staticmethod
    def save_playlists(playlists):
        """保存旧版动态歌单列表（原子写入）"""
        try:
            tmp_path = MUSIC_PLAYLISTS_PATH + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(playlists, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, MUSIC_PLAYLISTS_PATH)
        except Exception as e:
            _logger.warning(f"保存音乐动态歌单列表出错: {str(e)}")

    @staticmethod
    def _legacy_playlists():
        """旧版静态 config + 动态 json 合并去重（动态优先）"""
        merged = {}
        for item in MUSIC_PLAYLISTS:
            pid = str(item.get("id"))
            merged[pid] = {"id": pid, "name": item.get("name") or f"歌单{pid}"}
        for item in MusicUtils.load_playlists():
            pid = str(item.get("id"))
            merged[pid] = {"id": pid, "name": item.get("name") or f"歌单{pid}"}
        return list(merged.values())

    @staticmethod
    def migrate_legacy_playlists():
        """首次部署：把旧静态配置/动态 json 的歌单导入管理库（已存在的不改）"""
        db = MusicUtils._account_db()
        if db is None:
            return 0
        return db.import_legacy_music_playlists(MusicUtils._legacy_playlists())

    @staticmethod
    def list_playlists():
        """汇总歌单列表（兼容旧契约）：管理库优先，无库时回退静态 + 动态 json"""
        db = MusicUtils._account_db()
        rows = db.list_music_playlists() if db else []
        if rows:
            return [{"id": r["id"], "name": r["name"]} for r in rows]
        return MusicUtils._legacy_playlists()

    @staticmethod
    def list_playlists_detailed():
        """
        App 歌单列表：在管理库歌单基础上补充封面/曲目数/简介/创建者。
        元数据从 /playlist?pageSize=1 拉取并走 10 分钟缓存，失败时字段留空，
        保证后台不可达也不会挡住整个列表。
        """
        basic = MusicUtils.list_playlists()
        result = []
        for item in basic:
            row = {
                "id": str(item.get("id")),
                "name": item.get("name") or f"歌单{item.get('id')}",
                "coverUrl": "",
                "trackCount": 0,
                "description": "",
                "creator": "",
            }
            code, _, data = MusicUtils.playlist_detail(
                row["id"], page_num=1, page_size=1
            )
            if code == 200 and data:
                info = data.get("playlist") or {}
                row["coverUrl"] = info.get("coverImgUrl") or ""
                row["trackCount"] = info.get("trackCount") or 0
                row["description"] = info.get("description") or ""
                row["creator"] = info.get("creator") or ""
            result.append(row)
        return result

    @staticmethod
    def add_playlist(playlist_id, name=None):
        """
        添加歌单（管理库优先；兼容旧 json 路径）。
        name 缺省时从上游歌单详情拉取；不存在时抛 ValueError（路由转 404）。
        :return: 添加后的歌单列表 [{id, name}]
        """
        pid = str(playlist_id)
        if not name:
            code, message, data = MusicUtils.playlist_detail(
                pid, page_num=1, page_size=1
            )
            if code != 200 or not data:
                raise ValueError(
                    f"歌单 {pid} 不存在或无法访问（code={code} {message}）"
                )
            name = ((data.get("playlist") or {}).get("name")) or f"歌单{pid}"
        name = name.strip()
        db = MusicUtils._account_db()
        if db:
            if not db.get_music_playlist(pid):
                sort_order = len(db.list_music_playlists(enabled_only=False))
                db.add_music_playlist(pid, name, sort_order=sort_order)
            else:
                db.update_music_playlist(pid, name=name)
            return [
                {"id": r["id"], "name": r["name"]}
                for r in db.list_music_playlists(enabled_only=False)
            ]
        with _playlists_lock:
            playlists = [
                p for p in MusicUtils.load_playlists() if str(p.get("id")) != pid
            ]
            playlists.append({"id": pid, "name": name})
            MusicUtils.save_playlists(playlists)
        return MusicUtils.load_playlists()

    @staticmethod
    def remove_playlist(playlist_id):
        """删除歌单（管理库优先）：返回 (是否删除, 删除后的列表)"""
        pid = str(playlist_id)
        db = MusicUtils._account_db()
        if db:
            removed = db.delete_music_playlist(pid)
            return removed, [
                {"id": r["id"], "name": r["name"]}
                for r in db.list_music_playlists(enabled_only=False)
            ]
        with _playlists_lock:
            playlists = MusicUtils.load_playlists()
            remaining = [p for p in playlists if str(p.get("id")) != pid]
            if len(remaining) == len(playlists):
                return False, playlists
            MusicUtils.save_playlists(remaining)
        return True, MusicUtils.load_playlists()
