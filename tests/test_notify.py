"""Notification to the edge: best-effort, authenticated, never fatal."""

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from nmem_backup import config as cfgmod
from nmem_backup import notify


class Recorder(BaseHTTPRequestHandler):
    received = []

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        Recorder.received.append({
            "path": self.path,
            "auth": self.headers.get("Authorization"),
            "body": json.loads(self.rfile.read(length) or b"{}"),
        })
        self.send_response(202)
        self.end_headers()
        self.wfile.write(b'{"accepted":true}')

    def log_message(self, *_args):
        pass


def serve():
    server = HTTPServer(("127.0.0.1", 0), Recorder)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class NotifyTest(unittest.TestCase):
    def setUp(self):
        Recorder.received = []
        self.server = serve()
        self.cfg = mock.Mock()
        self.cfg.get = lambda key, default=None: {
            "notify_url": "http://127.0.0.1:%d/internal/ostore/notify"
                          % self.server.server_port,
            "notify_token_service": "fixture",
            "notify_timeout": 2,
        }.get(key, default)

    def tearDown(self):
        self.server.shutdown()

    def test_posts_snapshot_with_bearer(self):
        with mock.patch.object(cfgmod, "keychain_get", return_value="secret"):
            self.assertTrue(notify.notify_edge(self.cfg, {"snapshot": "20261205-120000"}))
        self.assertEqual(len(Recorder.received), 1)
        self.assertEqual(Recorder.received[0]["auth"], "Bearer secret")
        self.assertEqual(Recorder.received[0]["body"]["snapshot"], "20261205-120000")

    def test_disabled_without_url(self):
        self.cfg.get = lambda key, default=None: default
        self.assertFalse(notify.notify_edge(self.cfg, {}))
        self.assertEqual(Recorder.received, [])

    def test_no_token_means_skip(self):
        with mock.patch.object(cfgmod, "keychain_get", return_value=None), \
                mock.patch.dict("os.environ", {}, clear=True):
            self.assertFalse(notify.notify_edge(self.cfg, {}))
        self.assertEqual(Recorder.received, [])

    def test_unreachable_edge_is_not_fatal(self):
        self.cfg.get = lambda key, default=None: {
            "notify_url": "http://127.0.0.1:1/internal/ostore/notify",
            "notify_token_service": "fixture",
            "notify_timeout": 1,
        }.get(key, default)
        with mock.patch.object(cfgmod, "keychain_get", return_value="secret"):
            self.assertFalse(notify.notify_edge(self.cfg, {}))

    def test_plaintext_remote_is_refused(self):
        self.cfg.get = lambda key, default=None: {
            "notify_url": "http://example.com/internal/ostore/notify",
            "notify_token_service": "fixture",
        }.get(key, default)
        with mock.patch.object(cfgmod, "keychain_get", return_value="secret"):
            self.assertFalse(notify.notify_edge(self.cfg, {}))
        self.assertEqual(Recorder.received, [])


if __name__ == "__main__":
    unittest.main()
