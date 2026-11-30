"""Render an SVG from stdin to PNG on stdout with a headless Chromium browser.

A single headless Chromium process is shared across renderer subprocesses. Each
render borrows a tab from a pool, so multiple SVGs render in parallel while the
browser and its tabs are reused. CDP screenshots match the archived repository.

Usage: python mcp_image_svg.py MAX_DIMENSION TARGET_DIMENSION MAX_PIXELS CPU_SECONDS [DPI] [CROP_BOX_JSON] [EMOJI_FONT_PATH] [BROWSER_PATH]
Exit status 3 means Chromium or the CDP client dependency is unavailable.
"""

import base64
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import warnings
from io import BytesIO
from pathlib import Path

from PIL import Image

CAIRO_MISSING = 3
EMBEDDED_FORMATS = ("PNG", "JPEG", "GIF", "WEBP", "BMP")
MEMORY_LIMIT = 1_500_000_000
MAX_FONT_BYTES = 30_000_000
EMOJI_PATTERN = re.compile(r"[\U0001F300-\U0001FAFF]")
SYMBOL_PATTERN = re.compile(r"[\u0391-\u03C9\u2206\u220F\u2211]")
BROWSER_CANDIDATES = {
    "win32": [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        "msedge",
        "chrome",
        "chromium",
    ],
    "darwin": [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "google-chrome",
        "microsoft-edge",
        "chromium",
    ],
    "linux": [
        "google-chrome",
        "microsoft-edge",
        "chromium",
        "chromium-browser",
        "/usr/bin/google-chrome",
        "/usr/bin/microsoft-edge",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ],
}


class RenderError(Exception):
    """A reason the SVG cannot be rendered, reported as-is."""


