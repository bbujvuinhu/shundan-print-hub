"""隔离演练的第二道护栏。只在专用测试进程中安装，不供正式会话使用。"""
import os
from pathlib import Path
import socket
import sys


def _blocked(*args, **kwargs):
    raise PermissionError("隔离进程禁止访问网络、设备和系统配置")


def _audit(event, args):
    if event.startswith("winreg.") or event in {"socket.bind","socket.connect","socket.getaddrinfo",
                                                "socket.sendto","socket.gethostbyname","socket.gethostbyaddr"}:
        _blocked()
    if event=="ctypes.dlopen" and Path(str(args[0])).name.lower() in {
            "winspool", "winspool.drv", "xpsprint", "xpsprint.dll", "spoolss.dll"}:
        _blocked()


def enable(*, loopback_check=None):
    from contextlib import nullcontext
    if os.environ.get("SHUNDAN_ISOLATED_SMOKE_TEST")!="1" or "--formal-review" in sys.argv:
        raise PermissionError("缺少隔离环境")
    for name in ("TEMP","TMP","JUHE_BASE_DIR"):
        if not os.environ.get(name) or len(Path(os.environ[name]).resolve().drive) != 2:
            raise PermissionError("隔离区须使用本地目录")
    if active():
        return
    for name in ("DEEPSEEK_API_KEY","DASHSCOPE_API_KEY","JUHE_TCP_PORT"):
        os.environ.pop(name,None)
    os.environ["SHUNDAN_DISABLE_WINRT_OCR"]="1"
    import winreg
    registry={(winreg.HKEY_LOCAL_MACHINE,r"system\currentcontrolset\control\print\printers"):
              {"DefaultSpoolDirectory":(str(Path(os.environ["TMP"])/"fake-spool"),winreg.REG_SZ)}}

    def read(root,name,*args,**kwargs):
        key=(root,str(name).casefold())
        if key not in registry:
            raise FileNotFoundError(name)
        return nullcontext(registry[key])

    def query(key,name):
        if name not in key:
            raise FileNotFoundError(name)
        return key[name]

    winreg.OpenKey=winreg.OpenKeyEx=read
    winreg.QueryValueEx=query
    winreg.CreateKey=winreg.CreateKeyEx=winreg.SetValueEx=winreg.SetValue=_blocked
    winreg.DeleteKey=winreg.DeleteKeyEx=winreg.DeleteValue=_blocked
    socket.socket.bind=socket.socket.connect=socket.socket.connect_ex=_blocked
    socket.socket.sendto=socket.create_connection=socket.getaddrinfo=_blocked
    if loopback_check is None or getattr(sys, "frozen", False):
        sys.addaudithook(_audit)
    else:
        def test_audit(event, args):
            if event in {"socket.bind", "socket.connect"}:
                host, port = args[1][:2]
                if host == "127.0.0.1" and port != 19000 and loopback_check(event, port):
                    return
            _audit(event, args)
        sys.addaudithook(test_audit)
    sys._shundan_blocker=_blocked
    sys._shundan_guard=True


def active():
    block=getattr(sys,"_shundan_blocker",None)
    return bool(getattr(sys,"_shundan_guard",False)) and socket.socket.bind is block and socket.socket.connect is block
