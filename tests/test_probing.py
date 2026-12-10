"""流探测测试：可达/拒绝/超时判定、宽松 vs 严格口径"""
import http.server
import socketserver
import threading
import unittest

from core.probing import probe_stream


class _Handler(http.server.BaseHTTPRequestHandler):
    """本地 HTTP 服务：模拟可达流（200 + 1000 字节内容，无 Content-Type）"""

    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Length', '1000')
        self.end_headers()
        self.wfile.write(b'x' * 1000)

    def log_message(self, *args):
        pass


class _FakePageHandler(http.server.BaseHTTPRequestHandler):
    """200 + text/html 落地页：中转域名失效后的「假可达」响应（tvbox6.icu 实测形态）"""

    def do_GET(self):
        body = b'<html><body>migu live</body></html>'
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _MislabeledPlaylistHandler(http.server.BaseHTTPRequestHandler):
    """200 + text/html，但内容是 m3u8 播放列表：服务器误配 Content-Type"""

    def do_GET(self):
        body = b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000\nhttp://127.0.0.1/seg.m3u8\n'
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _JsonHandler(http.server.BaseHTTPRequestHandler):
    """200 + application/json 错误体：接口型「假可达」"""

    def do_GET(self):
        body = b'{"code":-1,"msg":"expired"}'
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _ForbiddenPageHandler(http.server.BaseHTTPRequestHandler):
    """403 + text/html：验证宽松口径对 403 保持旧判定（不看内容类型）"""

    def do_GET(self):
        body = b'<html><body>forbidden</body></html>'
        self.send_response(403)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class ProbeStreamTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.srv = socketserver.TCPServer(('127.0.0.1', 0), _Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def _with_server(self, handler_cls, checks):
        """起临时服务跑 checks(url)，用完即关（判据差异类测试共用）"""
        srv = socketserver.TCPServer(('127.0.0.1', 0), handler_cls)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{srv.server_address[1]}/probe.m3u8"
        try:
            checks(url)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_reachable_http(self):
        """可达流：200 且读到数据 -> True"""
        self.assertTrue(probe_stream(f"http://127.0.0.1:{self.port}/a.m3u8"))

    def test_connection_refused(self):
        """连接拒绝 -> False"""
        self.assertFalse(probe_stream("http://127.0.0.1:9/refused.m3u8"))

    def test_bad_url(self):
        """非法 URL -> False"""
        self.assertFalse(probe_stream("not-a-url"))

    def test_strict_vs_loose_403(self):
        """403 严格口径不可达、宽松口径可达（判据差异）"""
        # 起一个返回 403 的临时服务
        class ForbiddenHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(403)
                self.end_headers()
                self.wfile.write(b'forbidden')

            def log_message(self, *args):
                pass

        srv = socketserver.TCPServer(('127.0.0.1', 0), ForbiddenHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        url = f"http://127.0.0.1:{port}/x.m3u8"
        self.assertFalse(probe_stream(url))                    # 严格：403 不可达
        self.assertTrue(probe_stream(url, accept_403=True))    # 宽松：403 可达
        srv.shutdown()
        srv.server_close()

    def test_html_page_is_fake_reachable(self):
        """200 + text/html 落地页 -> False（假可达甄别，两种口径一致）"""
        def checks(url):
            self.assertFalse(probe_stream(url))
            self.assertFalse(probe_stream(url, accept_403=True))

        self._with_server(_FakePageHandler, checks)

    def test_mislabeled_playlist_still_reachable(self):
        """m3u8 被误配成 text/html：首字节 #EXTM3U 仍判可达（防误杀）"""
        def checks(url):
            self.assertTrue(probe_stream(url))

        self._with_server(_MislabeledPlaylistHandler, checks)

    def test_json_response_is_fake_reachable(self):
        """200 + application/json 错误体 -> False"""
        def checks(url):
            self.assertFalse(probe_stream(url))
            self.assertFalse(probe_stream(url, accept_403=True))

        self._with_server(_JsonHandler, checks)

    def test_403_html_keeps_loose_behavior(self):
        """403 + text/html：宽松口径保持旧判定不看内容类型（403 可能只是探测特征被拒）"""
        def checks(url):
            self.assertFalse(probe_stream(url))
            self.assertTrue(probe_stream(url, accept_403=True))

        self._with_server(_ForbiddenPageHandler, checks)


if __name__ == '__main__':
    unittest.main()