def _wait_for_json(url: str, timeout_seconds: float = 10):
    """Poll a local Chromium debugging endpoint until it returns JSON."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                if response.status == 200:
                    return json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError):
            pass
        time.sleep(0.1)
    raise RenderError(f"timed out waiting for the Chromium endpoint: {url}")


class CDPClient:
    """A small synchronous Chrome DevTools Protocol WebSocket client."""

    def __init__(self, websocket_url: str):
        from websocket import create_connection

        self.websocket = create_connection(websocket_url, timeout=5)
        self.next_id = 1
        self.events = []

    def send(self, method: str, params: dict | None = None, timeout_seconds: float = 15) -> dict:
        from websocket import WebSocketTimeoutException

        message_id = self.next_id
        self.next_id += 1
        self.websocket.send(json.dumps({"id": message_id, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout_seconds
        self.websocket.settimeout(0.5)
        while time.monotonic() < deadline:
            try:
                message = json.loads(self.websocket.recv())
            except WebSocketTimeoutException:
                continue
            if "id" not in message:
                self.events.append(message)
                continue
            if message["id"] != message_id:
                continue
            if "error" in message:
                raise RenderError(message["error"].get("message", "CDP request failed"))
            return message.get("result", {})
        raise RenderError(f"timed out waiting for CDP method {method}")

    def wait_for_event(self, method: str, timeout_seconds: float = 15):
        from websocket import WebSocketTimeoutException

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            for index, event in enumerate(self.events):
                if event.get("method") == method:
                    return self.events.pop(index).get("params", {})
            self.websocket.settimeout(0.2)
            try:
                message = json.loads(self.websocket.recv())
                if "id" not in message:
                    self.events.append(message)
            except WebSocketTimeoutException:
                pass
        raise RenderError(f"timed out waiting for CDP event {method}")

    def close(self) -> None:
        try:
            self.websocket.close()
        except Exception:
            pass


def find_browser(browser_path: str | None = None) -> str:
    """Resolve a Chromium executable from an explicit path, environment, or standard locations."""
    candidates = [browser_path, os.environ.get("MCP_IMAGE_BROWSER_PATH"), os.environ.get("CHROME_PATH")]
    candidates.extend(BROWSER_CANDIDATES.get(sys.platform, BROWSER_CANDIDATES["linux"]))
    for candidate in candidates:
        if not candidate:
            continue
        expanded = os.path.expanduser(candidate.strip().strip('"'))
        if os.path.isabs(expanded) or os.sep in expanded or (os.altsep and os.altsep in expanded):
            if os.path.isfile(expanded):
                return expanded
        else:
            resolved = shutil.which(expanded)
            if resolved:
                return resolved
    raise RenderError(
        "no Chromium browser was found; install Edge, Chrome, or Chromium, or set MCP_IMAGE_BROWSER_PATH to its executable"
    )


def browser_command(browser_path: str, port: int, profile_directory: str) -> list[str]:
    """Build a headless Chromium command equivalent to the archived renderer."""
    disabled_features = ["Translate"]
    if sys.platform == "win32":
        # Edge 157 默认启用 RendererAppContainer，把 renderer 放进 LowBox token 的 AppContainer 沙箱档。在非交互登录会话（如 OpenSSH/计划任务的网络登录，Session 0）中，Edge 会卡在该档 renderer 的启动准备阶段：既不调用 CreateProcess 也不报任何错误，导致第一个需要 renderer 的 CDP 调用（Page.enable）无限挂起直至超时，而 gpu/utility 等其他子进程均正常启动。禁用后 renderer 回退到经典的 restricted-token+lockdown 沙箱（Chromium 上游默认档），沙箱仍然开启，仅取消 AppContainer 这一档。Chrome/Chromium 会静默忽略未知 feature 名，因此对其他浏览器无副作用。
        disabled_features.append("RendererAppContainer")
    command = [
        browser_path,
        "--headless",
        "--window-position=-32000,-32000",
        "--hide-scrollbars",
        "--force-device-scale-factor=1",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-default-apps",
        "--disable-extensions",
        f"--disable-features={','.join(disabled_features)}",
        "--disable-sync",
        "--metrics-recording-only",
        "--mute-audio",
        "--no-default-browser-check",
        "--no-first-run",
        "--remote-allow-origins=*",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_directory}",
        "about:blank",
    ]
    if sys.platform == "win32":
        command.insert(1, "--disable-gpu")
    return command


def browser_popen_options() -> dict:
    """Keep browser output out of the MCP stdio channel and hide its console on Windows."""
    options = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if sys.platform == "win32":
        startup_info = subprocess.STARTUPINFO()
        startup_info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        options["startupinfo"] = startup_info
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
    return options


def _registry_paths() -> tuple[str, str]:
    """Return the shared browser registry and lock paths in the system temp directory."""
    directory = os.path.join(tempfile.gettempdir(), "mcp-image-chromium")
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, "registry.json"), os.path.join(directory, "registry.lock")


class _RegistryLock:
    """A short-lived cross-process lock protecting registry reads/writes and tab allocation."""

    def __enter__(self):
        _, lock_path = _registry_paths()
        self._file = open(lock_path, "a+b")
        self._file.seek(0, os.SEEK_END)
        if self._file.tell() == 0:
            self._file.write(b"0")
            self._file.flush()
        self._file.seek(0)
        deadline = time.monotonic() + 30
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise RenderError("timed out waiting for the shared Chromium tab pool lock")
                time.sleep(0.1)
        return self

    def __exit__(self, *_):
        try:
            self._file.seek(0)
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        self._file.close()


def _read_registry() -> dict:
    path, _ = _registry_paths()
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def _write_registry(registry: dict) -> None:
    path, _ = _registry_paths()
    temporary = path + f".tmp{os.getpid()}"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(registry, handle)
    os.replace(temporary, path)


def _endpoint_alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1) as response:
            return response.status == 200
    except Exception:
        return False


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _shutdown_browser(port: int, 进程号: int = 0) -> None:
    """关闭过期的共享浏览器；CDP 关闭无效时强制结束进程树，避免它继续占用配置目录。"""
    browser = None
    try:
        version = _wait_for_json(f"http://127.0.0.1:{port}/json/version", 2)
        browser_url = version.get("webSocketDebuggerUrl", "")
        if browser_url:
            browser = CDPClient(browser_url)
            if 进程号 <= 0:
                try:
                    process_info = browser.send("SystemInfo.getProcessInfo", timeout_seconds=2)
                    进程号 = next((int(item["id"]) for item in process_info.get("processInfo", []) if item.get("type") == "browser"), 0)
                except Exception:
                    pass
            try:
                browser.send("Browser.close", timeout_seconds=2)
            except Exception:
                pass
    except Exception:
        pass
    finally:
        if browser is not None:
            browser.close()
    if 进程号 <= 0:
        return
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        if not _pid_alive(进程号):
            return
        time.sleep(0.1)
    # 即使 CDP 已提前断开，只要登记的浏览器进程仍存活，就必须继续强制清理；否则新实例可能被旧实例接管。
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(进程号), "/T", "/F"], capture_output=True, timeout=5, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            import signal
            os.kill(进程号, signal.SIGTERM)
    except Exception:
        pass


def _浏览器页面健康(port: int) -> bool:
    """通过新建临时页面并执行 CDP 判断浏览器是否真正可用，而不只检查 HTTP 调试端点。"""
    if not _endpoint_alive(port):
        return False
    browser = None
    page = None
    target_id = ""
    try:
        version = _wait_for_json(f"http://127.0.0.1:{port}/json/version", 2)
        browser_url = version.get("webSocketDebuggerUrl", "")
        if not browser_url:
            return False
        browser = CDPClient(browser_url)
        target_id = browser.send("Target.createTarget", {"url": "about:blank"}, timeout_seconds=2)["targetId"]
        page_url = ""
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not page_url:
            targets = _wait_for_json(f"http://127.0.0.1:{port}/json/list", 1)
            target = next((item for item in targets if item.get("id") == target_id), None)
            page_url = target.get("webSocketDebuggerUrl", "") if target else ""
            if not page_url:
                time.sleep(0.1)
        if not page_url:
            return False
        page = CDPClient(page_url)
        page.send("Page.enable", timeout_seconds=2)
        result = page.send("Runtime.evaluate", {"expression": "1", "returnByValue": True}, timeout_seconds=2)
        return result.get("result", {}).get("value") == 1
    except Exception:
        return False
    finally:
        if page is not None:
            page.close()
        if browser is not None:
            if target_id:
                try:
                    browser.send("Target.closeTarget", {"targetId": target_id}, timeout_seconds=1)
                except Exception:
                    pass
            browser.close()


def _command_signature(executable: str) -> str:
    """浏览器启动命令及可执行文件版本的稳定指纹（与临时端口无关）。

    启动参数变化或浏览器升级后，旧实例不应继续复用；文件时间和大小也纳入签名，避免长期存活的旧版本进程拖住渲染。
    """
    import hashlib

    sample = browser_command(executable, 0, "")
    argv = [token for token in sample if not token.startswith("--remote-debugging-port=")]
    文件状态 = os.stat(executable)
    签名材料 = "\x00".join(argv) + f"\x00{文件状态.st_mtime_ns}\x00{文件状态.st_size}"
    return hashlib.sha256(签名材料.encode("utf-8")).hexdigest()[:16]


def _scan_live_debug_ports() -> list[int]:
    """Enumerate debug ports of leftover shared browser instances on this machine.

    Edge's single-instance model can hand a fresh launch off to an existing process, so the freshly chosen port never listens. When that happens the original instances are still alive and reusable.
    """
    ports: set[int] = set()
    try:
        if sys.platform == "win32":
            command = (
                "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' OR Name='chrome.exe' OR Name='chromium.exe'\" "
                "| Select-Object CommandLine | ConvertTo-Json -Depth 2"
            )
            out = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command", command],
                text=True,
                timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        else:
            out = subprocess.check_output(["ps", "-eo", "args"], text=True, timeout=10)
        for match in re.finditer(r"remote-debugging-port=(\d+)", out):
            ports.add(int(match.group(1)))
    except Exception:
        return []
    live = [port for port in sorted(ports) if _endpoint_alive(port)]
    return live


def ensure_shared_browser(browser_path: str | None) -> int:
    """Return the debug port of a shared headless Chromium, starting it once if needed."""
    executable = find_browser(browser_path)
    profile_directory, _ = _registry_paths()
    profile_directory = os.path.join(os.path.dirname(profile_directory), "profile")
    signature = _command_signature(executable)
    with _RegistryLock():
        registry = _read_registry()
        port = int(registry.get("port", 0) or 0)
        if port and registry.get("signature") == signature and _浏览器页面健康(port):
            return port
        # 即使调试端点仍能响应，页面失效或浏览器版本变化也必须自动重建，不能复用旧标签页。
        if port:
            _shutdown_browser(port, int(registry.get("browser_pid", 0) or 0))
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        os.makedirs(profile_directory, exist_ok=True)
        进程 = subprocess.Popen(browser_command(executable, port, profile_directory), **browser_popen_options())
        try:
            _wait_for_json(f"http://127.0.0.1:{port}/json/version", 20)
            if not _浏览器页面健康(port):
                raise RenderError("the shared Chromium browser did not create a usable page")
        except RenderError:
            # Edge 的单实例机制可能把新启动转交给既有进程；只收养通过相同页面健康检查的实例，避免再次落入失效池。
            for candidate in _scan_live_debug_ports():
                if candidate != port and _浏览器页面健康(candidate):
                    registry = {"port": candidate, "signature": signature, "browser_pid": 0, "tabs": {}}
                    _write_registry(registry)
                    return candidate
            raise
        registry = {"port": port, "signature": signature, "browser_pid": 进程.pid, "tabs": {}}
        _write_registry(registry)
        return port


def acquire_tab(port: int) -> tuple[str, str]:
    """Borrow a free tab from the shared pool, or create one; each render owns its tab in parallel."""
    version = _wait_for_json(f"http://127.0.0.1:{port}/json/version", 10)
    browser_websocket = version.get("webSocketDebuggerUrl", "")
    if not browser_websocket:
        raise RenderError("Chromium did not expose a browser WebSocket URL")
    with _RegistryLock():
        registry = _read_registry()
        tabs = registry.setdefault("tabs", {})
        for tab_id, info in list(tabs.items()):
            if info.get("busy") and not _pid_alive(int(info.get("pid", 0))):
                tabs.pop(tab_id, None)
        chosen = next((tab_id for tab_id, info in tabs.items() if not info.get("busy")), None)
        if chosen is None:
            browser = CDPClient(browser_websocket)
            try:
                chosen = browser.send("Target.createTarget", {"url": "about:blank"})["targetId"]
            finally:
                browser.close()
        tabs[chosen] = {"busy": True, "pid": os.getpid()}
        _write_registry(registry)

    page_target = None
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and page_target is None:
        targets = _wait_for_json(f"http://127.0.0.1:{port}/json/list", 2)
        page_target = next((t for t in targets if t.get("id") == chosen and t.get("webSocketDebuggerUrl")), None)
        if page_target is None:
            time.sleep(0.1)
    if page_target is None:
        raise RenderError("could not find the allocated Chromium tab")
    return chosen, page_target["webSocketDebuggerUrl"]


def release_tab(tab_id: str) -> None:
    """Return a borrowed tab to the pool without closing it, so later renders reuse it."""
    with _RegistryLock():
        registry = _read_registry()
        tabs = registry.setdefault("tabs", {})
        if tab_id in tabs:
            tabs[tab_id]["busy"] = False
            tabs[tab_id]["pid"] = 0
        _write_registry(registry)


def render_with_cdp(port: int, width: int, height: int, data: bytes, timeout_seconds: float) -> bytes:
    """Render into a pooled tab and capture it with Page.captureScreenshot; the tab stays open for reuse.

    Content is injected with Page.setDocumentContent rather than navigating to a data: URL.
    Chromium aborts navigation to very large data: URLs (net::ERR_ABORTED), which silently leaves a reused tab showing the previous render's document; setDocumentContent has no such size limit and always replaces the current DOM.
    """
    import uuid

    # Tag the document with a unique render id so the readiness poll can confirm it is reading the
    # freshly injected document, never a stale one left in a pooled tab.
    render_id = uuid.uuid4().hex
    shell = (
        '<!DOCTYPE html><html data-render-id="' + render_id + '"><head><meta charset="utf-8"></head>'
        '<body style="margin:0;background:transparent">'
    ).encode("utf-8") + data + b"</body></html>"
    target_id, websocket_url = acquire_tab(port)
    client = CDPClient(websocket_url)
    try:
        client.send("Page.enable")
        client.send("Runtime.enable")
        client.send("Emulation.setDefaultBackgroundColorOverride", {"color": {"r": 0, "g": 0, "b": 0, "a": 0}})
        frame_id = client.send("Page.getFrameTree", timeout_seconds=timeout_seconds)["frameTree"]["frame"]["id"]
        client.send(
            "Page.setDocumentContent",
            {"frameId": frame_id, "html": shell.decode("utf-8")},
            timeout_seconds,
        )
        # setDocumentContent replaces the DOM synchronously, but layout and SVG resources may still be settling. Poll until the injected document (matching render id) is complete with an SVG root.
        deadline = time.monotonic() + timeout_seconds
        poll_expression = (
            "document.documentElement.getAttribute('data-render-id') === '" + render_id + "'"
            " && document.readyState === 'complete' && !!document.querySelector('svg')"
        )
        while True:
            try:
                state = client.send(
                    "Runtime.evaluate",
                    {"expression": poll_expression, "returnByValue": True},
                    min(10, max(1, deadline - time.monotonic())),
                )
                ready = bool(state.get("result", {}).get("value"))
            except RenderError:
                # The execution context may briefly be unavailable while the document is replaced.
                ready = False
            if ready:
                break
            if time.monotonic() >= deadline:
                raise RenderError("timed out waiting for the SVG document to finish loading")
            time.sleep(0.2)
        client.send("Emulation.setDeviceMetricsOverride", {
            "width": width,
            "height": height,
            "deviceScaleFactor": 1,
            "mobile": False,
            "scale": 1,
        })
        client.send("Runtime.evaluate", {
            "expression": (
                "(() => {"
                "const svg = document.querySelector('svg');"
                "if (!svg) { throw new Error('No SVG root element exists in the rendering document'); }"
                "document.documentElement.style.margin = '0';"
                "document.documentElement.style.background = 'transparent';"
                "document.body.style.margin = '0';"
                "document.body.style.background = 'transparent';"
                "svg.style.display = 'block';"
                f"svg.style.width = '{width}px';"
                f"svg.style.height = '{height}px';"
                "svg.style.overflow = 'visible';"
                "})()"
            ),
            "returnByValue": True,
        })
        screenshot = client.send("Page.captureScreenshot", {
            "format": "png",
            "fromSurface": True,
            "captureBeyondViewport": True,
            "clip": {"x": 0, "y": 0, "width": width, "height": height, "scale": 1},
        }, timeout_seconds)
        return base64.b64decode(screenshot["data"])
    finally:
        client.close()
        # Keep the tab open and return it to the pool so later renders reuse it.
        try:
            release_tab(target_id)
        except Exception:
            pass


def _normalize_crop_box(crop_box: list[int] | None, image_width: int, image_height: int) -> tuple[int, int, int, int] | None:
    """Validate a crop box in [x, y, width, height] form and clamp it to the rendered image bounds."""
    if crop_box is None:
        return None
    if len(crop_box) != 4:
        raise RenderError(f"crop_box must contain four integers [x, y, width, height], got {crop_box}")
    try:
        x, y, width, height = (int(value) for value in crop_box)
    except (TypeError, ValueError) as error:
        raise RenderError(f"crop_box must contain four integers, got {crop_box}") from error
    if width <= 0 or height <= 0:
        raise RenderError("crop_box width and height must be positive")
    if x >= image_width or y >= image_height:
        raise RenderError(f"crop_box origin ({x}, {y}) is outside the {image_width}x{image_height} SVG rendering")
    x, y = max(0, x), max(0, y)
    return x, y, min(width, image_width - x), min(height, image_height - y)


def _format_number(value: float) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".") or "0"


def _replace_root_attribute(tag: str, name: str, value: str) -> str:
    pattern = rf'(\s{name}\s*=\s*)(["\'])[^"\']*\2'
    if re.search(pattern, tag):
        return re.sub(pattern, lambda match: match.group(1) + match.group(2) + value + match.group(2), tag, count=1)
    return tag[:-1] + f' {name}="{value}">'


def _rewrite_svg_crop(data: bytes, crop_box: tuple[int, int, int, int], full_width: int, full_height: int) -> bytes | None:
    """Rewrite the root viewBox and dimensions so only the requested vector region is rendered."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    root_match = re.search(r"<(?:[\w.-]+:)?svg\b[^>]*>", text)
    if not root_match:
        return None
    root_tag = root_match.group(0)
    viewbox_match = re.search(
        r"""viewBox\s*=\s*["']\s*([-\d.eE+]+)[\s,]+([-\d.eE+]+)[\s,]+([-\d.eE+]+)[\s,]+([-\d.eE+]+)""",
        root_tag,
        re.IGNORECASE,
    )
    if not viewbox_match:
        return None
    try:
        view_x, view_y, view_width, view_height = (float(value) for value in viewbox_match.groups())
    except ValueError:
        return None
    if view_width <= 0 or view_height <= 0:
        return None
    x, y, width, height = crop_box
    scale_x, scale_y = view_width / full_width, view_height / full_height
    new_viewbox = " ".join(
        _format_number(value)
        for value in (view_x + x * scale_x, view_y + y * scale_y, width * scale_x, height * scale_y)
    )
    new_tag = _replace_root_attribute(root_tag, "viewBox", new_viewbox)
    new_tag = _replace_root_attribute(new_tag, "width", str(width))
    new_tag = _replace_root_attribute(new_tag, "height", str(height))
    return (text[:root_match.start()] + new_tag + text[root_match.end():]).encode("utf-8")


