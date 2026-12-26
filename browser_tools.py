"""Playwright 浏览器辅助：自动发现登录状态、保存/注入 Cookie。"""
from __future__ import annotations

import time
import re
from typing import Any, Callable

from playwright.sync_api import BrowserContext, Page

from .config import SiteConfig
from .storage import Storage


def _contexts(page: Page) -> list[Any]:
    contexts: list[Any] = [page]
    try:
        main_frame = page.main_frame
        contexts.extend(frame for frame in page.frames if frame != main_frame)
    except Exception:
        pass
    return contexts


def find_first_selector(context: Any, selectors: list[str]):
    for selector in selectors:
        try:
            locator = context.locator(selector)
            if locator.count() > 0 and locator.first.is_visible(timeout=800):
                return locator.first
        except Exception:
            continue
    return None


def has_any_text(page: Page, selectors: list[str]) -> bool:
    for context in _contexts(page):
        for selector in selectors:
            try:
                locator = context.locator(selector)
                if locator.count() > 0 and locator.first.is_visible(timeout=500):
                    return True
            except Exception:
                continue
    return False


def visible_overlay_text(page: Page) -> str:
    """读取页面上可见的弹窗/提示文字，帮助识别验证码与结果。"""
    selectors = [
        ".layui-layer", ".layui-layer-content", ".ui-dialog", ".jd-dialog",
        ".dialog", ".modal", ".toast", "[class*='toast']", "[class*='dialog']",
        "[class*='captcha']", "[class*='verify']",
    ]
    fragments = []
    for context in _contexts(page):
        for selector in selectors:
            try:
                for element in context.locator(selector).all()[:5]:
                    if element.is_visible(timeout=300):
                        text = element.inner_text(timeout=300).strip()
                        if text and text not in fragments:
                            fragments.append(text[:500])
            except Exception:
                continue
    return "\n".join(fragments)


def read_cookies(context: BrowserContext, domain_hint: str = "") -> list[dict[str, Any]]:
    cookies = context.cookies()
    if domain_hint:
        cookies = [cookie for cookie in cookies if domain_hint in cookie.get("domain", "")]
    return cookies


def cookies_signed_in(
    cookies: list[dict[str, Any]], site: SiteConfig
) -> bool:
    names = {cookie["name"] for cookie in cookies}
    groups = list(site.login_cookie_groups or ())
    if site.login_cookie_names:
        groups.append(site.login_cookie_names)
    if groups:
        return any(all(name in names for name in group) for group in groups)
    return has_logged_in_cookie(cookies)


LOGIN_COOKIE_NAMES = {
    "pt_pin", "pt_key", "pin", "thor", "riskFpKey",
    "login_uid", "login_token", "session", "token", "uid", "user_token",
    "access_token", "auth_token", "JSESSIONID", "ASP.NET_SessionId",
}


def has_logged_in_cookie(cookies: list[dict[str, Any]]) -> bool:
    for cookie in cookies:
        name = cookie.get("name", "")
        value = str(cookie.get("value", ""))
        if not value:
            continue
        if name in LOGIN_COOKIE_NAMES:
            return True
        lowered = name.lower()
        if any(word in lowered for word in ("token", "session", "login", "passport", "auth")):
            return True
    return False


def inject_cookies(context: BrowserContext, cookies: list[dict[str, Any]]) -> None:
    cleaned = []
    for cookie in cookies:
        item = {
            "name": cookie["name"],
            "value": cookie["value"],
            "domain": cookie["domain"],
            "path": cookie.get("path", "/"),
            "secure": bool(cookie.get("secure", False)),
            "httpOnly": bool(cookie.get("httpOnly", False)),
            "sameSite": cookie.get("sameSite", "Lax"),
        }
        if "expires" in cookie and cookie["expires"] and cookie["expires"] > 0:
            item["expires"] = cookie["expires"]
        cleaned.append(item)
    if cleaned:
        context.add_cookies(cleaned)


def wait_for_login(
    context: BrowserContext,
    site: SiteConfig,
    stop_event: Any,
    on_detected: Callable[[list[dict[str, Any]]], None],
    timeout_seconds: float = 600,
    poll_seconds: float = 1.5,
) -> bool:
    """在可见浏览器里打开登录页，轮询 Cookie 直到登录成功或用户取消。"""
    page = context.new_page()
    if site.login_url:
        try:
            page.goto(site.login_url, wait_until="domcontentloaded", timeout=30000)
        except Exception:
            pass
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline and not stop_event.is_set():
        try:
            cookies = read_cookies(context)
            if cookies_signed_in(cookies, site):
                on_detected(cookies)
                return True
        except Exception:
            pass
        stop_event.wait(poll_seconds)
    return False


