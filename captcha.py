"""自建本地验证码识别 API 客户端（仅用于自有或已授权站点）。

服务端默认只监听 127.0.0.1:8000，本机程序通过可选的 SSH 隧道访问，
不要求服务端开放公网端口。支持四类验证码：

- 文字：POST /v1/recognize/raw -> {"result": "A7B9", ...}
- 滑块：POST /v1/slide         -> {"delta_x": ..., "target_x": ...}
- 轨迹：POST /v1/path/raw      -> {"points": [[x, y], ...], "width": ..., "height": ...}
- 语音：POST /v1/voice         -> {"result": "1234", ...}

配置均走环境变量或 card_binder/.env（已被 .gitignore 忽略），密钥不入库。
"""
from __future__ import annotations

import base64
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin

from playwright.sync_api import Page

from .config import BASE_DIR, SiteConfig


ENV_FILE = BASE_DIR / ".env"


class CaptchaError(RuntimeError):
    pass


def load_local_env(path: Path = ENV_FILE) -> None:
    """加载本地 .env；系统环境变量优先。"""
    if not path.is_file():
        return
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
    except OSError:
        pass


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass
class CaptchaConfig:
    enabled: bool
    endpoint: str
    api_key: str
    timeout: float
    min_confidence: float
    max_attempts: int
    ssh_host: str
    ssh_port: int
    ssh_user: str
    ssh_password: str
    ssh_key_path: str
    ssh_remote_host: str
    ssh_remote_port: int
    ssh_local_port: int

    @property
    def use_tunnel(self) -> bool:
        return bool(self.ssh_host and self.ssh_user)


def captcha_config() -> CaptchaConfig:
    load_local_env()
    return CaptchaConfig(
        enabled=os.environ.get("CARD_BINDER_CAPTCHA_ENABLED", "1").strip().lower() not in ("0", "false", "off"),
        endpoint=os.environ.get("CARD_BINDER_CAPTCHA_URL", "http://127.0.0.1:18000").strip().rstrip("/"),
        api_key=os.environ.get("CARD_BINDER_CAPTCHA_KEY", "").strip(),
        timeout=_env_float("CARD_BINDER_CAPTCHA_TIMEOUT", 20.0),
        min_confidence=_env_float("CARD_BINDER_CAPTCHA_MIN_CONFIDENCE", 0.0),
        max_attempts=max(1, _env_int("CARD_BINDER_CAPTCHA_MAX_ATTEMPTS", 3)),
        ssh_host=os.environ.get("CARD_BINDER_CAPTCHA_SSH_HOST", "").strip(),
        ssh_port=_env_int("CARD_BINDER_CAPTCHA_SSH_PORT", 22),
        ssh_user=os.environ.get("CARD_BINDER_CAPTCHA_SSH_USER", "").strip(),
        ssh_password=os.environ.get("CARD_BINDER_CAPTCHA_SSH_PASSWORD", "").strip(),
        ssh_key_path=os.environ.get("CARD_BINDER_CAPTCHA_SSH_KEY", "").strip(),
        ssh_remote_host=os.environ.get("CARD_BINDER_CAPTCHA_SSH_REMOTE_HOST", "127.0.0.1").strip(),
        ssh_remote_port=_env_int("CARD_BINDER_CAPTCHA_SSH_REMOTE_PORT", 8000),
        ssh_local_port=_env_int("CARD_BINDER_CAPTCHA_SSH_LOCAL_PORT", 18000),
    )


