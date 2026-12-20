"""Offline tests for the read-only account-center balance feature."""
from __future__ import annotations

import os
from pathlib import Path
import logging
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gateway.accounts import Account
from gateway.balance import ACCOUNT_CENTER_PATH, BalanceError, BalanceService
from gateway.upstream import UpstreamClient, UpstreamTransportError


class FakeResponse:
    def __init__(self, status=200, payload=None, *, raw=None):
        self.status_code = status
        self._payload = payload
        self._raw = raw

    def json(self):
        if self._raw is not None:
            raise ValueError(self._raw)
        return self._payload


class FakeUpstream:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def service_request(self, account, method, path, *, timeout=10.0):
        self.calls.append((account.id, method, path, timeout))
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, Exception):
            raise item
        return item


class FakePool:
    def __init__(self, public=None):
        self.public = public if public is not None else [{
            "id": "acc_test", "name": "测试账号", "enabled": True, "status": "ok",
            "token_info": {"userName": "user_test"},
        }]
        self.account = Account(id="acc_test", name="测试账号", token="fake", install_id="install-test", device_id="dev-test")

    def list_public(self):
        return self.public

    def get_credentials(self, acc_id):
        return self.account if acc_id == "acc_test" else None


def good(points="006499.96", **extra):
    data = {"current_points_balance": points, "plan_display_name": "免费版", "max_concurrent_tasks": 3, "is_free_benefit": True}
    data.update(extra)
    return FakeResponse(200, {"code": 200, "msg": "success", "data": data})


class BalanceServiceTests(unittest.TestCase):
    def service(self, upstream, pool=None, ttl=5.0):
        return BalanceService(pool or FakePool(), upstream, ttl_seconds=ttl, timeout_seconds=10.0)

    def test_reads_real_schema_and_normalizes_points(self):
        upstream = FakeUpstream(good())
        result = self.service(upstream).get_balance()
        self.assertEqual(result["points"], "6499.96")
        self.assertEqual(result["plan"], "免费版")
        self.assertEqual(result["max_concurrent_tasks"], 3)
        self.assertTrue(result["is_free_benefit"])
        self.assertEqual(result["account"], {"id": "acc_test", "name": "测试账号", "user": "user_test"})
        self.assertIsInstance(result["fetched_at"], float)
        self.assertEqual(upstream.calls, [("acc_test", "GET", ACCOUNT_CENTER_PATH, 10.0)])

    def test_large_decimal_does_not_lose_precision(self):
        upstream = FakeUpstream(good("1234567890123456789.123456789"))
        self.assertEqual(self.service(upstream).get_balance()["points"], "1234567890123456789.123456789")

    def test_cache_and_forced_refresh(self):
        upstream = FakeUpstream(good("10"), good("9.5"), good("8"))
        service = self.service(upstream, ttl=60)
        self.assertEqual(service.get_balance()["points"], "10")
        self.assertEqual(service.get_balance()["points"], "10")
        self.assertEqual(len(upstream.calls), 1)
        self.assertEqual(service.get_balance(force=True)["points"], "9.5")
        self.assertEqual(len(upstream.calls), 2)
        self.assertEqual(service.get_balance()["points"], "9.5")

    def test_no_account(self):
        with self.assertRaises(BalanceError) as ctx:
            self.service(FakeUpstream(good()), FakePool([])).get_balance()
        self.assertEqual((ctx.exception.code, ctx.exception.status), ("no_account", 503))

    def test_disabled_account_is_skipped(self):
        pool = FakePool([{"id": "acc_test", "enabled": False, "status": "ok"}])
        with self.assertRaises(BalanceError) as ctx:
            self.service(FakeUpstream(good()), pool).get_balance()
        self.assertEqual(ctx.exception.code, "no_account")

    def test_upstream_errors(self):
        cases = [
            (FakeUpstream(FakeResponse(500, {})), "upstream_http_error", 502),
            (FakeUpstream(FakeResponse(200, {"code": 401, "msg": "token expired"})), "upstream_api_error", 502),
            (FakeUpstream(FakeResponse(200, raw="not-json")), "invalid_response", 502),
            (FakeUpstream(FakeResponse(200, {"code": 200, "data": None})), "invalid_response", 502),
            (FakeUpstream(good(None)), "invalid_response", 502),
            (FakeUpstream(good("NaN")), "invalid_response", 502),
            (FakeUpstream(UpstreamTransportError("ReadTimeout: timed out")), "upstream_timeout", 504),
            (FakeUpstream(UpstreamTransportError("ConnectionError: refused")), "upstream_transport_error", 502),
        ]
        for upstream, code, status in cases:
            with self.subTest(code=code, status=status):
                with self.assertRaises(BalanceError) as ctx:
                    self.service(upstream).get_balance()
                self.assertEqual((ctx.exception.code, ctx.exception.status), (code, status))

    def test_failed_refresh_does_not_replace_cache(self):
        upstream = FakeUpstream(good("12.5"), FakeResponse(503, {}), good("12"))
        service = self.service(upstream, ttl=0)
        self.assertEqual(service.get_balance()["points"], "12.5")
        with self.assertRaises(BalanceError):
            service.get_balance(force=True)
        self.assertEqual(service.get_balance()["points"], "12")


