"""端到端验证自建验证码识别 API 接入、失败回退与第三方平台隔离。"""
from __future__ import annotations

import copy
import io
import json
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from card_binder.captcha import CaptchaClient, CaptchaConfig
from card_binder.config import SITES
from card_binder.engine import BindEngine
from card_binder.storage import STATUS_CAPTCHA, STATUS_SUCCESS, Storage


class CaptchaApiState:
    answer = "A7B9"
    calls = 0
    fail = False


class CaptchaApiHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def _json(self, payload: dict[str, object], status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/healthz":
            self._json({"status": "ok", "model": "mock-captcha"})
        else:
            self._json({"ok": False}, 404)

    def do_POST(self) -> None:
        if self.headers.get("X-API-Key") != "test-key":
            self._json({"ok": False, "error": {"code": "AUTH_REQUIRED", "message": "bad key"}}, 401)
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        if not body:
            self._json({"ok": False, "error": {"code": "INVALID_IMAGE", "message": "empty"}}, 422)
            return
        CaptchaApiState.calls += 1
        if CaptchaApiState.fail:
            self._json({"ok": False, "error": {"code": "INVALID_IMAGE", "message": "mock failure"}}, 422)
            return
        self._json({
            "ok": True, "result": CaptchaApiState.answer, "confidence": 0.99,
            "model": "mock-captcha", "model_version": "1.0.0", "elapsed_ms": 1.0,
        })


class BindSiteHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def _send(self, body: str | bytes, content_type: str = "text/html; charset=utf-8") -> None:
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self.path == "/captcha.png":
            image = Image.new("RGB", (100, 36), "white")
            ImageDraw.Draw(image).text((10, 10), "A7B9", fill="black")
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
            self._send(buffer.getvalue(), "image/png")
            return
        self._send("""<html><body><h1>自有站点绑卡</h1>
            <form method="post" action="/bind">
            <input name="cardNo" id="cardNo" placeholder="卡号" />
            <textarea name="cardPwd" id="cardPwd" placeholder="卡密"></textarea>
            <img id="captchaImg" src="/captcha.png" alt="验证码" />
            <input name="captcha" id="captchaCode" placeholder="验证码" />
            <button id="captchaOk" type="button">确定</button>
            <button type="submit">立即绑定</button></form>
            <div id="notice"></div></body></html>""")

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        fields = parse_qs(self.rfile.read(length).decode("utf-8"))
        captcha = fields.get("captcha", [""])[0].strip()
        if captcha != "A7B9":
            message = "请输入验证码"
        elif fields.get("cardNo", [""])[0] == "CARD-OK":
            message = "绑定成功"
        else:
            message = "卡密错误，绑定失败"
        self._send(f"<html><body><div class='notice'>{message}</div></body></html>")


def start_server(handler: type[BaseHTTPRequestHandler]) -> tuple[ThreadingHTTPServer, int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


def wait_engine(engine: BindEngine, seconds: float = 45) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not engine.running:
            return
        time.sleep(0.2)
    raise AssertionError("任务引擎超时未结束")


def main() -> None:
    api_server, api_port = start_server(CaptchaApiHandler)
    site_server, site_port = start_server(BindSiteHandler)
    original_site = copy.deepcopy(SITES["custom"])
    site = SITES["custom"]
    site.login_url = f"http://127.0.0.1:{site_port}/bind"
    site.bind_url = f"http://127.0.0.1:{site_port}/bind"
    site.home_url = site.bind_url
    site.login_cookie_names = ()
    site.selectors.update({
        "card_input": ["#cardNo", "#cardPwd"],
        "submit": ["button:has-text('立即绑定')"],
        "success": ["text=绑定成功"],
        "failure": ["text=卡密错误"],
        "captcha": ["text=请输入验证码"],
        "captcha_mode": ["text"],
        "captcha_image": ["#captchaImg"],
        "captcha_input": ["#captchaCode"],
        "captcha_submit": ["#captchaOk"],
    })
    try:
        with tempfile.TemporaryDirectory() as temp:
            storage = Storage(Path(temp) / "captcha.sqlite3", Path(temp) / "binder.log")
            engine = None
            client = CaptchaClient(CaptchaConfig(
                enabled=True, endpoint=f"http://127.0.0.1:{api_port}", api_key="test-key",
                timeout=10, min_confidence=0.0, max_attempts=2,
                ssh_host="", ssh_port=22, ssh_user="", ssh_password="", ssh_key_path="",
                ssh_remote_host="127.0.0.1", ssh_remote_port=8000, ssh_local_port=18000,
            ))
            try:
                account_id = storage.add_account("自有站点账号", "custom")
                storage.update_account(account_id, cookies=[{"name": "session", "value": "ok", "domain": "127.0.0.1", "path": "/"}], status="online")
                assert client.health()["ready"], "模拟识别服务未就绪"

                # 场景 1：自动识别成功
                CaptchaApiState.calls = 0
                CaptchaApiState.answer = "A7B9"
                CaptchaApiState.fail = False
                storage.import_orders([("CARD-OK", "88880001")], "custom", account_id, "自有站点账号", "b1")
                engine = BindEngine(storage, manual_captcha=False)
                engine.captcha_client = client
                engine.start()
                wait_engine(engine)
                assert storage.stats()["success"] == 1, storage.stats()
                assert CaptchaApiState.calls >= 1, "未调用验证码识别 API"

                # 场景 2：识别服务失败，回退人工待验证
                CaptchaApiState.calls = 0
                CaptchaApiState.fail = True
                storage.import_orders([("CARD-OK", "88880002")], "custom", account_id, "自有站点账号", "b2")
                engine = BindEngine(storage, manual_captcha=False)
                engine.captcha_client = client
                engine.start()
                wait_engine(engine)
                assert storage.stats()["captcha"] == 1, storage.stats()
                assert CaptchaApiState.calls == 2, CaptchaApiState.calls
            finally:
                if engine is not None:
                    engine.dispose()
                client.close()
                storage.close()
    finally:
        SITES["custom"] = original_site
        site_server.shutdown()
        api_server.shutdown()
    print("RESULT captcha=PASS")


if __name__ == "__main__":
    main()
