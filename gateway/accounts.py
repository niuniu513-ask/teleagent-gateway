"""Thread-safe account pool with credential masking, cooldown and usage statistics."""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .signer import DEFAULT_APP_VERSION


class AccountError(ValueError):
    pass


def _atomic_write_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def _clean_text(value: Any, field_name: str, *, required: bool = False, max_len: int = 8192, allow_unicode: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise AccountError(f"{field_name} 必须是字符串")
    value = value.strip()
    if required and not value:
        raise AccountError(f"{field_name} 不能为空")
    if len(value) > max_len:
        raise AccountError(f"{field_name} 过长")
    if any((ord(c) < 0x20 and c not in "\t") or ord(c) == 0x7F for c in value):
        raise AccountError(f"{field_name} 包含控制字符")
    if not allow_unicode and any(ord(c) > 0x7E for c in value):
        raise AccountError(f"{field_name} 只能包含可见 ASCII 字符")
    return value


def decode_token_info(token: str, now: float | None = None) -> dict[str, Any]:
    """Read non-secret claims from the JWT part for display and expiry checks."""
    now = time.time() if now is None else now
    info: dict[str, Any] = {"valid_jwt": False, "expired": False}
    try:
        jwt_part = token.split(":", 1)[1] if token.startswith("Em9xR4:") else token
        parts = jwt_part.split(".")
        if len(parts) != 3:
            return info
        payload_seg = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_seg).decode("utf-8"))
        if not isinstance(payload, dict):
            return info
        info["valid_jwt"] = True
        for key in ("exp", "iat", "nbf", "abs", "accountId", "userId", "accountName", "userName", "tenant", "jti"):
            if key in payload:
                info[key] = payload[key]
        for key in ("exp", "nbf", "iat", "abs"):
            if isinstance(info.get(key), (int, float)):
                info[key + "_iso"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(info[key]))
        if isinstance(info.get("exp"), (int, float)):
            info["expires_in"] = max(0, int(info["exp"] - now))
            info["expired"] = info["exp"] <= now + 15
        return info
    except Exception:
        return info


def mask_token(token: str) -> str:
    if not token:
        return ""
    if token.startswith("Em9xR4:") and len(token) > 30:
        return f"Em9xR4:{token[7:17]}…{token[-6:]}  ·  {len(token)} 字符"
    return f"{token[:6]}…{token[-4:]}  ·  {len(token)} 字符"


