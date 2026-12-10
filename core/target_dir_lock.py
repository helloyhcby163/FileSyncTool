# -*- coding: utf-8 -*-
"""目标目录锁：跨进程文件锁，非阻塞获取。

同一目标目录永远映射到同一把锁文件（临时目录下按绝对路径 SHA-256 命名），
获取失败立即返回 False，不做排队、不重试。
"""
import hashlib
import os
import tempfile
from pathlib import Path
from typing import Optional

import portalocker

_LOCK_DIR_NAME = "fssync_target_locks"


def lock_file_for(target_dir: str) -> Path:
    """稳定的锁文件路径：同一绝对路径 → 同一文件。"""
    normalized = str(Path(target_dir).resolve())
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:32]
    return Path(tempfile.gettempdir()) / _LOCK_DIR_NAME / f"{digest}.lock"


class TargetDirLock:
    """目录级互斥锁（跨进程）。"""

    def __init__(self, target_dir: str):
        self.target_dir = str(Path(target_dir).resolve())
        self.lock_path = lock_file_for(self.target_dir)
        self._handle = None

    @property
    def acquired(self) -> bool:
        return self._handle is not None

    def try_acquire(self) -> bool:
        """尝试获取锁：成功 True，已被占用 False。绝不阻塞等待。"""
        if self._handle is not None:
            return True
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(self.lock_path, "a+", encoding="utf-8")
        except OSError:
            return False
        try:
            portalocker.lock(handle, portalocker.LOCK_EX | portalocker.LOCK_NB)
        except Exception:  # noqa: BLE001
            try:
                handle.close()
            except OSError:
                pass
            return False
        self._handle = handle
        try:
            handle.seek(0)
            handle.truncate(0)
            handle.write(f"{os.getpid()}\n{self.target_dir}\n")
            handle.flush()
        except OSError:
            pass
        return True

    def release(self) -> None:
        """释放锁；幂等，重复调用不报错。"""
        handle = self._handle
        self._handle = None
        if handle is None:
            return
        try:
            portalocker.unlock(handle)
        except Exception:  # noqa: BLE001
            pass
        try:
            handle.close()
        except OSError:
            pass


def try_acquire(target_dir: str) -> Optional[TargetDirLock]:
    """获取成功返回锁对象，失败返回 None。"""
    lock = TargetDirLock(target_dir)
    return lock if lock.try_acquire() else None


def release(lock: Optional[TargetDirLock]) -> None:
    if lock is not None:
        lock.release()
