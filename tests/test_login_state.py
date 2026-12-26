"""登录态判定回归：防止未登录页面文案触发假阳性、秒关登录窗口。"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import card_binder.engine as engine_mod
from card_binder.browser_tools import cookies_signed_in
from card_binder.config import SITES, find_browser
from card_binder.engine import BindEngine
from card_binder.storage import Storage


ANONYMOUS_COOKIES = [
    {"name": name, "value": "x", "domain": ".jd.com", "path": "/"}
    for name in ("_t", "cvt", "cud", "guid", "__jdv", "__jdu", "csn", "__jdb")
]
LOGGED_IN_COOKIES = ANONYMOUS_COOKIES + [
    {"name": name, "value": "v", "domain": ".jd.com", "path": "/"}
    for name in ("pin", "thor", "unick", "light_key")
]
LEGACY_COOKIES = [
    {"name": "pt_pin", "value": "v", "domain": ".jd.com", "path": "/"},
    {"name": "pt_key", "value": "v", "domain": ".jd.com", "path": "/"},
]


class FakeLocator:
    def inner_text(self, timeout: int = 3000) -> str:
        return "绑定礼品卡 我的礼品卡 可用余额"


class FakePage:
    url = SITES["jd"].login_url

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator()

    def goto(self, url: str, **kwargs) -> None:
        self.url = url


class FakeContext:
    def __init__(self, state: dict[str, list[dict[str, str]]]) -> None:
        self._state = state
        self.pages: list[FakePage] = []

    def new_page(self) -> FakePage:
        page = FakePage()
        self.pages.append(page)
        return page

    def cookies(self) -> list[dict[str, str]]:
        return list(self._state["cookies"])

    def add_cookies(self, cookies: list[dict[str, str]]) -> None:
        pass

    def close(self) -> None:
        pass


class FakeBrowser:
    def __init__(self, state: dict[str, list[dict[str, str]]]) -> None:
        self._state = state

    def new_context(self) -> FakeContext:
        return FakeContext(self._state)

    def close(self) -> None:
        pass


class FakeChromium:
    def __init__(self, state: dict[str, list[dict[str, str]]]) -> None:
        self._state = state

    def launch(self, **kwargs) -> FakeBrowser:
        return FakeBrowser(self._state)

    def launch_persistent_context(self, **kwargs) -> FakeContext:
        return FakeContext(self._state)


class FakePlaywright:
    def __init__(self, state: dict[str, list[dict[str, str]]]) -> None:
        self.chromium = FakeChromium(state)

    def __enter__(self) -> FakePlaywright:
        return self

    def __exit__(self, *args) -> None:
        pass


def main() -> None:
    jd = SITES["jd"]
    assert not cookies_signed_in(ANONYMOUS_COOKIES, jd), "匿名 Cookie 不能被判为已登录"
    assert cookies_signed_in(LOGGED_IN_COOKIES, jd), "京东现行 pin+thor 登录态未识别"
    assert cookies_signed_in(LEGACY_COOKIES, jd), "旧 pt_pin+pt_key 登录态未识别"

    with tempfile.TemporaryDirectory() as temp:
        storage = Storage(Path(temp) / "login.sqlite3", Path(temp) / "binder.log")
        account_id = storage.add_account("登录验证账号", "jd", status="unknown")
        state: dict[str, list[dict[str, str]]] = {"cookies": list(ANONYMOUS_COOKIES)}
        original_playwright = engine_mod.sync_playwright
        engine = BindEngine(storage)
        engine_mod.sync_playwright = lambda: FakePlaywright(state)
        engine._stop.clear()

        engine.login_account(account_id)
        thread = engine._login_thread
        try:
            time.sleep(2.2)
            assert thread.is_alive(), "未登录时登录窗口被秒关（假阳性）"
            assert storage.get_account(account_id)["status"] == "unknown", "未登录却保存为 online"

            state["cookies"] = list(LOGGED_IN_COOKIES)
            thread.join(timeout=8)
            assert not thread.is_alive(), "登录 Cookie 就绪后未结束等待"
            assert storage.get_account(account_id)["status"] == "online", storage.get_account(account_id)
        finally:
            engine.stop()
            if thread:
                thread.join(timeout=3)
            engine.dispose()
            storage.close()
            engine_mod.sync_playwright = original_playwright

    with tempfile.TemporaryDirectory() as temp:
        storage = Storage(Path(temp) / "login_force.sqlite3", Path(temp) / "binder.log")
        account_id = storage.add_account("重登验证账号", "jd", status="online")
        storage.update_account(
            account_id, cookies=list(LOGGED_IN_COOKIES), status="online"
        )
        old_profile = storage.get_account(account_id)["profile_dir"]
        state: dict[str, list[dict[str, str]]] = {"cookies": list(ANONYMOUS_COOKIES)}
        original_playwright = engine_mod.sync_playwright
        engine = BindEngine(storage)
        engine_mod.sync_playwright = lambda: FakePlaywright(state)
        engine._stop.clear()
        try:
            engine.login_account(account_id, force=True)
            assert storage.get_account(account_id)["status"] == "unknown"
            assert storage.get_account(account_id)["profile_dir"] != old_profile
            assert storage.get_account(account_id)["cookies"] == []
            assert engine._login_thread and engine._login_thread.is_alive()
        finally:
            engine.stop()
            if engine._login_thread:
                engine._login_thread.join(timeout=3)
            engine.dispose()
            storage.close()
            engine_mod.sync_playwright = original_playwright
    print("RESULT total=7 failed=0")


if __name__ == "__main__":
    main()
