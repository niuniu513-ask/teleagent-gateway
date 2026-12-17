"""TeleAgent Gateway smoke test.

Usage:
    python tests/smoke_test.py                 # full test (sends one tiny chat request)
    python tests/smoke_test.py --skip-chat     # no upstream token consumption
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

import requests

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "data" / "config.json"


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)
    print(f"  PASS  {message}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="")
    parser.add_argument("--skip-chat", action="store_true")
    args = parser.parse_args()

    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    base = (args.base_url or f"http://{cfg.get('host', '127.0.0.1')}:{cfg.get('port', 8787)}").rstrip("/")
    admin = cfg["admin_token"]
    api_key = cfg["gateway_api_key"]
    admin_h = {"X-Admin-Token": admin}
    api_h = {"Authorization": f"Bearer {api_key}"}

    print(f"[1] Service & admin panel  ({base})")
    r = requests.get(base + "/healthz", timeout=15)
    check(r.status_code == 200 and r.json().get("ok") is True, "GET /healthz returns ok")
    r = requests.get(base + "/", timeout=15)
    check(r.status_code == 200 and "TeleAgent" in r.text and "text/html" in r.headers.get("Content-Type", ""), "admin panel HTML is served")
    r = requests.get(base + "/admin/api/overview", timeout=15)
    check(r.status_code == 401, "admin API rejects missing token")
    r = requests.get(base + "/admin/api/overview", headers=admin_h, timeout=15)
    check(r.status_code == 200 and "stats" in r.json() and "models" in r.json(), "admin overview returns stats/models")

    print("[2] Account pool")
    r = requests.get(base + "/admin/api/accounts", headers=admin_h, timeout=15)
    check(r.status_code == 200, "accounts endpoint reachable")
    body = r.json()
    accounts = body.get("accounts") or []
    check(len(accounts) >= 1, f"account pool contains {len(accounts)} account(s)")
    check(all("token" not in a or a["token"] == "" for a in accounts), "accounts API does not expose raw token")

    print("[3] OpenAI-compatible models")
    r = requests.get(base + "/v1/models", timeout=15)
    check(r.status_code == 401, "model listing requires API key")
    r = requests.get(base + "/v1/models", headers=api_h, timeout=15)
    check(r.status_code == 200 and len(r.json().get("data", [])) >= 1, "authorized model listing works")

    if not args.skip_chat:
        print("[4] Live chat completion (OpenAI format)")
        r = requests.post(
            base + "/v1/chat/completions",
            headers={**api_h, "Content-Type": "application/json"},
            json={
                "model": "gpt-4o-mini",
                "messages": [{"role": "user", "content": "Reply with exactly: PONG"}],
                "max_tokens": 128,
                "stream": False,
            },
            timeout=180,
        )
        check(r.status_code == 200, "chat completion HTTP 200")
        data = r.json()
        check(bool(data.get("choices")), "response contains choices (unknown gpt-* alias mapped upstream)")
        choice = data["choices"][0]
        print(f"        upstream model={data.get('model')} finish={choice.get('finish_reason')} usage={data.get('usage')}")

        print("[5] Streaming chat completion")
        with requests.post(
            base + "/v1/chat/completions",
            headers={**api_h, "Content-Type": "application/json"},
            json={"model": "chat-flash", "messages": [{"role": "user", "content": "Count from 1 to 3."}], "max_tokens": 128, "stream": True},
            stream=True,
            timeout=180,
        ) as sr:
            check(sr.status_code == 200 and "text/event-stream" in sr.headers.get("Content-Type", ""), "stream returns text/event-stream")
            done = False
            chunks = 0
            for line in sr.iter_lines(decode_unicode=False):
                if line and line.startswith(b"data: "):
                    payload = line[6:]
                    if payload.strip() == b"[DONE]":
                        done = True
                    else:
                        chunks += 1
            check(chunks >= 1 and done, f"received {chunks} SSE chunks and [DONE]")

        print("[6] Anthropic-compatible messages")
        r = requests.post(
            base + "/v1/messages",
            headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "Content-Type": "application/json"},
            json={"model": "claude-sonnet-4-5", "max_tokens": 256, "messages": [{"role": "user", "content": "Reply with the single word: HELLO"}]},
            timeout=180,
        )
        check(r.status_code == 200, "Anthropic messages HTTP 200")
        ad = r.json()
        check(ad.get("type") == "message" and isinstance(ad.get("content"), list), "Anthropic response shape is valid")
        print(f"        stop_reason={ad.get('stop_reason')} usage={ad.get('usage')}")

    print("\nALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"\nSMOKE TEST FAILED: {type(exc).__name__}: {exc}")
        sys.exit(1)
