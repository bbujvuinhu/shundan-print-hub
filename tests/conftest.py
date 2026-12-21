"""Isolate before importing the UI. No live printer, registry, listener or cloud."""
import os
from pathlib import Path
import socket
import sys
import tempfile

import pytest


def forbidden(*args, **kwargs):
    raise AssertionError("隔离测试禁止接收、部署或打印")


_ports = set()
_native_bind = socket.socket.bind
_native_connect = socket.socket.connect
_native = {}


def _local_only(event, port):
    return port in _ports or (event == "socket.bind" and port == 0)


def _start_sandbox():
    if sys.platform != "win32":
        raise pytest.UsageError("The native desktop application tests require Windows x64")
    folder = Path(tempfile.mkdtemp(prefix="shundan-offline-")).resolve()
    for name in ("TEMP", "TMP", "TMPDIR", "LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOME", "XDG_CACHE_HOME"):
        os.environ[name] = str(folder)
    tempfile.tempdir = str(folder)
    os.environ["QT_QPA_FONTDIR"] = str(Path(os.environ["SystemRoot"]) / "Fonts")
    os.environ.update(SHUNDAN_ISOLATED_SMOKE_TEST="1", JUHE_BASE_DIR=str(folder / "empty"),
                      QT_QPA_PLATFORM="offscreen", JUHE_MUTE_BEEP="1", CUDA_VISIBLE_DEVICES="-1",
                      OPENCV_OPENCL_RUNTIME="disabled", SHUNDAN_DISABLE_WINRT_OCR="1")
    (folder / "evidence").mkdir()
    (folder / "check").mkdir()
    os.environ.update(V08ROOT=str(folder), ARC_EVIDENCE=str(folder / "evidence"))
    os.environ.update(ARC_RUN="offline", ARC_TAG="public")
    from src import isolated_guard
    isolated_guard.enable(loopback_check=_local_only)
    from tests import samples0122  # materialize synthetic XPS only inside the sandbox
    from src import printer_manager as pm, runtime
    _native.update(reserve=runtime.reserve, start=pm.LocalTcpPrintReceiver.start, poll=pm.SpoolHarvester.poll_once)
    runtime.reserve = pm.LocalTcpPrintReceiver.start = forbidden
    pm._run_elevated_powershell = pm.SpoolHarvester.poll_once = forbidden
    for name in ("list_printers", "get_default_printer"):
        if hasattr(pm, name):
            setattr(pm, name, forbidden)


if not getattr(sys, "_shundan_guard", False):
    _start_sandbox()


@pytest.fixture(autouse=True)
def guard_business_endpoint():
    from src.isolated_guard import active
    assert active(), "隔离保护已丢失"


@pytest.fixture
def formal_session(monkeypatch):
    from src import runtime
    monkeypatch.setattr(runtime, "formal", lambda: True)


@pytest.fixture
def local_gateway(monkeypatch, guard_business_endpoint):
    """Only loopback, port 0 or a port just allocated inside this fixture."""
    from src import printer_manager as pm

    def bind(sock, address):
        if address[0] != "127.0.0.1" or address[1] not in _ports | {0}:
            raise PermissionError("只可绑定本测试获得的本机随机端口")
        _native_bind(sock, address)
        port = sock.getsockname()[1]
        assert port != 19000
        _ports.add(port)

    def connect(sock, address):
        if address[0] != "127.0.0.1" or address[1] not in _ports:
            raise PermissionError("禁止连接外部地址或现有端口")
        _native_connect(sock, address)

    def local_connection(address, timeout=None):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.settimeout(timeout)
            sock.connect(address)
            return sock
        except Exception:
            sock.close()
            raise

    monkeypatch.setattr(socket.socket, "bind", bind)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "create_connection", local_connection)
    monkeypatch.setattr(pm.LocalTcpPrintReceiver, "start", _native["start"])
    try:
        yield
    finally:
        _ports.clear()


@pytest.fixture
def synthetic_spool(monkeypatch):
    from src import printer_manager as pm
    monkeypatch.setattr(pm.SpoolHarvester, "poll_once", _native["poll"])


@pytest.fixture
def mock_reservation(monkeypatch):
    """Allow the ownership check with a mocked socket only."""
    from src import runtime
    from unittest.mock import Mock

    def reserve():
        assert isinstance(socket.socket, Mock)
        return _native["reserve"]()

    monkeypatch.setattr(runtime, "reserve", reserve)
