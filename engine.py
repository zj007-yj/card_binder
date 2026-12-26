"""绑卡任务引擎：按队列逐张执行，登录态失效自动暂停等待人工验证。"""
from __future__ import annotations

import threading
import time
import os
import uuid
from typing import Any, Callable

from playwright.sync_api import sync_playwright

from .browser_tools import (
    collect_bound_card_numbers,
    cookies_signed_in,
    describe_result,
    find_new_bound_card_number,
    has_any_text,
    inject_cookies,
    read_cookies,
    submit_card,
)
from .captcha import CaptchaClient, solve_captcha
from .config import DATA_DIR, SITES, SiteConfig, find_browser
from .storage import STATUS_CAPTCHA, STATUS_FAILED, STATUS_SUCCESS, Storage
from .storage import extract_account_identity


class BindEngine:
    def __init__(self, storage: Storage, manual_captcha: bool | None = None) -> None:
        self.storage = storage
        self.manual_captcha = (
            os.environ.get("CARD_BINDER_MANUAL_CAPTCHA", "0") == "1"
            if manual_captcha is None
            else manual_captcha
        )
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._login_thread: threading.Thread | None = None
        self._manual_done = threading.Event()
        self.headless = os.environ.get("CARD_BINDER_HEADLESS", "1") != "0"
        self.running = False
        self.status_text = "空闲"
        self.on_event: Callable[[str], None] | None = None
        self._playwright: Any = None
        self.captcha_client = CaptchaClient()

    def emit(self, message: str, level: str = "INFO") -> None:
        self.storage.log(message, level)
        if self.on_event:
            try:
                self.on_event(message)
            except Exception:
                pass

    def start(self) -> bool:
        with self._lock:
            if self.running and self._thread and self._thread.is_alive():
                return False
            self._stop.clear()
            self.running = True
            self.status_text = "运行中"
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
            return True

    def stop(self) -> None:
        self._stop.set()
        self.running = False
        self.status_text = "正在停止"
        self.emit("收到停止请求，当前卡处理完后退出")

    def resume_with_captcha_window(self) -> None:
        self.headless = False
        self.storage.requeue_captcha_orders()
        self.emit("已切换为可见验证模式，点击「开始绑卡」后如出现滑块，请手动完成验证")

    def mark_manual_done(self) -> None:
        """用户在可见验证窗口完成验证后调用，通知引擎续跑当前订单。"""
        self._manual_done.set()
        self.emit("已收到人工验证完成信号，正在继续当前订单")

    def dispose(self) -> None:
        self.stop()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=10)
        self.captcha_client.close()

    def _browser_path(self) -> str | None:
        return find_browser()

    def _run(self) -> None:
        try:
            browser_path = self._browser_path()
            if not browser_path:
                self.emit("未找到 Chrome/Edge 浏览器，无法启动自动化", "ERROR")
                return
            with sync_playwright() as playwright:
                self._playwright = playwright
                contexts: dict[int, Any] = {}
                browsers: dict[int, Any] = {}
                try:
                    while not self._stop.is_set():
                        order = self.storage.claim_next_order()
                        if order is None:
                            self.status_text = "空闲"
                            self.emit("队列已清空，等待新任务")
                            break
                        self._process_order(playwright, browser_path, contexts, browsers, order)
                finally:
                    for context in contexts.values():
                        try:
                            context.close()
                        except Exception:
                            pass
                    for browser in browsers.values():
                        try:
                            browser.close()
                        except Exception:
                            pass
                    contexts.clear()
                    browsers.clear()
        except Exception as error:
            self.emit(f"任务引擎异常：{error}", "ERROR")
        finally:
            self._playwright = None
            self.running = False
            if not self._stop.is_set():
                self.status_text = "已暂停"

    def _ensure_context(
        self,
        playwright: Any,
        browser_path: str,
        contexts: dict[str, Any],
        browsers: dict[int, Any],
        account: dict[str, Any],
        site: SiteConfig,
    ) -> Any:
        cached = contexts.get(account["id"])
        if cached is not None:
            try:
                if cached.pages and not cached.pages[0].is_closed():
                    return cached
            except Exception:
                pass
        is_persistent = bool(account.get("profile_dir"))
        if is_persistent:
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=account["profile_dir"],
                executable_path=browser_path,
                headless=self.headless,
                viewport={"width": 1280, "height": 840},
                args=["--disable-blink-features=AutomationControlled"],
            )
        else:
            browser = playwright.chromium.launch(
                executable_path=browser_path,
                headless=self.headless,
                args=["--disable-blink-features=AutomationControlled"],
            )
            context = browser.new_context(viewport={"width": 1280, "height": 840})
            browsers[account["id"]] = browser
            inject_cookies(context, account.get("cookies") or [])
        contexts[account["id"]] = context
        return context

    def _auto_solve_captcha(self, page: Any, site: SiteConfig, stage: str = "after") -> bool:
        """自有/授权站点配置了 captcha_image 时，调用本地识别 API 自动处理。"""
        if not self.captcha_client.ready or not site.selectors.get("captcha_image"):
            return False
        return bool(solve_captcha(page, site, self.captcha_client, self.emit, stage=stage))

    def _process_order(
        self,
        playwright: Any,
        browser_path: str,
        contexts: dict[str, Any],
        browsers: dict[int, Any],
        order: dict[str, Any],
    ) -> None:
        site = SITES.get(order["site"])
        if site is None or not site.bind_url:
            self.storage.finish_order(order["id"], STATUS_FAILED, "未配置绑定页面，请在平台设置中填写")
            self.emit(f"#{order['id']} 失败：未配置绑定页面", "WARN")
            return

        account = self.storage.get_account(order["account_id"]) if order["account_id"] else None
        if account is None:
            self.storage.finish_order(order["id"], STATUS_FAILED, "未找到对应账号")
            self.emit(f"#{order['id']} 失败：未找到对应账号", "WARN")
            return

        self.status_text = f"处理 #{order['id']}"
        self.emit(f"开始处理 #{order['id']} 账号={account['name']} 卡密={order['card_pwd'][:6]}***")
        context = None
        try:
            context = self._ensure_context(playwright, browser_path, contexts, browsers, account, site)
            page = context.pages[0] if context.pages else context.new_page()
            bind_url = account.get("bind_url") or site.bind_url
            try:
                page.goto(bind_url, wait_until="domcontentloaded", timeout=30000)
            except Exception as error:
                self.storage.update_account(account["id"], status="error")
                raise RuntimeError(f"打开绑卡页面失败：{error}") from error

            cookies = read_cookies(context)
            page_ok = has_any_text(page, site.selectors.get("logged_in", []))
            if not page_ok and not cookies_signed_in(cookies, site):
                self.storage.update_account(account["id"], status="logged_out", cookies=cookies)
                self.storage.finish_order(order["id"], STATUS_CAPTCHA, "登录状态失效，请重新登录账号后重试")
                self.emit(
                    f"账号 {account['name']} 登录状态失效，"
                    + ("已跳过该单并继续队列；请到「账号管理」重新登录该账号" if not self.manual_captcha else "已暂停队列；请到「账号管理」重新登录该账号"),
                    "WARN",
                )
                if self.manual_captcha:
                    self._stop.set()
                return

            self.storage.update_account(account["id"], status="online", cookies=cookies)
            self._auto_solve_captcha(page, site, "before")
            known_card_numbers = collect_bound_card_numbers(page, site)
            submit_card(page, site, order["card_no"], order["card_pwd"])
            status, message = describe_result(page, site)
            if status == STATUS_CAPTCHA and self._auto_solve_captcha(page, site):
                status, message = describe_result(page, site)
            bound_card_no = None
            if status == STATUS_CAPTCHA and self.manual_captcha:
                manual = self._manual_verify_and_submit(
                    playwright, browser_path, contexts, browsers,
                    account, site, order, known_card_numbers, bind_url,
                )
                if manual is not None:
                    status, message, bound_card_no = manual
            elif status == STATUS_SUCCESS and not order["card_no"]:
                discovered = find_new_bound_card_number(page, site, known_card_numbers)
                if discovered:
                    bound_card_no = discovered
                    self.emit(f"#{order['id']} 绑定成功，已回填卡号 {discovered}")
            self.storage.finish_order(order["id"], status, message, card_no=bound_card_no)
            self.emit(f"#{order['id']} {status}: {message}", "INFO" if status == STATUS_SUCCESS else "WARN")
            if status == STATUS_CAPTCHA:
                if self.manual_captcha:
                    self.emit("人工验证未完成，请手动处理后点击「重试待验证」继续", "WARN")
                    self._stop.set()
                else:
                    self.emit("纯自动模式：该单命中验证码，已标记待验证并继续下一单", "WARN")
        except Exception as error:
            self.storage.finish_order(order["id"], STATUS_FAILED, str(error))
            self.emit(f"#{order['id']} 失败：{error}", "ERROR")
        finally:
            latest = contexts.get(account["id"]) or context
            if latest is not None and account.get("profile_dir"):
                try:
                    cookies = read_cookies(latest)
                    self.storage.update_account(account["id"], cookies=cookies)
                except Exception:
                    pass
        time.sleep(0.4)

    def _manual_verify_and_submit(
        self,
        playwright: Any,
        browser_path: str,
        contexts: dict[str, Any],
        browsers: dict[int, Any],
        account: dict[str, Any],
        site: SiteConfig,
        order: dict[str, Any],
        known_card_numbers: list[str],
        bind_url: str,
    ) -> tuple[str, str, str | None] | None:
        """自动识别未通过时，弹出可见窗口供人工完成验证码，并在同一会话续跑当前订单。"""
        captcha_selectors = site.selectors.get("captcha", [])
        self._manual_done.clear()
        self.headless = False
        old_context = contexts.pop(account["id"], None)
        if old_context is not None:
            try:
                old_context.close()
            except Exception:
                pass
        context = self._ensure_context(playwright, browser_path, contexts, browsers, account, site)
        page = context.pages[0] if context.pages else context.new_page()
        try:
            page.goto(bind_url, wait_until="domcontentloaded", timeout=30000)
        except Exception as error:
            self.emit(f"打开人工验证窗口失败：{error}", "WARN")
            return None
        self.emit(
            "已弹出可见验证窗口，请手动完成验证码；完成后点击「完成人工验证」或关闭窗口",
            "WARN",
        )
        deadline = time.monotonic() + 300
        saw_captcha = False
        start = time.monotonic()
        while time.monotonic() < deadline and not self._stop.is_set():
            if self._manual_done.is_set():
                break
            try:
                if page.is_closed():
                    break
                if has_any_text(page, captcha_selectors):
                    saw_captcha = True
                elif saw_captcha:
                    time.sleep(1.0)
                    break
                elif time.monotonic() - start > 20:
                    # 未再次检测到验证码元素，直接尝试提交当前卡密
                    break
            except Exception:
                break
            time.sleep(1.0)
        self._manual_done.clear()
        if self._stop.is_set():
            return None
        try:
            if page.is_closed():
                raise RuntimeError("验证窗口已关闭")
            status, message = describe_result(page, site)
            if status not in (STATUS_SUCCESS, STATUS_FAILED) or status == STATUS_CAPTCHA:
                submit_card(page, site, order["card_no"], order["card_pwd"])
                status, message = describe_result(page, site)
            bound_card_no = None
            if status == STATUS_SUCCESS and not order["card_no"]:
                discovered = find_new_bound_card_number(page, site, known_card_numbers)
                if discovered:
                    bound_card_no = discovered
                    self.emit(f"#{order['id']} 人工验证后绑定成功，已回填卡号 {discovered}")
            self.storage.update_account(account["id"], cookies=read_cookies(context), status="online")
            self.emit(f"人工验证后续跑 #{order['id']}：{status} - {message}", "INFO" if status == STATUS_SUCCESS else "WARN")
            return status, message, bound_card_no
        except Exception as error:
            self.emit(f"人工验证未完成：{error}", "WARN")
            return None

    def login_account(self, account_id: int, force: bool = False) -> None:
        """打开可见浏览器让用户手工登录，检测 Cookie 后保存。"""
        account = self.storage.get_account(account_id)
        if account is None:
            raise ValueError("账号不存在")
        site = SITES.get(account["site"])
        if site is None:
            raise ValueError("平台配置不存在")
        if self._login_thread and self._login_thread.is_alive():
            self.emit("已有登录窗口在运行，请先完成或关闭当前登录窗口", "WARN")
            return
        if force:
            # 重新登录：换一个全新的浏览器配置目录并清空旧 Cookie，
            # 避免 persistent profile 里的旧登录态让窗口瞬间关闭。
            fresh_profile = str(
                DATA_DIR / "profiles" / f"{site.key}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:4]}"
            )
            self.storage.update_account(
                account_id, cookies=[], profile_dir=fresh_profile, status="unknown"
            )
            account = self.storage.get_account(account_id)
            self.emit(f"账号 {account['name']} 已清除旧登录态，请在新窗口中重新登录", "INFO")

        def worker() -> None:
            browser_path = self._browser_path()
            if not browser_path:
                self.emit("未找到 Chrome/Edge 浏览器", "ERROR")
                return
            with sync_playwright() as playwright:
                if account.get("profile_dir"):
                    context = playwright.chromium.launch_persistent_context(
                        user_data_dir=account["profile_dir"],
                        executable_path=browser_path,
                        headless=False,
                        viewport={"width": 1280, "height": 840},
                    )
                    close_browser = context.close
                else:
                    browser = playwright.chromium.launch(
                        executable_path=browser_path, headless=False
                    )
                    context = browser.new_context()
                    inject_cookies(context, account.get("cookies") or [])
                    close_browser = browser.close
                try:
                    page = context.new_page()
                    login_url = account.get("login_url") or site.login_url or site.bind_url
                    if login_url:
                        try:
                            page.goto(login_url, wait_until="domcontentloaded", timeout=30000)
                        except Exception:
                            pass
                    self.emit("[login-debug] open login url: " + str(login_url))
                    self.emit(f"已打开 {account['name']} 登录窗口，请扫码或账密登录；检测到登录态后自动保存并关闭")
                    deadline = time.monotonic() + 600
                    last_report = 0
                    while time.monotonic() < deadline and not self._stop.is_set():
                        cookies = read_cookies(context)
                        now_sec = int(time.monotonic())
                        if now_sec - last_report >= 5:
                            last_report = now_sec
                            names = [cookie["name"] for cookie in cookies]
                            self.emit("[login-debug] cookies={} names={} url={}".format(
                                len(cookies), ",".join(names[:20]), page.url
                            ))
                        # 配置了登录 Cookie 的站点（如京东）只认真实登录 Cookie，
                        # 避免未登录页面文案触发假阳性、登录窗口被秒关。
                        strict_cookies = bool(site.login_cookie_names or site.login_cookie_groups)
                        logged_in = cookies_signed_in(cookies, site)
                        if not logged_in and not strict_cookies:
                            try:
                                if has_any_text(page, site.selectors.get("logged_in", [])):
                                    logged_in = True
                            except Exception:
                                pass
                        if logged_in:
                            identity = extract_account_identity(cookies)
                            self.storage.update_account(
                                account_id,
                                cookies=cookies,
                                status="online",
                                nickname=identity.get("nickname") or account["name"],
                            )
                            self.emit(f"账号 {account['name']} 登录成功，Cookie 已保存，登录窗口即将关闭", "INFO")
                            self.headless = True
                            time.sleep(1.0)
                            return
                        time.sleep(1.5)
                    cookies = read_cookies(context)
                    self.storage.update_account(account_id, cookies=cookies, status="unknown")
                    self.emit(f"账号 {account['name']} 登录等待结束，已保存当前 Cookie", "WARN")
                finally:
                    try:
                        close_browser()
                    except Exception:
                        pass

        self._login_thread = threading.Thread(target=worker, daemon=True)
        self._login_thread.start()