def _inject_svg_fonts(data: bytes, emoji_font_path: str | None) -> bytes:
    """Inject emoji and symbol fonts without permitting external SVG resources."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    if not EMOJI_PATTERN.search(text) and not SYMBOL_PATTERN.search(text):
        return data

    font_declaration = ""
    emoji_fonts = "'Segoe UI Emoji', 'Apple Color Emoji', 'Noto Color Emoji'"
    if emoji_font_path:
        font_file = Path(emoji_font_path)
        try:
            font_data = font_file.read_bytes()
        except OSError as error:
            raise RenderError(f"could not read the emoji font: {error}") from error
        if len(font_data) > MAX_FONT_BYTES:
            raise RenderError(f"emoji font exceeds the {MAX_FONT_BYTES / 1_000_000:g} MB limit")
        font_type = {".otf": "font/otf", ".woff": "font/woff", ".woff2": "font/woff2"}.get(font_file.suffix.lower(), "font/ttf")
        font_url = f"data:{font_type};base64,{base64.b64encode(font_data).decode('ascii')}"
        font_declaration = f"<style type=\"text/css\">@font-face{{font-family:'MCP Emoji';src:url('{font_url}');}}</style>"
        emoji_fonts = "'MCP Emoji', " + emoji_fonts

    def rewrite_text_node(match: re.Match[str]) -> str:
        attributes, content = match.group(1), match.group(2)
        has_emoji = bool(EMOJI_PATTERN.search(content))
        if not has_emoji and not SYMBOL_PATTERN.search(content):
            return match.group(0)
        preferred_fonts = emoji_fonts if has_emoji else "'Segoe UI Symbol', 'Cambria Math', 'Arial Unicode MS'"
        new_attributes = re.sub(
            r"font-family\s*=\s*([\"'])(.*?)\1",
            lambda font: f"font-family={font.group(1)}{preferred_fonts}, {font.group(2)}{font.group(1)}",
            attributes,
            count=1,
        )
        new_attributes = re.sub(
            r"font-family\s*:\s*([^;\"'<>}]+)",
            lambda font: f"font-family: {preferred_fonts}, {font.group(1)}",
            new_attributes,
            count=1,
        )
        if new_attributes == attributes:
            new_attributes = f'{attributes} font-family="{preferred_fonts}"'
        return f"<text{new_attributes}>{content}</text>"

    text = re.sub(r"<text([^>]*)>(.*?)</text>", rewrite_text_node, text, flags=re.DOTALL)
    if font_declaration:
        root_match = re.search(r"<(?:[\w.-]+:)?svg\b[^>]*>", text)
        if root_match:
            text = text[:root_match.end()] + font_declaration + text[root_match.end():]
    return text.encode("utf-8")


def _root_uses_pixel_size(data: bytes) -> bool:
    root_match = re.search(rb"<(?:[\w.-]+:)?svg\b[^>]*>", data, re.IGNORECASE)
    if not root_match:
        return False
    root_tag = root_match.group(0)
    for attribute in (b"width", b"height"):
        match = re.search(rb"\s" + attribute + rb"\s*=\s*([\"'])(.*?)\1", root_tag, re.IGNORECASE)
        if not match or not re.fullmatch(rb"\s*[-+\d.]+(?:px)?\s*", match.group(2), re.IGNORECASE):
            return False
    return True


def _parse_svg_length(value: str | None, dpi: float) -> float | None:
    """Convert an SVG width or height with physical units to CSS pixels."""
    if not value:
        return None
    match = re.fullmatch(r"\s*([-+\d.]+)\s*([a-z%]*)\s*", value)
    if not match:
        return None
    number, unit = float(match.group(1)), match.group(2).lower() or "px"
    factors = {"px": 1, "in": dpi, "cm": dpi / 2.54, "mm": dpi / 25.4, "pt": dpi / 72, "pc": dpi / 6}
    return number * factors[unit] if unit in factors else None


def _svg_dimensions(data: bytes, dpi: float) -> tuple[float, float]:
    """Read declared SVG dimensions without executing scripts or fetching resources."""
    from defusedxml import ElementTree

    root = ElementTree.fromstring(data)
    width = _parse_svg_length(root.attrib.get("width"), dpi)
    height = _parse_svg_length(root.attrib.get("height"), dpi)
    if width is not None and height is not None:
        return width, height
    viewbox = root.attrib.get("viewBox")
    if viewbox:
        parts = re.split(r"[\s,]+", viewbox.strip())
        if len(parts) == 4:
            return float(parts[2]) * dpi / 96, float(parts[3]) * dpi / 96
    raise RenderError("SVG has no usable width, height, or viewBox")


def _validate_embedded_images(data: bytes, max_pixels: int) -> None:
    """Reject embedded raster bombs before Chromium decodes them."""
    import html

    for match in re.finditer(
        rb"data:(image/(?:png|jpeg|gif|webp|bmp));base64,((?:[A-Za-z0-9+/=\s]|&#(?:x[0-9A-Fa-f]+|\d+);|&[A-Za-z]+;)+)",
        data,
        re.IGNORECASE,
    ):
        # Exporters such as MATLAB interleave XML character entities (e.g. &#10;) inside base64 data.
        try:
            content = base64.b64decode(html.unescape(match.group(2).decode("ascii")))
            with Image.open(BytesIO(content), formats=EMBEDDED_FORMATS):
                pass
        except Image.DecompressionBombError:
            raise RenderError(f"an embedded image is over {max_pixels / 1_000_000:g} megapixels") from None
        except Exception:
            raise RenderError("embedded images must be valid PNG, JPEG, GIF, WebP, or BMP data") from None
    if re.search(rb"(?:href|src)\s*=\s*[\"']\s*(?:https?:|file:)", data, re.IGNORECASE):
        raise RenderError("external image URLs and file paths are not allowed in SVGs")


def render(
    data: bytes,
    max_dimension: int,
    target: int,
    max_pixels: int,
    dpi: int | None = None,
    crop_box: list[int] | None = None,
    emoji_font_path: str | None = None,
    browser_path: str | None = None,
    timeout_seconds: float = 10,
) -> bytes:
    """Render the document through headless Chromium and return a PNG screenshot."""
    data = _inject_svg_fonts(data, emoji_font_path)
    _validate_embedded_images(data, max_pixels)
    width, height = _svg_dimensions(data, 96 if dpi is None else max(50, min(dpi, 1200)))
    if width <= 0 or height <= 0:
        raise RenderError("SVG has no width or height")
    if width * height > max_pixels:
        raise RenderError(f"SVG declares {width:.0f}x{height:.0f}px; at most {max_pixels / 1_000_000:g} megapixels are supported")

    longest = max(width, height)
    if dpi is None:
        scale = min(max(longest, target), max_dimension) / longest
    else:
        # Honor DPI for physical SVG units while preserving the pixel semantics of explicitly pixel-sized documents.
        requested_scale = 1.0 if _root_uses_pixel_size(data) else max(50, min(dpi, 1200)) / 96.0
        scale = min(requested_scale, max_dimension / longest)
    full_width, full_height = max(1, round(width * scale)), max(1, round(height * scale))
    normalized_crop = _normalize_crop_box(crop_box, full_width, full_height)
    if normalized_crop:
        rewritten_data = _rewrite_svg_crop(data, normalized_crop, full_width, full_height)
        if rewritten_data is not None:
            data = rewritten_data
            _, _, full_width, full_height = normalized_crop
            normalized_crop = None

    port = ensure_shared_browser(browser_path)
    png = render_with_cdp(port, full_width, full_height, data, timeout_seconds)

    if normalized_crop:
        x, y, crop_width, crop_height = normalized_crop
        with Image.open(BytesIO(png)) as image:
            cropped = image.crop((x, y, x + crop_width, y + crop_height))
            output = BytesIO()
            cropped.save(output, "PNG")
            return output.getvalue()
    return png


def limit_resources(cpu_seconds: int) -> None:
    """Cap memory and CPU time in the kernel, so the renderer stays bounded even if the server dies.

    Only POSIX has these limits, and macOS does not enforce the memory one.
    """
    try:
        import resource
    except ImportError:
        return
    for which, soft, hard in (
        (resource.RLIMIT_AS, MEMORY_LIMIT, MEMORY_LIMIT),
        (resource.RLIMIT_CPU, cpu_seconds, cpu_seconds + 1),
    ):
        try:
            resource.setrlimit(which, (soft, hard))
        except (ValueError, OSError):
            pass


def main() -> None:
    max_dimension, target, max_pixels, cpu_seconds = (int(arg) for arg in sys.argv[1:5])
    dpi = int(sys.argv[5]) if len(sys.argv) > 5 and sys.argv[5] else None
    crop_box = json.loads(sys.argv[6]) if len(sys.argv) > 6 and sys.argv[6] else None
    emoji_font_path = sys.argv[7] if len(sys.argv) > 7 and sys.argv[7] else None
    browser_path = sys.argv[8] if len(sys.argv) > 8 and sys.argv[8] else None
    limit_resources(cpu_seconds)
    Image.MAX_IMAGE_PIXELS = max_pixels // 2
    warnings.filterwarnings("ignore", category=Image.DecompressionBombWarning)
    try:
        png = render(sys.stdin.buffer.read(), max_dimension, target, max_pixels, dpi, crop_box, emoji_font_path, browser_path, max(2, cpu_seconds - 5))
    except RenderError as e:
        sys.exit(str(e))
    except MemoryError:
        sys.exit(f"SVG needs more than {MEMORY_LIMIT / 1e9:g} GB of memory to render")
    except Exception as e:
        sys.exit(f"{type(e).__name__}: {e}")
    sys.stdout.buffer.write(png)


if __name__ == "__main__":
    main()
