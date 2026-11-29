"""Directory handles for safe publication on Windows."""

import ctypes
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path

from .exceptions import TzstArchiveError

_FILE_READ_ATTRIBUTES = 0x0080
_FILE_SHARE_READ = 0x0001
_OPEN_EXISTING = 3
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_ATTRIBUTE_TAG_INFO = 9
_INVALID_HANDLE = ctypes.c_void_p(-1).value

_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_create_file = _kernel.CreateFileW
_create_file.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.LPVOID,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
]
_create_file.restype = wintypes.HANDLE

_get_file_information = _kernel.GetFileInformationByHandleEx
_get_file_information.argtypes = [
    wintypes.HANDLE,
    ctypes.c_int,
    wintypes.LPVOID,
    wintypes.DWORD,
]
_get_file_information.restype = wintypes.BOOL

_close_handle = _kernel.CloseHandle
_close_handle.argtypes = [wintypes.HANDLE]
_close_handle.restype = wintypes.BOOL


@contextmanager
def lock_directory(path: Path) -> Iterator[None]:
    """Keep a directory from being renamed or modified through another handle."""
    handle = _create_file(
        str(path),
        _FILE_READ_ATTRIBUTES,
        _FILE_SHARE_READ,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_OPEN_REPARSE_POINT | _FILE_FLAG_BACKUP_SEMANTICS,
        None,
    )
    if handle == _INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())

    try:
        # FILE_ATTRIBUTE_TAG_INFO contains two DWORDs: attributes and reparse tag.
        info = (wintypes.DWORD * 2)()
        if not _get_file_information(
            handle, _FILE_ATTRIBUTE_TAG_INFO, ctypes.byref(info), ctypes.sizeof(info)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        attributes = info[0]
        if not attributes & stat.FILE_ATTRIBUTE_DIRECTORY or (
            attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise TzstArchiveError(f"Refusing to write outside destination: {path}")
        yield
    finally:
        _close_handle(handle)