class SshTunnel:
    """把本机 127.0.0.1:<local_port> 转发到服务器 127.0.0.1:<remote_port>。"""

    def __init__(self, config: CaptchaConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._listener: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._transport: Any = None
        self._active: list[socket.socket] = []

    def _port_open(self) -> bool:
        probe = socket.socket()
        probe.settimeout(0.3)
        try:
            probe.connect(("127.0.0.1", self.config.ssh_local_port))
            return True
        except OSError:
            return False
        finally:
            probe.close()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        if self._port_open():
            return
        try:
            import paramiko
        except ImportError as error:
            raise CaptchaError("SSH 隧道需要 paramiko，请先安装：python -m pip install paramiko") from error

        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        kwargs: dict[str, Any] = {
            "hostname": self.config.ssh_host,
            "port": self.config.ssh_port,
            "username": self.config.ssh_user,
            "timeout": 10,
        }
        if self.config.ssh_key_path:
            kwargs["key_filename"] = self.config.ssh_key_path
        if self.config.ssh_password:
            kwargs["password"] = self.config.ssh_password
        try:
            client.connect(**kwargs)
        except Exception as error:
            raise CaptchaError(f"连接验证码服务 SSH 隧道失败：{error}") from error

        self._stop.clear()
        self._transport = client.get_transport()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", self.config.ssh_local_port))
            listener.listen(16)
        except OSError as error:
            client.close()
            raise CaptchaError(f"本地隧道端口 {self.config.ssh_local_port} 绑定失败：{error}") from error
        listener.settimeout(1.0)
        self._listener = listener
        self._thread = threading.Thread(target=self._serve, daemon=True, name="captcha-ssh-tunnel")
        self._thread.start()

    @staticmethod
    def _pipe(sock: socket.socket, channel: Any) -> None:
        try:
            while True:
                data = sock.recv(32768)
                if not data:
                    break
                channel.sendall(data)
        except Exception:
            pass
        finally:
            try:
                channel.shutdown_write()
            except Exception:
                pass

    @staticmethod
    def _pipe_back(sock: socket.socket, channel: Any) -> None:
        try:
            while True:
                data = channel.recv(32768)
                if not data:
                    break
                sock.sendall(data)
        except Exception:
            pass
        finally:
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def _serve(self) -> None:
        assert self._listener is not None
        while not self._stop.is_set():
            try:
                client, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                self._active.append(client)
            try:
                channel = self._transport.open_channel(
                    "direct-tcpip",
                    (self.config.ssh_remote_host, self.config.ssh_remote_port),
                    client.getpeername(),
                )
            except Exception:
                client.close()
                with self._lock:
                    if client in self._active:
                        self._active.remove(client)
                continue
            threading.Thread(target=self._pipe, args=(client, channel), daemon=True).start()
            threading.Thread(target=self._pipe_back, args=(client, channel), daemon=True).start()

    def close(self) -> None:
        self._stop.set()
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
            self._listener = None
        with self._lock:
            for sock in self._active:
                try:
                    sock.close()
                except OSError:
                    pass
            self._active.clear()
        if self._transport is not None:
            try:
                self._transport.close()
            except Exception:
                pass
            self._transport = None


class CaptchaClient:
    """调用自建 captcha-api-local 的 HTTP 客户端。"""

    def __init__(self, config: CaptchaConfig | None = None) -> None:
        self.config = config or captcha_config()
        self._tunnel: SshTunnel | None = None
        self._tunnel_lock = threading.Lock()

    @property
    def ready(self) -> bool:
        return self.config.enabled and bool(self.config.api_key)

    def ensure_tunnel(self) -> None:
        if not self.config.use_tunnel:
            return
        with self._tunnel_lock:
            if self._tunnel is None:
                self._tunnel = SshTunnel(self.config)
            self._tunnel.start()

    def close(self) -> None:
        if self._tunnel is not None:
            self._tunnel.close()
            self._tunnel = None

    def _post(
        self,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        raw: bytes | None = None,
        content_type: str = "application/octet-stream",
    ) -> dict[str, Any]:
        if not self.ready:
            raise CaptchaError("未配置验证码识别服务（CARD_BINDER_CAPTCHA_KEY）")
        if self.config.use_tunnel:
            self.ensure_tunnel()
        url = self.config.endpoint + path
        headers = {"X-API-Key": self.config.api_key}
        data: bytes
        if raw is not None:
            data = raw
            headers["Content-Type"] = content_type
        else:
            data = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.config.timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            try:
                body = json.loads(error.read().decode("utf-8"))
                detail = body.get("error") or {}
                code = detail.get("code") or str(error.code)
                message = detail.get("message") or str(error.reason)
            except Exception:
                code, message = str(error.code), str(error.reason)
            raise CaptchaError(f"验证码服务 {path} 返回 {code}：{message}") from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise CaptchaError(f"无法连接验证码服务 {url}：{error}") from error
        if not isinstance(body, dict) or not body.get("ok"):
            raise CaptchaError(f"验证码识别失败：{body}")
        return body

    def health(self) -> dict[str, Any]:
        if not self.ready:
            return {"ready": False, "detail": "未配置 CARD_BINDER_CAPTCHA_KEY"}
        try:
            if self.config.use_tunnel:
                self.ensure_tunnel()
            request = urllib.request.Request(
                self.config.endpoint + "/healthz",
                headers={"X-API-Key": self.config.api_key},
            )
            with urllib.request.urlopen(request, timeout=min(self.config.timeout, 8)) as response:
                data = json.loads(response.read().decode("utf-8"))
            return {"ready": True, "detail": data.get("model", "ok"), "tunnel": self.config.use_tunnel}
        except Exception as error:
            return {"ready": False, "detail": str(error), "tunnel": self.config.use_tunnel}

    @staticmethod
    def _to_base64(image: bytes) -> str:
        return "data:image/png;base64," + base64.b64encode(image).decode("ascii")

    def recognize_text(self, image: bytes) -> str:
        data = self._post("/v1/recognize/raw", raw=image, content_type="image/png")
        confidence = float(data.get("confidence") or 0.0)
        if confidence < self.config.min_confidence:
            raise CaptchaError(f"识别置信度 {confidence:.2f} 低于阈值 {self.config.min_confidence:.2f}")
        return str(data.get("result") or "").strip()

    def recognize_slide(self, background: bytes, piece: bytes | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"background": self._to_base64(background)}
        if piece:
            payload["piece"] = self._to_base64(piece)
        return self._post("/v1/slide", payload=payload)

    def recognize_path(self, image: bytes) -> dict[str, Any]:
        return self._post("/v1/path/raw", raw=image, content_type="image/png")

    def recognize_voice(self, audio: bytes) -> str:
        data = self._post(
            "/v1/voice",
            payload={"audio": "data:audio/wav;base64," + base64.b64encode(audio).decode("ascii")},
        )
        return str(data.get("result") or "").strip()


def _contexts(page: Page) -> list[Any]:
    items: list[Any] = [page]
    try:
        main = page.main_frame
        items.extend(frame for frame in page.frames if frame != main)
    except Exception:
        pass
    return items


def _find_visible(contexts: list[Any], selectors: list[str]) -> Any | None:
    for context in contexts:
        for selector in selectors:
            try:
                locator = context.locator(selector)
                if locator.count() > 0 and locator.first.is_visible(timeout=500):
                    return locator.first
            except Exception:
                continue
    return None


def _image_bytes(page: Page, element: Any) -> bytes:
    """优先读取 img 的原始 src（清晰且无缩放误差），否则直接截图元素。"""
    try:
        tag = element.evaluate("el => el.tagName.toLowerCase()")
        if tag == "img":
            src = element.get_attribute("src") or ""
            if src.startswith("data:image/"):
                _, _, encoded = src.partition(",")
                if encoded:
                    return base64.b64decode(encoded)
            if src.startswith(("http://", "https://")):
                url = urljoin(page.url, src)
                response = page.request.get(url, timeout=8000)
                if response.ok:
                    return response.body()
    except Exception:
        pass
    return element.screenshot(timeout=5000)


def _collect_image(page: Page, selectors: list[str]) -> bytes:
    element = _find_visible(_contexts(page), selectors)
    if element is None:
        raise CaptchaError("未找到验证码图片元素")
    return _image_bytes(page, element)


def _click_first(page: Page, selectors: list[str]) -> bool:
    element = _find_visible(_contexts(page), selectors)
    if element is None:
        return False
    try:
        element.click(timeout=3000)
        return True
    except Exception:
        return False


def _captcha_present(page: Page, site: SiteConfig) -> bool:
    selectors = site.selectors.get("captcha", [])
    for context in _contexts(page):
        for selector in selectors:
            try:
                locator = context.locator(selector)
                if locator.count() > 0 and locator.first.is_visible(timeout=300):
                    return True
            except Exception:
                continue
    return False


def _fill_text_answer(page: Page, site: SiteConfig, answer: str) -> None:
    inputs = [
        "input[placeholder*='验证码']", "input[name*='captcha']", "input[name*='verify']",
        "input[id*='captcha']", "input[id*='code']", "input[name='code']",
    ] + site.selectors.get("captcha_input", [])
    target = _find_visible(_contexts(page), inputs)
    if target is None:
        raise CaptchaError("未找到验证码输入框")
    target.fill(answer)
    submit = site.selectors.get("captcha_submit", [])
    if submit and _click_first(page, submit):
        return
    try:
        target.press("Enter")
    except Exception as error:
        raise CaptchaError("无法提交验证码") from error


def _drag_slide(page: Page, site: SiteConfig, delta_x: float) -> None:
    selectors = site.selectors.get("captcha_slider", [])
    handle = _find_visible(_contexts(page), selectors)
    if handle is None:
        raise CaptchaError("未找到滑块手柄")
    box = handle.bounding_box()
    if not box:
        raise CaptchaError("无法获取滑块位置")
    start_x = box["x"] + box["width"] / 2
    start_y = box["y"] + box["height"] / 2
    piece_selectors = site.selectors.get("captcha_piece") or []
    piece = _find_visible(_contexts(page), piece_selectors) if piece_selectors else None
    piece_start = piece.bounding_box() if piece is not None else None
    page.mouse.move(start_x, start_y)
    page.mouse.down()
    if piece is not None and piece_start is not None:
        # 部分站点（如京东 jcap）手柄位移与拼块位移不是 1:1，按拼块实际位置闭环拖动
        target_x = piece_start["x"] + float(delta_x)
        mouse_x = start_x
        for _ in range(60):
            current = piece.bounding_box()
            if current is None:
                break
            remain = target_x - current["x"]
            if abs(remain) <= 1.5:
                break
            mouse_x += max(-24.0, min(24.0, remain * 1.2))
            page.mouse.move(mouse_x, start_y)
            page.wait_for_timeout(45)
        page.wait_for_timeout(260)
    else:
        page.mouse.move(start_x + float(delta_x), start_y, steps=24)
        page.wait_for_timeout(120)
    page.mouse.up()


def _draw_path(page: Page, site: SiteConfig, points: list[list[float]], width: int, height: int) -> None:
    canvas = _find_visible(_contexts(page), site.selectors.get("captcha_canvas", []))
    if canvas is None or not points:
        raise CaptchaError("未找到轨迹画布或轨迹点为空")
    box = canvas.bounding_box()
    if not box or not width or not height:
        raise CaptchaError("无法计算轨迹坐标映射")
    scale_x = box["width"] / float(width)
    scale_y = box["height"] / float(height)
    coords = [(box["x"] + x * scale_x, box["y"] + y * scale_y) for x, y in points]
    page.mouse.move(*coords[0])
    page.mouse.down()
    for x, y in coords[1:]:
        page.mouse.move(x, y, steps=2)
    page.mouse.up()


def solve_captcha(
    page: Page,
    site: SiteConfig,
    client: CaptchaClient,
    on_log: Callable[[str], None] | None = None,
    stage: str = "after",
) -> str:
    """对自有/授权站点尝试自动识别并填入验证码；成功返回说明，失败返回空串。"""
    modes = site.selectors.get("captcha_mode") or []
    mode = str(modes[0] if modes else "text").strip().lower() or "text"
    image_selectors = site.selectors.get("captcha_image") or []
    if not client.ready or not image_selectors or mode not in ("text", "slide", "path", "voice"):
        return ""
    # domcontentloaded 后验证码图片可能尚未渲染出尺寸，短暂等待其可见
    for _ in range(5):
        if _find_visible(_contexts(page), image_selectors) is not None:
            break
        page.wait_for_timeout(200)
    if _find_visible(_contexts(page), image_selectors) is None:
        return ""

    def report(message: str) -> None:
        if on_log:
            on_log(message)

    attempts = client.config.max_attempts
    last_error = ""
    for attempt in range(1, attempts + 1):
        try:
            if attempt > 1:
                _click_first(page, site.selectors.get("captcha_refresh", []))
                page.wait_for_timeout(600)
            if mode == "text":
                image = _collect_image(page, image_selectors)
                answer = client.recognize_text(image)
                if not answer:
                    raise CaptchaError("识别结果为空")
                _fill_text_answer(page, site, answer)
                detail = f"识别结果 {answer}"
            elif mode == "slide":
                background = _collect_image(page, image_selectors)
                piece = b""
                if site.selectors.get("captcha_piece"):
                    piece = _collect_image(page, site.selectors["captcha_piece"])
                result = client.recognize_slide(background, piece or None)
                delta_x = float(result.get("delta_x") or 0)
                if not delta_x:
                    raise CaptchaError("未返回滑块偏移量")
                # 接口返回的偏移基于图片原始像素，页面上可能被缩放，需要换算为 CSS 像素
                bg_element = _find_visible(_contexts(page), image_selectors)
                bg_box = bg_element.bounding_box() if bg_element is not None else None
                api_width = float(result.get("width") or 0)
                if bg_box and api_width:
                    delta_x *= bg_box["width"] / api_width
                _drag_slide(page, site, delta_x)
                detail = f"滑块偏移 {delta_x:.0f}px"
            elif mode == "path":
                image = _collect_image(page, image_selectors)
                result = client.recognize_path(image)
                points = result.get("points") or []
                _draw_path(page, site, points, int(result.get("width") or 0), int(result.get("height") or 0))
                detail = f"轨迹点 {len(points)} 个"
            else:
                raise CaptchaError("语音验证码需配置 audio 采集，当前未启用")

            if stage == "before":
                report(f"验证码已通过本地识别 API 自动填入（{mode}，第 {attempt} 次，{detail}）")
                return detail
            page.wait_for_timeout(1200)
            if not _captcha_present(page, site):
                report(f"验证码已通过本地识别 API 自动处理（{mode}，第 {attempt} 次，{detail}）")
                return detail
            last_error = "提交后验证码仍存在"
        except CaptchaError as error:
            last_error = str(error)
        except Exception as error:
            last_error = str(error)
        report(f"验证码自动识别第 {attempt}/{attempts} 次未通过：{last_error}")
        time.sleep(0.4)
    return ""


def captcha_status(client: CaptchaClient | None = None) -> dict[str, Any]:
    current = client or CaptchaClient()
    info = current.health()
    info["endpoint"] = current.config.endpoint
    info["tunnel_target"] = (
        f"{current.config.ssh_host}:{current.config.ssh_remote_port}"
        if current.config.use_tunnel else ""
    )
    return info