@dataclass
class Account:
    id: str
    name: str
    token: str
    device_id: str = ""
    install_id: str = ""
    app_version: str = DEFAULT_APP_VERSION
    enabled: bool = True
    weight: int = 1
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_record(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "token": self.token,
            "device_id": self.device_id,
            "install_id": self.install_id,
            "app_version": self.app_version,
            "enabled": self.enabled,
            "weight": self.weight,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_record(cls, raw: dict[str, Any]) -> "Account":
        return cls(
            id=str(raw["id"]),
            name=str(raw.get("name") or "TeleAgent"),
            token=str(raw.get("token") or ""),
            device_id=str(raw.get("device_id") or ""),
            install_id=str(raw.get("install_id") or ""),
            app_version=str(raw.get("app_version") or DEFAULT_APP_VERSION),
            enabled=bool(raw.get("enabled", True)),
            weight=max(1, min(100, int(raw.get("weight") or 1))),
            created_at=float(raw.get("created_at") or time.time()),
            updated_at=float(raw.get("updated_at") or time.time()),
        )


class AccountPool:
    def __init__(
        self,
        accounts_path: str,
        state_path: str,
        config: dict[str, Any] | None = None,
        logger=None,
    ) -> None:
        self.accounts_path = accounts_path
        self.state_path = state_path
        self.config = config or {}
        self.log = logger or (lambda *args, **kwargs: None)
        self._lock = threading.RLock()
        self._accounts: dict[str, Account] = {}
        self._runtime: dict[str, dict[str, Any]] = {}
        self._stats: dict[str, dict[str, Any]] = {}
        self._last_picked: dict[str, float] = {}
        self._load()

    # ------------------------------------------------------------------ storage
    def _empty_stats(self) -> dict[str, Any]:
        return {
            "success_requests": 0,
            "failed_requests": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "last_used_at": 0,
            "last_latency_ms": 0,
        }

    def _load(self) -> None:
        with self._lock:
            if os.path.exists(self.accounts_path):
                try:
                    raw = json.loads(open(self.accounts_path, encoding="utf-8").read())
                    records = raw.get("accounts", []) if isinstance(raw, dict) else raw
                    for item in records:
                        acc = Account.from_record(item)
                        if acc.id and acc.token:
                            self._accounts[acc.id] = acc
                except Exception as exc:
                    self.log("ERROR", f"读取 accounts.json 失败: {exc}")
            if os.path.exists(self.state_path):
                try:
                    raw = json.loads(open(self.state_path, encoding="utf-8").read())
                    self._stats = dict(raw.get("stats") or {})
                    self._runtime = dict(raw.get("runtime") or {})
                except Exception as exc:
                    self.log("WARN", f"读取 state.json 失败，已忽略: {exc}")
            for acc_id in self._accounts:
                self._stats.setdefault(acc_id, self._empty_stats())
                self._runtime.setdefault(acc_id, {"status": "ok", "failures": 0, "cooldown_until": 0, "last_error": ""})

    def _save_accounts(self) -> None:
        payload = {
            "version": 1,
            "note": "本地明文凭据文件；仅保存在本机，请勿提交到公开仓库。",
            "accounts": [a.to_record() for a in self._accounts.values()],
        }
        _atomic_write_json(self.accounts_path, payload)

    def _save_state(self) -> None:
        try:
            _atomic_write_json(
                self.state_path,
                {"version": 1, "stats": self._stats, "runtime": self._runtime},
            )
        except Exception as exc:
            self.log("WARN", f"保存 state.json 失败: {exc}")

    # ------------------------------------------------------------------ status
    def _effective_status(self, acc: Account, now: float | None = None) -> str:
        now = time.time() if now is None else now
        if not acc.enabled:
            return "disabled"
        rt = self._runtime.get(acc.id) or {}
        status = rt.get("status", "ok")
        if status == "cooldown" and float(rt.get("cooldown_until", 0)) <= now:
            rt.update({"status": "ok", "cooldown_until": 0, "failures": 0})
            status = "ok"
        if status == "invalid":
            return "invalid"
        info = decode_token_info(acc.token, now)
        if info.get("expired"):
            return "expired"
        return "ok"

    def _public_locked(self, acc: Account, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        rt = self._runtime.get(acc.id) or {}
        status = self._effective_status(acc, now)
        stats = copy.deepcopy(self._stats.get(acc.id) or self._empty_stats())
        return {
            "id": acc.id,
            "name": acc.name,
            "enabled": acc.enabled,
            "weight": acc.weight,
            "device_id": acc.device_id,
            "install_id": acc.install_id,
            "app_version": acc.app_version,
            "created_at": acc.created_at,
            "updated_at": acc.updated_at,
            "masked_token": mask_token(acc.token),
            "token_info": decode_token_info(acc.token, now),
            "status": status,
            "failures": int(rt.get("failures", 0)),
            "last_error": str(rt.get("last_error", "")),
            "cooldown_remaining": max(0, int(float(rt.get("cooldown_until", 0)) - now)),
            "stats": stats,
        }

    def list_public(self) -> list[dict[str, Any]]:
        with self._lock:
            now = time.time()
            return [self._public_locked(a, now) for a in self._accounts.values()]

    def get_public(self, acc_id: str) -> dict[str, Any] | None:
        with self._lock:
            acc = self._accounts.get(acc_id)
            return self._public_locked(acc) if acc else None

    def get_credentials(self, acc_id: str) -> Account | None:
        """Full credentials for internal upstream use only."""
        with self._lock:
            acc = self._accounts.get(acc_id)
            return copy.deepcopy(acc) if acc else None

    def summary(self) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            counts: dict[str, int] = {}
            totals = {"success_requests": 0, "failed_requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
            for acc in self._accounts.values():
                st = self._effective_status(acc, now)
                counts[st] = counts.get(st, 0) + 1
                stats = self._stats.get(acc.id) or self._empty_stats()
                for key in totals:
                    totals[key] += int(stats.get(key, 0) or 0)
            return {
                "accounts_total": len(self._accounts),
                "accounts_available": counts.get("ok", 0),
                "status_counts": counts,
                **totals,
            }

    # ------------------------------------------------------------------ mutations
    def _validate_payload(self, payload: dict[str, Any], *, partial: bool = False) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise AccountError("请求体必须是 JSON 对象")
        out: dict[str, Any] = {}
        if not partial or "name" in payload:
            out["name"] = _clean_text(payload.get("name") or "TeleAgent 账号", "name", max_len=80, allow_unicode=True)
        if not partial or "token" in payload:
            token = _clean_text(payload.get("token"), "token", required=True)
            if len(token) < 20 or token.count(".") < 2:
                raise AccountError("token 看起来不是有效的 TeleAgent 凭据")
            out["token"] = token
        if not partial or "install_id" in payload:
            out["install_id"] = _clean_text(payload.get("install_id"), "install_id", required=True, max_len=128)
        if not partial or "device_id" in payload:
            out["device_id"] = _clean_text(payload.get("device_id") or "", "device_id", max_len=128)
        if not partial or "app_version" in payload:
            out["app_version"] = _clean_text(payload.get("app_version") or DEFAULT_APP_VERSION, "app_version", max_len=32)
        if not partial or "enabled" in payload:
            out["enabled"] = bool(payload.get("enabled", True))
        if not partial or "weight" in payload:
            try:
                out["weight"] = max(1, min(100, int(payload.get("weight") or 1)))
            except (TypeError, ValueError) as exc:
                raise AccountError("weight 必须是 1-100 的整数") from exc
        return out

    def _upsert_locked(self, fields: dict[str, Any], *, preserve_disabled: bool = False) -> tuple[Account, bool]:
        existing = next((a for a in self._accounts.values() if a.install_id == fields["install_id"]), None)
        now = time.time()
        if existing:
            for key in ("name", "token", "device_id", "install_id", "app_version", "weight"):
                if key in fields:
                    setattr(existing, key, fields[key])
            if not preserve_disabled and "enabled" in fields:
                existing.enabled = bool(fields["enabled"])
            existing.updated_at = now
            acc = existing
            created = False
            self._runtime[acc.id] = {"status": "ok", "failures": 0, "cooldown_until": 0, "last_error": ""}
        else:
            base = "acc_" + hashlib.sha256(fields["install_id"].encode("utf-8")).hexdigest()[:10]
            acc_id = base
            if acc_id in self._accounts:
                acc_id = base + "_" + uuid.uuid4().hex[:4]
            acc = Account(
                id=acc_id,
                name=fields.get("name", "TeleAgent 账号"),
                token=fields["token"],
                device_id=fields.get("device_id", ""),
                install_id=fields["install_id"],
                app_version=fields.get("app_version", DEFAULT_APP_VERSION),
                enabled=fields.get("enabled", True),
                weight=fields.get("weight", 1),
                created_at=now,
                updated_at=now,
            )
            self._accounts[acc.id] = acc
            self._stats[acc.id] = self._empty_stats()
            self._runtime[acc.id] = {"status": "ok", "failures": 0, "cooldown_until": 0, "last_error": ""}
            created = True
        self._save_accounts()
        self._save_state()
        return acc, created

    def add(self, payload: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        fields = self._validate_payload(payload)
        with self._lock:
            acc, created = self._upsert_locked(fields)
            return self._public_locked(acc), created

    def upsert_runtime(self, *, token: str, device_id: str, install_id: str, app_version: str = DEFAULT_APP_VERSION, name: str = "本机 TeleAgent") -> tuple[dict[str, Any], bool]:
        fields = self._validate_payload(
            {
                "name": name,
                "token": token,
                "device_id": device_id,
                "install_id": install_id,
                "app_version": app_version,
                "enabled": True,
                "weight": 1,
            }
        )
        with self._lock:
            acc, created = self._upsert_locked(fields, preserve_disabled=True)
            return self._public_locked(acc), created

    def update(self, acc_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            acc = self._accounts.get(acc_id)
            if not acc:
                raise KeyError(acc_id)
            fields = self._validate_payload(patch, partial=True)
            credentials_changed = any(k in fields and fields[k] != getattr(acc, k) for k in ("token", "install_id", "device_id", "app_version"))
            for key, value in fields.items():
                setattr(acc, key, value)
            acc.updated_at = time.time()
            if credentials_changed or patch.get("reset"):
                self._runtime[acc.id] = {"status": "ok", "failures": 0, "cooldown_until": 0, "last_error": ""}
            self._save_accounts()
            self._save_state()
            return self._public_locked(acc)

    def delete(self, acc_id: str) -> bool:
        with self._lock:
            if acc_id not in self._accounts:
                return False
            del self._accounts[acc_id]
            self._runtime.pop(acc_id, None)
            self._stats.pop(acc_id, None)
            self._save_accounts()
            self._save_state()
            return True

    # ------------------------------------------------------------------ selection / reporting
    def acquire(self, exclude: set[str] | None = None) -> Account | None:
        exclude = exclude or set()
        with self._lock:
            now = time.time()
            candidates = [
                acc
                for acc in self._accounts.values()
                if acc.id not in exclude and self._effective_status(acc, now) == "ok"
            ]
            if not candidates:
                return None
            candidates.sort(
                key=lambda a: (
                    self._last_picked.get(a.id, 0.0) / max(1, a.weight),
                    self._stats.get(a.id, {}).get("last_used_at", 0) / max(1, a.weight),
                    a.id,
                )
            )
            chosen = candidates[0]
            self._last_picked[chosen.id] = time.time()
            return Account(**chosen.to_record())

    def _stat(self, acc_id: str) -> dict[str, Any]:
        return self._stats.setdefault(acc_id, self._empty_stats())

    def _exists(self, acc_id: str) -> bool:
        if acc_id not in self._accounts:
            self.log("WARN", f"更新状态时账号已不存在: {acc_id}")
            return False
        return True

    def mark_success(self, acc_id: str, *, usage: dict[str, Any] | None = None, latency_ms: int | None = None) -> None:
        with self._lock:
            if not self._exists(acc_id):
                return
            now = time.time()
            self._runtime[acc_id] = {"status": "ok", "failures": 0, "cooldown_until": 0, "last_error": ""}
            st = self._stat(acc_id)
            st["success_requests"] = int(st.get("success_requests", 0)) + 1
            st["last_used_at"] = now
            if latency_ms is not None:
                st["last_latency_ms"] = int(latency_ms)
            if isinstance(usage, dict):
                self._apply_usage_locked(st, usage)
            self._save_state()

    def add_usage(self, acc_id: str, usage: dict[str, Any] | None) -> None:
        if not isinstance(usage, dict):
            return
        with self._lock:
            if not self._exists(acc_id):
                return
            self._apply_usage_locked(self._stat(acc_id), usage)
            self._save_state()

    @staticmethod
    def _apply_usage_locked(st: dict[str, Any], usage: dict[str, Any]) -> None:
        try:
            prompt = int(usage.get("prompt_tokens") or 0)
            completion = int(usage.get("completion_tokens") or 0)
            total = int(usage.get("total_tokens") or (prompt + completion))
        except (TypeError, ValueError):
            return
        st["prompt_tokens"] = int(st.get("prompt_tokens", 0)) + max(0, prompt)
        st["completion_tokens"] = int(st.get("completion_tokens", 0)) + max(0, completion)
        st["total_tokens"] = int(st.get("total_tokens", 0)) + max(0, total)

    def mark_failure(self, acc_id: str, kind: str, message: str, retry_after: float | None = None) -> None:
        """kind: auth | rate_limit | server | network"""
        with self._lock:
            if not self._exists(acc_id):
                return
            message = str(message or "")[:500]
            rt = self._runtime.setdefault(acc_id, {"status": "ok", "failures": 0, "cooldown_until": 0, "last_error": ""})
            rt["failures"] = int(rt.get("failures", 0)) + 1
            rt["last_error"] = message
            st = self._stat(acc_id)
            st["failed_requests"] = int(st.get("failed_requests", 0)) + 1
            st["last_used_at"] = time.time()
            if kind == "auth":
                rt["status"] = "invalid"
            elif kind == "rate_limit":
                seconds = retry_after if retry_after and retry_after > 0 else float(self.config.get("rate_limit_cooldown_seconds", 30))
                rt["status"] = "cooldown"
                rt["cooldown_until"] = time.time() + min(max(seconds, 1), 3600)
            else:
                seconds = float(self.config.get("failure_cooldown_seconds", 5))
                rt["status"] = "cooldown"
                rt["cooldown_until"] = time.time() + max(1, seconds)
            self._save_state()

    def reset(self, acc_id: str) -> dict[str, Any]:
        with self._lock:
            if acc_id not in self._accounts:
                raise KeyError(acc_id)
            self._runtime[acc_id] = {"status": "ok", "failures": 0, "cooldown_until": 0, "last_error": ""}
            self._save_state()
            return self._public_locked(self._accounts[acc_id])
