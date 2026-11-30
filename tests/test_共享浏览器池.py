from types import SimpleNamespace

import mcp_image_svg as svg


def 准备注册表(tmp_path, monkeypatch, 内容=None):
    注册表路径 = tmp_path / "registry.json"
    锁路径 = tmp_path / "registry.lock"
    monkeypatch.setattr(svg, "_registry_paths", lambda: (str(注册表路径), str(锁路径)))
    monkeypatch.setattr(svg, "find_browser", lambda _: "fake-browser.exe")
    monkeypatch.setattr(svg, "_command_signature", lambda _: "测试签名")
    if 内容 is not None:
        svg._write_registry(内容)
    return 注册表路径


def test_健康实例直接复用(tmp_path, monkeypatch):
    原注册表 = {"port": 57932, "signature": "测试签名", "browser_pid": 1234, "tabs": {"旧标签": {"busy": False, "pid": 0}}}
    准备注册表(tmp_path, monkeypatch, 原注册表)
    monkeypatch.setattr(svg, "_浏览器页面健康", lambda port: True)

    def 不应启动(*args, **kwargs):
        raise AssertionError("健康实例不应重新启动")

    monkeypatch.setattr(svg.subprocess, "Popen", 不应启动)
    assert svg.ensure_shared_browser(None) == 57932
    assert svg._read_registry()["tabs"] == 原注册表["tabs"]


def test_页面失效时自动关闭并重建(tmp_path, monkeypatch):
    准备注册表(tmp_path, monkeypatch, {"port": 57932, "signature": "测试签名", "browser_pid": 1234, "tabs": {"失效标签": {"busy": True, "pid": 999}}})
    新端口 = []
    关闭调用 = []
    健康调用 = []

    def 假健康检查(port):
        健康调用.append(port)
        return port != 57932

    def 假启动(command, **kwargs):
        port = int(next(item.split("=", 1)[1] for item in command if item.startswith("--remote-debugging-port=")))
        新端口.append(port)
        return SimpleNamespace(pid=4567)

    monkeypatch.setattr(svg, "_浏览器页面健康", 假健康检查)
    monkeypatch.setattr(svg, "_shutdown_browser", lambda port, pid=0: 关闭调用.append((port, pid)))
    monkeypatch.setattr(svg, "_wait_for_json", lambda *args, **kwargs: {})
    monkeypatch.setattr(svg.subprocess, "Popen", 假启动)

    assert svg.ensure_shared_browser(None) == 新端口[0]
    assert 关闭调用 == [(57932, 1234)]
    assert 健康调用 == [57932, 新端口[0]]
    assert svg._read_registry() == {"port": 新端口[0], "signature": "测试签名", "browser_pid": 4567, "tabs": {}}


def test_回退扫描跳过失效实例(tmp_path, monkeypatch):
    准备注册表(tmp_path, monkeypatch)
    monkeypatch.setattr(svg, "_wait_for_json", lambda *args, **kwargs: (_ for _ in ()).throw(svg.RenderError("新端口未监听")))
    monkeypatch.setattr(svg, "_scan_live_debug_ports", lambda: [57932, 57933])
    monkeypatch.setattr(svg, "_浏览器页面健康", lambda port: port == 57933)
    monkeypatch.setattr(svg.subprocess, "Popen", lambda *args, **kwargs: SimpleNamespace(pid=4567))

    assert svg.ensure_shared_browser(None) == 57933
    assert svg._read_registry() == {"port": 57933, "signature": "测试签名", "browser_pid": 0, "tabs": {}}


def test_页面健康检查识别CDP挂起(monkeypatch):
    调用 = []

    class 假浏览器:
        def send(self, method, params=None, timeout_seconds=15):
            调用.append(method)
            if method == "Target.createTarget":
                return {"targetId": "临时页面"}
            return {}

        def close(self):
            pass

    class 假页面:
        def send(self, method, params=None, timeout_seconds=15):
            raise svg.RenderError("页面无响应")

        def close(self):
            pass

    monkeypatch.setattr(svg, "_endpoint_alive", lambda port: True)
    monkeypatch.setattr(svg, "_wait_for_json", lambda url, timeout: {"webSocketDebuggerUrl": "ws://browser"} if url.endswith("/json/version") else [{"id": "临时页面", "webSocketDebuggerUrl": "ws://page"}])
    monkeypatch.setattr(svg, "CDPClient", lambda url: 假浏览器() if url == "ws://browser" else 假页面())

    assert not svg._浏览器页面健康(57932)
    assert "Target.closeTarget" in 调用


def test_浏览器文件更新会使签名变化(tmp_path):
    文件 = tmp_path / "fake-browser.exe"
    文件.write_bytes(b"browser")
    原签名 = svg._command_signature(str(文件))
    文件.write_bytes(b"new browser")
    assert svg._command_signature(str(文件)) != 原签名


def test_优雅关闭失败后强制结束进程树(monkeypatch):
    强制关闭 = []
    时间 = iter([0, 3])

    class 假浏览器:
        def send(self, method, params=None, timeout_seconds=15):
            if method == "Browser.close":
                return {}
            return {}

        def close(self):
            pass

    monkeypatch.setattr(svg, "_wait_for_json", lambda *args, **kwargs: {"webSocketDebuggerUrl": "ws://browser"})
    monkeypatch.setattr(svg, "CDPClient", lambda _: 假浏览器())
    monkeypatch.setattr(svg, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(svg.time, "monotonic", lambda: next(时间))
    monkeypatch.setattr(svg.time, "sleep", lambda _: None)
    monkeypatch.setattr(svg.subprocess, "run", lambda command, **kwargs: 强制关闭.append(command))

    svg._shutdown_browser(57932, 1234)
    assert 强制关闭 == [["taskkill", "/PID", "1234", "/T", "/F"]]
