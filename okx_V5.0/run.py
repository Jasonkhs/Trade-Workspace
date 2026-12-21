"""OKX v5.0 本地命令入口，无账户、密钥或联网交易参数。"""

import sys

from v5.cli import main

if __name__ == "__main__":
    # Windows 终端仍采用原生控制台。重定向日志约定为 UTF-8。
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
