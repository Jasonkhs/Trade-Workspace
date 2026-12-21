"""交易库的投递占用。固定旁文件始终为空，操作系统在进程退出时释放排他锁。"""

import os
from contextlib import contextmanager
from pathlib import Path

from .common import Rejection, require


@contextmanager
def dispatch_guard(database: Path):
    path = database.with_name("." + database.name + ".dispatch.guard")
    require(not path.is_symlink() and not path.is_junction(), "dispatch.guard_link")
    try:
        file = path.open("a+b", buffering=0)
    except OSError:
        raise Rejection("dispatch.guard_unavailable") from None
    with file:
        stat = os.fstat(file.fileno())
        require(
            stat.st_size == 0
            and stat.st_nlink == 1
            and os.path.samestat(stat, path.stat()),
            "dispatch.guard_file",
        )
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
        else:
            # 关闭句柄释放操作系统锁，避免先释放锁再执行落盘。
            yield True
