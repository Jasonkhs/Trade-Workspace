"""V4.2 离线研究入口的外联阻断。

研究流水线和小时纸面交易只能读取本地文件与 SQLite；任何 DNS 解析或
TCP 连接都会在这里被拒绝，避免误连真实交易所或数据源。
"""

from __future__ import annotations

import socket

MESSAGE = "V4.2 offline: network access is disabled for factor research"


class NetworkDisabled(OSError):
    """研究代码尝试真实外联时抛出。"""


def _deny(*args, **kwargs):
    raise NetworkDisabled(MESSAGE)


class _BlockedSocket(socket.socket):
    """替换 ``socket.socket``，在 connect 之前拒绝连接。"""

    def connect(self, address):
        _deny()

    def connect_ex(self, address):
        _deny()

    def sendto(self, *args, **kwargs):
        _deny()


def install() -> None:
    """进程内安装外联阻断；对已导入的 requests/urllib 同样生效。"""
    socket.socket = _BlockedSocket
    socket.create_connection = _deny
    socket.getaddrinfo = _deny
    socket.gethostbyname = _deny
    socket.gethostbyname_ex = _deny
