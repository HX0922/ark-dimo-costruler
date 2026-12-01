"""Windows & cross-platform installation discovery for Android emulators (MuMu 12, LDPlayer, ADB)."""

from __future__ import annotations

import ctypes
import os
import shutil
import sys
from pathlib import Path
from typing import Iterable


MUMU_PROCESS_NAMES: tuple[str, ...] = (
    "mumuplayer.exe",
    "mumunxmain.exe",
    "mumunxdevice.exe",
    "mumuplayerservice.exe",
)


def find_running_process_executables(process_names: Iterable[str]) -> list[Path]:
    """Return executable paths for running Windows processes matching ``process_names``.

    Implemented with pure standard-library ``ctypes`` (kernel32 Toolhelp32 +
    ``QueryFullProcessImageNameW``) so it has zero external dependencies.
    """
    if sys.platform != "win32":
        return []

    import ctypes.wintypes as wt

    targets = {name.lower() for name in process_names}
    if not targets:
        return []

    TH32CS_SNAPPROCESS = 0x00000002
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wt.DWORD),
            ("cntUsage", wt.DWORD),
            ("th32ProcessID", wt.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wt.DWORD),
            ("cntThreads", wt.DWORD),
            ("th32ParentProcessID", wt.DWORD),
            ("pcPriClassBase", wt.LONG),
            ("dwFlags", wt.DWORD),
            ("szExeFile", wt.WCHAR * 260),
        ]

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    kernel32.OpenProcess.restype = wt.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wt.HANDLE,
        wt.DWORD,
        wt.LPWSTR,
        ctypes.POINTER(wt.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wt.BOOL

    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return []

    paths: list[Path] = []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            return []

        while True:
            exe_name = entry.szExeFile.lower()
            if exe_name in targets:
                hproc = kernel32.OpenProcess(
                    PROCESS_QUERY_LIMITED_INFORMATION,
                    False,
                    entry.th32ProcessID,
                )
                if hproc:
                    try:
                        buf_len = wt.DWORD(1024)
                        buf = ctypes.create_unicode_buffer(buf_len.value)
                        if kernel32.QueryFullProcessImageNameW(
                            hproc, 0, buf, ctypes.byref(buf_len)
                        ):
                            exe_path = Path(buf.value)
                            if exe_path.is_file():
                                paths.append(exe_path)
                    finally:
                        kernel32.CloseHandle(hproc)
            if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(snap)

    return _dedupe_paths(paths)


def _dedupe_paths(paths: Iterable[Path]) -> list[Path]:
    seen: set[str] = set()
    result: list[Path] = []
    for path in paths:
        try:
            key = str(path.resolve()).lower()
        except OSError:
            key = str(path).lower()
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


def _strip_uninstall_command(raw_value: str) -> Path | None:
    """Extract an installation directory from a Windows Registry UninstallString/DisplayIcon."""
    text = raw_value.strip()
    if not text:
        return None
    if text.startswith('"'):
        end = text.find('"', 1)
        exe_part = text[1:end] if end > 1 else text.strip('"')
    else:
        # Handle unquoted paths like `C:\Program Files\...\uninstall.exe /S` or `...,0`
        exe_part = text.split(",")[0].strip()
        lower = exe_part.lower()
        exe_idx = lower.find(".exe")
        if exe_idx != -1:
            exe_part = exe_part[: exe_idx + 4]
    path = Path(exe_part)
    if path.suffix.lower() in (".exe", ".ico", ".dll"):
        return path.parent
    return path


def _query_windows_registry_paths(
    subkeys: Iterable[tuple[str, str, tuple[str, ...]]],
) -> list[Path]:
    """Query Windows registry keys for emulator install paths (no-op on non-Windows)."""
    if sys.platform != "win32":
        return []
    try:
        import winreg
    except ImportError:  # pragma: no cover
        return []

    roots = {
        "HKLM": winreg.HKEY_LOCAL_MACHINE,
        "HKCU": winreg.HKEY_CURRENT_USER,
    }
    found: list[Path] = []
    for root_name, subkey, value_names in subkeys:
        root = roots.get(root_name)
        if root is None:
            continue
        try:
            with winreg.OpenKey(root, subkey) as key:
                for value_name in value_names:
                    try:
                        val, _ = winreg.QueryValueEx(key, value_name)
                    except OSError:
                        continue
                    if isinstance(val, str) and val.strip():
                        candidate = _strip_uninstall_command(val)
                        if candidate is not None and candidate.exists():
                            found.append(candidate)
        except OSError:
            continue
    return _dedupe_paths(found)


def _normalize_mumu_root(path: Path) -> Path:
    """Normalize a MuMu subdir (e.g. ``shell`` or ``nx_device/12.0/shell``) back toward root."""
    name = path.name.lower()
    if name == "sdk" and path.parent.name.lower() in ("shell", "nx_main"):
        path = path.parent
        name = path.name.lower()
    if name == "shell":
        parent = path.parent
        if parent.parent.name.lower() == "nx_device":
            return parent.parent.parent
        return parent
    if name == "nx_main":
        return path.parent
    return path


def _mumu_dll_filename() -> str:
    """Return the architecture-appropriate MuMu IPC DLL filename."""
    is_64bit = sys.maxsize > 2**32
    return "external_renderer_ipc.dll" if is_64bit else "external_renderer_ipc_32.dll"


def resolve_mumu_dll_candidates(install_dir: str | Path) -> list[tuple[Path, Path]]:
    """Return ordered ``(dll_path, nemu_connect_dir)`` pairs for MuMu Player 12 (v4 & v5).

    Supports:
    - MuMu 12 v5 (Nx): ``<root>/nx_device/12.0/shell/sdk/external_renderer_ipc.dll``
      (``nemu_connect`` expects ``<root>/nx_device/12.0``)
    - MuMu 12 v5 (nx_main): ``<root>/nx_main/sdk/external_renderer_ipc.dll``
      (``nemu_connect`` expects ``<root>/nx_main`` or ``<root>/nx_device/12.0``)
    - MuMu 12 v4 & Arknights custom edition (``YXArkNights-12.0``):
      ``<root>/shell/sdk/external_renderer_ipc.dll`` (``nemu_connect`` expects ``<root>``)
    - Direct DLL file path or inner ``shell``/``nx_main`` directory passed by user.
    """
    dll_name = _mumu_dll_filename()
    base = Path(install_dir)
    if base.is_file() and base.name.lower() in (
        "external_renderer_ipc.dll",
        "external_renderer_ipc_32.dll",
    ):
        # Derive connect_dir from .../shell/sdk/dll -> parent of shell, else parent of sdk
        if base.parent.name.lower() == "sdk" and base.parent.parent.name.lower() == "shell":
            return [(base, base.parent.parent.parent)]
        if base.parent.name.lower() == "sdk":
            return [(base, base.parent.parent)]
        return [(base, base.parent)]

    root = _normalize_mumu_root(base)
    raw_pairs: list[tuple[Path, Path]] = []

    # Direct checks relative to passed directory first (handles custom subdirs cleanly)
    if base != root:
        raw_pairs.extend(
            [
                (base / "sdk" / dll_name, base.parent if base.name.lower() == "shell" else base),
                (base / "shell" / "sdk" / dll_name, base),
                (base / dll_name, base),
            ]
        )

    # Standard MuMu 12 v4 and v5 layouts relative to root
    nx_device_12 = root / "nx_device" / "12.0"
    raw_pairs.extend(
        [
            # MuMu 12 v5 (nx_device/12.0/shell/sdk)
            (nx_device_12 / "shell" / "sdk" / dll_name, nx_device_12),
            # MuMu 12 v4 / YXArkNights-12.0 (shell/sdk)
            (root / "shell" / "sdk" / dll_name, root),
            # MuMu 12 v5 (nx_main/sdk)
            (
                root / "nx_main" / "sdk" / dll_name,
                nx_device_12 if nx_device_12.is_dir() else root / "nx_main",
            ),
            # Legacy / alternate shell placement
            (root / "shell" / dll_name, root),
        ]
    )

    # Also scan any versioned nx_device/<ver>/shell/sdk directory (e.g. future 12.1+)
    nx_device_root = root / "nx_device"
    if nx_device_root.is_dir():
        for child in sorted(nx_device_root.iterdir(), reverse=True):
            if child.is_dir():
                raw_pairs.append((child / "shell" / "sdk" / dll_name, child))

    seen: set[str] = set()
    valid: list[tuple[Path, Path]] = []
    for dll_path, connect_dir in raw_pairs:
        if not dll_path.is_file():
            continue
        key = f"{dll_path.resolve()}::{connect_dir.resolve()}".lower()
        if key not in seen:
            seen.add(key)
            valid.append((dll_path, connect_dir))
    return valid


def resolve_mumu_manager_exe(install_dir: str | Path) -> Path | None:
    """Locate ``MuMuManager.exe`` under a MuMu Player 12 installation directory."""
    base = Path(install_dir)
    root = _normalize_mumu_root(base)
    candidates = [
        base / "MuMuManager.exe",
        root / "nx_main" / "MuMuManager.exe",
        root / "shell" / "MuMuManager.exe",
        root / "nx_device" / "12.0" / "shell" / "MuMuManager.exe",
        root / "MuMuManager.exe",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def find_mumu_install_dirs(explicit_dir: str | Path | None = None) -> list[Path]:
    """Discover MuMu Player 12 installation directories on this host."""
    candidates: list[Path] = []
    if explicit_dir:
        p = Path(explicit_dir)
        if p.exists():
            candidates.append(_normalize_mumu_root(p))

    env_dir = os.environ.get("MUMU_INSTALL_DIR")
    if env_dir:
        p = Path(env_dir)
        if p.exists():
            candidates.append(_normalize_mumu_root(p))

    if sys.platform == "win32":
        # 1. Prioritize currently running MuMu processes (catches custom paths like YXArkNights-12.0)
        for exe_path in find_running_process_executables(MUMU_PROCESS_NAMES):
            candidates.append(_normalize_mumu_root(exe_path.parent))

        # 2. Windows Registry uninstall entries
        reg_keys = [
            ("HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\MuMuPlayer-12.0", ("InstallLocation", "UninstallString", "DisplayIcon")),
            ("HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\MuMuPlayerGlobal-12.0", ("InstallLocation", "UninstallString", "DisplayIcon")),
            ("HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\YXArkNights-12.0", ("InstallLocation", "UninstallString", "DisplayIcon")),
            ("HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\MuMuPlayer", ("InstallLocation", "UninstallString", "DisplayIcon")),
            ("HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\MuMu Player 12", ("InstallLocation", "UninstallString", "DisplayIcon")),
            ("HKLM", r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\MuMuPlayer-12.0", ("InstallLocation", "UninstallString", "DisplayIcon")),
            ("HKCU", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\MuMuPlayer-12.0", ("InstallLocation", "UninstallString", "DisplayIcon")),
            ("HKCU", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\YXArkNights-12.0", ("InstallLocation", "UninstallString", "DisplayIcon")),
        ]
        for reg_path in _query_windows_registry_paths(reg_keys):
            candidates.append(_normalize_mumu_root(reg_path))

        # 3. User Saved Games custom Arknights MuMu edition + common install roots
        saved_games_yx = Path.home() / "Saved Games" / "YXArkNights-12.0"
        if saved_games_yx.is_dir():
            candidates.append(saved_games_yx)

        for drive in ("C:", "D:", "E:", "F:"):
            for rel in (
                r"Program Files\Netease\MuMuPlayer-12.0",
                r"Program Files\Netease\MuMu Player 12",
                r"Program Files\Netease\MuMuPlayerGlobal-12.0",
                r"Program Files\Netease\MuMu",
                r"MuMuPlayer-12.0",
                r"MuMu Player 12",
            ):
                p = Path(f"{drive}\\{rel}")
                if p.is_dir():
                    candidates.append(p)

    return _dedupe_paths(candidates)


def find_ldplayer_install_dirs(explicit_dir: str | Path | None = None) -> list[Path]:
    """Discover LDPlayer (9 / 4 / 64-bit) installation directories on this host."""
    candidates: list[Path] = []
    if explicit_dir:
        p = Path(explicit_dir)
        if p.exists():
            candidates.append(p)

    env_dir = os.environ.get("LDPLAYER_INSTALL_DIR")
    if env_dir:
        p = Path(env_dir)
        if p.exists():
            candidates.append(p)

    if sys.platform == "win32":
        reg_keys = [
            ("HKCU", r"Software\leidian\LDPlayer9", ("InstallDir",)),
            ("HKCU", r"Software\leidian\LDPlayer64", ("InstallDir",)),
            ("HKCU", r"Software\leidian\LDPlayer", ("InstallDir",)),
            ("HKLM", r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\LDPlayer9", ("InstallLocation", "DisplayIcon", "UninstallString")),
            ("HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\LDPlayer9", ("InstallLocation", "DisplayIcon", "UninstallString")),
        ]
        candidates.extend(_query_windows_registry_paths(reg_keys))

        for drive in ("C:", "D:", "E:", "F:"):
            for rel in (
                r"LDPlayer\LDPlayer9",
                r"LDPlayer\LDPlayer4.0",
                r"LDPlayer\LDPlayer64",
                r"leidian\LDPlayer9",
                r"Program Files\LDPlayer\LDPlayer9",
            ):
                p = Path(f"{drive}\\{rel}")
                if p.is_dir():
                    candidates.append(p)

    return _dedupe_paths(candidates)


def resolve_ldconsole_exe(install_dir: str | Path) -> Path | None:
    """Locate ``ldconsole.exe`` inside an LDPlayer installation directory."""
    base = Path(install_dir)
    for name in ("ldconsole.exe", "dnconsole.exe"):
        candidate = base / name
        if candidate.is_file():
            return candidate
    return None


def resolve_adb_executable(explicit_path: str | None = None) -> str | None:
    """Resolve an executable ``adb`` binary from explicit path, PATH, or emulator bundles."""
    if explicit_path:
        p = Path(explicit_path)
        if p.is_file():
            return str(p)
        located = shutil.which(explicit_path)
        if located:
            return located
        return None

    in_path = shutil.which("adb")
    if in_path:
        return in_path

    # Probe bundled adb.exe inside MuMu 12 and LDPlayer installations on Windows
    if sys.platform == "win32":
        for mumu_dir in find_mumu_install_dirs():
            for rel in (
                Path("nx_main") / "adb.exe",
                Path("nx_device") / "12.0" / "shell" / "adb.exe",
                Path("shell") / "adb.exe",
            ):
                candidate = mumu_dir / rel
                if candidate.is_file():
                    return str(candidate)

        for ld_dir in find_ldplayer_install_dirs():
            candidate = ld_dir / "adb.exe"
            if candidate.is_file():
                return str(candidate)

    return None
