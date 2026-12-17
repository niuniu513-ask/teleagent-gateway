"""Import the currently logged-in TeleAgent runtime credential from its own process memory.

The desktop keeps the decrypted AuthState (token / device id / install id) only in the
SuperAgent runtime process. This module reads that process with ReadProcessMemory, just like
a local debugger would, so the gateway can stay in sync after the desktop refreshes its token.
Windows only; every other platform gets a clear RuntimeImportError.
"""
from __future__ import annotations

import ctypes
import re
import struct
import sys
import time
from dataclasses import dataclass

from .signer import DEFAULT_APP_VERSION

PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_VM_READ = 0x0010
MEM_COMMIT = 0x1000
TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
CHUNK = 4 * 1024 * 1024


class RuntimeImportError(RuntimeError):
    pass


@dataclass
class RuntimeAuth:
    pid: int
    token: str
    device_id: str
    install_id: str
    token_address: int


if sys.platform == "win32":
    from ctypes import wintypes as wt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel32.OpenProcess.restype = wt.HANDLE
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CloseHandle.restype = wt.BOOL
    kernel32.ReadProcessMemory.argtypes = [
        wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)
    ]
    kernel32.ReadProcessMemory.restype = wt.BOOL
    kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    kernel32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.c_void_p]
    kernel32.Process32FirstW.restype = wt.BOOL
    kernel32.Process32NextW.argtypes = [wt.HANDLE, ctypes.c_void_p]
    kernel32.Process32NextW.restype = wt.BOOL
    kernel32.VirtualQueryEx.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
    kernel32.VirtualQueryEx.restype = ctypes.c_size_t
    kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
    kernel32.QueryFullProcessImageNameW.restype = wt.BOOL

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wt.DWORD),
            ("cntUsage", wt.DWORD),
            ("th32ProcessID", wt.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wt.DWORD),
            ("cntThreads", wt.DWORD),
            ("th32ParentProcessID", wt.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wt.DWORD),
            ("szExeFile", wt.WCHAR * 260),
        ]

    class MEMORY_BASIC_INFORMATION64(ctypes.Structure):
        _fields_ = [
            ("BaseAddress", ctypes.c_ulonglong),
            ("AllocationBase", ctypes.c_ulonglong),
            ("AllocationProtect", wt.DWORD),
            ("alignment1", wt.DWORD),
            ("RegionSize", ctypes.c_ulonglong),
            ("State", wt.DWORD),
            ("Protect", wt.DWORD),
            ("Type", wt.DWORD),
            ("alignment2", wt.DWORD),
        ]


def _teleagent_pids() -> list[int]:
    if sys.platform != "win32":
        raise RuntimeImportError("运行时凭据导入仅支持 Windows")
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot == INVALID_HANDLE_VALUE:
        raise RuntimeImportError(f"CreateToolhelp32Snapshot 失败: {ctypes.get_last_error()}")
    pids: list[int] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            if entry.szExeFile.lower() == "teleagent.exe":
                pids.append(int(entry.th32ProcessID))
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return pids


def _read(handle, address: int, size: int) -> bytes:
    buf = ctypes.create_string_buffer(size)
    got = ctypes.c_size_t()
    ok = kernel32.ReadProcessMemory(handle, ctypes.c_void_p(address), buf, size, ctypes.byref(got))
    if not ok and got.value == 0:
        raise OSError(f"ReadProcessMemory @0x{address:x} 失败: {ctypes.get_last_error()}")
    return buf.raw[: got.value]


def _image_path(pid: int) -> str:
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(32768)
        size = wt.DWORD(len(buf))
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _regions(handle) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    mbi = MEMORY_BASIC_INFORMATION64()
    address = 0
    while address < 0x7FFFFFFFFFFF:
        n = kernel32.VirtualQueryEx(handle, ctypes.c_void_p(address), ctypes.byref(mbi), ctypes.sizeof(mbi))
        if not n:
            break
        base, size = int(mbi.BaseAddress), int(mbi.RegionSize)
        if size <= 0 or base + size <= address:
            break
        if mbi.State == MEM_COMMIT and (mbi.Protect & 0xEE) != 0:
            out.append((base, size))
        address = base + size
    return out


