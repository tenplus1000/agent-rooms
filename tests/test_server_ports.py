"""遠端入口只在明示 auto 或指定埠時開啟。"""
import unittest
from unittest import mock

from rooms import server


class ServerPorts(unittest.TestCase):
    def test_remote_disabled_by_default_and_zero(self):
        for settings in ({}, {"remote_port": 0}, {"remote_port": "0"}, {"remote_port": ""}):
            with self.subTest(settings=settings), mock.patch.object(server, "Core"), \
                    mock.patch.object(server, "judge"), mock.patch.object(server, "ThreadingHTTPServer") as httpd:
                server.serve("unused", port=0, **settings)
                httpd.assert_called_once_with(("127.0.0.1", 0), mock.ANY)
                httpd.return_value.serve_forever.assert_called_once_with()

    def test_remote_auto_and_fixed_port(self):
        for setting, port in (("auto", 0), ("8776", 8776)):
            with self.subTest(setting=setting), mock.patch.object(server, "Core"), \
                    mock.patch.object(server, "judge"), mock.patch.object(server, "threading"), \
                    mock.patch.object(server, "ThreadingHTTPServer") as httpd:
                server.serve("unused", port=0, remote_port=setting)
                self.assertEqual([call.args[0] for call in httpd.call_args_list],
                                 [("127.0.0.1", port), ("127.0.0.1", 0)])
