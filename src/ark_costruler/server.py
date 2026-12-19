"""Game-server (区服) choice: persisted per user, shared with programs embedding the ruler.

The record lives outside any install folder so the standalone ruler and an embedding program
(e.g. ArkAutoplay) read the same choice:

- ``$ARK_COSTRULER_SETTINGS`` if set (full path to the JSON file);
- Windows: ``%APPDATA%\\ark-dimo-costruler\\settings.json``;
- elsewhere: ``$XDG_CONFIG_HOME`` or ``~/.config``, then ``ark-dimo-costruler/settings.json``.

File format (other keys are preserved on write)::

    {"version": 1, "server": "en", "server_set_at": "2026-12-18T17:00:00+08:00"}

``server`` is one of ``SERVER_IDS`` or ``null`` (not chosen). A mismatch warning is raised
only when the game window identifies a different server with certainty; anything unknown
stays silent.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

SERVERS: tuple[tuple[str, str], ...] = (
    ("cn", "国服 / B服"),
    ("tc", "繁中服"),
    ("en", "国际服"),
    ("jp", "日服"),
    ("kr", "韩服"),
)
SERVER_IDS: tuple[str, ...] = tuple(sid for sid, _ in SERVERS)
SETTINGS_ENV = "ARK_COSTRULER_SETTINGS"
SETTINGS_VERSION = 1

# Window-title markers that identify one server with certainty. Only verified entries belong here:
# the JP client is titled アークナイツ (2026-12-18). The CN / TC / EN / KR titles are not yet verified
# to differ from each other ("明日方舟" / "Arknights" / ...), so they do not identify a server.
_TITLE_MARKERS: tuple[tuple[str, str], ...] = (("アークナイツ", "jp"),)


def server_label(server: str | None) -> str:
    return dict(SERVERS).get(server or "", "未选择")


def settings_path() -> Path:
    override = os.environ.get(SETTINGS_ENV)
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = os.environ.get("APPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Roaming"
    else:
        base = os.environ.get("XDG_CONFIG_HOME")
        root = Path(base) if base else Path.home() / ".config"
    return root / "ark-dimo-costruler" / "settings.json"


def load_settings(path: Path | None = None) -> dict[str, Any]:
    target = path or settings_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def load_server(path: Path | None = None) -> str | None:
    """The chosen server id, or ``None`` when not chosen (or the file is missing / invalid)."""
    value = load_settings(path).get("server")
    return value if value in SERVER_IDS else None


_cache: dict[str, Any] = {"path": None, "mtime": None, "server": None}


def current_server() -> str | None:
    """``load_server()`` for polling callers: re-reads the file only when it changed."""
    target = settings_path()
    try:
        mtime = target.stat().st_mtime_ns
    except OSError:
        mtime = None
    if _cache["path"] != target or _cache["mtime"] != mtime:
        _cache.update(path=target, mtime=mtime, server=load_server(target) if mtime is not None else None)
    return _cache["server"]


def server_status(backend: object) -> dict[str, Any]:
    """``{"server": id|None, "serverLabel": str, "serverWarning": str|None}`` for HUD / API."""
    server = current_server()
    return {
        "server": server,
        "serverLabel": server_label(server),
        "serverWarning": check_window_server(server, backend_window_title(backend)),
    }


def save_server(server: str | None, path: Path | None = None) -> Path:
    """Record the chosen server (``None`` clears it); other keys in the file are kept."""
    if server is not None and server not in SERVER_IDS:
        raise ValueError(f"unknown server {server!r}; expected one of {', '.join(SERVER_IDS)}")
    target = path or settings_path()
    data = load_settings(target)
    data["version"] = SETTINGS_VERSION
    data["server"] = server
    data["server_set_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return target


def detect_window_server(window_title: str | None, exe_path: str | None = None) -> str | None:
    """Server identified with certainty from the game window, else ``None``.

    ``exe_path`` is accepted for install-path rules once the client paths are verified; unused now.
    """
    del exe_path
    title = window_title or ""
    for marker, sid in _TITLE_MARKERS:
        if marker in title:
            return sid
    return None


def check_window_server(server: str | None, window_title: str | None, exe_path: str | None = None) -> str | None:
    """Warning text when the chosen server certainly differs from the game window, else ``None``."""
    detected = detect_window_server(window_title, exe_path)
    if detected is None:
        return None
    if server is None:
        return f"未选择区服；游戏窗口是{server_label(detected)}"
    if detected != server:
        return f"区服选的是{server_label(server)}，但游戏窗口是{server_label(detected)}"
    return None


def backend_window_title(backend: object) -> str | None:
    """Title of the game window a capture backend is attached to, when it knows one."""
    win = getattr(backend, "_window", None)
    title = getattr(win, "title", None)
    return title if isinstance(title, str) else None
