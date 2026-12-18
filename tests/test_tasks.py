"""Offline tests for points-center task discovery and claiming."""
from __future__ import annotations

import copy
from types import SimpleNamespace
import unittest

from gateway.tasks import (
    ACTION_PREFIX,
    TASK_PATH,
    TaskError,
    TaskService,
    automatic_action_path,
    plain_text,
)


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class FakePool:
    def __init__(self, account_id="acc_test"):
        self.account_id = account_id
        self.account = SimpleNamespace(id=account_id, token="fixture-token", device_id="fixture-device", install_id="fixture-install", app_version="3.2.0")

    def list_public(self):
        return [{
            "id": self.account_id, "name": "测试账号", "enabled": True, "status": "ok",
            "token_info": {"userName": "fixture_user", "accountName": "fixture_account"},
        }]

    def get_credentials(self, account_id):
        return self.account if account_id == self.account_id else None


class FakeUpstream:
    def __init__(self, initial, final=None, claims=None):
        self.initial = initial
        self.final = final if final is not None else initial
        self.claims = claims or {}
        self.calls = []
        self.task_reads = 0

    def service_request(self, account, method, path, *, timeout=15.0):
        self.calls.append((account.id, method, path, timeout))
        if path == TASK_PATH:
            self.task_reads += 1
            return FakeResponse(payload=copy.deepcopy(self.initial if self.task_reads == 1 else self.final))
        if path in self.claims:
            result = self.claims[path]
            return result() if callable(result) else result
        raise AssertionError(f"unexpected claim path: {path}")


def task(title, *, action_type="api", status="incomplete", url=None, visible=True, action_text="立即领取"):
    return {
        "visible": visible, "activity_title": title, "activity_subtitle": f"{title} · 进度",
        "action_type": action_type, "action_status": status, "action_text": action_text,
        "jump_url": ACTION_PREFIX + "companyStore/checkTask?type=daily_login" if url is None else url,
    }


def wrap(activities, **data):
    return {"code": 200, "msg": "success", "data": {"brand_title": "积分福利社", "activity_data": activities, **data}}


