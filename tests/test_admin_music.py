"""音乐后台管理测试：公用会员账号（加密落库）+ 歌单 CRUD + App 端点联动

全部使用临时 SQLite 与 mock 上游请求，不碰真实音乐服务、不碰运行数据。
运行：python -m unittest discover -s tests -t .
"""

import os
import tempfile
import unittest
from unittest import mock

import core.music
from admin import db
from app import create_app
from core.music import MusicUtils


def _ok(data):
    """构造 code=200 的上游响应"""
    resp = mock.Mock()
    resp.ok = True
    resp.json.return_value = {"code": 200, "message": "success", "data": data}
    return resp


class AdminMusicTest(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.db_patcher = mock.patch(
            "admin.db.ADMIN_DB_PATH", os.path.join(self.tmp_dir, "music-test.db")
        )
        self.db_patcher.start()
        db.init_db()
        self.secret_patcher = mock.patch.object(
            core.music, "MUSIC_COOKIE_SECRET", "test-secret"
        )
        self.secret_patcher.start()
        self.pass_patcher = mock.patch("admin.api.ADMIN_PASSWORD", "testpass")
        self.pass_patcher.start()
        self.app = create_app()
        self.client = self.app.test_client()
        MusicUtils.clear_cache()
        resp = self.client.post("/api/admin/login", json={"password": "testpass"})
        self.assertEqual(resp.status_code, 200)

    def tearDown(self):
        self.pass_patcher.stop()
        self.secret_patcher.stop()
        self.db_patcher.stop()
        MusicUtils.clear_cache()

    # ------------------------------------------------------------ 会员账号

    def test_account_cookie_encrypted_at_rest(self):
        """保存 cookie：密文落库、页面脱敏、登录调用带 token + MUSIC_U"""
        music_u = "MUSIC_U_TEST_12345678"
        with mock.patch.object(
            core.music.requests, "post", return_value=_ok({})
        ) as post:
            resp = self.client.put("/api/admin/music/account", json={"musicU": music_u})
        self.assertEqual(resp.status_code, 200)
        account = db.get_music_account()
        self.assertIsNotNone(account)
        self.assertNotIn(music_u, account["cookie_enc"])  # 明文绝不落库
        self.assertEqual(account["status"], "ok")
        # 上游登录请求携带 token 与解密后的 MUSIC_U
        self.assertEqual(post.call_args[1]["json"]["cookies"], {"MUSIC_U": music_u})
        self.assertEqual(post.call_args[1]["json"]["token"], account["token"])

        info = self.client.get("/api/admin/music/account").get_json()
        self.assertTrue(info["configured"])
        self.assertTrue(info["secret_configured"])
        self.assertEqual(info["cookie_masked"], "****5678")

    def test_account_empty_cookie_rejected(self):
        resp = self.client.put("/api/admin/music/account", json={"musicU": "   "})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(
            self.client.get("/api/admin/music/account").get_json()["configured"]
        )

    def test_account_test_song_and_relogin(self):
        """测试歌曲可保存并用于会员验证；重新登录触发上游 /login"""
        self.assertEqual(
            self.client.put(
                "/api/admin/music/account/test-song", json={"songId": "abc"}
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.put(
                "/api/admin/music/account/test-song", json={"songId": "3404293607"}
            ).status_code,
            200,
        )
        self.assertEqual(db.get_setting("music_test_song_id"), "3404293607")
        with mock.patch.object(core.music.requests, "post", return_value=_ok({})):
            self.assertEqual(
                self.client.put(
                    "/api/admin/music/account", json={"musicU": "MUSIC_U_TEST"}
                ).status_code,
                200,
            )

        with mock.patch.object(
            MusicUtils, "_request_get", return_value=_ok({"url": "http://cdn/song.mp3"})
        ):
            resp = self.client.post("/api/admin/music/account/test", json={})
        self.assertTrue(resp.get_json()["ok"])

        with mock.patch.object(core.music.requests, "post", return_value=_ok({})):
            resp = self.client.post("/api/admin/music/account/relogin")
        self.assertEqual(resp.status_code, 200)

    # ------------------------------------------------------------ 歌单管理

    def test_playlist_crud_and_app_endpoint(self):
        """后台增删改 → /api/music/playlists 只返回启用的歌单"""
        with mock.patch.object(
            MusicUtils,
            "playlist_detail",
            return_value=(
                200,
                "ok",
                {"playlist": {"coverImgUrl": "http://cover", "trackCount": 10}},
            ),
        ):
            resp = self.client.post(
                "/api/admin/music/playlists", json={"id": "3778678", "name": "热歌榜"}
            )
        self.assertEqual(resp.status_code, 200)
        listed = self.client.get("/api/admin/music/playlists").get_json()
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["items"][0]["name"], "热歌榜")

        with mock.patch.object(
            MusicUtils,
            "playlist_detail",
            return_value=(
                200,
                "ok",
                {"playlist": {"coverImgUrl": "http://cover", "trackCount": 10}},
            ),
        ):
            app_list = self.client.get("/api/music/playlists").get_json()["playlists"]
        self.assertEqual(app_list[0]["coverUrl"], "http://cover")
        self.assertEqual(app_list[0]["trackCount"], 10)

        resp = self.client.put(
            "/api/admin/music/playlists/3778678",
            json={"name": "改名", "enabled": False, "sortOrder": 5},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(db.get_music_playlist("3778678")["enabled"])
        with mock.patch.object(
            MusicUtils, "playlist_detail", return_value=(200, "ok", {"playlist": {}})
        ):
            self.assertEqual(
                self.client.get("/api/music/playlists").get_json()["playlists"], []
            )

        self.assertEqual(
            self.client.delete("/api/admin/music/playlists/3778678").status_code, 200
        )
        self.assertEqual(
            self.client.get("/api/admin/music/playlists").get_json()["total"], 0
        )

    def test_playlist_add_invalid_id(self):
        self.assertEqual(
            self.client.post(
                "/api/admin/music/playlists", json={"id": "abc"}
            ).status_code,
            400,
        )

    def test_music_admin_requires_login(self):
        client = create_app().test_client()
        self.assertEqual(client.get("/api/admin/music/account").status_code, 401)
        self.assertEqual(client.get("/api/admin/music/playlists").status_code, 401)

    def test_music_tables_self_heal(self):
        """音乐表被删（老库升级/建表失败）：读接口自动补建，并在响应里报告状态"""
        import sqlite3

        conn = sqlite3.connect(db.ADMIN_DB_PATH)
        conn.executescript("DROP TABLE music_account; DROP TABLE music_playlists;")
        conn.commit()
        conn.close()
        self.assertFalse(db.music_schema_ready())

        data = self.client.get("/api/admin/music/account").get_json()
        self.assertTrue(data["music_tables_ready"])
        self.assertTrue(db.music_schema_ready())
        self.assertTrue(
            self.client.get("/api/admin/music/playlists").get_json()[
                "music_tables_ready"
            ]
        )

    def test_health_reports_version_and_features(self):
        """/health 带版本与功能清单：用于核对线上镜像是否包含音乐接口"""
        data = self.client.get("/health").get_json()
        self.assertEqual(data["status"], "healthy")
        self.assertTrue(data["version"])
        self.assertIn("music", data["features"])


if __name__ == "__main__":
    unittest.main()
