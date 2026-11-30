"""Cross-platform advisory file locks.

Best-effort serialization for state files (clusters.yaml, dedup_index.json)
that may be touched by concurrent research-hub processes — for example,
a long-running dashboard server while the CLI ingests papers in another
terminal. Does not protect against processes that ignore locks.

Usage:
    from research_hub.locks import file_lock
    with file_lock(target_path):
        target_path.write_text(...)

The lock file lives at `<target>.lock` and is created lazily.
"""

from __future__ import annotations

import contextlib
import errno
import os
import stat
import sys
import time
from pathlib import Path


def _reject_linked_lock_leaf(lock_path: Path) -> None:
    """Reject a symlink or Windows reparse point at the lock file path itself."""
    if lock_path.is_symlink():
        raise ValueError(f"Lock file cannot be a symlink or reparse point: {lock_path}")
    try:
        st = lock_path.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ValueError(f"Lock file cannot be inspected safely: {lock_path}") from exc
    if getattr(st, "st_file_attributes", 0) & 0x400:
        raise ValueError(f"Lock file cannot be a symlink or reparse point: {lock_path}")


if sys.platform.startswith("win"):
    import ctypes
    import ctypes.wintypes as wintypes
    import msvcrt

    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
    _OPEN_ALWAYS = 4
    _FILE_ATTRIBUTE_NORMAL = 0x00000080
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _kernel32 = ctypes.windll.kernel32
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    _kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    _kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION),
    ]

    def _open_lock_file_win(lock_path: Path):
        _reject_linked_lock_leaf(lock_path)
        handle = _kernel32.CreateFileW(
            str(lock_path),
            _GENERIC_READ | _GENERIC_WRITE,
            _FILE_SHARE_ALL,
            None,
            _OPEN_ALWAYS,
            _FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if not handle or handle == _INVALID_HANDLE_VALUE:
            raise OSError(f"Unable to open lock file safely: {lock_path}")
        try:
            info = _BY_HANDLE_FILE_INFORMATION()
            if not _kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
                raise ValueError(f"Lock file handle could not be verified: {lock_path}")
            if info.dwFileAttributes & 0x400:
                raise ValueError(f"Lock file cannot be a symlink or reparse point: {lock_path}")
            fd = msvcrt.open_osfhandle(handle, os.O_RDWR)
        except Exception:
            _kernel32.CloseHandle(handle)
            raise
        return os.fdopen(fd, "r+b")

    @contextlib.contextmanager
    def file_lock(path: Path | str, *, timeout: float = 30.0):
        lock_path = Path(str(path) + ".lock")
        _reject_linked_lock_leaf(lock_path)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + timeout
        with _open_lock_file_win(lock_path) as fh:
            while True:
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise TimeoutError(
                            f"could not acquire {lock_path} within {timeout}s"
                        )
                    time.sleep(0.1)
            try:
                yield
            finally:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
else:
    import fcntl

    def _open_lock_file_posix(lock_path: Path):
        _reject_linked_lock_leaf(lock_path)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(lock_path), flags, 0o600)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(f"Lock file cannot be a symlink or reparse point: {lock_path}") from exc
            raise
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Lock file must be a regular file: {lock_path}")
        except Exception:
            os.close(fd)
            raise
        return os.fdopen(fd, "r+b")

    @contextlib.contextmanager
    def file_lock(path: Path | str, *, timeout: float = 30.0):
        lock_path = Path(str(path) + ".lock")
        _reject_linked_lock_leaf(lock_path)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + timeout
        with _open_lock_file_posix(lock_path) as fh:
            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        raise TimeoutError(
                            f"could not acquire {lock_path} within {timeout}s"
                        )
                    time.sleep(0.1)
            try:
                yield
            finally:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass


__all__ = ["file_lock"]