class ParsingTests(unittest.TestCase):
    def test_plain_text_removes_markup_and_control_characters(self):
        self.assertEqual(plain_text("<b>每日</b><br>可领&nbsp;100积分\x00"), "每日 可领 100积分")
        self.assertEqual(plain_text({"not": "text"}), "")
        self.assertEqual(len(plain_text("积" * 300)), 160)

    def test_only_same_origin_user_portal_paths_are_claimable(self):
        good = [
            "/superCowork/sapi/user/portal/companyStore/checkTask?type=daily_login",
            "/superCowork/sapi/user/portal/reward/claim?campaign=a+b",
        ]
        for raw in good:
            with self.subTest(raw=raw):
                path = automatic_action_path(raw)
                self.assertIsNotNone(path)
                self.assertTrue(path.startswith("/user/portal/"))
        bad = [
            None, "", "javascript:alert(1)", "https://evil.example/superCowork/sapi/user/portal/x",
            "//evil.example/superCowork/sapi/user/portal/x", "/superCowork/sapi/user/portal/../../admin",
            "/superCowork/sapi/user/portal/%2e%2e/admin", "/superCowork/sapi/user/portal/a%2fb",
            "/superCowork/sapi/user/portal/%5c..%5cother", "/superCowork/sapi/user/portals/other",
            "/superCowork/sapi/user/portal/claim\nX-Injected: 1", "/superCowork/sapi/user/portal/a#fragment",
            "/superCowork/sapi/other/claim",
        ]
        for raw in bad:
            with self.subTest(raw=raw):
                self.assertIsNone(automatic_action_path(raw))

    def test_parse_filters_hidden_tasks_and_classifies_states(self):
        pool = FakePool()
        activities = [
            task("<b>每日可领100积分</b>"),
            task("隐藏任务", visible=False),
            task("完成示例", status="completed", action_text="今日已领"),
            task("前往活动页", action_type="web", status="incomplete", url="https://example.invalid/"),
            task("危险链接", url="https://evil.invalid/claim"),
            task("进行中", status="processing"),
            task("已冻结", status="fixed", action_type="other"),
        ]
        service = TaskService(pool, FakeUpstream(wrap(activities)))
        result = service.list_tasks()
        self.assertEqual(result["account"], {"id": "acc_test", "name": "测试账号", "user": "fixture_user"})
        self.assertEqual([t["title"] for t in result["tasks"]], ["每日可领100积分", "完成示例", "前往活动页", "危险链接", "进行中", "已冻结"])
        self.assertEqual([t["state"] for t in result["tasks"]], ["available", "completed", "manual", "unavailable", "unavailable", "manual"])
        self.assertEqual(result["tasks"][1]["action_label"], "今日已领")
        self.assertEqual(result["tasks"][3]["action_label"], "暂不支持自动领取")
        self.assertEqual(result["summary"], {"total": 6, "available": 1, "completed": 1, "manual": 2, "unavailable": 2, "can_run": True})
        self.assertTrue(all("_action_path" not in t for t in result["tasks"]))
        self.assertEqual(len({t["id"] for t in result["tasks"]}), 6)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.first_path = ACTION_PREFIX + "companyStore/checkTask?type=daily_login"
        self.second_path = ACTION_PREFIX + "companyStore/checkTask?type=bonus"
        self.initial_activities = [
            task("每日签到"),
            task("额外奖励", url=self.second_path),
            task("手动活动", action_type="web", url="https://example.invalid/"),
            task("隐藏任务", visible=False),
        ]
        self.final_activities = [task("每日签到", status="completed"), task("额外奖励", status="completed", url=self.second_path), self.initial_activities[2], self.initial_activities[3]]
        self.claimed_paths = []

    def claim_ok(self, path):
        def response():
            self.claimed_paths.append(path)
            return FakeResponse(payload={"code": 200, "msg": "success", "data": []})
        return response

    def make_service(self, claims=None, final=None):
        claims = claims if claims is not None else {
            "/user/portal/companyStore/checkTask?type=daily_login": self.claim_ok("daily"),
            "/user/portal/companyStore/checkTask?type=bonus": self.claim_ok("bonus"),
        }
        final_activities = final if final is not None else self.final_activities
        final_payload = final_activities if isinstance(final_activities, dict) else wrap(final_activities)
        upstream = FakeUpstream(wrap(self.initial_activities), final_payload, claims)
        return TaskService(FakePool(), upstream), upstream

    def test_list_uses_cache_and_force_refreshes(self):
        service, upstream = self.make_service()
        first = service.list_tasks()
        second = service.list_tasks()
        self.assertEqual(first, second)
        self.assertEqual(upstream.task_reads, 1)
        service.list_tasks(force=True)
        self.assertEqual(upstream.task_reads, 2)
        self.assertEqual(upstream.calls[0], ("acc_test", "GET", TASK_PATH, 15.0))

    def test_run_claims_only_safe_available_api_tasks_and_returns_final_state(self):
        service, upstream = self.make_service()
        public, run = service.run_tasks()
        self.assertEqual(self.claimed_paths, ["daily", "bonus"])
        self.assertEqual([call[2] for call in upstream.calls].count(TASK_PATH), 2)
        self.assertEqual([call[2] for call in upstream.calls if call[2] not in (TASK_PATH, "/user/portal/companyStore/checkTask?type=daily_login", "/user/portal/companyStore/checkTask?type=bonus")], [])
        self.assertEqual(run["requested"], 2)
        self.assertEqual(run["claimed"], 2)
        self.assertEqual(run["failed"], 0)
        self.assertTrue(all(result["ok"] and result["code"] == "claimed" for result in run["results"]))
        self.assertEqual([t["state"] for t in public["tasks"]], ["completed", "completed", "manual"])
        self.assertEqual(public["summary"], {"total": 3, "available": 0, "completed": 2, "manual": 1, "unavailable": 0, "can_run": False})
        self.assertTrue(all("_action_path" not in t for t in public["tasks"]))

    def test_run_with_nothing_to_claim_is_idempotent(self):
        service, upstream = self.make_service(claims={})
        service.upstream.initial = wrap(self.final_activities)
        service.upstream.final = wrap(self.final_activities)
        public, run = service.run_tasks()
        self.assertEqual(run["requested"], 0)
        self.assertEqual(run["claimed"], 0)
        self.assertEqual(run["failed"], 0)
        self.assertEqual(run["message"], "今日可领取任务已完成")
        self.assertEqual(upstream.task_reads, 2)
        self.assertEqual([call[2] for call in upstream.calls], [TASK_PATH, TASK_PATH])

    def test_already_claimed_is_treated_as_success_and_confirmed_by_refresh(self):
        claim = lambda: FakeResponse(payload={"code": 400, "msg": "今日已领取"})
        final = wrap([task("每日签到", status="completed"), task("额外奖励", status="completed", url=self.second_path), self.initial_activities[2]])
        claims = {"/user/portal/companyStore/checkTask?type=daily_login": claim, "/user/portal/companyStore/checkTask?type=bonus": self.claim_ok("bonus")}
        service, _ = self.make_service(claims=claims, final=final)
        public, run = service.run_tasks()
        self.assertEqual(run["requested"], 2)
        self.assertEqual(run["claimed"], 2)
        self.assertEqual(run["results"][0]["code"], "already_claimed")
        self.assertTrue(all(t["state"] == "completed" for t in public["tasks"][:2]))

    def test_failed_claim_is_reported_and_state_refresh_confirms_actual_result(self):
        claims = {
            "/user/portal/companyStore/checkTask?type=daily_login": lambda: FakeResponse(payload={"code": 500, "msg": "活动火爆"}),
            "/user/portal/companyStore/checkTask?type=bonus": lambda: FakeResponse(payload={"code": 200, "msg": "success", "data": []}),
        }
        final = wrap([task("每日签到", status="completed"), task("额外奖励", status="completed", url=self.second_path), self.initial_activities[2]])
        service, _ = self.make_service(claims=claims, final=final)
        public, run = service.run_tasks()
        self.assertEqual((run["requested"], run["claimed"], run["failed"]), (2, 2, 0))
        self.assertEqual(run["results"][0]["code"], "confirmed")
        self.assertEqual(run["results"][0]["message"], "状态刷新确认已完成")
        self.assertEqual(public["summary"]["completed"], 2)

    def test_unconfirmed_claim_remains_a_failure(self):
        claims = {
            "/user/portal/companyStore/checkTask?type=daily_login": lambda: FakeResponse(payload={"code": 500, "msg": "活动火爆"}),
            "/user/portal/companyStore/checkTask?type=bonus": lambda: FakeResponse(payload={"code": 200, "msg": "success", "data": None}),
        }
        final = wrap([task("每日签到", status="incomplete"), task("额外奖励", status="incomplete", url=self.second_path), self.initial_activities[2]])
        service, _ = self.make_service(claims=claims, final=final)
        public, run = service.run_tasks()
        self.assertEqual((run["claimed"], run["failed"]), (0, 2))
        self.assertEqual(run["results"][0]["code"], "upstream_api_error")
        self.assertEqual(run["results"][1]["code"], "unconfirmed")
        self.assertEqual(public["summary"]["available"], 2)
        self.assertEqual(run["message"], "已完成 0 项，2 项未完成")

    def test_refresh_failure_keeps_locally_confirmed_claim_result(self):
        claims = {
            "/user/portal/companyStore/checkTask?type=daily_login": lambda: FakeResponse(payload={"code": 200, "msg": "success", "data": []}),
            "/user/portal/companyStore/checkTask?type=bonus": lambda: FakeResponse(payload={"code": 500, "msg": "活动火爆"}),
        }
        service, upstream = self.make_service(claims=claims)
        original = upstream.service_request
        def service_request(account, method, path, *, timeout=15.0):
            if path == TASK_PATH and upstream.task_reads >= 1:
                upstream.task_reads += 1
                upstream.calls.append((account.id, method, path, timeout))
                return FakeResponse(status_code=503, payload=None)
            return original(account, method, path, timeout=timeout)
        upstream.service_request = service_request
        public, run = service.run_tasks()
        self.assertEqual((run["claimed"], run["failed"]), (1, 1))
        self.assertTrue(run["refresh_error"])
        self.assertEqual([t["state"] for t in public["tasks"][:2]], ["completed", "available"])
        self.assertTrue(all("_action_path" not in t for t in public["tasks"]))
        # A failed state refresh never poisons the cache.
        self.assertIsNone(service._cache)

    def test_rejects_malformed_task_payload(self):
        for payload in (
            FakeResponse(status_code=500, payload=None),
            FakeResponse(payload={"code": 200, "data": []}),
            FakeResponse(payload={"code": 400, "msg": "<b>登录已失效</b>"}),
            FakeResponse(payload=ValueError("not json")),
        ):
            with self.subTest(payload=payload._payload):
                upstream = SimpleNamespace(service_request=lambda *a, _p=payload, **k: _p)
                service = TaskService(FakePool(), upstream)
                with self.assertRaises(TaskError) as caught:
                    service.list_tasks()
                self.assertIsInstance(caught.exception.code, str)


if __name__ == "__main__":
    unittest.main()
