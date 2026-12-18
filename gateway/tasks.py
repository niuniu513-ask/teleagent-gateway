"""Points-center tasks: read activity status and claim eligible API tasks.

The desktop welfare center returns visible activities from a signed GET.  Only
``action_type == "api"`` activities can be claimed directly; other activities
open pages or app views and stay manual.  This module deliberately restricts
automatic claims to same-origin user-portal paths advertised by that endpoint.
"""
from __future__ import annotations

import copy
from html.parser import HTMLParser
import hashlib
import re
import threading
import time
from typing import Any
from urllib.parse import unquote, urlsplit

from .accounts import Account, AccountPool
from .upstream import UpstreamClient, UpstreamTransportError


TASK_PATH = "/user/portal/companyStore/v3/checkDayTask?theme=light"
ACTION_PREFIX = "/superCowork/sapi/user/portal/"
ELIGIBLE_ACTIONS = frozenset(("incomplete", "not_joined", "fixed"))


class TaskError(RuntimeError):
    def __init__(self, message: str, *, code: str = "tasks_unavailable", status: int = 502) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class _TextOnly(HTMLParser):
    """Extract visible text from the small HTML fragments in activity labels."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag.lower() in ("br", "div", "p", "li"):
            self.parts.append(" ")

    def handle_startendtag(self, tag: str, attrs: Any) -> None:
        if tag.lower() in ("br", "div", "p", "li"):
            self.parts.append(" ")


def plain_text(value: Any, limit: int = 160) -> str:
    """Convert an upstream display fragment to a bounded, inert plain label."""
    if value is None or isinstance(value, (dict, list, bool)):
        return ""
    parser = _TextOnly()
    try:
        parser.feed(str(value))
        parser.close()
        text = "".join(parser.parts)
    except Exception:
        text = str(value)
    text = re.sub(r"\s+", " ", text).strip()
    # Labels are shown with textContent; drop control characters too.
    text = "".join(ch for ch in text if ch == " " or ord(ch) >= 32)
    return text[:limit]


def automatic_action_path(raw_url: Any) -> str | None:
    """Return the signed service path for a safe auto-claim action, or ``None``.

    Upstream activity data is untrusted.  Never turn it into an arbitrary URL,
    another host, a navigational scheme, or a path outside the user portal.
    """
    if not isinstance(raw_url, str):
        return None
    raw = raw_url.strip()
    if not raw.startswith(ACTION_PREFIX) or any(ord(ch) < 32 or ch == "\\" for ch in raw):
        return None
    parts = urlsplit(raw)
    if parts.scheme or parts.netloc or parts.fragment:
        return None
    decoded_path = unquote(parts.path)
    if not decoded_path.startswith(ACTION_PREFIX) or "\\" in decoded_path:
        return None
    if any(segment in (".", "..") for segment in decoded_path.split("/")):
        return None
    # Keep action paths literal: encoded slashes or dot segments are never
    # needed by the portal's claim endpoints and complicate path validation.
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", parts.path):
        return None
    if parts.query and not re.fullmatch(r"[A-Za-z0-9_.~=&%+/-]+", parts.query):
        return None
    path = raw[len("/superCowork/sapi"):]
    # Re-run the parser on the outgoing relative path.
    out = urlsplit(path)
    if out.scheme or out.netloc or not out.path.startswith("/user/portal/"):
        return None
    return path


def _response_payload(response: Any) -> dict[str, Any]:
    if response.status_code != 200:
        raise TaskError(f"上游积分中心返回 HTTP {response.status_code}", code="upstream_http_error")
    try:
        payload = response.json()
    except ValueError as exc:
        raise TaskError("上游积分中心返回了无法解析的数据", code="invalid_response") from exc
    if not isinstance(payload, dict):
        raise TaskError("上游积分中心返回了无法解析的数据", code="invalid_response")
    return payload


def _is_success(payload: dict[str, Any]) -> bool:
    code = payload.get("code")
    return code in (0, 200, "0", "200") or payload.get("success") is True


def _api_error(payload: dict[str, Any]) -> str:
    detail = plain_text(payload.get("msg") or payload.get("message"), 100) or "未知错误"
    return f"上游积分中心返回错误：{detail}"


class TaskService:
    """Account-center task discovery and explicit, serialized claiming."""

    def __init__(
        self,
        pool: AccountPool,
        upstream: UpstreamClient,
        *,
        ttl_seconds: float = 10.0,
        timeout_seconds: float = 15.0,
    ) -> None:
        self.pool = pool
        self.upstream = upstream
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self._lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._cache: dict[str, Any] | None = None
        self._cache_account_id = ""
        self._cache_at = 0.0

    def _resolve_account(self, account_id: str | None = None) -> tuple[dict[str, Any], Account]:
        all_public = self.pool.list_public()
        if account_id:
            owner = next((item for item in all_public if str(item.get("id") or "") == account_id), None)
            if owner is None:
                raise TaskError("账号不存在", code="account_not_found", status=404)
            if not owner.get("enabled") or owner.get("status") in ("disabled", "invalid", "expired"):
                raise TaskError("该账号当前不可用，请先恢复账号状态", code="account_unavailable", status=409)
            public = owner
        else:
            candidates = [
                item
                for item in all_public
                if item.get("enabled") and item.get("status") not in ("disabled", "invalid", "expired")
            ]
            if not candidates:
                raise TaskError("账号池里没有可执行任务的账号", code="no_account", status=503)
            candidates.sort(key=lambda item: (item.get("status") != "ok", str(item.get("id") or "")))
            public = candidates[0]
        account = self.pool.get_credentials(str(public.get("id") or ""))
        if account is None:
            raise TaskError("账号池里没有可执行任务的账号", code="no_account", status=503)
        return public, account

    @staticmethod
    def _summarize(tasks: list[dict[str, Any]]) -> dict[str, int]:
        counts = {"available": 0, "completed": 0, "manual": 0, "unavailable": 0}
        for task in tasks:
            state = task.get("state")
            if state in counts:
                counts[state] += 1
        return {"total": len(tasks), "available": counts["available"], "completed": counts["completed"],
                "manual": counts["manual"], "unavailable": counts["unavailable"],
                "can_run": counts["available"] > 0}

    def _parse(self, data: dict[str, Any], public: dict[str, Any]) -> dict[str, Any]:
        raw_tasks = data.get("activity_data")
        if not isinstance(raw_tasks, list):
            raise TaskError("上游积分中心未返回任务列表", code="invalid_response")
        tasks: list[dict[str, Any]] = []
        for index, item in enumerate(raw_tasks):
            if not isinstance(item, dict) or item.get("visible") is not True:
                continue
            title = plain_text(item.get("activity_title"), 120) or "未命名任务"
            subtitle = plain_text(item.get("activity_subtitle"), 160)
            action_type = str(item.get("action_type") or "").strip().lower()
            action_status = str(item.get("action_status") or "").strip().lower()
            action_label = plain_text(item.get("action_text"), 32)
            raw_url = item.get("jump_url")
            action_path = None
            state = "unavailable"
            if action_status == "completed":
                state = "completed"
                action_label = action_label or "已完成"
            elif action_type == "api" and action_status in ELIGIBLE_ACTIONS:
                action_path = automatic_action_path(raw_url)
                if action_path:
                    state = "available"
                    action_label = action_label or "立即领取"
                else:
                    state = "unavailable"
                    action_label = "暂不支持自动领取"
            elif action_type == "api":
                state = "unavailable"
                action_label = action_label or "暂不可领取"
            else:
                state = "manual"
                action_label = action_label or "需手动"
            fingerprint = f"{action_type}|{raw_url if isinstance(raw_url, str) else ''}|{title}|{index}"
            task_id = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:12]
            tasks.append({
                "id": task_id, "title": title, "subtitle": subtitle, "state": state,
                "action_type": action_type[:24] or "unknown", "action_status": action_status[:24] or "unknown",
                "action_label": action_label[:32], "_action_path": action_path,
            })
        account_id = str(public.get("id") or "")
        info = public.get("token_info") or {}
        user = str(info.get("userName") or info.get("accountName") or "").strip()
        name = str(public.get("name") or account_id).strip() or account_id
        return {
            "brand": plain_text(data.get("brand_title"), 80) or "积分福利社",
            "account": {"id": account_id, "name": name[:80], "user": user[:80]},
            "tasks": tasks, "summary": self._summarize(tasks), "fetched_at": time.time(),
        }

    @staticmethod
    def _public_state(state: dict[str, Any]) -> dict[str, Any]:
        public = copy.deepcopy(state)
        for task in public.get("tasks", []):
            task.pop("_action_path", None)
        return public

    def _load(self, account_id: str | None, force: bool) -> tuple[dict[str, Any], Account]:
        with self._lock:
            public, account = self._resolve_account(account_id)
            selected_id = str(public.get("id") or "")
            if (
                not force
                and self._cache is not None
                and self._cache_account_id == selected_id
                and time.monotonic() - self._cache_at < self.ttl_seconds
            ):
                return copy.deepcopy(self._cache), account
            try:
                response = self.upstream.service_request(account, "GET", TASK_PATH, timeout=self.timeout_seconds)
            except UpstreamTransportError as exc:
                if "Timeout" in str(exc):
                    raise TaskError("上游积分中心响应超时，请稍后重试", code="upstream_timeout", status=504) from exc
                raise TaskError("连接上游积分中心失败，请稍后重试", code="upstream_transport_error") from exc
            payload = _response_payload(response)
            if not _is_success(payload):
                raise TaskError(_api_error(payload), code="upstream_api_error")
            data = payload.get("data")
            if not isinstance(data, dict):
                raise TaskError("上游积分中心未返回任务数据", code="invalid_response")
            state = self._parse(data, public)
            self._cache = state
            self._cache_account_id = selected_id
            self._cache_at = time.monotonic()
            return copy.deepcopy(state), account

    def list_tasks(self, *, account_id: str | None = None, force: bool = False) -> dict[str, Any]:
        state, _ = self._load(account_id, force)
        return self._public_state(state)

    def _claim(self, account: Account, path: str) -> tuple[bool, str, str]:
        try:
            response = self.upstream.service_request(account, "GET", path, timeout=self.timeout_seconds)
        except UpstreamTransportError as exc:
            code = "upstream_timeout" if "Timeout" in str(exc) else "upstream_transport_error"
            return False, code, "请求超时，状态待刷新确认" if code == "upstream_timeout" else "连接上游失败，状态待刷新确认"
        try:
            payload = _response_payload(response)
        except TaskError as exc:
            return False, exc.code, str(exc)
        if not _is_success(payload):
            message = _api_error(payload)
            lowered = message.lower()
            if "已领" in message or "already claimed" in lowered or "already_claimed" in lowered or "already received" in lowered:
                return True, "already_claimed", "今日已领取"
            return False, "upstream_api_error", message
        # The desktop client treats a successful envelope with null data as not
        # confirmed.  Real daily_login success returns an empty list.
        if payload.get("data") is None:
            return False, "unconfirmed", "上游未确认领取结果"
        return True, "claimed", "领取成功"

    def run_tasks(self, *, account_id: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        if not self._run_lock.acquire(blocking=False):
            raise TaskError("任务正在执行中，请稍候", code="task_in_progress", status=409)
        try:
            state, account = self._load(account_id, True)
            results: list[dict[str, Any]] = []
            requested = 0
            for task in state["tasks"]:
                if task.get("state") != "available":
                    continue
                path = task.get("_action_path")
                if not path or not automatic_action_path("/superCowork/sapi" + path):
                    continue
                requested += 1
                ok, code, message = self._claim(account, path)
                results.append({"id": task["id"], "title": task["title"], "ok": ok, "code": code, "message": message})
            ran_at = time.time()
            refresh_error = ""
            try:
                final_state, _ = self._load(account_id or state["account"]["id"], True)
            except TaskError as exc:
                refresh_error = str(exc)
                final_state = state
                with self._lock:
                    self._cache = None
                for task in final_state["tasks"]:
                    if any(result["id"] == task["id"] and result["ok"] for result in results):
                        task["state"] = "completed"
                        task["action_label"] = "已领取"
                        task["_action_path"] = None
                final_state["summary"] = self._summarize(final_state["tasks"])
            else:
                completed_ids = {task["id"] for task in final_state["tasks"] if task.get("state") == "completed"}
                for result in results:
                    if not result["ok"] and result["id"] in completed_ids and result["code"] not in ("already_claimed",):
                        result["ok"] = True
                        result["code"] = "confirmed"
                        result["message"] = "状态刷新确认已完成"
            claimed = sum(1 for result in results if result["ok"])
            failed = len(results) - claimed
            run = {
                "ran_at": ran_at, "account_id": final_state["account"]["id"], "requested": requested,
                "claimed": claimed, "failed": failed, "results": results,
            }
            if refresh_error:
                run["refresh_error"] = refresh_error
            if requested == 0:
                run["message"] = "今日可领取任务已完成" if final_state["summary"]["completed"] else "当前没有可自动领取的任务"
            else:
                run["message"] = f"已完成 {claimed} 项" + (f"，{failed} 项未完成" if failed else "")
            return self._public_state(final_state), run
        finally:
            self._run_lock.release()