def _scan_chunks(handle, regions: list[tuple[int, int]]):
    for base, size in regions:
        offset = 0
        while offset < size:
            want = min(CHUNK, size - offset)
            try:
                raw = _read(handle, base + offset, want)
            except OSError:
                raw = b""
            if raw:
                yield base + offset, raw
            offset += len(raw) if raw else want


TOKEN_RE = re.compile(rb"Em9xR4:[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
PRINTABLE_ID = re.compile(r"^[A-Za-z0-9._:-]+$")


def _extract_from_process(pid: int) -> RuntimeAuth | None:
    handle = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
    if not handle:
        return None
    try:
        regions = _regions(handle)
        if not regions:
            return None
        candidates: list[tuple[int, str]] = []
        for address, raw in _scan_chunks(handle, regions):
            for m in TOKEN_RE.finditer(raw):
                candidate = m.group(0).decode("ascii")
                if len(candidate) < 100:
                    continue
                candidates.append((address + m.start(), candidate))
            if len(candidates) >= 32:
                break
        if not candidates:
            return None

        pointers = {struct.pack("<Q", addr): (addr, candidate) for addr, candidate in candidates}
        for address, raw in _scan_chunks(handle, regions):
            start = 0
            while True:
                hit_pos = -1
                hit = None
                for pointer in pointers:
                    pos = raw.find(pointer, start)
                    if pos >= 0 and (hit_pos < 0 or pos < hit_pos):
                        hit_pos, hit = pos, pointer
                if hit is None:
                    break
                start = hit_pos + 1
                struct_addr = address + hit_pos
                token_address, candidate = pointers[hit]
                try:
                    fields = struct.unpack("<6Q", _read(handle, struct_addr, 0x30))
                except OSError:
                    continue
                token_ptr, token_len, dev_ptr, dev_len, inst_ptr, inst_len = fields
                if token_ptr != token_address or not (100 <= token_len <= len(candidate)):
                    continue
                # The regex is greedy and adjacent memory may continue with base64url
                # characters, so trust the AuthState length field for the real token end.
                token = candidate[:token_len]
                if not (0 <= dev_len <= 256 and 8 <= inst_len <= 256):
                    continue
                try:
                    device_id = _read(handle, dev_ptr, dev_len).decode("ascii") if dev_len else ""
                    install_id = _read(handle, inst_ptr, inst_len).decode("ascii")
                except (OSError, UnicodeDecodeError):
                    continue
                if not PRINTABLE_ID.match(install_id) or (device_id and not PRINTABLE_ID.match(device_id)):
                    continue
                return RuntimeAuth(pid, token, device_id, install_id, token_address)
        return None
    finally:
        kernel32.CloseHandle(handle)


def read_runtime_auth() -> RuntimeAuth:
    """Return the first live TeleAgent runtime AuthState found."""
    pids = _teleagent_pids()
    if not pids:
        raise RuntimeImportError("没有找到正在运行的 TeleAgent.exe，请先启动并登录 TeleAgent 桌面端")
    # The desktop ships several helper processes named TeleAgent.exe. The SuperAgent
    # runtime lives under ...\super-agent-code\bin\, so probe that one first.
    pids.sort(key=lambda pid: 0 if "super-agent-code" in _image_path(pid).lower() else 1)
    for pid in pids:
        try:
            auth = _extract_from_process(pid)
        except OSError:
            auth = None
        if auth:
            return auth
    raise RuntimeImportError("TeleAgent 正在运行，但未找到已登录的 SuperAgent 认证状态；请确认桌面端已登录并完成初始化")


def sync_runtime_to_pool(pool, *, app_version: str | None = None, name: str = "本机 TeleAgent") -> tuple[dict, bool, RuntimeAuth]:
    auth = read_runtime_auth()
    version = app_version or pool.config.get("app_version") or DEFAULT_APP_VERSION
    public, created = pool.upsert_runtime(
        token=auth.token,
        device_id=auth.device_id,
        install_id=auth.install_id,
        app_version=version,
        name=name,
    )
    return public, created, auth


if __name__ == "__main__":
    # Manual smoke test: print only masked identifiers.
    try:
        result = read_runtime_auth()
        print("pid", result.pid, "token_len", len(result.token), "device_id", result.device_id, "install_id", result.install_id)
    except RuntimeImportError as exc:
        print("import failed:", exc)
        raise SystemExit(1)
