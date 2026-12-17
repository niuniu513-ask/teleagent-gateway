"""Read-only upstream points balance for the console overview."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import threading
import time
from typing import Any

from .accounts import Account, AccountPool
from .upstream import UpstreamClient, UpstreamTransportError


ACCOUNT_CENTER_PATH = "/user/portal/companyStore/userCenter"


class BalanceError(RuntimeError):
    def __init__(self, message: str, *, code: str = "balance_unavailable", status: int = 502) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class BalanceService:
    """Fetch ``current_points_balance`` with the signed account-center API.

    The result is cached briefly so automatic console refreshes do not hammer
    the account center. A manual refresh passes ``force=True`` to bypass it.
    This endpoint is read-only and does not send chat requests or change
    account runtime state.
    """

    def __init__(
        self,
        pool: AccountPool,
        upstream: UpstreamClient,
        *,
        ttl_seconds: float = 5.0,
        timeout_seconds: float = 10.0,
    ) -> None:
        self.pool = pool
        self.upstream = upstream
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self._lock = threading.Lock()
        self._cache: dict[str, Any] | None = None
        self._cache_account_id = ""
        self._cache_at = 0.0

    @staticmethod
    def _points(value: Any) -> str:
        if value is None or isinstance(value, bool):
            raise BalanceError("上游账户中心未返回积分余额", code="invalid_response")
        text = str(value).strip()
        if not text or len(text) > 40:
            raise BalanceError("上游账户中心返回的积分格式异常", code="invalid_response")
        try:
            number = Decimal(text)
        except InvalidOperation as exc:
            raise BalanceError("上游账户中心返回的积分格式异常", code="invalid_response") from exc
        if not number.is_finite():
            raise BalanceError("上游账户中心返回的积分格式异常", code="invalid_response")
        normalized = format(number, "f")
        if len(normalized) > 40:
            raise BalanceError("上游账户中心返回的积分格式异常", code="invalid_response")
        return normalized

    def _pick_account(self) -> tuple[dict[str, Any], Account]:
        candidates = [
            item
            for item in self.pool.list_public()
            if item.get("enabled") and item.get("status") not in ("disabled", "invalid", "expired")
        ]
        if not candidates:
            raise BalanceError("账号池里没有可查询余额的账号", code="no_account", status=503)
        candidates.sort(key=lambda item: (item.get("status") != "ok", str(item.get("id") or "")))
        public = candidates[0]
        account = self.pool.get_credentials(str(public.get("id") or ""))
        if account is None:
            raise BalanceError("账号池里没有可查询余额的账号", code="no_account", status=503)
        return public, account

    def get_balance(self, *, force: bool = False) -> dict[str, Any]:
        with self._lock:
            public, account = self._pick_account()
            account_id = str(public.get("id") or "")
            now = time.monotonic()
            if (
                not force
                and self._cache is not None
                and self._cache_account_id == account_id
                and now - self._cache_at < self.ttl_seconds
            ):
                return self._cache

            try:
                response = self.upstream.service_request(
                    account, "GET", ACCOUNT_CENTER_PATH, timeout=self.timeout_seconds
                )
            except UpstreamTransportError as exc:
                if "Timeout" in str(exc):
                    raise BalanceError("上游账户中心响应超时，请稍后重试", code="upstream_timeout", status=504) from exc
                raise BalanceError("连接上游账户中心失败，请稍后重试", code="upstream_transport_error") from exc

            if response.status_code != 200:
                raise BalanceError(
                    f"上游账户中心返回 HTTP {response.status_code}", code="upstream_http_error"
                )
            try:
                payload = response.json()
            except ValueError as exc:
                raise BalanceError("上游账户中心返回了无法解析的数据", code="invalid_response") from exc
            if not isinstance(payload, dict):
                raise BalanceError("上游账户中心返回了无法解析的数据", code="invalid_response")
            if str(payload.get("code")) != "200":
                detail = str(payload.get("msg") or "未知错误").strip()[:80]
                raise BalanceError(f"上游账户中心返回错误：{detail}", code="upstream_api_error")
            data = payload.get("data")
            if not isinstance(data, dict):
                raise BalanceError("上游账户中心未返回账户数据", code="invalid_response")

            points = self._points(data.get("current_points_balance"))
            max_tasks = data.get("max_concurrent_tasks")
            if isinstance(max_tasks, bool):
                max_tasks = None
            elif max_tasks is not None:
                try:
                    max_tasks = int(max_tasks)
                except (TypeError, ValueError):
                    max_tasks = None
            plan = str(data.get("plan_display_name") or "").strip()[:80] or "未命名套餐"
            info = public.get("token_info") or {}
            user = str(info.get("userName") or info.get("accountName") or "").strip()
            name = str(public.get("name") or account_id).strip() or account_id
            result = {
                "points": points,
                "plan": plan,
                "max_concurrent_tasks": max_tasks,
                "is_free_benefit": data.get("is_free_benefit") is True,
                "account": {"id": account_id, "name": name[:80], "user": user[:80]},
                "fetched_at": time.time(),
            }
            self._cache = result
            self._cache_account_id = account_id
            self._cache_at = time.monotonic()
            return result