def describe_result(page: Page, site: SiteConfig) -> tuple[str, str]:
    """结合页面提示判断成功/失败/验证码，返回 (状态, 说明)。"""
    fragments = []
    for context in _contexts(page):
        try:
            body_text = context.locator("body").inner_text(timeout=2000).strip()
            if body_text:
                fragments.append(body_text)
        except Exception:
            continue
    text = "\n".join(fragments)[:5000]
    overlay = visible_overlay_text(page)
    combined = f"{text}\n{overlay}"
    overlay_failure = False
    if overlay:
        try:
            overlay_failure = has_any_text(page, site.selectors.get("failure", []))
        except Exception:
            overlay_failure = False

    if has_any_text(page, site.selectors.get("captcha", [])):
        return "captcha", "页面出现验证码，需人工处理后重试"

    if overlay_failure or has_any_text(page, site.selectors.get("failure", [])):
        if overlay and any(word in overlay for word in ("填写", "错误", "无效", "已使用", "已绑定", "不存在", "过期", "失败")):
            return "failed", overlay.splitlines()[0][:200]
        for keyword in ("卡密错误", "已使用", "已绑定", "无效", "不存在", "失败", "过期", "请填写"):
            if keyword in combined:
                return "failed", keyword
        return "failed", "页面提示绑卡失败"

    if has_any_text(page, site.selectors.get("success", [])) or overlay and "成功" in overlay:
        return "success", "绑定成功"
    if "绑定成功" in combined or "兑换成功" in combined or "添加成功" in combined:
        return "success", "绑定成功"

    return "failed", "未识别到绑卡结果，请检查页面选择器或账号状态；页面提示：" + (overlay or text[-160:])


def _visible_card_inputs(context: Any, selectors: list[str]) -> list[Any]:
    """收集当前 frame 内可见且不重复的候选输入框。"""
    result = []
    seen: set[tuple[int, int, int, int]] = set()
    for selector in selectors:
        try:
            locator = context.locator(selector)
            for index in range(min(locator.count(), 12)):
                item = locator.nth(index)
                if not item.is_visible(timeout=400):
                    continue
                box = item.bounding_box()
                if not box:
                    continue
                key = (
                    round(box["x"] / 4),
                    round(box["y"] / 4),
                    round(box["width"] / 4),
                    round(box["height"] / 4),
                )
                if key not in seen:
                    seen.add(key)
                    result.append(item)
        except Exception:
            continue
    if result:
        return result[:8]
    try:
        generic = context.locator("input[type='text']:visible, input:not([type]):visible, textarea:visible")
        for index in range(min(generic.count(), 8)):
            item = generic.nth(index)
            box = item.bounding_box()
            if not box:
                continue
            key = (
                round(box["x"] / 4),
                round(box["y"] / 4),
                round(box["width"] / 4),
                round(box["height"] / 4),
            )
            if key not in seen:
                seen.add(key)
                result.append(item)
    except Exception:
        pass
    return result


def _input_hint(item: Any) -> str:
    parts = []
    for attr in ("placeholder", "name", "id", "aria-label"):
        try:
            value = item.get_attribute(attr)
            if value:
                parts.append(value)
        except Exception:
            pass
    return " ".join(parts).lower()


def _fill_card_inputs(inputs: list[Any], card_no: str, card_pwd: str) -> None:
    if not inputs:
        raise RuntimeError("未找到卡密输入框，请检查平台选择器")
    if len(inputs) == 1:
        target = inputs[0]
        payload = f"{card_no} {card_pwd}".strip() if card_no else card_pwd
        target.fill(payload)
        return

    hints = [_input_hint(item) for item in inputs]
    no_index = next(
        (index for index, hint in enumerate(hints)
         if any(word in hint for word in ("卡号", "cardno", "card_no", "card-number"))),
        None,
    )
    pwd_index = next(
        (index for index, hint in enumerate(hints)
         if any(word in hint for word in ("卡密", "密码", "cardpwd", "card_pwd", "password", "pwd"))),
        None,
    )
    if pwd_index is None:
        pwd_index = 1
    if no_index is None and card_no:
        no_index = 0 if pwd_index != 0 else 1

    if no_index is not None and no_index != pwd_index:
        inputs[no_index].fill(card_no)
    inputs[pwd_index].fill(card_pwd)


def submit_card(page: Page, site: SiteConfig, card_no: str, card_pwd: str) -> None:
    """尽可能把卡号/卡密填入页面中第一组可用输入框并点击绑定按钮。"""
    selectors = site.selectors.get("card_input", [])
    target_context = page
    inputs: list[Any] = []
    for context in _contexts(page):
        inputs = _visible_card_inputs(context, selectors)
        if inputs:
            target_context = context
            break

    _fill_card_inputs(inputs, card_no, card_pwd)

    submit = find_first_selector(target_context, site.selectors.get("submit", []))
    if submit is None:
        raise RuntimeError("未找到绑卡提交按钮，请检查平台选择器")
    submit.click()
    page.wait_for_timeout(1800)


def _page_visible_text(page: Page) -> str:
    fragments = []
    for context in _contexts(page):
        try:
            value = context.locator("body").inner_text(timeout=1200).strip()
            if value:
                fragments.append(value)
        except Exception:
            continue
    return "\n".join(fragments)


def collect_bound_card_numbers(page: Page, site: SiteConfig) -> set[str]:
    """收集当前页面已出现的平台卡号，用于成功后识别新增卡号。"""
    patterns = site.selectors.get("card_number_pattern", [])
    if not patterns:
        return set()
    text = _page_visible_text(page)
    found: set[str] = set()
    for pattern in patterns:
        try:
            found.update(match.group(0).upper() for match in re.finditer(pattern, text, re.IGNORECASE))
        except re.error:
            continue
    return found


def find_new_bound_card_number(page: Page, site: SiteConfig, before: set[str]) -> str:
    """绑定成功后读取页面上新出现的卡号；找不到时返回空字符串。"""
    after = collect_bound_card_numbers(page, site)
    for card_no in sorted(after - before):
        if card_no:
            return card_no
    return ""
