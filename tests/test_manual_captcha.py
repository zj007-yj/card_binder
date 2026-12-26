"""集合流程回归：自动识别未通过 -> 弹出可见人工验证窗口 -> 同会话续跑成功。"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import card_binder.engine as engine_mod
from card_binder.captcha import CaptchaClient, CaptchaConfig
from card_binder.config import SITES, find_browser
from card_binder.storage import STATUS_CAPTCHA, STATUS_SUCCESS, Storage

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

    def is_closed(self) -> bool:
        return False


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
        self._state["closed_contexts"] += 1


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
    state: dict = {"done": False, "closed_contexts": 0, "launched_headed": False}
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
    engine_mod.has_any_text = lambda page, selectors: not state["done"] and bool(selectors)
    engine_mod.describe_result = lambda page, site: (
        (STATUS_SUCCESS, "绑定成功") if state["done"] else (STATUS_CAPTCHA, "页面出现验证码")
    )
    def fake_submit(page, site, card_no, card_pwd):
        state["submit_calls"] = state.get("submit_calls", 0) + 1

    engine_mod.submit_card = fake_submit
    engine_mod.collect_bound_card_numbers = lambda page, site: []

    try:
        with tempfile.TemporaryDirectory() as temp:
            storage = Storage(Path(temp) / "manual.sqlite3", Path(temp) / "binder.log")
            account_id = storage.add_account(
                "人工验证账号", "jd", cookies=LOGGED_IN_COOKIES, status="online"
            )
            storage.import_orders(
                [("CARD-OK", "88880001")], "jd", account_id, "人工验证账号", "b1"
            )
            engine = engine_mod.BindEngine(storage, manual_captcha=True)
            engine.captcha_client = CaptchaClient(CaptchaConfig(
                enabled=False, endpoint="", api_key="", timeout=1,
                min_confidence=0, max_attempts=1, ssh_host="", ssh_port=22,
                ssh_user="", ssh_password="", ssh_key_path="", ssh_remote_host="",
                ssh_remote_port=8000, ssh_local_port=18000,
            ))

            timer = threading.Timer(2.5, lambda: (state.__setitem__("done", True), engine.mark_manual_done()))
            timer.start()
            engine.start()
            try:
                for _ in range(60):
                    time.sleep(0.5)
                    if not engine.running:
                        break
                order = storage.list_orders(limit=10)[0]
                assert order["status"] == STATUS_SUCCESS, (order["status"], order["message"])
                assert engine.headless is False, "未切换为可见验证模式"
                assert state["launched_headed"], "未弹出可见浏览器窗口"
                assert state.get("submit_calls", 0) >= 1, "未续跑提交当前订单"
            finally:
                timer.join(timeout=3)
                engine.dispose()
                storage.close()
    finally:
        (
            engine_mod.sync_playwright,
            engine_mod.has_any_text,
            engine_mod.describe_result,
            engine_mod.submit_card,
            engine_mod.collect_bound_card_numbers,
            engine_mod.find_browser,
        ) = original
    print("RESULT manual_captcha=PASS")


if __name__ == "__main__":
    main()
