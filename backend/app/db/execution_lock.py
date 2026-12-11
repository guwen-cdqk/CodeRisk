"""用进程持有的文件锁界定 SQLite 任务库的执行者。"""

import errno
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from app.core.errors import ModuleError

if os.name == "nt":
    import msvcrt
else:
    import fcntl


@contextmanager
def execution_lock(database: Path) -> Iterator[None]:
    try:
        path = database.resolve()
        handle = path.with_name(f"{path.name}.worker.lock").open("a+b")
    except (OSError, ValueError):
        raise ModuleError(
            "REVIEW_STORE_UNAVAILABLE",
            "Review storage is unavailable",
            status_code=503,
            retryable=True,
        ) from None
    with handle:
        try:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise ModuleError(
                    "REVIEW_STORE_UNAVAILABLE",
                    "Review storage is unavailable",
                    status_code=503,
                    retryable=True,
                ) from None
            raise ModuleError(
                "REVIEW_WORKER_ACTIVE",
                "Another review service owns this database",
                status_code=503,
                retryable=True,
            ) from None
        # 关闭文件描述符或进程退出时由操作系统释放锁。锁文件路径必须保留。
        yield
