"""项目入口与桌面快捷方式共用的只读看板启动器。"""

from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import os
from pathlib import Path
import subprocess
import sys
import time
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "storage/okx_demo_auto_20261212/orders.sqlite3"
DEFAULT_ENV = ROOT.parent / "okx_v3/.env.demo"
HOST = "127.0.0.1"


def profile_id(db, demo_env):
    paths = [os.path.normcase(str(path.resolve())) for path in (db, demo_env)]
    return sha256("\n".join(paths).encode()).hexdigest()


def ready(port, profile):
    connection = HTTPConnection(HOST, port, timeout=1)
    try:
        connection.request("GET", "/")
        response = connection.getresponse()
        if (
            response.status != 200
            or response.read(65536) != (ROOT / "dashboard/index.html").read_bytes()
        ):
            raise RuntimeError(f"看板端口 {port} 已被占用")
        active = response.getheader("X-Dashboard-Profile")
        if active is None and port == 8765:
            # 首版桌面服务固定使用原模拟账户和原账本。
            active = profile_id(DEFAULT_DB, DEFAULT_ENV)
        if active != profile:
            raise RuntimeError("当前看板使用其他模拟账户或账本")
        return True
    except (OSError, HTTPException):
        return False
    finally:
        connection.close()


def ensure_dashboard(db=DEFAULT_DB, demo_env=DEFAULT_ENV):
    profile = profile_id(db, demo_env)
    port = (
        8765
        if profile == profile_id(DEFAULT_DB, DEFAULT_ENV)
        else 10000 + int(profile[:6], 16) % 30000
    )
    url = f"http://{HOST}:{port}/"
    if ready(port, profile):
        return url

    python = ROOT / ".venv/Scripts/python.exe"
    command = [
        str(python) if python.is_file() else sys.executable,
        "-B",
        "-m",
        "dashboard.server",
        "--demo-env",
        str(demo_env.resolve()),
        "--db",
        str(db.resolve()),
        "--port",
        str(port),
    ]
    log_path = db.resolve().parent / "dashboard.err"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("ab") as log:
        subprocess.Popen(
            command,
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        time.sleep(0.25)
        if ready(port, profile):
            return url
    raise RuntimeError(f"看板启动超时，请查看日志：{log_path}")


def open_dashboard(db=None, demo_env=None):
    if db is None and demo_env is None:
        # V4.2 默认入口改为本机离线只读看板；不再指向旧的模拟账户账本。
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from runtime.cli import dashboard_main

        return dashboard_main([])
    db = DEFAULT_DB if db is None else db
    demo_env = DEFAULT_ENV if demo_env is None else demo_env
    url = ensure_dashboard(db, demo_env)
    if os.name == "nt":
        os.startfile(url)
    elif not webbrowser.open(url):
        raise RuntimeError(f"请在浏览器打开 {url}")
    return url
