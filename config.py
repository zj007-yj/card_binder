"""平台配置与浏览器路径解析。"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path


FROZEN = getattr(sys, "frozen", False)
# 冻结后资源在临时解压目录，用户数据/配置必须在 exe 同级目录持久化
APP_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
BASE_DIR = Path(sys.executable).resolve().parent if FROZEN else APP_DIR
DATA_DIR = Path(os.environ.get("CARD_BINDER_DATA_DIR", BASE_DIR / "data"))
DB_PATH = DATA_DIR / "card_binder.sqlite3"
LOG_PATH = DATA_DIR / "binder.log"
PROFILE_DIR = DATA_DIR / "profiles"

BROWSER_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]

# 自有/已授权站点的验证码识别配置项（仅在站点填写了 captcha_image 时启用识别）。
CAPTCHA_SELECTOR_GROUPS = (
    "captcha_mode", "captcha_image", "captcha_input", "captcha_submit",
    "captcha_refresh", "captcha_slider", "captcha_piece", "captcha_canvas",
)


@dataclass
class SiteConfig:
    key: str
    name: str
    login_url: str
    bind_url: str
    home_url: str
    login_cookie_names: tuple[str, ...]
    login_cookie_groups: tuple[tuple[str, ...], ...] = ()
    selectors: dict[str, list[str]] = field(default_factory=dict)


SITES: dict[str, SiteConfig] = {
    "jd": SiteConfig(
        key="jd",
        name="京东 E 卡",
        login_url="https://passport.jd.com/new/login.aspx?ReturnUrl=https%3A%2F%2Fmygiftcard.jd.com%2Fgiftcard%2FmyGiftCardInit.action",
        bind_url="https://mygiftcard.jd.com/giftcard/myGiftCardInit.action",
        home_url="https://mygiftcard.jd.com/giftcard/myGiftCardInit.action",
        login_cookie_names=("pt_pin", "pt_key"),
        # 京东礼品卡现行登录态以 pin + thor（或 pin + unick）为准，兼容旧 pt_pin/pt_key
        login_cookie_groups=(("pin", "thor"), ("pin", "unick"), ("pt_pin", "pt_key")),
        selectors={
            "logged_in": ["text=绑定礼品卡", "text=我的礼品卡", "text=可用余额"],
            "card_input": [
                ".bind-card .bind-form .input-w input",
                ".bind-form .input-w input",
                "input[placeholder*='卡密']", "textarea[placeholder*='卡密']",
                "input[name='cardPwd']", "textarea[name='cardPwd']",
                "#cardPwd", "#cardNo",
                "input[name='cardNo']", ".card-code-input textarea",
            ],
            "submit": [
                ".bind-card .bind-form .e-btn.red",
                ".bind-form .e-btn.red",
                "div.e-btn.red:has-text('立即绑定')",
                "button:has-text('立即绑定')", "a:has-text('立即绑定')",
                "input[value='立即绑定']", "button[type='submit']",
            ],
            "success": ["text=绑定成功", "text=兑换成功", ".bind-success", ".success"],
            "failure": [
                ".bind-card .error-msg", "text=卡密错误", "text=无效",
                "text=已使用", "text=失败", ".bind-error",
            ],
            "captcha": [
                "text=请按照图中轨迹绘制", "text=安全验证",
                "#captcha", ".jcap", "iframe[src*='captcha']",
            ],
            "card_number_pattern": [r"\bJDV[A-Z0-9]{12,28}\b"],
        },
    ),
    "tmall": SiteConfig(
        key="tmall",
        name="天猫超市卡",
        login_url="https://login.taobao.com/member/login.jhtml?redirectURL=https%3A%2F%2Fchaoshi.tmall.com%2Fgift-card.htm",
        bind_url="https://chaoshi.tmall.com/gift-card.htm",
        home_url="https://chaoshi.tmall.com/gift-card.htm",
        login_cookie_names=("unb",),
        selectors={
            "logged_in": [
                "text=绑定享淘卡", "text=绑定超市卡", "text=我的超市卡",
                "text=猫超卡", "text=享淘卡",
            ],
            "card_input": [
                "input[placeholder*='卡号']", "input[placeholder*='请输入卡号']",
                "input[placeholder*='卡密']", "input[placeholder*='请输入卡密']",
                "input[name*='cardNo']", "input[name*='cardPwd']",
                "textarea[placeholder*='卡号']", "textarea[placeholder*='卡密']",
                ".gift-card input", ".giftcard input", ".bind-card input",
            ],
            "submit": [
                "button:has-text('立即绑定')", "button:has-text('绑定享淘卡')",
                "button:has-text('绑定超市卡')", "button:has-text('确定')",
                "button:has-text('确认')", "a:has-text('绑定')",
                "input[value*='绑定']", "button[type='submit']",
            ],
            "success": [
                "text=绑定成功", "text=兑换成功", "text=添加成功",
                ".success", ".bind-success",
            ],
            "failure": [
                "text=卡号错误", "text=卡密错误", "text=无效",
                "text=已使用", "text=已绑定", "text=失败", ".error",
            ],
            "captcha": [
                "text=安全验证", "text=滑动验证", "text=请输入验证码",
                "#nc_1_wrapper", ".nc-container", "iframe[src*='captcha']",
            ],
            "card_number_pattern": [],
        },
    ),
    "custom": SiteConfig(
        key="custom",
        name="自有/授权站点",
        login_url="",
        bind_url="",
        home_url="",
        login_cookie_names=(),
        selectors={
            "logged_in": [],
            "card_input": ["input[placeholder*='卡密']", "textarea[placeholder*='卡密']"],
            "submit": ["button:has-text('立即绑定')", "button[type='submit']"],
            "success": ["text=绑定成功", "text=兑换成功"],
            "failure": ["text=失败", "text=无效", "text=已使用"],
            "captcha": ["text=请输入验证码", "text=安全验证", "[class*='captcha']:visible"],
            "card_number_pattern": [],
            "captcha_mode": ["text"],
            "captcha_image": ["img[src*='captcha']", "img[alt*='验证码']", ".captcha img", "#captchaImg"],
            "captcha_input": ["input[placeholder*='验证码']", "input[name*='captcha']", "input[name*='code']"],
            "captcha_submit": ["button:has-text('确定')", "button:has-text('提交')"],
            "captcha_refresh": ["a:has-text('看不清')", ".captcha-refresh"],
            "captcha_slider": [".slider-handle", ".nc_slider_button", "[class*='slider'] [class*='handle']"],
            "captcha_piece": [],
            "captcha_canvas": ["canvas"],
        },
    ),
}


def find_browser() -> str | None:
    override = os.environ.get("CARD_BINDER_BROWSER")
    if override and Path(override).is_file():
        return override
    for candidate in BROWSER_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    local_cache = Path.home() / "AppData" / "Local" / "ms-playwright"
    for exe in sorted(local_cache.glob("chromium-*/chrome-win64/chrome.exe"), reverse=True):
        if exe.is_file():
            return str(exe)
    return None
