"""TeleAgent Gateway: Flask service exposing OpenAI + Anthropic compatible APIs."""
from __future__ import annotations

import hmac
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import secrets
import sys
import threading
import time
from collections import deque
from typing import Any

import requests
from flask import Flask, Response, jsonify, request, send_from_directory, stream_with_context

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gateway import __version__
from gateway.accounts import AccountError, AccountPool
from gateway.balance import BalanceError, BalanceService
from gateway.adapters import (
    AnthropicStreamTranslator,
    anthropic_error,
    anthropic_request_to_openai,
    anthropic_sse,
    compact_json,
    estimate_prompt_tokens,
    normalize_openai_chunk,
    normalize_openai_response_bytes,
    openai_error,
    openai_to_anthropic_response,
    parse_upstream_sse_line,
)
from gateway.runtime_import import RuntimeAuth, read_runtime_auth, sync_runtime_to_pool
from gateway.signer import DEFAULT_APP_VERSION
from gateway.tasks import TaskError, TaskService
from gateway.upstream import UpstreamClient, UpstreamTransportError


MODEL_CATALOG: list[dict[str, Any]] = [
    {"id": "chat-flagship", "name": "旗舰", "modality": "chat", "context": 1000000, "max_output": 65536},
    {"id": "chat-flash", "name": "极速", "modality": "chat", "context": 1000000, "max_output": 65536},
    {"id": "chat-lite", "name": "轻量", "modality": "chat", "context": 100000, "max_output": 16384},
    {"id": "chat-nano", "name": "轻速", "modality": "chat", "context": 100000, "max_output": 16384},
    {"id": "chat-pro", "name": "智能", "modality": "chat", "context": 1000000, "max_output": 65536},
    {"id": "kimi-k3.1-pro-a", "name": "Kimi K3.1 Pro", "modality": "chat", "context": 1000000, "max_output": 65536},
    {"id": "qwen4-max", "name": "Qwen4-Max", "modality": "chat", "context": 1000000, "max_output": 65536},
    {"id": "tele-safety-answer", "name": "Tele Safety Answer", "modality": "chat", "context": 100000, "max_output": 16384},
    {"id": "xing4.1-preview", "name": "Xing4.1-Preview", "modality": "chat", "context": 1024000, "max_output": 128000},
]
MODEL_IDS = {m["id"] for m in MODEL_CATALOG}

DEFAULT_CONFIG: dict[str, Any] = {
    "host": "127.0.0.1",
    "port": 8787,
    "gateway_api_key": "",
    "admin_token": "",
    "upstream_base": "https://agent.teleai.com.cn/superCowork/sapi/api/v1",
    "upstream_route": "ops-gateway",
    "app_version": DEFAULT_APP_VERSION,
    "default_model": "chat-flash",
    "anthropic_model": "chat-flash",
    "model_map": {"claude": "chat-flash", "gpt": "chat-flash", "o1": "chat-flash", "o3": "chat-flash", "o4": "chat-flash", "codex": "chat-flash"},
    "connect_timeout": 15,
    "read_timeout": 300,
    "trust_env": True,
    "max_attempts": 3,
    "rate_limit_cooldown_seconds": 30,
    "failure_cooldown_seconds": 5,
    "auto_sync_runtime": True,
    "auto_sync_interval_seconds": 60,
    "test_model": "chat-nano",
    "log_level": "INFO",
}


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def ensure_config(data_dir: Path, config_file: Path | None = None) -> tuple[dict[str, Any], bool]:
    path = config_file or (data_dir / "config.json")
    changed = False
    cfg: dict[str, Any] = {}
    if path.exists():
        try:
            cfg = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(cfg, dict):
                cfg = {}
        except Exception:
            cfg = {}
    for key, value in DEFAULT_CONFIG.items():
        if key not in cfg or cfg[key] is None:
            cfg[key] = value
            changed = True
    if not cfg.get("gateway_api_key"):
        cfg["gateway_api_key"] = "sk-tele-" + secrets.token_urlsafe(24)
        changed = True
    if not cfg.get("admin_token"):
        cfg["admin_token"] = secrets.token_urlsafe(24)
        changed = True
    if isinstance(cfg.get("model_map"), dict):
        for key, value in DEFAULT_CONFIG["model_map"].items():
            if key not in cfg["model_map"]:
                cfg["model_map"][key] = value
                changed = True
    for key in ("connect_timeout", "read_timeout", "max_attempts", "rate_limit_cooldown_seconds", "failure_cooldown_seconds", "auto_sync_interval_seconds", "port"):
        try:
            cfg[key] = int(cfg[key])
        except Exception:
            cfg[key] = DEFAULT_CONFIG[key]
    if changed or not path.exists():
        _atomic_write_json(path, cfg)
    return cfg, True


