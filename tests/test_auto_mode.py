"""纯自动无人值守模式回归：命中验证码不弹窗、不暂停队列，继续处理后续订单。"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import card_binder.engine as engine_mod
from card_binder.captcha import CaptchaClient, CaptchaConfig
from card_binder.config import SITES, find_browser
from card_binder.storage import STATUS_CAPTCHA, STATUS_SUCCESS, Storage
from card_binder.web_app import BinderService

LOGGED_IN_COOKIES = [
    {"name": name, "value": "v", "domain": ".jd.com", "path": "/"}
    for name in ("pin", "thor", "unick")
]


class FakePage:
    def __init__(self, state: dict) -> None:
        self._state = state
        self.url = SITES["jd"].bind_url

    def goto(self, url: str, **kwargs) -> None:
        self.url = url


class FakeContext:
    def __init__(self, state: dict) -> None:
        self._state = state
        self.pages: list[FakePage] = []

    def new_page(self) -> FakePage:
        page = FakePage(self._state)
        self.pages.append(page)
        return page

    def cookies(self) -> list[dict[str, str]]:
        return list(LOGGED_IN_COOKIES)

    def add_cookies(self, cookies: list[dict[str, str]]) -> None:
        pass

    def close(self) -> None:
        pass


class FakeBrowser:
    def __init__(self, state: dict) -> None:
        self._state = state

    def new_context(self, **kwargs) -> FakeContext:
        return FakeContext(self._state)

    def close(self) -> None:
        pass


class FakeChromium:
    def __init__(self, state: dict) -> None:
        self._state = state

    def launch(self, **kwargs) -> FakeBrowser:
        self._state["launched_headed"] = kwargs.get("headless") is False
        return FakeBrowser(self._state)

    def launch_persistent_context(self, **kwargs) -> FakeContext:
        self._state["launched_headed"] = kwargs.get("headless") is False
        return FakeContext(self._state)


class FakePlaywright:
    def __init__(self, state: dict) -> None:
        self.chromium = FakeChromium(state)

    def __enter__(self) -> FakePlaywright:
        return self

    def __exit__(self, *args) -> None:
        pass


def main() -> None:
    os.environ.pop("CARD_BINDER_MANUAL_CAPTCHA", None)
    state: dict = {"launched_headed": False}
    original = (
        engine_mod.sync_playwright,
        engine_mod.has_any_text,
        engine_mod.describe_result,
        engine_mod.submit_card,
        engine_mod.collect_bound_card_numbers,
        engine_mod.find_browser,
    )
    engine_mod.sync_playwright = lambda: FakePlaywright(state)
    engine_mod.find_browser = find_browser
    engine_mod.has_any_text = lambda page, selectors: bool(selectors)
    engine_mod.describe_result = lambda page, site: (
        (STATUS_SUCCESS, "绑定成功")
        if state.get("submit_calls", 0) >= 2
        else (STATUS_CAPTCHA, "页面出现验证码")
    )

    def fake_submit(page, site, card_no, card_pwd):
        state["submit_calls"] = state.get("submit_calls", 0) + 1

    engine_mod.submit_card = fake_submit
    engine_mod.collect_bound_card_numbers = lambda page, site: []

    try:
        with tempfile.TemporaryDirectory() as temp:
            storage = Storage(Path(temp) / "auto.sqlite3", Path(temp) / "binder.log")
            account_id = storage.add_account(
                "纯自动账号", "jd", cookies=LOGGED_IN_COOKIES, status="online"
            )
            storage.import_orders(
                [("CARD1", "88880001"), ("CARD2", "88880002")],
                "jd", account_id, "纯自动账号", "b1",
            )
            engine = engine_mod.BindEngine(storage)
            assert engine.manual_captcha is False, "默认应为纯自动模式"
            assert engine.headless is True, "纯自动模式应保持后台无窗口"
            engine.captcha_client = CaptchaClient(CaptchaConfig(
                enabled=False, endpoint="", api_key="", timeout=1,
                min_confidence=0, max_attempts=1, ssh_host="", ssh_port=22,
                ssh_user="", ssh_password="", ssh_key_path="", ssh_remote_host="",
                ssh_remote_port=8000, ssh_local_port=18000,
            ))
            engine.start()
            deadline = time.monotonic() + 20
            while engine.running and time.monotonic() < deadline:
                time.sleep(0.2)
            engine.dispose()

            orders = sorted(storage.list_orders(limit=10), key=lambda o: o["id"])
            assert [o["status"] for o in orders] == [STATUS_CAPTCHA, STATUS_SUCCESS], [
                (o["status"], o["message"]) for o in orders
            ]
            assert state["launched_headed"] is False, "纯自动模式不应弹出可见窗口"
            assert any("继续下一单" in log["message"] for log in storage.recent_logs(limit=30)), "未记录纯自动跳过日志"
            storage.close()

        service = BinderService()
        try:
            assert service.snapshot()["engine"]["manual_captcha"] is False
            service.engine.headless = False
            assert service.retry_orders()["ok"] is True
            assert service.engine.headless is True, "纯自动模式重试不应切回可见窗口"
            service.engine.manual_captcha = True
            assert service.retry_orders()["ok"] is True
            assert service.engine.headless is False, "人工模式重试应切可见窗口"
        finally:
            service.shutdown()
    finally:
        (
            engine_mod.sync_playwright,
            engine_mod.has_any_text,
            engine_mod.describe_result,
            engine_mod.submit_card,
            engine_mod.collect_bound_card_numbers,
            engine_mod.find_browser,
        ) = original
    print("RESULT auto_mode=PASS")


if __name__ == "__main__":
    main()
