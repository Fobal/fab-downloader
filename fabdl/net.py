# Copyright (C) 2026 Fobal - https://github.com/Fobal/fab-downloader
# SPDX-License-Identifier: GPL-3.0-only
"""Small urllib wrapper shared by the Epic, Fab and CDN requests."""

from __future__ import annotations

import http.client
import http.cookiejar
import json
import os
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

# Epic's services expect a launcher user agent.
LAUNCHER_USER_AGENT = "UELauncher/17.0.1-37584233+++Portal+Release-Live Windows/10.0.19043.1.0.64bit"
# Where each system keeps its trusted root certificates, the first that loads wins. On macOS, the
# ones it keeps for its own command-line tools. On Linux, the bundle each distribution family
# installs.
SYSTEM_ROOTS = {
    "darwin": (Path("/etc/ssl/cert.pem"),),
    "linux": (
        Path("/etc/ssl/certs/ca-certificates.crt"),  # Debian, Ubuntu, Arch, Gentoo
        Path("/etc/pki/tls/certs/ca-bundle.crt"),  # Fedora, RHEL
        Path("/etc/ssl/ca-bundle.pem"),  # openSUSE
        Path("/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem"),  # CentOS, RHEL 7
        Path("/etc/ssl/cert.pem"),  # Alpine
    ),
}


def system_roots() -> list[Path]:
    """The system's root certificate bundles that exist, in the order to try them."""
    return [path for path in SYSTEM_ROOTS.get(sys.platform, ()) if path.is_file()]


def system_tls_context() -> ssl.SSLContext | None:
    """A TLS context that trusts the system's root certificates, if OpenSSL found no roots itself.

    macOS keeps its roots in the Keychain, which OpenSSL cannot read, so Python from python.org
    and the released app trust nothing until certificates are installed for them. The released
    Linux app carries the OpenSSL of the Ubuntu it was built on, which looks only in Ubuntu's
    /usr/lib/ssl, so on other distributions it trusts nothing either. Returns None where urllib's
    default context already has roots, the user points OpenSSL at their own, or no system bundle
    loads.
    """
    bundles = system_roots()
    if not bundles:
        return None
    defaults = ssl.get_default_verify_paths()
    if os.environ.get(defaults.openssl_cafile_env) or os.environ.get(defaults.openssl_capath_env):
        return None
    context = ssl.create_default_context()
    if context.cert_store_stats()["x509_ca"]:
        return None
    for bundle in bundles:
        try:
            context.load_verify_locations(cafile=str(bundle))
        except OSError:
            # An empty, malformed or unreadable bundle (ssl.SSLError is an OSError): try the next.
            continue
        return context
    return None


class HttpError(Exception):
    """The server answered with an error status."""

    def __init__(self, method: str, url: str, status: int, body: bytes):
        # Drop the query string: signed CDN URLs carry their signature there.
        super().__init__(f"{method} {url.split('?', 1)[0]} failed: HTTP {status}")
        self.status = status
        self.body = body


# Everything a request can raise: error statuses, network failures and broken responses.
REQUEST_ERRORS = (HttpError, OSError, http.client.HTTPException)


class HttpClient:
    def __init__(self, timeout: float = 60):
        self._timeout = timeout
        handlers: list[urllib.request.BaseHandler] = [urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())]
        context = system_tls_context()
        if context is not None:
            handlers.append(urllib.request.HTTPSHandler(context=context))
        self._opener = urllib.request.build_opener(*handlers)

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> bytes:
        request = urllib.request.Request(
            url,
            data=body,
            method=method,
            headers={"User-Agent": LAUNCHER_USER_AGENT, **(headers or {})},
        )
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            raise HttpError(method, url, error.code, error.read()) from None

    def json(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> Any:
        data = self.request(
            method, url, headers={"Accept": "application/json", **(headers or {})}, body=body
        )
        return json.loads(data)