def create_app(data_dir: str | os.PathLike[str] | None = None, config_file: str | os.PathLike[str] | None = None) -> Flask:
    root = Path(__file__).resolve().parent.parent
    data_path = Path(data_dir or os.environ.get("TELEAGENT_DATA_DIR") or (root / "data"))
    data_path.mkdir(parents=True, exist_ok=True)
    cfg, _ = ensure_config(data_path, Path(config_file) if config_file else None)

    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024
    app.json.ensure_ascii = False
    app.url_map.strict_slashes = False

    # ----- logging ---------------------------------------------------------
    logger = logging.getLogger(f"teleagent_gateway.{id(app)}")
    logger.setLevel(getattr(logging, str(cfg.get("log_level", "INFO")).upper(), logging.INFO))
    logger.propagate = False
    if not logger.handlers:
        fh = RotatingFileHandler(data_path / "gateway.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(fh)
    logs: deque[dict[str, Any]] = deque(maxlen=600)
    logs_lock = threading.Lock()
    log_seq = {"n": 0}

    def log_event(level: str, message: str, **meta: Any) -> None:
        level = level.upper()
        with logs_lock:
            log_seq["n"] += 1
            logs.append({"id": log_seq["n"], "ts": time.time(), "level": level, "message": message, "meta": meta or None})
        logger.log(getattr(logging, level, logging.INFO), message + ((" " + compact_json(meta)) if meta else ""))

    pool = AccountPool(str(data_path / "accounts.json"), str(data_path / "state.json"), cfg, lambda level, msg: log_event(level, msg))
    upstream = UpstreamClient(cfg)
    balance = BalanceService(pool, upstream)
    tasks = TaskService(pool, upstream)
    started_at = time.time()
    stats_lock = threading.Lock()
    stats: dict[str, Any] = {
        "total_requests": 0, "success_requests": 0, "failed_requests": 0, "stream_requests": 0,
        "openai_requests": 0, "anthropic_requests": 0, "last_request_at": None,
    }

    def bump(key: str, delta: int = 1) -> None:
        with stats_lock:
            stats[key] = int(stats.get(key, 0)) + delta

    def record_done(ok: bool) -> None:
        with stats_lock:
            stats["success_requests" if ok else "failed_requests"] += 1
            stats["last_request_at"] = time.time()

    def api_token_valid() -> bool:
        auth = request.headers.get("Authorization", "")
        token = ""
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
        if not token:
            token = request.headers.get("x-api-key") or request.headers.get("api-key") or ""
        return bool(token) and hmac.compare_digest(token, str(cfg["gateway_api_key"]))

    def admin_token_valid() -> bool:
        token = request.headers.get("X-Admin-Token", "")
        auth = request.headers.get("Authorization", "")
        if not token and auth.lower().startswith("bearer "):
            token = auth[7:].strip()
        return bool(token) and hmac.compare_digest(token, str(cfg["admin_token"]))

    def resolve_model(requested: Any, endpoint: str) -> str:
        name = str(requested or "").strip()
        if name in MODEL_IDS:
            return name
        low = name.lower()
        mapping = cfg.get("model_map") if isinstance(cfg.get("model_map"), dict) else {}
        for prefix, target in mapping.items():
            if low.startswith(str(prefix).lower()) and str(target) in MODEL_IDS:
                return str(target)
        fallback = cfg.get("anthropic_model") if endpoint == "anthropic" else cfg.get("default_model")
        return str(fallback) if str(fallback) in MODEL_IDS else "chat-flash"

    def _retry_after(resp: requests.Response) -> float | None:
        raw = resp.headers.get("Retry-After")
        if not raw:
            return None
        try:
            return float(raw)
        except Exception:
            return None

    def _read_json(resp: requests.Response) -> Any:
        try:
            return json.loads(resp.content.decode("utf-8", errors="replace"))
        except Exception:
            return None

    def _error_message(parsed: Any, fallback: str) -> str:
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict) and err.get("message"):
                return str(err["message"])
            if isinstance(err, str) and err:
                return err
            if parsed.get("message"):
                return str(parsed["message"])
            if parsed.get("detail"):
                return str(parsed["detail"])
        return fallback

    def _classify_status(status: int) -> str:
        if status in (401, 403):
            return "auth"
        if status == 429:
            return "rate_limit"
        return "server"

    def _retryable_status(status: int) -> bool:
        return status in (401, 403, 408, 409, 425, 429) or status >= 500

    def _openai_client_error(status: int, parsed: Any, fallback: str, endpoint: str) -> Response:
        message = _error_message(parsed, fallback)[:2000]
        if endpoint == "anthropic":
            amap = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error", 404: "not_found_error", 413: "request_too_large", 422: "invalid_request_error", 429: "rate_limit_error"}
            return jsonify(anthropic_error(message, type_=amap.get(status, "api_error"))), status
        if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
            return Response(compact_json(parsed), status=status, mimetype="application/json")
        type_ = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error", 404: "not_found_error", 429: "rate_limit_error"}.get(status, "api_error")
        return jsonify(openai_error(message, status=status, type_=type_)), status

    def _gateway_error(status: int, message: str, code: str, endpoint: str) -> Response:
        if endpoint == "anthropic":
            amap = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error", 404: "not_found_error", 429: "rate_limit_error", 503: "overloaded_error"}
            return jsonify(anthropic_error(message, type_=amap.get(status, "api_error"))), status
        type_ = "authentication_error" if status == 401 else ("invalid_request_error" if status == 400 else "api_error")
        return jsonify(openai_error(message, status=status, type_=type_, code=code)), status

    def _upstream_failure_response(status: int, parsed: Any, text_fallback: str, endpoint: str) -> Response:
        msg = _error_message(parsed, text_fallback or f"Upstream returned HTTP {status}")[:1000]
        if endpoint == "anthropic":
            if status == 429:
                atype = "rate_limit_error"
            elif status == 400:
                atype = "invalid_request_error"
            elif status == 401:
                atype = "authentication_error"
            elif status == 404:
                atype = "not_found_error"
            elif status == 529:
                atype = "overloaded_error"
            else:
                atype = "api_error"
            return jsonify(anthropic_error(msg, type_=atype)), status
        if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
            return Response(compact_json(parsed), status=status, mimetype="application/json")
        return jsonify(openai_error(msg, status=status, type_="api_error")), status

    # ----- upstream request attempts --------------------------------------
    def _post_nonstream(body: dict[str, Any], endpoint: str, label: str) -> tuple[requests.Response | None, dict[str, Any] | None, Response | None]:
        body_bytes = compact_json(body).encode("utf-8")
        attempted: set[str] = set()
        attempts = max(1, int(cfg.get("max_attempts") or 3))
        last_status: int | None = None
        last_body = ""
        last_parsed: Any = None
        for attempt in range(attempts):
            acc = pool.acquire(attempted)
            if acc is None:
                break
            attempted.add(acc.id)
            t0 = time.monotonic()
            try:
                resp = upstream.request(acc, "POST", "/chat/completions", body_bytes, stream=False)
            except UpstreamTransportError as exc:
                latency = int((time.monotonic() - t0) * 1000)
                pool.mark_failure(acc.id, "network", str(exc)[:300])
                log_event("WARN", f"{label} transport error", account=acc.id, attempt=attempt + 1, latency_ms=latency, error=str(exc)[:160])
                continue
            latency = int((time.monotonic() - t0) * 1000)
            if resp.status_code == 200:
                raw = resp.content
                try:
                    obj = json.loads(raw.decode("utf-8", errors="replace"))
                except Exception:
                    pool.mark_failure(acc.id, "server", "Upstream returned invalid JSON")
                    log_event("WARN", f"{label} invalid JSON", account=acc.id, attempt=attempt + 1, latency_ms=latency)
                    last_status, last_body, last_parsed = 502, "", None
                    continue
                if isinstance(obj, dict) and obj.get("error") and not obj.get("choices"):
                    pool.mark_failure(acc.id, "server", _error_message(obj, "upstream error")[:300])
                    log_event("WARN", f"{label} error object in 200", account=acc.id, attempt=attempt + 1, latency_ms=latency)
                    last_status, last_parsed = 502, obj
                    continue
                norm, usage = normalize_openai_result_then_log(obj, resp, acc.id, usage_hint=None)
                pool.mark_success(acc.id, usage=usage, latency_ms=latency)
                log_event("INFO", f"{label} ok", account=acc.id, attempt=attempt + 1, status=200, latency_ms=latency, stream=False)
                bump("success_requests")
                stats["last_request_at"] = time.time()
                return None, {"obj": norm, "usage": usage, "latency_ms": latency, "account": acc.id}, None
            status = resp.status_code
            parsed = _read_json(resp)
            text = resp.text[:1000] if not parsed else ""
            last_status, last_body, last_parsed = status, text, parsed
            if _retryable_status(status):
                pool.mark_failure(acc.id, _classify_status(status), _error_message(parsed, text or f"HTTP {status}")[:300], _retry_after(resp))
                log_event("WARN", f"{label} upstream retryable", account=acc.id, attempt=attempt + 1, status=status, latency_ms=latency)
                continue
            log_event("WARN", f"{label} upstream rejected", account=acc.id, attempt=attempt + 1, status=status, latency_ms=latency)
            bump("failed_requests")
            stats["last_request_at"] = time.time()
            return None, None, _upstream_failure_response(status, parsed, text, endpoint)
        bump("failed_requests")
        stats["last_request_at"] = time.time()
        if last_status is None:
            return None, None, _gateway_error(503, "No available upstream accounts. Sync the local TeleAgent runtime or add an account in the admin panel.", "no_available_account", endpoint)
        log_event("ERROR", f"{label} exhausted retries", last_status=last_status)
        return None, None, _upstream_failure_response(last_status if last_status >= 400 else 502, last_parsed, last_body, endpoint)

    def normalize_openai_result_then_log(obj: dict[str, Any], resp: requests.Response, acc_id: str, usage_hint: Any) -> tuple[dict[str, Any], dict[str, Any] | None]:
        # Reuse adapter normalization in object form by round-tripping bytes.
        norm_bytes, usage = normalize_openai_response_bytes(compact_json(obj).encode("utf-8"), resp.headers.get("Content-Type", ""))
        return json.loads(norm_bytes.decode("utf-8")), usage

    def _post_stream(body: dict[str, Any], endpoint: str, label: str, *, requested_model: str = "", prompt_hint: int = 0):
        """Return (resp, acc, meta) on success or (None, None, error Response)."""
        body_bytes = compact_json(body).encode("utf-8")
        attempted: set[str] = set()
        attempts = max(1, int(cfg.get("max_attempts") or 3))
        last_status: int | None = None
        last_body = ""
        last_parsed: Any = None
        for attempt in range(attempts):
            acc = pool.acquire(attempted)
            if acc is None:
                break
            attempted.add(acc.id)
            t0 = time.monotonic()
            try:
                resp = upstream.request(acc, "POST", "/chat/completions", body_bytes, stream=True)
            except UpstreamTransportError as exc:
                latency = int((time.monotonic() - t0) * 1000)
                pool.mark_failure(acc.id, "network", str(exc)[:300])
                log_event("WARN", f"{label} transport error", account=acc.id, attempt=attempt + 1, latency_ms=latency, error=str(exc)[:160])
                continue
            latency = int((time.monotonic() - t0) * 1000)
            if resp.status_code == 200:
                log_event("INFO", f"{label} stream open", account=acc.id, attempt=attempt + 1, status=200, latency_ms=latency, stream=True)
                return resp, acc, {"latency_ms": latency, "endpoint": endpoint, "label": label, "requested_model": requested_model, "prompt_hint": prompt_hint}
            status = resp.status_code
            parsed = _read_json(resp)
            text = resp.text[:1000] if not parsed else ""
            resp.close()
            last_status, last_body, last_parsed = status, text, parsed
            if _retryable_status(status):
                pool.mark_failure(acc.id, _classify_status(status), _error_message(parsed, text or f"HTTP {status}")[:300], _retry_after(resp))
                log_event("WARN", f"{label} stream retryable", account=acc.id, attempt=attempt + 1, status=status, latency_ms=latency)
                continue
            log_event("WARN", f"{label} stream rejected", account=acc.id, attempt=attempt + 1, status=status, latency_ms=latency)
            bump("failed_requests")
            stats["last_request_at"] = time.time()
            return None, None, _upstream_failure_response(status, parsed, text, endpoint)
        bump("failed_requests")
        stats["last_request_at"] = time.time()
        if last_status is None:
            return None, None, _gateway_error(503, "No available upstream accounts. Sync the local TeleAgent runtime or add an account in the admin panel.", "no_available_account", endpoint)
        log_event("ERROR", f"{label} stream exhausted retries", last_status=last_status)
        return None, None, _upstream_failure_response(last_status if last_status >= 400 else 502, last_parsed, last_body, endpoint)

    # ----- OpenAI-compatible streaming generator --------------------------
    def _openai_stream_generator(resp: requests.Response, acc_id: str, meta: dict[str, Any]):
        t0 = time.monotonic()
        usage: dict[str, Any] | None = None
        done_sent = False
        finalized = False

        def finalize_success():
            nonlocal finalized
            if finalized:
                return
            finalized = True
            latency = int((time.monotonic() - t0) * 1000)
            pool.mark_success(acc_id, usage=usage, latency_ms=latency)
            log_event("INFO", f"{meta['label']} stream done", account=acc_id, latency_ms=latency, stream=True)
            bump("success_requests")
            stats["last_request_at"] = time.time()

        try:
            for raw_line in resp.iter_lines(decode_unicode=False):
                line, u = parse_upstream_sse_line(raw_line)
                if u is not None:
                    usage = u
                if line is None:
                    continue
                if line == "[DONE]":
                    yield "data: [DONE]\n\n"
                    done_sent = True
                    finalize_success()
                    break
                yield line + "\n\n"
            if not done_sent:
                yield "data: [DONE]\n\n"
                finalize_success()
        except GeneratorExit:
            # Client closed the connection; do not penalize the upstream account.
            finalize_success()
            raise
        except Exception as exc:
            if not finalized:
                finalized = True
                latency = int((time.monotonic() - t0) * 1000)
                pool.mark_failure(acc_id, "network", f"stream error: {exc}"[:300])
                log_event("WARN", f"{meta['label']} stream interrupted", account=acc_id, latency_ms=latency, error=str(exc)[:160])
                bump("failed_requests")
                stats["last_request_at"] = time.time()
            try:
                yield "data: " + compact_json(openai_error("Upstream stream interrupted", status=502, type_="api_error", code="stream_interrupted")) + "\n\n"
                yield "data: [DONE]\n\n"
            except Exception:
                pass
        finally:
            try:
                resp.close()
            except Exception:
                pass

    # ----- OpenAI streaming generator -------------------------------------
    def _anthropic_stream_generator(resp: requests.Response, acc_id: str, meta: dict[str, Any]):
        t0 = time.monotonic()
        translator = AnthropicStreamTranslator(meta["requested_model"], meta.get("prompt_hint", 0))
        usage_pool: dict[str, Any] | None = None
        finalized = False

        def finalize_success():
            nonlocal finalized
            if finalized:
                return
            finalized = True
            latency = int((time.monotonic() - t0) * 1000)
            if translator.usage_input is not None or translator.usage_output is not None:
                pool_usage = {
                    "prompt_tokens": translator.usage_input or 0,
                    "completion_tokens": translator.usage_output or 0,
                    "total_tokens": (translator.usage_input or 0) + (translator.usage_output or 0),
                }
            else:
                pool_usage = usage_pool
            pool.mark_success(acc_id, usage=pool_usage, latency_ms=latency)
            log_event("INFO", f"{meta['label']} stream done", account=acc_id, latency_ms=latency, stream=True)
            bump("success_requests")
            stats["last_request_at"] = time.time()

        try:
            for raw_line in resp.iter_lines(decode_unicode=False):
                line, u = parse_upstream_sse_line(raw_line)
                if u is not None:
                    usage_pool = u
                if line is None:
                    continue
                if line == "[DONE]":
                    break
                try:
                    obj = json.loads(line[6:])
                except Exception:
                    continue
                if isinstance(obj, dict) and obj.get("error") and not obj.get("choices"):
                    msg = _error_message(obj, "Upstream stream error")
                    for ev, data in translator.finalize():
                        yield anthropic_sse(ev, data)
                    yield anthropic_sse("error", anthropic_error(msg, type_="api_error"))
                    pool.mark_failure(acc_id, "server", msg[:300])
                    finalized = True
                    bump("failed_requests")
                    stats["last_request_at"] = time.time()
                    return
                for ev, data in translator.feed(obj):
                    yield anthropic_sse(ev, data)
            for ev, data in translator.finalize():
                yield anthropic_sse(ev, data)
            finalize_success()
        except GeneratorExit:
            finalize_success()
            raise
        except Exception as exc:
            if not finalized:
                finalized = True
                latency = int((time.monotonic() - t0) * 1000)
                pool.mark_failure(acc_id, "network", f"stream error: {exc}"[:300])
                log_event("WARN", f"{meta['label']} stream interrupted", account=acc_id, latency_ms=latency, error=str(exc)[:160])
                bump("failed_requests")
                stats["last_request_at"] = time.time()
            try:
                yield anthropic_sse("error", anthropic_error("Upstream stream interrupted", type_="api_error"))
            except Exception:
                pass
        finally:
            try:
                resp.close()
            except Exception:
                pass

    def _sse_headers() -> dict[str, str]:
        return {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no", "Connection": "keep-alive"}

    # ----- API routes ------------------------------------------------------
    @app.after_request
    def add_headers(resp: Response) -> Response:
        resp.headers.setdefault("Access-Control-Allow-Origin", "*")
        resp.headers.setdefault("Access-Control-Allow-Headers", "Authorization, Content-Type, x-api-key, anthropic-version, anthropic-beta, X-Admin-Token")
        resp.headers.setdefault("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
        resp.headers.setdefault("X-Gateway-Version", __version__)
        return resp

    def _parse_json_body(endpoint: str):
        raw = request.get_data(cache=False, as_text=False) or b""
        if not raw:
            return None, _gateway_error(400, "Request body must be a JSON object", "invalid_request", endpoint)
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            return None, _gateway_error(400, "Request body is not valid JSON", "invalid_json", endpoint)
        if not isinstance(body, dict):
            return None, _gateway_error(400, "Request body must be a JSON object", "invalid_request", endpoint)
        return body, None

    @app.get("/")
    def index():
        web_dir = root / "web"
        if (web_dir / "index.html").exists():
            return send_from_directory(str(web_dir), "index.html")
        return Response("TeleAgent Gateway is running. Admin UI files are missing.", status=200, mimetype="text/plain")

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True, "version": __version__, "uptime_seconds": int(time.time() - started_at), "accounts": pool.summary()})

    @app.route("/v1/models", methods=["GET", "OPTIONS"])
    def list_models():
        if request.method == "OPTIONS":
            return ("", 204)
        if not api_token_valid():
            return _gateway_error(401, "Invalid or missing API key", "invalid_api_key", "openai")
        created = int(started_at)
        data = []
        for m in MODEL_CATALOG:
            data.append({
                "id": m["id"], "object": "model", "type": "model", "created": created, "created_at": "2026-01-01T00:00:00Z",
                "owned_by": "teleagent", "display_name": m["name"], "name": m["name"],
                "context_window": m["context"], "max_output_tokens": m["max_output"],
            })
        return jsonify({"object": "list", "data": data, "has_more": False, "first_id": data[0]["id"], "last_id": data[-1]["id"]})

    @app.route("/v1/chat/completions", methods=["POST", "OPTIONS"])
    def chat_completions():
        if request.method == "OPTIONS":
            return ("", 204)
        if not api_token_valid():
            return _gateway_error(401, "Invalid or missing API key", "invalid_api_key", "openai")
        body, err = _parse_json_body("openai")
        if err is not None:
            return err
        bump("total_requests")
        bump("openai_requests")
        incoming_model = body.get("model")
        body["model"] = resolve_model(incoming_model, "openai")
        # TeleAgent upstream ignores OpenAI's forced tool_choice values
        # ("required" / {"type":"function",...}) and answers with pseudo-tool text.
        # Normalize to the portable "auto" mode whenever tools are supplied.
        if isinstance(body.get("tools"), list) and body["tools"]:
            tc = body.get("tool_choice")
            if tc not in ("auto", "none"):
                body["tool_choice"] = "auto"
        else:
            body.pop("tool_choice", None)
        stream = bool(body.get("stream"))
        if stream:
            bump("stream_requests")
            body["stream_options"] = {"include_usage": True}
            resp, acc, meta = _post_stream(body, "openai", "openai.chat", requested_model=body["model"])
            if resp is None:
                return meta
            gen = _openai_stream_generator(resp, acc.id, meta)
            return Response(stream_with_context(gen), status=200, mimetype="text/event-stream", headers=_sse_headers())
        _, result, err_resp = _post_nonstream(body, "openai", "openai.chat")
        if err_resp is not None:
            return err_resp
        return Response(compact_json(result["obj"]), status=200, mimetype="application/json")

    @app.route("/v1/messages", methods=["POST", "OPTIONS"])
    def anthropic_messages():
        if request.method == "OPTIONS":
            return ("", 204)
        if not api_token_valid():
            return _gateway_error(401, "Invalid or missing API key", "invalid_api_key", "anthropic")
        body, err = _parse_json_body("anthropic")
        if err is not None:
            return err
        bump("total_requests")
        bump("anthropic_requests")
        requested_model = str(body.get("model") or cfg.get("anthropic_model") or "claude")
        upstream_model = resolve_model(requested_model, "anthropic")
        try:
            converted = anthropic_request_to_openai(body, upstream_model)
        except ValueError as exc:
            return _gateway_error(400, str(exc), "invalid_request", "anthropic")
        stream = bool(converted.get("stream"))
        if stream:
            bump("stream_requests")
            hint = estimate_prompt_tokens(converted)
            resp, acc, meta = _post_stream(converted, "anthropic", "anthropic.messages", requested_model=requested_model, prompt_hint=hint)
            if resp is None:
                return meta
            gen = _anthropic_stream_generator(resp, acc.id, meta)
            return Response(stream_with_context(gen), status=200, mimetype="text/event-stream", headers=_sse_headers())
        _, result, err_resp = _post_nonstream(converted, "anthropic", "anthropic.messages")
        if err_resp is not None:
            return err_resp
        try:
            anth = openai_to_anthropic_response(result["obj"], requested_model)
        except Exception as exc:
            log_event("ERROR", "anthropic response translation failed", error=str(exc)[:200])
            return _gateway_error(502, "Failed to translate upstream response", "translation_error", "anthropic")
        return jsonify(anth)

    # ----- Admin API -------------------------------------------------------
    def admin_required():
        if not admin_token_valid():
            return jsonify({"error": {"message": "Admin token required", "type": "authentication_error"}}), 401
        return None

    @app.get("/admin/api/overview")
    def admin_overview():
        denied = admin_required()
        if denied:
            return denied
        with stats_lock:
            stats_snapshot = dict(stats)
        safe_cfg = {
            "host": cfg.get("host"), "port": cfg.get("port"),
            "gateway_api_key": cfg.get("gateway_api_key"), "upstream_base": cfg.get("upstream_base"),
            "upstream_route": cfg.get("upstream_route"), "app_version": cfg.get("app_version"),
            "default_model": cfg.get("default_model"), "anthropic_model": cfg.get("anthropic_model"),
            "model_map": cfg.get("model_map"), "max_attempts": cfg.get("max_attempts"),
            "rate_limit_cooldown_seconds": cfg.get("rate_limit_cooldown_seconds"),
            "failure_cooldown_seconds": cfg.get("failure_cooldown_seconds"),
            "read_timeout": cfg.get("read_timeout"), "connect_timeout": cfg.get("connect_timeout"),
            "auto_sync_runtime": cfg.get("auto_sync_runtime"), "auto_sync_interval_seconds": cfg.get("auto_sync_interval_seconds"),
            "test_model": cfg.get("test_model"),
        }
        return jsonify({
            "version": __version__, "uptime_seconds": int(time.time() - started_at), "stats": stats_snapshot,
            "accounts": pool.summary(), "config": safe_cfg, "models": MODEL_CATALOG,
            "base_url": f"http://{request.host}",
        })

    @app.get("/admin/api/logs")
    def admin_logs():
        denied = admin_required()
        if denied:
            return denied
        try:
            limit = max(1, min(600, int(request.args.get("limit", "200"))))
        except Exception:
            limit = 200
        with logs_lock:
            items = list(logs)[-limit:][::-1]
        return jsonify({"logs": items})

    @app.get("/admin/api/accounts")
    def admin_accounts():
        denied = admin_required()
        if denied:
            return denied
        return jsonify({"accounts": pool.list_public(), "summary": pool.summary()})

    @app.get("/admin/api/balance")
    def admin_balance():
        denied = admin_required()
        if denied:
            return denied
        force = request.args.get("fresh", "").lower() in ("1", "true", "yes")
        try:
            data = balance.get_balance(force=force)
        except BalanceError as exc:
            response = jsonify({"error": {"message": str(exc), "type": "balance_unavailable", "code": exc.code}})
            response.status_code = exc.status
        else:
            response = jsonify({"balance": data})
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/admin/api/tasks")
    def admin_tasks():
        denied = admin_required()
        if denied:
            return denied
        force = request.args.get("fresh", "").lower() in ("1", "true", "yes")
        account_id = str(request.args.get("account_id") or "").strip() or None
        try:
            data = tasks.list_tasks(account_id=account_id, force=force)
        except TaskError as exc:
            response = jsonify({"error": {"message": str(exc), "type": "tasks_unavailable", "code": exc.code}})
            response.status_code = exc.status
        else:
            response = jsonify({"tasks": data})
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/admin/api/tasks/run")
    def admin_tasks_run():
        denied = admin_required()
        if denied:
            return denied
        payload = request.get_json(silent=True)
        if payload is not None and not isinstance(payload, dict):
            return jsonify({"error": {"message": "JSON object expected", "type": "invalid_request_error"}}), 400
        account_id = str((payload or {}).get("account_id") or "").strip() or None
        try:
            data, run = tasks.run_tasks(account_id=account_id)
        except TaskError as exc:
            log_event("WARNING", "points task run failed", account=account_id or "auto", code=exc.code)
            response = jsonify({"error": {"message": str(exc), "type": "tasks_unavailable", "code": exc.code}})
            response.status_code = exc.status
        else:
            log_event("INFO", "points tasks executed", account=run["account_id"], requested=run["requested"],
                      claimed=run["claimed"], failed=run["failed"])
            response = jsonify({"tasks": data, "run": run})
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/admin/api/accounts")
    def admin_add_account():
        denied = admin_required()
        if denied:
            return denied
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": {"message": "JSON object expected", "type": "invalid_request_error"}}), 400
        try:
            public, created = pool.add(payload)
        except AccountError as exc:
            return jsonify({"error": {"message": str(exc), "type": "invalid_request_error"}}), 400
        log_event("INFO", "account added" if created else "account updated", account=public.get("id"))
        return jsonify({"account": public, "created": created}), (201 if created else 200)

    @app.route("/admin/api/accounts/<acc_id>", methods=["GET", "PATCH", "PUT", "DELETE"])
    def admin_account_item(acc_id: str):
        denied = admin_required()
        if denied:
            return denied
        if request.method == "GET":
            public = pool.get_public(acc_id)
            if not public:
                return jsonify({"error": {"message": "Account not found", "type": "not_found_error"}}), 404
            return jsonify({"account": public})
        if request.method == "DELETE":
            if not pool.delete(acc_id):
                return jsonify({"error": {"message": "Account not found", "type": "not_found_error"}}), 404
            log_event("INFO", "account deleted", account=acc_id)
            return jsonify({"ok": True})
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": {"message": "JSON object expected", "type": "invalid_request_error"}}), 400
        try:
            public = pool.update(acc_id, payload)
        except KeyError:
            return jsonify({"error": {"message": "Account not found", "type": "not_found_error"}}), 404
        except AccountError as exc:
            return jsonify({"error": {"message": str(exc), "type": "invalid_request_error"}}), 400
        log_event("INFO", "account updated", account=acc_id)
        return jsonify({"account": public})

    @app.post("/admin/api/accounts/<acc_id>/reset")
    def admin_reset_account(acc_id: str):
        denied = admin_required()
        if denied:
            return denied
        try:
            public = pool.reset(acc_id)
        except KeyError:
            return jsonify({"error": {"message": "Account not found", "type": "not_found_error"}}), 404
        log_event("INFO", "account reset", account=acc_id)
        return jsonify({"account": public})

    @app.post("/admin/api/accounts/<acc_id>/test")
    def admin_test_account(acc_id: str):
        denied = admin_required()
        if denied:
            return denied
        acc = pool.get_credentials(acc_id)
        if not acc:
            return jsonify({"error": {"message": "Account not found", "type": "not_found_error"}}), 404
        test_body = {"model": cfg.get("test_model") or "chat-nano", "messages": [{"role": "user", "content": "Reply with exactly: OK"}], "max_tokens": 16, "temperature": 0, "stream": False}
        t0 = time.monotonic()
        try:
            resp = upstream.request(acc, "POST", "/chat/completions", compact_json(test_body).encode("utf-8"), stream=False)
        except UpstreamTransportError as exc:
            latency = int((time.monotonic() - t0) * 1000)
            pool.mark_failure(acc.id, "network", str(exc)[:300])
            log_event("WARN", "account test network error", account=acc.id, latency_ms=latency)
            return jsonify({"ok": False, "status": 0, "latency_ms": latency, "error": str(exc)[:300]})
        latency = int((time.monotonic() - t0) * 1000)
        parsed = _read_json(resp)
        if resp.status_code == 200 and isinstance(parsed, dict) and not parsed.get("error"):
            usage = parsed.get("usage") if isinstance(parsed.get("usage"), dict) else None
            pool.mark_success(acc.id, usage=usage, latency_ms=latency)
            log_event("INFO", "account test ok", account=acc.id, latency_ms=latency, status=200)
            reply = ""
            try:
                reply = str(parsed["choices"][0]["message"].get("content") or "")[:80]
            except Exception:
                pass
            return jsonify({"ok": True, "status": 200, "latency_ms": latency, "model": cfg.get("test_model") or "chat-nano", "reply": reply, "usage": usage})
        status = resp.status_code
        message = _error_message(parsed, resp.text[:300] if not parsed else f"HTTP {status}")[:300]
        if status == 200:
            status_for_failure = 502
            pool.mark_failure(acc.id, "server", message)
        else:
            status_for_failure = status
            pool.mark_failure(acc.id, _classify_status(status), message, _retry_after(resp))
        log_event("WARN", "account test failed", account=acc.id, status=status, latency_ms=latency)
        return jsonify({"ok": False, "status": status_for_failure, "latency_ms": latency, "error": message})

    @app.post("/admin/api/sync-runtime")
    @app.post("/admin/api/accounts/sync-runtime")
    def admin_sync_runtime():
        denied = admin_required()
        if denied:
            return denied
        try:
            public, created, auth = sync_runtime_to_pool(pool, app_version=str(cfg.get("app_version") or DEFAULT_APP_VERSION), name="本机 TeleAgent")
        except Exception as exc:
            msg = str(exc)
            log_event("WARN", "runtime sync failed", error=msg[:200])
            return jsonify({"error": {"message": msg[:500], "type": "runtime_sync_error"}}), 404
        log_event("INFO", "runtime synced", account=public.get("id"), created=bool(created), pid=auth.pid)
        return jsonify({"ok": True, "created": bool(created), "account": public, "pid": auth.pid, "summary": pool.summary()})

    # ----- optional background runtime sync -------------------------------
    stop_event = threading.Event()

    def _auto_sync_loop():
        interval = max(15, int(cfg.get("auto_sync_interval_seconds") or 60))
        last_state: tuple[Any, ...] | None = None
        while not stop_event.wait(interval):
            try:
                public, created, auth = sync_runtime_to_pool(pool, app_version=str(cfg.get("app_version") or DEFAULT_APP_VERSION), name="本机 TeleAgent")
                state = (auth.pid, auth.token[-8:], auth.device_id)
                if created or state != last_state:
                    log_event("INFO", "runtime auto-synced", account=public.get("id"), created=bool(created), pid=auth.pid)
                last_state = state
            except Exception as exc:
                msg = str(exc)
                if last_state != ("error", msg):
                    log_event("DEBUG", "runtime auto-sync skipped", reason=msg[:160])
                last_state = ("error", msg)

    auto_sync_enabled = bool(cfg.get("auto_sync_runtime")) and os.environ.get("TELEAGENT_DISABLE_AUTO_SYNC") != "1"
    auto_sync_thread: threading.Thread | None = None
    if auto_sync_enabled:
        auto_sync_thread = threading.Thread(target=_auto_sync_loop, name="runtime-auto-sync", daemon=True)
        auto_sync_thread.start()

    @app.post("/admin/api/auto-sync/stop")
    def admin_stop_auto_sync():
        denied = admin_required()
        if denied:
            return denied
        stop_event.set()
        return jsonify({"ok": True})

    # ----- generic errors --------------------------------------------------
    @app.errorhandler(404)
    def not_found(_exc):
        if request.path.startswith("/v1/"):
            ep = "anthropic" if request.path.startswith("/v1/messages") else "openai"
            return _gateway_error(404, "Endpoint not found", "not_found", ep)
        return jsonify({"error": {"message": "Not found", "type": "not_found_error"}}), 404

    @app.errorhandler(405)
    def method_not_allowed(_exc):
        return jsonify({"error": {"message": "Method not allowed", "type": "invalid_request_error"}}), 405

    @app.errorhandler(413)
    def too_large(_exc):
        return jsonify({"error": {"message": "Request body too large", "type": "invalid_request_error"}}), 413

    @app.errorhandler(Exception)
    def unhandled(exc):
        log_event("ERROR", "unhandled exception", error=f"{type(exc).__name__}: {exc}"[:300])
        if request.path.startswith("/v1/messages"):
            return jsonify(anthropic_error("Internal gateway error", type_="api_error")), 500
        if request.path.startswith("/v1/"):
            return jsonify(openai_error("Internal gateway error", status=500, type_="api_error")), 500
        return jsonify({"error": {"message": "Internal server error", "type": "api_error"}}), 500

    app.extensions["teleagent_state"] = {
        "config": cfg, "pool": pool, "upstream": upstream, "balance": balance, "tasks": tasks, "stats": stats, "logs": logs,
        "data_dir": data_path, "stop_event": stop_event, "logger": logger,
    }
    return app


app = create_app()


def _print_startup(data_path: Path, cfg: dict[str, Any]) -> None:
    host = cfg.get("host", "127.0.0.1")
    port = cfg.get("port", 8787)
    print("=" * 64, flush=True)
    print(f"TeleAgent Gateway {__version__}", flush=True)
    print(f"Admin panel : http://{host}:{port}/#token={cfg.get('admin_token')}", flush=True)
    print(f"OpenAI base : http://{host}:{port}/v1   (API key: {cfg.get('gateway_api_key')})", flush=True)
    print(f"Anthropic   : http://{host}:{port}     (ANTHROPIC_BASE_URL, same API key)", flush=True)
    print(f"Data dir    : {data_path}", flush=True)
    print("=" * 64, flush=True)


if __name__ == "__main__":
    state = app.extensions["teleagent_state"]
    cfg = state["config"]
    _print_startup(state["data_dir"], cfg)
    app.run(host=str(cfg.get("host") or "127.0.0.1"), port=int(cfg.get("port") or 8787), threaded=True, debug=False, use_reloader=False)
