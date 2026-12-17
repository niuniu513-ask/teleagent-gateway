"""HTTP client for the signed SuperAgent OpenAI-style upstream."""
from __future__ import annotations

import threading
from typing import Any
from urllib.parse import urlsplit

import requests

from .accounts import Account
from .signer import Credentials, DEFAULT_APP_VERSION, sign_headers


class UpstreamTransportError(RuntimeError):
    pass


class UpstreamClient:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.base = str(config.get("upstream_base") or "https://agent.teleai.com.cn/superCowork/sapi/api/v1").rstrip("/")
        self.route = str(config.get("upstream_route") or "ops-gateway")
        self.app_version = str(config.get("app_version") or DEFAULT_APP_VERSION)
        self.connect_timeout = float(config.get("connect_timeout") or 15)
        self.read_timeout = float(config.get("read_timeout") or 300)
        self.trust_env = bool(config.get("trust_env", True))
        self._local = threading.local()

    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.trust_env = self.trust_env
            self._local.session = session
        return session

    def request(
        self,
        account: Account,
        method: str,
        suffix: str,
        body: bytes = b"",
        *,
        stream: bool = False,
    ) -> requests.Response:
        url = self.base + "/" + suffix.lstrip("/")
        uri = urlsplit(url).path
        if urlsplit(url).query:
            uri += "?" + urlsplit(url).query
        creds = Credentials(
            token=account.token,
            device_id=account.device_id,
            install_id=account.install_id,
            app_version=account.app_version or self.app_version,
        )
        headers = sign_headers(creds, method, uri, body)
        if self.route:
            headers["X-Route-Target"] = self.route
        headers["Accept-Encoding"] = "identity"
        headers["Accept"] = "text/event-stream" if stream else "application/json"
        headers["User-Agent"] = "TeleAgent-Gateway/0.1"
        if body or method.upper() in ("POST", "PUT", "PATCH"):
            headers["Content-Type"] = "application/json"
        try:
            return self._session().request(
                method.upper(),
                url,
                headers=headers,
                data=body if body else None,
                stream=stream,
                timeout=(self.connect_timeout, self.read_timeout),
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise UpstreamTransportError(f"{type(exc).__name__}: {exc}") from exc
