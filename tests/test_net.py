# Copyright (C) 2026 Fobal - https://github.com/Fobal/fab-downloader
# SPDX-License-Identifier: GPL-3.0-only
import ssl
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from fabdl import net
from fabdl.net import HttpClient


class SystemRootsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.missing = Path(temp.name) / "missing.pem"
        self.roots = Path(temp.name) / "cert.pem"
        self.roots.write_text("roots")
        roots = (self.missing, self.roots)
        self._patch(net, "SYSTEM_ROOTS", new={"darwin": roots, "linux": roots})
        self.environ = self._patch_dict(net.os.environ, clear=True)
        self.context = mock.Mock()
        self.context.cert_store_stats.return_value = {"x509_ca": 0}
        self.create_context = self._patch(net.ssl, "create_default_context", return_value=self.context)

    def _patch(self, target, name, **kwargs):
        patcher = mock.patch.object(target, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _patch_dict(self, target, **kwargs):
        patcher = mock.patch.dict(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _on(self, platform):
        return mock.patch.object(net.sys, "platform", platform)

    def test_trusts_the_system_roots_when_openssl_has_none(self):
        for platform in ("darwin", "linux"):
            self.context.reset_mock()
            with self._on(platform):
                self.assertIs(net.system_tls_context(), self.context)

            self.context.load_verify_locations.assert_called_once_with(cafile=str(self.roots))

    def test_keeps_the_default_when_openssl_has_roots(self):
        self.context.cert_store_stats.return_value = {"x509_ca": 140}

        with self._on("linux"):
            self.assertIsNone(net.system_tls_context())

        self.context.load_verify_locations.assert_not_called()

    def test_keeps_the_default_without_the_system_roots(self):
        self.roots.unlink()

        for platform in ("darwin", "linux"):
            with self._on(platform):
                self.assertIsNone(net.system_tls_context())

    def test_skips_a_bundle_that_does_not_load(self):
        broken = self.missing
        broken.write_text("")
        self.context.load_verify_locations.side_effect = [ssl.SSLError("no certificate"), None]

        with self._on("linux"):
            self.assertIs(net.system_tls_context(), self.context)

        self.assertEqual(
            self.context.load_verify_locations.call_args_list,
            [mock.call(cafile=str(broken)), mock.call(cafile=str(self.roots))],
        )

    def test_keeps_the_default_when_no_bundle_loads(self):
        self.context.load_verify_locations.side_effect = ssl.SSLError("no certificate")

        with self._on("linux"):
            self.assertIsNone(net.system_tls_context())

    def test_keeps_the_roots_the_user_points_openssl_at(self):
        defaults = ssl.get_default_verify_paths()
        for variable in (defaults.openssl_cafile_env, defaults.openssl_capath_env):
            with mock.patch.dict(net.os.environ, {variable: "/somewhere"}), self._on("linux"):
                self.assertIsNone(net.system_tls_context())

        self.create_context.assert_not_called()

    def test_leaves_windows_alone(self):
        with self._on("win32"):
            self.assertIsNone(net.system_tls_context())

        self.create_context.assert_not_called()

    def test_the_client_uses_it(self):
        with self._on("linux"):
            client = HttpClient()

        handlers = [h for h in client._opener.handlers if isinstance(h, urllib.request.HTTPSHandler)]
        self.assertEqual([h._context for h in handlers], [self.context])


@unittest.skipUnless(sys.platform in ("darwin", "linux"), "macOS and Linux only")
class RealSystemRootsTests(unittest.TestCase):
    def test_the_system_has_a_roots_file(self):
        bundles = net.system_roots()

        self.assertTrue(bundles)
        context = ssl.create_default_context(cafile=str(bundles[0]))
        self.assertGreater(context.cert_store_stats()["x509_ca"], 0)


if __name__ == "__main__":
    unittest.main()
