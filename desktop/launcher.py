"""Silent Windows desktop entry point: local gateway + browser + tray controls.

Run from source with ``python -m desktop.launcher`` (or build a windowed
executable with ``desktop/build.ps1``). The HTTP service runs in a background
thread while the tray icon keeps the main thread alive. Clicking the icon or
choosing "打开控制台" opens the same local console users already had.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable
import webbrowser

import requests


APP_NAME = "TeleAgent Gateway"
NO_BROWSER_ENV = "TELEAGENT_NO_BROWSER"


def _truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def format_points(raw: Any) -> str:
    """Format a points balance without dropping decimal places or rounding."""
    try:
        number = Decimal(str(raw).strip())
        if not number.is_finite():
            raise InvalidOperation
        text = format(number, "f")
    except (InvalidOperation, ValueError, TypeError):
        return str(raw or "—")
    sign = ""
    if text.startswith("-"):
        sign, text = "-", text[1:]
    whole, dot, fraction = text.partition(".")
    grouped = f"{int(whole):,}"
    return f"{sign}{grouped}{dot + fraction if dot else ''}"


class GatewayController:
    """Own a threaded Werkzeug server in-process and expose a tiny lifecycle API."""

    def __init__(self, app: Any, *, browser_open: Callable[..., Any] = webbrowser.open):
        state = app.extensions["teleagent_state"]
        cfg = state["config"]
        self.app = app
        self.state = state
        self.cfg = cfg
        self.bind_host = str(cfg.get("host") or "127.0.0.1")
        self.port = int(cfg.get("port") or 8787)
        shown_host = "127.0.0.1" if self.bind_host in {"0.0.0.0", "::", ""} else self.bind_host
        if ":" in shown_host and not shown_host.startswith("["):
            shown_host = f"[{shown_host}]"
        self.url = f"http://{shown_host}:{self.port}/"
        self.browser_open = browser_open
        self.server: Any = None
        self.thread: threading.Thread | None = None
        self._close_lock = threading.Lock()

    def is_running(self, timeout: float = 0.6) -> bool:
        try:
            response = requests.get(f"{self.url}healthz", timeout=timeout, proxies={"http": None, "https": None})
            data = response.json()
            return (
                response.status_code == 200
                and data.get("ok") is True
                and bool(data.get("version"))
                and isinstance(data.get("accounts"), dict)
            )
        except Exception:
            return False

    def start(self) -> bool:
        """Start serving; return False when a healthy gateway already owns the port."""
        if self.is_running():
            return False
        from werkzeug.serving import make_server

        self.server = make_server(self.bind_host, self.port, self.app, threaded=True)
        self.thread = threading.Thread(target=self.server.serve_forever, name="gateway-http", daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if self.is_running(timeout=0.25):
                return True
            if not self.thread.is_alive():
                break
            time.sleep(0.05)
        self.close()
        raise RuntimeError(f"本地服务未能在 {self.url} 就绪，请检查 8787 端口是否被占用。")

    def open_panel(self) -> bool:
        try:
            return bool(self.browser_open(self.url, new=2))
        except Exception:
            return False

    def close(self) -> None:
        with self._close_lock:
            server, thread = self.server, self.thread
            self.server = self.thread = None
        if server is None:
            return
        stop_event = self.state.get("stop_event")
        if stop_event is not None:
            stop_event.set()
        server.shutdown()
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        server.server_close()

    def read_balance_text(self) -> str:
        try:
            data = self.state["balance"].get_balance(force=True)
            return f"积分余额：{format_points(data.get('points'))}"
        except Exception as exc:
            logger = self.state.get("logger")
            if logger is not None:
                logger.warning("Desktop tray balance refresh failed: %s", exc)
            return "积分余额：暂不可用"


class TrayApplication:
    """Tray icon for opening the console and stopping the owned gateway cleanly."""

    def __init__(self, controller: GatewayController, icon_path: Path):
        self.controller = controller
        self.icon_path = icon_path
        self.icon: Any = None
        self.balance_text = "积分余额：读取中…"
        self._stop = threading.Event()
        self._balance_lock = threading.Lock()

    def _refresh_worker(self) -> None:
        if not self._balance_lock.acquire(blocking=False):
            return
        try:
            text = self.controller.read_balance_text()
            self.balance_text = text
            if self.icon is not None:
                try:
                    self.icon.update_menu()
                except Exception:
                    pass
        finally:
            self._balance_lock.release()

    def _balance_loop(self) -> None:
        while not self._stop.is_set():
            self._refresh_worker()
            self._stop.wait(60.0)

    def _menu_text(self, _item: Any) -> str:
        return self.balance_text

    def _open(self, _icon: Any = None, _item: Any = None) -> None:
        self.controller.open_panel()

    def _refresh(self, _icon: Any = None, _item: Any = None) -> None:
        threading.Thread(target=self._refresh_worker, name="tray-balance", daemon=True).start()

    def _quit(self, _icon: Any = None, _item: Any = None) -> None:
        self._stop.set()
        self.controller.close()
        if self.icon is not None:
            self.icon.stop()

    def _make_icon(self) -> Any:
        from PIL import Image
        import pystray

        image = Image.open(self.icon_path).convert("RGBA")
        return pystray.Icon(
            "teleagent-gateway",
            image,
            f"{APP_NAME} · 本地积分网关",
            pystray.Menu(
                pystray.MenuItem(self._menu_text, None, enabled=False),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("打开控制台", self._open, default=True),
                pystray.MenuItem("刷新余额", self._refresh),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("退出网关", self._quit),
            ),
        )

    def run(self, *, open_browser: bool) -> None:
        self.icon = self._make_icon()

        def setup(icon: Any) -> None:
            icon.visible = True
            if open_browser:
                self.controller.open_panel()
            threading.Thread(target=self._balance_loop, name="tray-balance-loop", daemon=True).start()

        try:
            self.icon.run(setup=setup)
        finally:
            self._stop.set()
            self.controller.close()


def _show_error(message: str) -> None:
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, message, APP_NAME, 0x10)
    except Exception:
        pass


def _resource_root() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))


def main() -> int:
    controller: GatewayController | None = None
    try:
        from gateway import __version__
        from gateway.app import app

        controller = GatewayController(app)
        started = controller.start()
        open_browser = not _truthy(os.environ.get(NO_BROWSER_ENV))
        if not started:
            # Another gateway instance already serves this panel: just show it.
            if open_browser:
                controller.open_panel()
            return 0
        tray = TrayApplication(controller, _resource_root() / "desktop" / "assets" / "teleagent.ico")
        tray.run(open_browser=open_browser)
        return 0
    except Exception as exc:
        if controller is not None:
            controller.close()
        _show_error(f"启动失败：{exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
