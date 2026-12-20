"""Offline tests for the Windows desktop launcher lifecycle."""
from __future__ import annotations

import socket
import sys
from pathlib import Path
import threading
import unittest

from flask import Flask, jsonify

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desktop.launcher import GatewayController, format_points


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class FakeBalance:
    def __init__(self, points="6499.96"):
        self.points = points
        self.calls = []

    def get_balance(self, *, force=False):
        self.calls.append(force)
        if isinstance(self.points, Exception):
            raise self.points
        return {"points": self.points, "plan": "免费版"}


def fake_app(port: int):
    app = Flask(__name__)
    balance = FakeBalance()
    app.extensions["teleagent_state"] = {
        "config": {"host": "127.0.0.1", "port": port},
        "balance": balance,
        "stop_event": threading.Event(),
    }

    @app.get("/healthz")
    def health():
        return jsonify({"ok": True, "version": "test", "accounts": {"accounts_available": 1}})

    return app


class PointsFormattingTests(unittest.TestCase):
    def test_groups_points_without_rounding(self):
        self.assertEqual(format_points("6499.96"), "6,499.96")
        self.assertEqual(format_points("1234567.8900"), "1,234,567.8900")
        self.assertEqual(format_points("-1000.5"), "-1,000.5")
        self.assertEqual(format_points("0"), "0")

    def test_non_numeric_points_degrade_gracefully(self):
        self.assertEqual(format_points("not-a-number"), "not-a-number")
        self.assertEqual(format_points(None), "—")
        self.assertEqual(format_points(float("nan")), "nan")


class GatewayControllerTests(unittest.TestCase):
    def test_starts_in_process_health_balance_and_browser(self):
        app = fake_app(free_port())
        opened = []
        controller = GatewayController(app, browser_open=lambda url, new=0: opened.append((url, new)) or True)
        try:
            self.assertTrue(controller.start())
            self.assertTrue(controller.is_running())
            self.assertEqual(opened, [])
            self.assertTrue(controller.open_panel())
            self.assertEqual(opened, [(controller.url, 2)])
            self.assertEqual(controller.read_balance_text(), "积分余额：6,499.96")
            self.assertEqual(app.extensions["teleagent_state"]["balance"].calls, [True])
        finally:
            controller.close()
        self.assertFalse(controller.is_running(timeout=0.2))

    def test_second_launch_reuses_healthy_gateway_without_taking_ownership(self):
        app = fake_app(free_port())
        first = GatewayController(app, browser_open=lambda *a, **k: True)
        second = GatewayController(app, browser_open=lambda *a, **k: True)
        try:
            self.assertTrue(first.start())
            self.assertFalse(second.start())
            second.close()
            self.assertTrue(first.is_running(), "closing the second launcher must not stop the owner")
        finally:
            first.close()
            second.close()

    def test_balance_failure_is_nonfatal_for_tray(self):
        app = fake_app(free_port())
        app.extensions["teleagent_state"]["balance"] = FakeBalance(RuntimeError("offline"))
        controller = GatewayController(app)
        self.assertEqual(controller.read_balance_text(), "积分余额：暂不可用")

    def test_close_is_idempotent(self):
        controller = GatewayController(fake_app(free_port()))
        controller.close()
        controller.close()
        self.assertFalse(controller.is_running(timeout=0.1))


if __name__ == "__main__":
    unittest.main()