class UpstreamUrlTests(unittest.TestCase):
    def test_service_root_excludes_api_v1(self):
        client = UpstreamClient({"upstream_base": "https://example.test/superCowork/sapi/api/v1/"})
        self.assertEqual(client.base, "https://example.test/superCowork/sapi/api/v1")
        self.assertEqual(client.service_base, "https://example.test/superCowork/sapi")
        with patch.object(client, "_send", return_value=good()) as send:
            client.service_request(FakePool().account, "GET", ACCOUNT_CENTER_PATH, timeout=7.0)
        send.assert_called_once()
        args, kwargs = send.call_args
        self.assertEqual(args[2], "https://example.test/superCowork/sapi/user/portal/companyStore/userCenter")
        self.assertEqual(kwargs, {"stream": False, "timeout": 7.0})


class BalanceEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        os.environ["TELEAGENT_DATA_DIR"] = cls.tmp.name
        os.environ["TELEAGENT_DISABLE_AUTO_SYNC"] = "1"
        from gateway.app import create_app
        cls.app = create_app(data_dir=cls.tmp.name)
        cls.state = cls.app.extensions["teleagent_state"]
        cls.client = cls.app.test_client()

    @classmethod
    def tearDownClass(cls):
        for name in list(logging.root.manager.loggerDict):
            if str(name).startswith("teleagent_gateway."):
                logger = logging.getLogger(name)
                for handler in list(logger.handlers):
                    handler.close()
                    logger.removeHandler(handler)
        cls.tmp.cleanup()

    def test_console_opens_without_login_token(self):
        self.assertEqual(self.client.get("/admin/api/overview").status_code, 200)
        self.assertNotIn("admin_token", self.state["config"])

    def test_returns_balance_and_disables_cache(self):
        data = {"points": "77.70", "plan": "测试套餐", "max_concurrent_tasks": 2, "is_free_benefit": False, "account": {"id": "a", "name": "n", "user": "u"}, "fetched_at": 1.0}
        with patch.object(self.state["balance"], "get_balance", return_value=data) as stub:
            response = self.client.get("/admin/api/balance?fresh=1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["balance"]["points"], "77.70")
        stub.assert_called_once_with(force=True)
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_maps_balance_error(self):
        error = BalanceError("账户中心暂不可用", code="upstream_http_error", status=502)
        with patch.object(self.state["balance"], "get_balance", side_effect=error):
            response = self.client.get("/admin/api/balance")
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.get_json()["error"]["code"], "upstream_http_error")
        self.assertEqual(response.headers["Cache-Control"], "no-store")


class RetiredAdminTokenTests(unittest.TestCase):
    def test_legacy_token_is_removed_from_existing_config(self):
        from gateway.app import ensure_config
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text('{"admin_token": "legacy-secret", "port": 8787}', encoding="utf-8")
            cfg, _ = ensure_config(Path(tmp), path)
            self.assertNotIn("admin_token", cfg)
            self.assertNotIn("admin_token", path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
