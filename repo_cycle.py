"""Repo Cycle - clipboard-driven snippet runner + local CTX scout for a local git repo.

Python 3.10+, Windows 10/11, macOS and Linux (X11/XWayland; Wayland degrades gracefully).
"""
from __future__ import annotations

import ast
import ctypes
import json
import logging
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
try:
    from ctypes import wintypes
except (ImportError, ValueError):  # pragma: no cover
    wintypes = None
from logging.handlers import RotatingFileHandler
from pathlib import Path

try:  # tkinter is missing in headless test environments
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk
except ImportError:  # pragma: no cover
    tk = filedialog = messagebox = scrolledtext = ttk = None

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
LOG_PATH = BASE_DIR / "repo_cycle.log"
IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")
POLL_MS = 300 if IS_MAC else 150  # macOS polls pbpaste, so poll a bit slower
UI_FONT = "Segoe UI"
MONO_FONT = "Consolas"

# === LOGGING SETUP ===
logger = logging.getLogger("repo_cycle")
logger.setLevel(logging.INFO)
if not logger.handlers:
    try:
        _handler = RotatingFileHandler(LOG_PATH, maxBytes=512_000, backupCount=2, encoding="utf-8")
        _handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(threadName)s: %(message)s"))
        logger.addHandler(_handler)
    except OSError:  # read-only dir etc.: never fail at import because of logging
        logger.addHandler(logging.NullHandler())


def _sys_excepthook(exc_type, exc_value, exc_tb):
    logger.critical("Uncaught main-thread exception", exc_info=(exc_type, exc_value, exc_tb))
    sys.__excepthook__(exc_type, exc_value, exc_tb)


def _thread_excepthook(args):
    logger.critical(
        "Uncaught exception in thread %s",
        getattr(args.thread, "name", "?"),
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
    )


sys.excepthook = _sys_excepthook
threading.excepthook = _thread_excepthook

# === CONFIG ===
DEFAULT_CONFIG: dict = {
    "repo_dir": r"C:\path\to\your\repo",
    "llm_url": "http://127.0.0.1:1234/v1/chat/completions",
    "model": "minicpm5-2b",          # use the exact identifier run.cmd loads; "auto" = first non-embedding model
    "context_length": 32768,
    "eval_batch_size": 512,
    "llm_params": {"temperature": 0.7, "top_p": 0.95, "min_p": 0.0, "reasoning_effort": "none"},
    "python_exe": "",                # "" = repo .venv if present, else python from PATH
    "source_title_hints": ["chat"],  # window-title fragments; [] = treat every source as chat
    "exec_timeout_sec": 600,
    "max_output_chars": 60000,
    "confirm_dangerous": True,       # ask before running snippets that match DANGER_PATTERNS
    "stop_lm_studio_on_exit": True,  # Stop button / closing the window unloads the model and stops LM Studio
    "allow_dirty_tree": False,       # override clean-tree rule in Scout prompts & patch warnings
    "watch_copy": True,              # monitor the clipboard for copied snippets
    "include_header": True,          # attach AGENTS.md + REPO MAP to Scout prompts
    "auto_run_inspects": True,       # automatically execute safe inspect/repo_map copies from AI Studio
}

CFG: dict = json.loads(json.dumps(DEFAULT_CONFIG))
REPO_DIR = Path(CFG["repo_dir"])
_CACHED_MODEL_ID: str | None = None


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, indent=2), encoding="utf-8")
        logger.info("Created default config at %s", CONFIG_PATH)
        return json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as e:
        raise ValueError(f"config.json is not valid JSON: {e}") from e
    if not isinstance(loaded, dict):
        raise ValueError("config.json must contain a JSON object")
    cfg = {**DEFAULT_CONFIG, **loaded}
    params = loaded.get("llm_params", {})
    cfg["llm_params"] = {**DEFAULT_CONFIG["llm_params"], **(params if isinstance(params, dict) else {})}
    if not isinstance(cfg["source_title_hints"], list):
        cfg["source_title_hints"] = [str(cfg["source_title_hints"])]
    return cfg


def init_config() -> None:
    global CFG, REPO_DIR, _CACHED_MODEL_ID
    CFG = load_config()
    raw_repo = str(CFG.get("repo_dir") or "").strip()
    REPO_DIR = Path(raw_repo) if raw_repo else (BASE_DIR / "__repo_dir_not_configured__")
    _CACHED_MODEL_ID = None


def _update_config_atomic(updates: dict) -> dict:
    """Read existing config.json strictly (never wipe on parse error) and write updates atomically."""
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as e:
            raise ValueError(f"config.json could not be parsed and was not modified: {e}") from e
        if not isinstance(data, dict):
            raise ValueError("config.json must contain a JSON object; aborted write")
    else:
        data = {}

    data.update(updates)
    tmp = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)
    return data


def set_repo_dir(path: str) -> Path:
    """Switch the active repo and persist it to config.json (other keys are preserved)."""
    global REPO_DIR
    raw = str(path or "").strip()
    if not raw:
        raise ValueError("Repo folder path cannot be empty")
    p = Path(os.path.normpath(raw))
    if not p.is_dir():
        raise ValueError(f"Not a folder: {p}")
    _update_config_atomic({"repo_dir": str(p)})
    REPO_DIR = p
    CFG["repo_dir"] = str(p)
    logger.info("repo_dir set to %s", p)
    return p


def set_config_bool(key: str, value: bool) -> bool:
    """Update a boolean flag in CFG and persist it atomically to config.json."""
    val = bool(value)
    _update_config_atomic({key: val})
    CFG[key] = val
    logger.info("%s set to %s", key, val)
    return val


def cfg_bool(key: str, default: bool = False) -> bool:
    """Read a boolean config value, tolerating 0/1 and "true"/"false" strings."""
    val = CFG.get(key, default)
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


REASONING_EFFORT_OPTIONS = ("none", "minimal", "low", "medium", "high", "xhigh")


def set_llm_param(key: str, value):
    """Update a key inside CFG['llm_params'] and persist atomically to config.json."""
    if CONFIG_PATH.exists():
        try:
            existing = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as e:
            raise ValueError(f"config.json could not be parsed and was not modified: {e}") from e
        if not isinstance(existing, dict):
            raise ValueError("config.json must contain a JSON object; aborted write")
        raw_params = existing.get("llm_params")
    else:
        raw_params = {}
    merged = dict(CFG.get("llm_params", {}))
    if isinstance(raw_params, dict):
        merged.update(raw_params)
    merged[key] = value
    _update_config_atomic({"llm_params": merged})
    CFG.setdefault("llm_params", {})[key] = value
    logger.info("llm_params.%s set to %r", key, value)
    return value


def is_known_source_title(title: str, hints: list[str] | None = None) -> bool:
    """True only when source_title_hints is non-empty and matches the foreground window title."""
    src_hints = CFG.get("source_title_hints", []) if hints is None else hints
    cleaned = [str(h).strip().lower() for h in (src_hints or []) if str(h).strip()]
    if not cleaned:
        return False
    tl = (title or "").lower()
    return any(h in tl for h in cleaned)

# === PLATFORM LAYER (Windows / macOS / Linux) ===
# Everything OS-specific lives here: clipboard, foreground-window title,
# single-instance guard, work area. The rest of the app only calls
# get_clip_seq / get_clip_text / set_clip_text / foreground_title /
# work_area / acquire_single_instance / set_dpi_awareness.
user32 = kernel32 = None
if IS_WIN:
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.OpenClipboard.argtypes = [wintypes.HWND]
        user32.OpenClipboard.restype = wintypes.BOOL
        user32.CloseClipboard.restype = wintypes.BOOL
        user32.EmptyClipboard.restype = wintypes.BOOL
        user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
        user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
        user32.GetClipboardData.argtypes = [wintypes.UINT]
        user32.GetClipboardData.restype = wintypes.HANDLE
        user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        user32.SetClipboardData.restype = wintypes.HANDLE
        user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
        kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
        kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
    except Exception:  # pragma: no cover
        logger.exception("Win32 setup failed")
        user32 = kernel32 = None

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
ERROR_ALREADY_EXISTS = 183
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_MUTEX = None
_LOCK_FH = None
_TK_ROOT = None  # set by the app; used as the clipboard fallback on Linux/macOS


def set_tk_root(root) -> None:
    global _TK_ROOT
    _TK_ROOT = root


def set_dpi_awareness() -> None:
    if not IS_WIN:
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def acquire_single_instance() -> bool:
    global _MUTEX, _LOCK_FH
    if IS_WIN:
        if not kernel32:
            return True
        _MUTEX = kernel32.CreateMutexW(None, False, "Local\\RepoCycle_SingleInstance")
        return ctypes.get_last_error() != ERROR_ALREADY_EXISTS
    try:
        import fcntl
        uid = os.getuid() if hasattr(os, "getuid") else 0
        _LOCK_FH = open(Path(tempfile.gettempdir()) / f"repocycle-{uid}.lock", "w")
        fcntl.flock(_LOCK_FH, fcntl.LOCK_EX | fcntl.LOCK_NB)  # released automatically on exit
        return True
    except (ImportError, OSError):
        return _LOCK_FH is None  # lock held elsewhere -> OSError with _LOCK_FH set


# ---- non-Windows clipboard ----
def _which(*names: str) -> str | None:
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    return None


def _utf8_env() -> dict:
    # pbcopy/pbpaste honour LANG; GUI launches often have none and would mangle Unicode.
    return {**os.environ, "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}


def _clip_cmds() -> tuple[list[str] | None, list[str] | None]:
    """(read_cmd, write_cmd) for the best external clipboard tool, or None -> use Tk."""
    if IS_MAC:
        return ["pbpaste"], ["pbcopy"]
    wayland = bool(os.environ.get("WAYLAND_DISPLAY"))
    if wayland and _which("wl-paste") and _which("wl-copy"):
        return ["wl-paste", "--no-newline"], ["wl-copy"]
    if _which("xclip"):
        return ["xclip", "-selection", "clipboard", "-o"], ["xclip", "-selection", "clipboard", "-i"]
    if _which("xsel"):
        return ["xsel", "--clipboard", "--output"], ["xsel", "--clipboard", "--input"]
    return None, None


_CLIP_READ_CMD, _CLIP_WRITE_CMD = (None, None)
_CLIP_RESOLVED = False
_TK_OWNS_CLIP = False  # we fell back to writing via Tk: reading it with an external tool would deadlock
_clip_state = {"text": None, "seq": 0}


def _resolve_clip_cmds() -> None:
    global _CLIP_READ_CMD, _CLIP_WRITE_CMD, _CLIP_RESOLVED
    if not _CLIP_RESOLVED:
        _CLIP_READ_CMD, _CLIP_WRITE_CMD = _clip_cmds()
        _CLIP_RESOLVED = True


def _posix_read_clip() -> str | None:
    """'' = no text on clipboard, None = unreadable right now."""
    _resolve_clip_cmds()
    # Tk is the fallback when no external tool exists (or while Tk itself owns the clipboard).
    if _TK_ROOT is not None and (_TK_OWNS_CLIP or not _CLIP_READ_CMD):
        try:
            return _TK_ROOT.clipboard_get()
        except Exception as e:  # TclError: empty / non-text selection
            return "" if "selection" in str(e).lower() or "form" in str(e).lower() else None
    if _CLIP_READ_CMD:
        try:
            res = subprocess.run(_CLIP_READ_CMD, capture_output=True, timeout=2,
                                 stdin=subprocess.DEVNULL, env=_utf8_env())
        except (OSError, subprocess.SubprocessError):
            return None
        if res.returncode != 0:
            return ""  # e.g. xclip: "target STRING not available" for non-text
        return res.stdout.decode("utf-8", errors="replace")
    return None


def _posix_write_clip(text: str) -> bool:
    global _TK_OWNS_CLIP
    _resolve_clip_cmds()
    if _CLIP_WRITE_CMD:
        try:
            # xclip/xsel/wl-copy fork into the background to keep serving the selection
            res = subprocess.run(_CLIP_WRITE_CMD, input=text.encode("utf-8"), stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, timeout=3, env=_utf8_env())
            if res.returncode == 0:
                _TK_OWNS_CLIP = False
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    if _TK_ROOT is not None:
        try:
            _TK_ROOT.clipboard_clear()
            _TK_ROOT.clipboard_append(text)
            _TK_ROOT.update()
            _TK_OWNS_CLIP = True
            return True
        except Exception:
            return False
    return False


def _posix_refresh_clip() -> str | None:
    """Read the clipboard and bump a synthetic change counter when its content changed."""
    text = _posix_read_clip()
    if text is None:
        return None
    if text != _clip_state["text"]:
        _clip_state["text"] = text
        _clip_state["seq"] += 1
    return text


def get_clip_seq() -> int:
    if IS_WIN:
        if not user32:
            return -1
        try:
            return int(user32.GetClipboardSequenceNumber())
        except Exception:
            return -1
    try:
        return _clip_state["seq"] if _posix_refresh_clip() is not None else -1
    except Exception:
        return -1


def _open_clipboard(retries: int = 10, delay: float = 0.02) -> bool:
    for _ in range(retries):
        if user32.OpenClipboard(None):
            return True
        time.sleep(delay)
    return False


def get_clip_text() -> str | None:
    """Return clipboard text verbatim (CRLF preserved on Windows).

    ''   -> clipboard holds no text format (image, files, ...)
    None -> clipboard could not be read (locked by another app / no backend); retry later
    """
    if not IS_WIN:
        try:
            return _posix_refresh_clip()
        except Exception:
            return None
    if not user32:
        return None
    if not _open_clipboard():
        return None
    try:
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return ""
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def set_clip_text(text: str) -> bool:
    if not IS_WIN:
        if not _posix_write_clip(text):
            return False
        # Wait until a read-back shows our text, so the change counter settles on it
        # (the caller records the counter as "own" and must not see it as a user copy).
        for _ in range(15):
            if _posix_refresh_clip() == text:
                return True
            time.sleep(0.02)
        _clip_state["text"], _clip_state["seq"] = text, _clip_state["seq"] + 1
        return True
    if not user32:
        return False
    data = text.encode("utf-16-le") + b"\x00\x00"
    handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not handle:
        return False
    ptr = kernel32.GlobalLock(handle)
    if not ptr:
        kernel32.GlobalFree(handle)
        return False
    ctypes.memmove(ptr, data, len(data))
    kernel32.GlobalUnlock(handle)
    if not _open_clipboard():
        kernel32.GlobalFree(handle)
        return False
    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_UNICODETEXT, handle):
            kernel32.GlobalFree(handle)
            return False
        return True  # the system owns the memory now
    finally:
        user32.CloseClipboard()


# ---- foreground window title (trust signal for source_title_hints) ----
def _run_text(cmd: list[str], timeout: float = 1.5) -> str:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=timeout, stdin=subprocess.DEVNULL)
        return res.stdout.strip() if res.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _linux_foreground_title() -> str:
    if _which("xdotool"):
        t = _run_text(["xdotool", "getactivewindow", "getwindowname"])
        if t:
            return t
        t = _run_text(["xdotool", "getwindowfocus", "getwindowname"])  # no window manager running
        if t:
            return t
    if _which("xprop"):
        root = _run_text(["xprop", "-root", "_NET_ACTIVE_WINDOW"])
        m = re.search(r"window id # (0x[0-9a-fA-F]+)", root)
        if m and m.group(1) != "0x0":
            props = _run_text(["xprop", "-id", m.group(1), "_NET_WM_NAME", "WM_NAME"])
            m2 = re.search(r'_NET_WM_NAME\(\w+\)\s*=\s*"(.*)"', props) or re.search(r'WM_NAME\(\w+\)\s*=\s*"(.*)"', props)
            if m2:
                return m2.group(1)
    if _which("kdotool"):  # KDE Wayland
        t = _run_text(["kdotool", "getactivewindow", "getwindowname"])
        if t:
            return t
    if os.environ.get("SWAYSOCK") and _which("swaymsg"):
        try:
            node = json.loads(_run_text(["swaymsg", "-t", "get_tree"]) or "{}")
            stack = [node]
            while stack:
                n = stack.pop()
                if n.get("focused"):
                    return str(n.get("name") or "")
                stack.extend(n.get("nodes", []) + n.get("floating_nodes", []))
        except (ValueError, AttributeError):
            pass
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and _which("hyprctl"):
        try:
            return str(json.loads(_run_text(["hyprctl", "activewindow", "-j"]) or "{}").get("title") or "")
        except ValueError:
            pass
    return ""  # e.g. GNOME Wayland forbids this; callers treat "" as "untrusted source"


_MAC_TITLE_SCRIPT = (
    'tell application "System Events"\n'
    '  set p to first application process whose frontmost is true\n'
    '  try\n'
    '    return (name of front window of p)\n'
    '  on error\n'
    '    return ""\n'
    '  end try\n'
    'end tell'
)


def _mac_foreground_title() -> str:
    # Needs Accessibility permission for the app running Python; "" if not granted.
    return _run_text(["osascript", "-e", _MAC_TITLE_SCRIPT], timeout=2.5)


def foreground_title() -> str:
    if IS_WIN:
        if not user32:
            return ""
        try:
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return ""
            n = user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            return buf.value
        except Exception:
            return ""
    try:
        return _mac_foreground_title() if IS_MAC else _linux_foreground_title()
    except Exception:
        return ""


def work_area(fallback: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    if user32:
        try:
            rect = wintypes.RECT()
            if user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):  # SPI_GETWORKAREA
                return rect.left, rect.top, rect.right, rect.bottom
        except Exception:
            pass
    if IS_MAC:  # keep clear of the menu bar and the Dock
        l, t, r, b = fallback
        return l, t + 28, r, b - 90
    if not IS_WIN:  # leave room for a typical Linux panel
        l, t, r, b = fallback
        return l, t + 32, r, b - 48
    return fallback


# ---- process / shell helpers ----
def popen_group_kwargs() -> dict:
    """Popen kwargs so the whole child tree can be killed (own session on POSIX)."""
    return {} if IS_WIN else {"start_new_session": True}


def venv_python(repo_dir: Path) -> Path:
    return repo_dir / ".venv" / ("Scripts" if IS_WIN else "bin") / ("python.exe" if IS_WIN else "python")


LMS_NAME = "lms.exe" if IS_WIN else "lms"


# === FENCE PARSING ===
_FENCE_LINE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")


def _parse_fence(line: str):
    """Return (marker, info) if `line` is a fence line, else None."""
    m = _FENCE_LINE.match(line.rstrip("\r\n"))
    if not m:
        return None
    marker, info = m.group(1), m.group(2).strip()
    if marker[0] == "`" and "`" in info:  # "```code```" inline, not a fence
        return None
    return marker, info


def _lang_from_info(info: str) -> str:
    token = info.strip().lstrip("{.").split()[0] if info.strip().lstrip("{.") else ""
    return token.rstrip("}").lower() or "text"


def extract_blocks(text: str) -> list[dict]:
    """Split text into fenced code blocks; preserves the code verbatim (line endings included)."""
    lines = text.splitlines(keepends=True)
    n = len(lines)
    blocks: list[dict] = []
    saw_fence = False
    i = 0
    while i < n:
        f = _parse_fence(lines[i])
        if f is None:
            i += 1
            continue
        saw_fence = True
        marker, info = f
        ch, size = marker[0], len(marker)

        if not info and not blocks:
            # A bare fence with code-looking text before it and no later fence is a
            # stray closing fence (the copy started in the middle of a block).
            before = "".join(lines[:i]).strip("\r\n")
            later_fences = any(_parse_fence(l) for l in lines[i + 1:])
            if before.strip() and not later_fences and _is_strong_code(before):
                blocks.append({"lang": "raw", "code": before})
                i += 1
                continue

        depth = 0
        body: list[str] = []
        j = i + 1
        while j < n:
            g = _parse_fence(lines[j])
            if g and g[0][0] == ch:
                gm, ginfo = g
                if not ginfo and len(gm) >= size:
                    if depth == 0:
                        break
                    if len(gm) == size:
                        depth -= 1
                elif ginfo and len(gm) == size:
                    depth += 1
            body.append(lines[j])
            j += 1
        code = "".join(body).strip("\r\n")  # keep indentation of the first line
        if code.strip():
            blocks.append({"lang": _lang_from_info(info), "code": code})
        i = j + 1  # unclosed fence: j == n, consumes the rest

    if blocks:
        return blocks
    cleaned = "".join(l for l in lines if not _parse_fence(l)) if saw_fence else text
    return [{"lang": "raw", "code": cleaned.strip("\r\n")}]


def has_fence(text: str) -> bool:
    return any(_parse_fence(l) for l in text.splitlines())


# === SNIPPET DETECTION ===
_VERBS = (
    "Get|Set|New|Remove|Out|Select|Write|Read|Invoke|Test|Copy|Move|Add|Import|Export|Start|Stop|"
    "Join|Split|Sort|Measure|Format|Clear|Rename|Compare|Resolve|ConvertTo|ConvertFrom"
)
_CMD_START = re.compile(
    r"^(?:"
    r"\$\w+\s*=|\$\w+\.\w+|@['\"]\s*$|"
    rf"(?:{_VERBS})-[A-Z]\w+(?:\s|$)|"
    r"(?:python3?|py|pytest|ruff|pip3?|uv|npm|npx|pwsh|powershell|git|lms)\s+[-\w./\\\"'].*|"
    r"cd\s+\S+|"
    r"import\s+[\w.]+(?:\s+as\s+\w+)?(?:\s*,\s*[\w.]+(?:\s+as\s+\w+)?)*\s*$|"
    r"from\s+[\w.]+\s+import\s+[\w.*,\s()]+$|"
    r"def\s+\w+\s*\(.*\)\s*(?:->.*)?:\s*$|class\s+\w+.*:\s*$|"
    r"\[IO\.File\]::|\[System\.\w+"
    r")"
)
STRONG_MARKERS = (
    "$code", "__run.py", "__ctx.py", "inspect_ctx.txt", "scripts.repo_map",
    "tests/run_all.py", "[IO.File]::", "Set-Clipboard",
)
OWN_OUTPUT_MARKERS = (
    "--- git diff --stat ---",
    "--- git status --short ---",
    "===== REPO MAP =====",
    "All relevant repository context is attached above.",
)
_CODE_CHARS = re.compile(r"[={}();|$\[\]<>\\]")


def _is_strong_code(code: str) -> bool:
    if any(m in code for m in STRONG_MARKERS):
        return True
    first = next((l for l in code.splitlines() if l.strip()), "").strip()
    return bool(first and _CMD_START.match(first))


def _loose_code_score(code: str) -> bool:
    """Used only when the copy came from a known source window (chat)."""
    lines = [l for l in code.splitlines() if l.strip()]
    if len(lines) < 2:
        return False
    codey = sum(1 for l in lines if _CODE_CHARS.search(l) or l.startswith(("    ", "\t")))
    prosey = sum(1 for l in lines if re.search(r"[.!?:]\s*$", l) and not _CODE_CHARS.search(l))
    return codey / len(lines) >= 0.6 and prosey / len(lines) < 0.5


def looks_like_snippet(raw: str, blocks: list[dict], known_source: bool = False) -> bool:
    s = raw.strip()
    if len(s) < 3:
        return False
    if s.startswith("Exit code:") or any(m in s for m in OWN_OUTPUT_MARKERS):
        return False
    if has_fence(raw):
        return True
    code = blocks[0]["code"]
    if _is_strong_code(code):
        return True
    return known_source and _loose_code_score(code)


PS_LANGS = {"powershell", "ps1", "pwsh", "ps", "posh", "shell", "sh", "bash", "cmd", "bat", "batch", "console", "terminal"}
PY_LANGS = {"python", "py", "python3", "py3"}
_PS_STRONG = re.compile(r"^\s*\$\w+\s*=|\[IO\.File\]::|\bSet-Content\b|\bWrite-Host\b|@['\"]\s*$", re.M)
_PY_LINE = re.compile(
    r"^\s*(?:import\s+\w|from\s+[\w.]+\s+import\s|def\s+\w+\s*\(|class\s+\w+|if\s+__name__|print\(|"
    r"with\s+open\(|try:\s*$|except\b.*:\s*$|elif\b.*:\s*$|else:\s*$|for\s+\w+\s+in\s.*:\s*$|"
    r"while\b.*:\s*$|assert\s|raise\s+\w|return\b|@\w+)"
)
_PS_LINE = re.compile(
    rf"^\s*(?:\$\w+|(?:{_VERBS})-[A-Z]\w+|@['\"]\s*$|['\"]@|\[[A-Za-z.]+\]::|&\s|\.\\|"
    r"python3?\s|py\s|git\s|pytest\b|ruff\b|pip3?\s|npm\s|cd\s|ls\b|dir\b|foreach\s*\(|param\s*\()"
)


def detect_runner(lang: str, code: str) -> str:
    """Deterministic runner choice. The LLM never decides how code is executed."""
    l = (lang or "").lower()
    if l in PY_LANGS:
        return "powershell" if _PS_STRONG.search(code) else "python"  # mis-tagged PS wrapper
    if l in PS_LANGS:
        return "powershell"
    if _PS_STRONG.search(code):
        return "powershell"
    lines = code.splitlines()
    py = sum(1 for ln in lines if _PY_LINE.match(ln))
    ps = sum(1 for ln in lines if _PS_LINE.match(ln))
    return "python" if py > ps else "powershell"


def fast_classify(blocks: list[dict]) -> dict | None:
    if len(blocks) != 1:
        return None
    code, lang = blocks[0]["code"], blocks[0]["lang"]
    runner = detect_runner(lang, code)
    nlines = code.count("\n") + 1

    def plan(kind, risk, summary):
        return {"kind": kind, "block_index": 0, "runner": runner, "risk": risk, "summary": summary}

    if "scripts.repo_map" in code and nlines <= 8 and "__run.py" not in code:
        return plan("repo_map", "low", "Generate repo_structure.txt")
    if ("inspect_ctx.txt" in code or "__ctx.py" in code) and "__run.py" not in code:
        return plan("inspect", "low", "Slice lines to inspect_ctx.txt")
    if "__run.py" in code or "tests/run_all.py" in code or "txt.count(" in code:
        return plan("patch", "medium", "Apply atomic patch & run tests")
    if lang in PS_LANGS or lang in PY_LANGS or _is_strong_code(code):
        label = "Python snippet" if runner == "python" else "PowerShell command"
        return plan("other", "low", f"Run {label}")
    return None


def _offline_fallback_plan(blocks: list[dict]) -> dict:
    """Deterministic block selection when LLM is offline."""
    for idx, b in enumerate(blocks):
        p = fast_classify([b])
        if p and p["kind"] in ("patch", "inspect", "repo_map"):
            return {**p, "block_index": idx}
    for idx, b in enumerate(blocks):
        if b["lang"] in PY_LANGS or b["lang"] in PS_LANGS:
            return {
                "kind": "other", "block_index": idx,
                "runner": detect_runner(b["lang"], b["code"]),
                "risk": "medium",
                "summary": f"Offline mode: selected block {idx + 1}/{len(blocks)}",
            }
    return {
        "kind": "other", "block_index": 0,
        "runner": detect_runner(blocks[0]["lang"], blocks[0]["code"]),
        "risk": "medium",
        "summary": f"Offline mode: using block 1/{len(blocks)}",
    }


# === DANGER CHECKS ===
DANGER_PATTERNS = [
    ("file deletion", r"\bRemove-Item\b|\brm\s+-|\brd\s+/s|\brmdir\s+/s|\bdel\s+/|\bos\.(?:remove|unlink|rmdir)\(|\bshutil\.rmtree\(|\.unlink\("),
    ("git discard/force", r"\bgit\s+(?:reset\s+--hard|clean\s+-[a-z]*f|checkout\s+--|restore\b|stash\s+(?:drop|clear)|branch\s+-D|push\b[^\n]*(?:--force|\s-f\b))"),
    ("network access", r"\bInvoke-WebRequest\b|\bInvoke-RestMethod\b|\bcurl\b|\bwget\b|\biwr\b|\birm\b|urllib\.request|\brequests\.(?:get|post)"),
    ("dynamic code execution", r"\bInvoke-Expression\b|\biex\b|-EncodedCommand|FromBase64String|\bexec\(|\beval\("),
    ("system change", r"\bsudo\b|\bmkfs\b|\bdd\s+if=|\b(?:chmod|chown)\s+-R\b|\blaunchctl\b|\bsystemctl\s+(?:stop|disable|mask)\b|Set-ExecutionPolicy|\breg\s+(?:add|delete)\b|\bnetsh\b|\bschtasks\b|\bsc\s+(?:delete|stop)\b|Stop-Computer|Restart-Computer|\bshutdown\b|\bformat\s+[a-z]:"),
]
_DANGER_RE = [(label, re.compile(rx, re.IGNORECASE)) for label, rx in DANGER_PATTERNS]


def find_dangers(code: str) -> list[str]:
    return [label for label, rx in _DANGER_RE if rx.search(code)]


def needs_danger_confirmation(warnings: list[str], enabled: bool = True) -> bool:
    """True only when risky patterns were found and confirmation is enabled."""
    return bool(warnings) and bool(enabled)


_PS_REPO_MAP_ALLOW_RE = re.compile(
    r"""^\s*(?:python3?|py)\s+-m\s+scripts\.repo_map"""
    r"""(?:\s*(?:;|\r?\n)\s*if\s*\(\s*\$LASTEXITCODE\s*-eq\s*0\s*\)\s*\{\s*"""
    r"""Get-Content\s+(?:-LiteralPath\s+|-Path\s+)?["']?repo_structure\.txt["']?(?:\s+-Raw|\s+-Encoding\s+UTF8)*\s*\|\s*Set-Clipboard"""
    r"""\s*;?\s*\})?\s*$""",
    re.IGNORECASE,
)

_PS_CTX_WRAPPER_RE = re.compile(
    r"""^\s*\$code\s*=\s*@'\r?\n(?P<py>.*?)\r?\n'@\s*(?:;|\r?\n)\s*"""
    r"""(?:\[IO\.File\]::WriteAllText\(\s*["'](?:\$PWD[/\\])?__ctx\.py["']\s*,\s*\$code"""
    r"""(?:\s*,\s*(?:\(New-Object\s+Text\.UTF8Encoding\s+\$false\)|\[Text\.UTF8Encoding\]::new\(\$false\)|\[Text\.Encoding\]::UTF8))?\s*\)|"""
    r"""Set-Content\s+(?:-[A-Za-z]+\s+\S+\s+)*["']?(?:\.\\)?__ctx\.py["']?\s+\$code)\s*(?:;|\r?\n)\s*"""
    r"""(?:python3?|py)\s+(?:-u\s+)?__ctx\.py\s*(?:;|\r?\n)\s*"""
    r"""if\s*\(\s*\$LASTEXITCODE\s*-eq\s*0\s*\)\s*\{\s*"""
    r"""Get-Content\s+(?:-LiteralPath\s+|-Path\s+)?["']?inspect_ctx\.txt["']?(?:\s+-Raw|\s+-Encoding\s+UTF8)*\s*\|\s*Set-Clipboard"""
    r"""(?:\s*(?:;|\r?\n)\s*Remove-Item\s+(?:-LiteralPath\s+|-Path\s+)?["']?(?:\.\\)?__ctx\.py["']?)?\s*;?\s*\}\s*$""",
    re.DOTALL | re.IGNORECASE,
)

_SAFE_INSPECT_MODULES = {
    "pathlib", "re", "json", "ast", "os", "os.path",
    "math", "collections", "itertools", "fnmatch", "textwrap", "difflib",
}
_SAFE_INSPECT_CALLS = {
    "Path", "print", "len", "range", "enumerate", "min", "max", "sorted", "reversed",
    "zip", "map", "filter", "any", "all", "sum", "abs", "round", "int", "float",
    "str", "bool", "list", "dict", "set", "tuple", "repr", "isinstance", "open",
}
_SAFE_INSPECT_ATTRS = {
    # pathlib / os.path / os read-only
    "Path", "read_text", "read_bytes", "write_text", "exists", "is_file", "is_dir",
    "iterdir", "glob", "rglob", "resolve", "relative_to", "suffix", "stem", "name",
    "parts", "parent", "parents", "stat", "st_size", "with_suffix", "as_posix", "match",
    "walk", "path", "relpath", "basename", "dirname", "splitext", "isfile", "isdir",
    "listdir", "scandir", "sep", "altsep", "curdir",
    # re / json / ast / math
    "compile", "search", "fullmatch", "findall", "finditer", "sub", "split",
    "IGNORECASE", "MULTILINE", "DOTALL", "I", "M", "S",
    "loads", "dumps", "parse", "FunctionDef", "AsyncFunctionDef", "ClassDef",
    "lineno", "end_lineno", "decorator_list", "body", "ceil", "floor",
    # str / list / dict / set / match helpers
    "splitlines", "strip", "lstrip", "rstrip", "lower", "upper", "startswith",
    "endswith", "find", "rfind", "index", "count", "replace", "join", "rsplit",
    "format", "encode", "decode", "append", "extend", "insert", "pop", "get",
    "items", "keys", "values", "add", "update", "sort", "copy", "clear",
    "group", "groups", "start", "end", "span",
}


def _is_path_inspect_ctx(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    if not (isinstance(node.func, ast.Name) and node.func.id == "Path"):
        return False
    if len(node.args) != 1 or node.keywords:
        return False
    arg0 = node.args[0]
    return isinstance(arg0, ast.Constant) and arg0.value == "inspect_ctx.txt"


def _is_safe_open_call(node: ast.Call) -> bool:
    if len(node.args) > 2:
        return False
    mode = "r"
    if len(node.args) == 2:
        if not isinstance(node.args[1], ast.Constant) or not isinstance(node.args[1].value, str):
            return False
        mode = node.args[1].value
    for kw in node.keywords:
        if kw.arg == "mode":
            if not isinstance(kw.value, ast.Constant) or not isinstance(kw.value.value, str):
                return False
            mode = kw.value.value
        elif kw.arg not in ("encoding", "errors", "newline"):
            return False
    return mode in ("r", "rt", "rb")


def _extract_safe_ctx_python(code: str, runner: str) -> str | None:
    if runner == "python":
        return code
    if runner == "powershell":
        m = _PS_CTX_WRAPPER_RE.match(code)
        if not m:
            return None
        py_body = m.group("py")
        if re.search(r"(?m)^'@", py_body):
            return None
        return py_body
    return None


def _is_safe_inspect_python_ast(py_code: str) -> bool:
    try:
        tree = ast.parse(py_code)
    except SyntaxError:
        return False

    local_fns = {
        n.name for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name not in _SAFE_INSPECT_CALLS
    }
    allowed_names = _SAFE_INSPECT_CALLS | local_fns

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in _SAFE_INSPECT_MODULES:
                    return False
        elif isinstance(node, ast.ImportFrom):
            if node.level != 0 or (node.module or "") not in _SAFE_INSPECT_MODULES:
                return False
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_") or node.attr not in _SAFE_INSPECT_ATTRS:
                return False
            if node.attr == "write_text" and not _is_path_inspect_ctx(node.value):
                return False
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name):
                if fn.id not in allowed_names:
                    return False
                if fn.id == "open" and not _is_safe_open_call(node):
                    return False
            elif isinstance(fn, ast.Attribute):
                if fn.attr.startswith("_") or fn.attr not in _SAFE_INSPECT_ATTRS:
                    return False
                if fn.attr == "write_text" and not _is_path_inspect_ctx(fn.value):
                    return False
            else:
                return False
    return True


def should_auto_run_inspect(
    plan: dict,
    code: str,
    from_watcher: bool,
    known_source: bool,
    repo_dir: Path,
) -> bool:
    """Strict allowlist: auto-run ONLY exact repo_map or AST-verified __ctx.py inspect scripts."""
    if not cfg_bool("auto_run_inspects", True):
        return False
    if not from_watcher or not known_source or not repo_dir.is_dir():
        return False
    if not [h for h in (CFG.get("source_title_hints") or []) if str(h).strip()]:
        return False
    kind = plan.get("kind")
    if kind not in ("inspect", "repo_map") or plan.get("risk") == "high":
        return False
    if kind == "repo_map":
        return bool(_PS_REPO_MAP_ALLOW_RE.match(code))
    py_body = _extract_safe_ctx_python(code, plan.get("runner", ""))
    if py_body is None:
        return False
    return _is_safe_inspect_python_ast(py_body)

# === LLM ===
CLASSIFY_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "snippet_classification",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["repo_map", "inspect", "patch", "other"]},
                "block_index": {"type": "integer"},
                "risk": {"type": "string", "enum": ["low", "medium", "high"]},
                "summary": {"type": "string"},
            },
            "required": ["kind", "block_index", "risk", "summary"],
            "additionalProperties": False,
        },
    },
}
SCOUT_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "ctx_scout_plan",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "targets": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "file": {"type": "string"},
                            "symbol": {"type": "string"},
                            "start": {"type": "integer"},
                            "end": {"type": "integer"},
                            "reason": {"type": "string"},
                        },
                        "required": ["file", "symbol", "start", "end", "reason"],
                        "additionalProperties": False,
                    },
                },
                "keywords": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
            "required": ["targets", "keywords"],
            "additionalProperties": False,
        },
    },
}
SCOUT_PROBE_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "ctx_scout_probe",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "goals": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "need": {"type": "string"},
                            "q": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["need", "q"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["goals"],
            "additionalProperties": False,
        },
    },
}
SCOUT_CURATE_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "ctx_scout_curate",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "reasoning": {"type": "string"},
                "pick_ids": {"type": "array", "items": {"type": "integer"}},
                "extra": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "file": {"type": "string"},
                            "symbol": {"type": "string"},
                        },
                        "required": ["file", "symbol"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["reasoning", "pick_ids", "extra"],
            "additionalProperties": False,
        },
    },
}
VALID_KINDS = {"repo_map", "inspect", "patch", "other"}
VALID_RISKS = {"low", "medium", "high"}


def normalize_plan(plan: dict, blocks: list[dict]) -> dict:
    """Validate whatever the LLM/fast path produced; runner is always chosen deterministically."""
    try:
        idx = int(plan.get("block_index", 0))
    except (TypeError, ValueError):
        idx = 0
    idx = min(max(idx, 0), len(blocks) - 1)
    code, lang = blocks[idx]["code"], blocks[idx]["lang"]
    kind = plan.get("kind") if plan.get("kind") in VALID_KINDS else "other"
    if kind == "repo_map" and "scripts.repo_map" not in code:
        kind = "other"
    if kind == "inspect" and "inspect_ctx.txt" not in code and "__ctx.py" not in code:
        kind = "other"
    risk = plan.get("risk") if plan.get("risk") in VALID_RISKS else "medium"
    summary = str(plan.get("summary") or "").strip()[:120] or "Run snippet"
    return {"kind": kind, "block_index": idx, "runner": detect_runner(lang, code), "risk": risk, "summary": summary}


def base_server_url() -> str:
    return re.split(r"/(?:api/)?v1/", CFG["llm_url"], maxsplit=1)[0]


def resolve_model_id() -> str:
    global _CACHED_MODEL_ID
    configured = (CFG.get("model") or "auto").strip()
    if configured.lower() != "auto":
        return configured
    if _CACHED_MODEL_ID:
        return _CACHED_MODEL_ID
    with urllib.request.urlopen(base_server_url() + "/v1/models", timeout=5) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    ids = [m["id"] for m in (data.get("data") or []) if "embed" not in m["id"].lower()]
    if not ids:
        raise RuntimeError("No chat model available in LM Studio (/v1/models is empty).")
    _CACHED_MODEL_ID = ids[0]
    logger.info("model=auto resolved to %s", _CACHED_MODEL_ID)
    return _CACHED_MODEL_ID


def _post_json(url: str, payload: dict, timeout: float = 60.0) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def call_local_llm(
    system_prompt: str,
    user_prompt: str,
    json_mode: bool = False,
    max_tokens: int | None = None,
    response_schema: dict | None = None,
    timeout: float = 60.0,
) -> tuple[str, str]:
    global _CACHED_MODEL_ID
    model_id = resolve_model_id()
    messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}]
    payload = {"model": model_id, "messages": messages, **CFG.get("llm_params", {})}
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    if json_mode:
        payload["response_format"] = response_schema or CLASSIFY_SCHEMA

    data, last_err = None, ""
    # Progressively drop parameters the server rejects with HTTP 400.
    for drop in ((), ("response_format",), ("response_format", "reasoning_effort")):
        if drop and not any(k in payload for k in drop):
            continue
        attempt = {k: v for k, v in payload.items() if k not in drop}
        try:
            data = _post_json(CFG["llm_url"], attempt, timeout=timeout)
            break
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code}: {e.read().decode('utf-8', errors='replace')[:300]}"
            logger.warning("LLM %s", last_err)
            err_l = last_err.lower()
            no_retry = any(k in err_l for k in ("unload", "context", "n_ctx", "token", "exceed", "too long", "not found"))
            if e.code != 400 or no_retry:
                raise RuntimeError(last_err) from e
        except urllib.error.URLError as e:
            _CACHED_MODEL_ID = None
            raise RuntimeError(f"LLM server unreachable: {e.reason}") from e
    if data is None:
        raise RuntimeError(last_err or "LLM request failed")

    text = (data["choices"][0]["message"].get("content") or "")
    if "<think>" in text:
        logger.warning("LLM output contained <think> block despite reasoning_effort=%r", CFG.get("llm_params", {}).get("reasoning_effort"))
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip(), model_id


def classify_snippet(raw_text: str, blocks: list[dict]) -> tuple[dict, str]:
    preview = "\n\n".join(f"[Block {i} | lang={b['lang']}]\n{b['code'][:1200]}" for i, b in enumerate(blocks))
    sys_prompt = (
        "Classify this code snippet for a Windows git repo. Reply with ONLY valid JSON:\n"
        '{"kind":"repo_map|inspect|patch|other","block_index":0,"risk":"low|medium|high","summary":"<12 words"}\n'
        "block_index = the block the user should run. kind rules: 'repo_map' ONLY if running scripts.repo_map; "
        "'inspect' if dumping lines to inspect_ctx.txt; 'patch' if modifying files or running __run.py; otherwise 'other'."
    )
    content, model_id = call_local_llm(sys_prompt, f"Context:\n{raw_text[:600]}\n\nBlocks:\n{preview}", json_mode=True)
    match = re.search(r"\{.*\}", content, re.DOTALL)
    if not match:
        raise ValueError(f"Expected JSON, got: {content[:120]}")
    return json.loads(match.group(0)), model_id


def triage_failure(output: str) -> str:
    try:
        msg, _ = call_local_llm(
            "Summarize the root cause of this command/test failure in one concise sentence.",
            output[-2500:], json_mode=False,
        )
        return msg
    except Exception:
        logger.exception("triage_failure failed")
        return ""


# === CTX SCOUT (multi-language indexing + 2-pass Think -> Probe -> Pick IDs -> Slice) ===
CTX_SKIP = {
    ".git", "__pycache__", "node_modules", ".venv", "venv", "backups", "workspaces", "fonts",
    "target", "dist", "build", "out", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", "coverage",
}
CTX_EXT = {
    ".py", ".js", ".mjs", ".ts", ".tsx", ".jsx",
    ".html", ".css", ".json", ".md", ".txt",
    ".sql", ".yaml", ".yml", ".toml", ".ps1", ".cmd",
}
_CTX_IGNORE_NAMES = {
    "inspect_ctx.txt", "__ctx.py", "repo_structure.txt", "repo_cycle.log",
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
}

_SECRET_EXACT_NAMES = {
    ".npmrc", ".pypirc", ".netrc", ".htpasswd",
    "id_rsa", "id_ed25519", "id_dsa", "id_ecdsa",
}
_SECRET_EXTS = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".der")
_SECRET_KEY_WORDS = (
    r"api[_-]?key|secret[_-]?key|access[_-]?key|client[_-]?secret|"
    r"auth[_-]?token|access[_-]?token|refresh[_-]?token|bearer[_-]?token|"
    r"private[_-]?key|password|passwd|secret|token|apikey|connection[_-]?string"
)
_REDACT_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,}|gh[pousr]_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[0-9A-Za-z-]{10,}|hf_[A-Za-z0-9]{20,})\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"(?i)(\bBearer\s+)[A-Za-z0-9._~+/=-]{12,}"), r"\1[REDACTED]"),
    (re.compile(rf"""(?i)(["']?[A-Za-z0-9_.-]*(?:{_SECRET_KEY_WORDS})["']?\s*[:=]\s*)(["'])((?:\\.|(?!\2).){{5,}})\2"""), r"\1\2[REDACTED]\2"),
    (re.compile(rf"(?im)^([ \t]*[A-Za-z0-9_.-]*(?:{_SECRET_KEY_WORDS})\s*[:=]\s*)([^\s\"'#`\[\]{{}}(),;]{{5,}})([ \t]*(?:#.*)?)$"), r"\1[REDACTED]\3"),
]


def _is_secret_file(filename: str) -> bool:
    fl = filename.strip().lower()
    if not fl:
        return False
    if fl in _SECRET_EXACT_NAMES or fl.startswith(".env"):
        return True
    if fl.startswith(("id_rsa.", "id_ed25519.", "id_dsa.", "id_ecdsa.")):
        return True
    if fl.endswith(_SECRET_EXTS):
        return True
    if "secret" in fl or "credential" in fl:
        return True
    return False


def redact_secrets(text: str) -> str:
    """Redact inline API keys, tokens, private keys, and password values from context text."""
    out = text
    for rx, repl in _REDACT_PATTERNS:
        out = rx.sub(repl, out)
    return out
CTX_MAXF, CTX_MAXTOT, CTX_WIN, CTX_MAXSPAN = 500_000, 200_000, 15, 200
_GENERIC_KW = {
    "get", "set", "data", "item", "items", "self", "cls", "true", "false", "none", "null", "undefined",
    "return", "import", "from", "const", "let", "var", "function", "async", "await", "class",
    "the", "and", "for", "with", "this", "that", "into", "when", "they", "them",
    "dont", "doesnt", "should", "shouldnt", "cannot", "cant", "could", "would",
    "fix", "bug", "bugs", "issue", "issues", "rule", "rules", "logic", "system",
    "object", "objects", "file", "files", "code", "error", "same", "other", "all",
}
_TARGET_MAX_LINES = 600
_DEFAULT_WHOLE_LINES = 160

_JS_CONTROL_KW = {
    "if", "for", "while", "switch", "catch", "else", "try", "do", "with",
    "return", "throw", "new", "typeof", "delete", "void", "await", "case", "default",
}
_JS_BANNER = re.compile(r"^\s*(?://|/\*)\s*(?:={3,}|-{3,})\s*([^=*/-]+?)\s*(?:={3,}|-{3,})?\s*(?:\*/)?\s*$")
_JS_DECL_FN = re.compile(r"^(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)\s*\(")
_JS_DECL_CLASS = re.compile(r"^(?:export\s+(?:default\s+)?)?class\s+([A-Za-z_$][\w$]*)\b")
_JS_DECL_VAR_FN = re.compile(
    r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*"
    r"(?:async\s+)?(?:function\b|\([^)]*\)\s*=>|[A-Za-z_$][\w$]*\s*=>)"
)
_JS_DECL_PROP_FN = re.compile(
    r"^(?:static\s+|get\s+|set\s+|async\s+)*([A-Za-z_$][\w$]*)\s*"
    r"(?::\s*(?:async\s+)?(?:function\b|\(.*\)\s*=>|[A-Za-z_$][\w$]*\s*=>)|\(.*\)\s*\{)"
)
_CSS_BANNER = re.compile(r"^\s*/\*\s*(?:={3,}|-{3,})\s*([^*]+?)\s*(?:={3,}|-{3,})?\s*\*/\s*$")
_HTML_BANNER = re.compile(r"^\s*<!--\s*(?:={2,}|-{2,})?\s*([^-]+?)\s*(?:={2,}|-{2,})?\s*-->\s*$")
_HTML_BLOCK_TAG = re.compile(r"<(script|style)\b", re.I)
_HTML_ID = re.compile(r"""<(script|style|section|main|header|footer|form|dialog|template|div)\b[^>]*\bid=["']([^"']+)["']""", re.I)


def _js_lex_line(line: str, state: dict) -> tuple[str, int, int]:
    """Strip comments/strings/regexes from a JS/TS line and track brace depth accurately."""
    depth_before = state["depth"]
    out: list[str] = []
    n = len(line)
    i = 0
    quote: str | None = None
    in_regex = False
    regex_class = False
    last_sig = state["last_sig"]
    regex_prev_chars = set("(=,:;[!&|?{}~^+-*%")

    while i < n:
        ch = line[i]
        nxt = line[i + 1] if i + 1 < n else ""

        if state["in_block_comment"]:
            if ch == "*" and nxt == "/":
                state["in_block_comment"] = False
                i += 2
                continue
            i += 1
            continue

        if state["in_template"] and state["tpl_expr_depth"] == 0:
            if ch == "\\":
                i += 2
                continue
            if ch == "$" and nxt == "{":
                state["tpl_expr_depth"] = 1
                out.append("  ")
                i += 2
                continue
            if ch == "`":
                state["in_template"] = False
                out.append("`")
                last_sig = "`"
                i += 1
                continue
            i += 1
            continue

        if quote is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                out.append(quote)
                last_sig = quote
                quote = None
            i += 1
            continue

        if in_regex:
            if ch == "\\":
                i += 2
                continue
            if ch == "[":
                regex_class = True
            elif ch == "]" and regex_class:
                regex_class = False
            elif ch == "/" and not regex_class:
                in_regex = False
                last_sig = "/"
            i += 1
            continue

        if ch == "/" and nxt == "/":
            break
        if ch == "/" and nxt == "*":
            state["in_block_comment"] = True
            i += 2
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "`":
            state["in_template"] = True
            out.append("`")
            i += 1
            continue
        if ch == "/" and nxt != ">" and last_sig != "<" and (last_sig == "" or last_sig in regex_prev_chars):
            in_regex = True
            regex_class = False
            i += 1
            continue

        if ch == "{":
            if state["in_template"] and state["tpl_expr_depth"] > 0:
                state["tpl_expr_depth"] += 1
            else:
                state["depth"] += 1
        elif ch == "}":
            if state["in_template"] and state["tpl_expr_depth"] > 0:
                state["tpl_expr_depth"] -= 1
                if state["tpl_expr_depth"] == 0:
                    out.append(" ")
                    i += 1
                    continue
            elif state["depth"] > 0:
                state["depth"] -= 1

        out.append(ch)
        if not ch.isspace():
            last_sig = ch
        i += 1

    state["last_sig"] = last_sig
    return "".join(out).strip(), depth_before, state["depth"]


def _match_js_header(header: str) -> tuple[str, bool] | None:
    s = header.strip()
    if not s or s.startswith(("return ", "throw ", "if ", "if(", "for ", "for(", "while ", "while(", "switch ", "catch ")):
        return None
    for rx, is_cls in ((_JS_DECL_CLASS, True), (_JS_DECL_FN, False), (_JS_DECL_VAR_FN, False), (_JS_DECL_PROP_FN, False)):
        m = rx.match(s)
        if m:
            name = m.group(1)
            if name not in _JS_CONTROL_KW:
                return name, is_cls
    return None


def _scan_js_symbols(lines: list[str]) -> tuple[list[tuple[int, int]], list[tuple[str, tuple[int, int]]], list[str]]:
    """Scan JS/TS files for functions, classes, methods, arrow handlers, and section banners."""
    state = {"in_block_comment": False, "in_template": False, "tpl_expr_depth": 0, "depth": 0, "last_sig": ""}
    clean_lines: list[str] = []
    stack: list[tuple[str, int, int, bool]] = []  # (name, start_ln, open_depth, is_class)
    raw_items: list[tuple[int, int, str, int, bool]] = []  # (start, end, name, indent_lvl, is_banner)

    for idx, raw_ln in enumerate(lines):
        lineno = idx + 1
        b_m = _JS_BANNER.match(raw_ln)
        if b_m and not state["in_block_comment"] and not state["in_template"]:
            label = b_m.group(1).strip()
            if len(label) >= 3:
                raw_items.append((lineno, lineno, f"[{label}]", 0, True))

        clean, d_before, d_after = _js_lex_line(raw_ln, state)
        clean_lines.append(clean)

        if d_after > d_before and d_before <= 3:
            matched = _match_js_header(clean)
            start_ln = lineno
            if matched is None and idx > 0 and clean.lstrip().startswith((")", "=>", "{")):
                for k in range(idx - 1, max(-1, idx - 5), -1):
                    prev = clean_lines[k]
                    if not prev or prev.endswith((";", "}", "{")):
                        break
                    joined = " ".join(clean_lines[k:idx + 1])
                    matched = _match_js_header(joined)
                    if matched is not None:
                        start_ln = k + 1
                        break
            if matched is not None:
                name, is_cls = matched
                parent_cls = next((s[0] for s in reversed(stack) if s[3]), None)
                display_name = f"{parent_cls}.{name}" if (parent_cls and not is_cls) else name
                stack.append((display_name, start_ln, d_before, is_cls))
        elif d_after == d_before and d_before <= 2 and "{" in clean and "}" in clean:
            matched = _match_js_header(clean)
            if matched is not None:
                name, _ = matched
                parent_cls = next((s[0] for s in reversed(stack) if s[3]), None)
                display_name = f"{parent_cls}.{name}" if parent_cls else name
                raw_items.append((lineno, lineno, display_name, 1 if parent_cls else 0, False))

        while stack and d_after <= stack[-1][2]:
            name, start_ln, _, _is_cls = stack.pop()
            raw_items.append((start_ln, lineno, name, 1 if "." in name else 0, False))

    n_lines = len(lines)
    while stack:
        name, start_ln, _, _ = stack.pop()
        raw_items.append((start_ln, n_lines, name, 1 if "." in name else 0, False))

    raw_items.sort(key=lambda x: (x[0], -x[1]))
    spans: list[tuple[int, int]] = []
    symbols: list[tuple[str, tuple[int, int]]] = []
    map_rows: list[str] = []
    for s, e, name, indent_lvl, is_banner in raw_items:
        pad = "      " if indent_lvl else "    "
        if is_banner:
            map_rows.append(f"{pad}L{s}: {name}")
            continue
        spans.append((s, e))
        symbols.append((name, (s, e)))
        map_rows.append(f"{pad}L{s}-{e}: {name}")
    return spans, symbols, map_rows


def _scan_css_symbols(lines: list[str]) -> tuple[list[tuple[int, int]], list[tuple[str, tuple[int, int]]], list[str]]:
    spans: list[tuple[int, int]] = []
    symbols: list[tuple[str, tuple[int, int]]] = []
    map_rows: list[str] = []
    depth = 0
    cur_sel: tuple[str, int] | None = None
    for idx, raw in enumerate(lines):
        ln = idx + 1
        bm = _CSS_BANNER.match(raw)
        if bm:
            map_rows.append(f"    L{ln}: [{bm.group(1).strip()}]")
        s = re.sub(r"/\*.*?\*/", "", raw).strip()
        if not s:
            continue
        opens = s.count("{")
        closes = s.count("}")
        if depth == 0 and opens > 0:
            sel = s.split("{", 1)[0].strip()[:60]
            if sel:
                if closes >= opens:
                    spans.append((ln, ln))
                    symbols.append((sel, (ln, ln)))
                    map_rows.append(f"    L{ln}-{ln}: {sel}")
                else:
                    cur_sel = (sel, ln)
        depth = max(0, depth + opens - closes)
        if cur_sel and depth == 0:
            sel, sln = cur_sel
            spans.append((sln, ln))
            symbols.append((sel, (sln, ln)))
            map_rows.append(f"    L{sln}-{ln}: {sel}")
            cur_sel = None
    return spans, symbols, map_rows


def _scan_html_symbols(lines: list[str]) -> tuple[list[tuple[int, int]], list[tuple[str, tuple[int, int]]], list[str]]:
    spans: list[tuple[int, int]] = []
    symbols: list[tuple[str, tuple[int, int]]] = []
    map_rows: list[str] = []
    block_start: tuple[str, int] | None = None
    for idx, raw in enumerate(lines):
        ln = idx + 1
        bm = _HTML_BANNER.match(raw)
        if bm and len(bm.group(1).strip()) >= 3:
            map_rows.append(f"    L{ln}: [{bm.group(1).strip()[:50]}]")
        if block_start:
            tag, sln = block_start
            if f"</{tag}>" in raw.lower():
                spans.append((sln, ln))
                symbols.append((tag, (sln, ln)))
                map_rows.append(f"    L{sln}-{ln}: <{tag}>")
                block_start = None
            continue
        m_id = _HTML_ID.search(raw)
        if m_id:
            tag, elem_id = m_id.group(1).lower(), m_id.group(2)
            label = f"#{elem_id}"
            spans.append((ln, min(len(lines), ln + 30)))
            symbols.append((label, (ln, min(len(lines), ln + 30))))
            symbols.append((elem_id, (ln, min(len(lines), ln + 30))))
            map_rows.append(f"    L{ln}: <{tag} id={elem_id}>")
        m_blk = _HTML_BLOCK_TAG.search(raw)
        if m_blk:
            tag = m_blk.group(1).lower()
            if f"</{tag}>" not in raw.lower():
                block_start = (tag, ln)
    return spans, symbols, map_rows


def _merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not ranges:
        return []
    merged: list[tuple[int, int]] = []
    for a, b in sorted(ranges):
        if merged and a <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
        else:
            merged.append((a, b))
    return merged


def _subtract_ranges(ranges: list[tuple[int, int]], covered: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not ranges or not covered:
        return ranges
    out: list[tuple[int, int]] = []
    cov = _merge_ranges(covered)
    for a, b in ranges:
        cur_a, cur_b = a, b
        for ca, cb in cov:
            if cb < cur_a:
                continue
            if ca > cur_b:
                break
            if ca > cur_a:
                out.append((cur_a, ca - 1))
            cur_a = cb + 1
            if cur_a > cur_b:
                break
        if cur_a <= cur_b:
            out.append((cur_a, cur_b))
    return out


def _resolve_target_entry(file_ref: str, file_index: dict[str, dict]) -> dict | None:
    ref = str(file_ref or "").strip().strip("\"'`").replace("\\", "/")
    while ref.startswith("./"):
        ref = ref[2:]
    if not ref:
        return None
    if ref in file_index:
        return file_index[ref]
    ref_l = ref.lower()
    for k, entry in file_index.items():
        if k.lower() == ref_l:
            return entry
    suffix_matches = [entry for k, entry in file_index.items() if k.lower().endswith("/" + ref_l) or Path(k).name.lower() == ref_l]
    if len(suffix_matches) == 1:
        return suffix_matches[0]
    return None


def _ranges_for_target(target: dict, entry: dict) -> list[tuple[int, int]]:
    lines = entry["lines"]
    n = len(lines)
    if n == 0:
        return []
    try:
        start = int(target.get("start") or 0)
    except (TypeError, ValueError):
        start = 0
    try:
        end = int(target.get("end") or 0)
    except (TypeError, ValueError):
        end = 0
    symbol = str(target.get("symbol") or "").strip()

    if start > 0:
        a = max(1, min(start, n))
        b = max(a, min(end, n)) if end >= start else min(n, a + 80)
        if b - a + 1 > _TARGET_MAX_LINES:
            b = a + _TARGET_MAX_LINES - 1
        return [(a, b)]

    if symbol:
        sym_l = symbol.lower()
        exact = [sp for name, sp in entry["symbols"] if name == symbol]
        if not exact:
            exact = [sp for name, sp in entry["symbols"] if name.lower() == sym_l]
        if not exact:
            exact = [sp for name, sp in entry["symbols"] if name.lower().endswith("." + sym_l)]
        if exact:
            clamped = []
            for s, e in exact:
                a, b = max(1, s), min(n, e)
                if b - a + 1 > _TARGET_MAX_LINES:
                    b = a + _TARGET_MAX_LINES - 1
                clamped.append((a, b))
            return _merge_ranges(clamped)
        hits = [i for i, ln in enumerate(lines, 1) if sym_l in ln.lower()]
        if hits:
            return _merge_ranges([(max(1, h - CTX_WIN), min(n, h + CTX_WIN)) for h in hits[:8]])

    b = min(n, _TARGET_MAX_LINES if n <= _TARGET_MAX_LINES else _DEFAULT_WHOLE_LINES)
    return [(1, b)]


def scan_repo(repo_dir: Path) -> tuple[str, dict[str, dict]]:
    """Walk repo_dir once and build (repo_map, file_index) using only needed CTX_EXT files."""
    rows: list[str] = []
    file_index: dict[str, dict] = {}

    for root_dir, dirs, files in os.walk(repo_dir):
        dirs[:] = sorted(
            d for d in dirs
            if d not in CTX_SKIP and not d.startswith(".") and not d.startswith("_test_")
        )
        dir_rows: list[str] = []
        for f in sorted(files):
            fl = f.lower()
            if (
                f in _CTX_IGNORE_NAMES
                or f.startswith("_test_")
                or fl.endswith((".min.js", ".min.css", ".map"))
                or _is_secret_file(f)
            ):
                continue
            p = Path(root_dir) / f
            ext = p.suffix.lower()
            if ext not in CTX_EXT:
                continue
            try:
                sz = p.stat().st_size
            except OSError:
                continue
            if sz > CTX_MAXF:
                continue

            txt = p.read_text(encoding="utf-8-sig", errors="ignore")
            lines = txt.splitlines()
            rel = os.path.relpath(p, repo_dir)
            rel_key = rel.replace("\\", "/")
            dir_rows.append("  %s (%dL)" % (f, len(lines)))
            spans: list[tuple[int, int]] = []
            symbols: list[tuple[str, tuple[int, int]]] = []
            if ext == ".py":
                try:
                    for n in ast.parse(txt).body:
                        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                            s = min([n.lineno] + [d.lineno for d in n.decorator_list])
                            dir_rows.append("    L%d-%d: %s" % (s, n.end_lineno, n.name))
                            spans.append((s, n.end_lineno))
                            symbols.append((n.name, (s, n.end_lineno)))
                            if isinstance(n, ast.ClassDef):
                                for m in n.body:
                                    if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                                        ms = min([m.lineno] + [d.lineno for d in m.decorator_list])
                                        dir_rows.append("      L%d-%d: %s" % (ms, m.end_lineno, m.name))
                                        spans.append((ms, m.end_lineno))
                                        symbols.append((f"{n.name}.{m.name}", (ms, m.end_lineno)))
                except Exception as e:
                    dir_rows.append("    !parse_error: %s" % e)
            elif ext in (".js", ".mjs", ".ts", ".tsx", ".jsx"):
                spans, symbols, map_rows = _scan_js_symbols(lines)
                dir_rows.extend(map_rows[:140])
                if len(map_rows) > 140:
                    dir_rows.append(f"    ... ({len(map_rows) - 140} more JS symbols)")
            elif ext == ".css":
                spans, symbols, map_rows = _scan_css_symbols(lines)
                dir_rows.extend(map_rows[:80])
            elif ext == ".html":
                spans, symbols, map_rows = _scan_html_symbols(lines)
                dir_rows.extend(map_rows[:80])

            file_index[rel_key] = {
                "rel": rel,
                "key": rel_key,
                "ext": ext,
                "lines": lines,
                "spans": spans,
                "symbols": symbols,
            }

        if dir_rows:
            rows.append("\n[%s]" % os.path.relpath(root_dir, repo_dir))
            rows.extend(dir_rows)

    return "\n".join(rows), file_index


def build_ctx_map_and_dump(
    repo_dir: Path,
    keywords: list[str] | None = None,
    targets: list[dict] | None = None,
    file_index: dict[str, dict] | None = None,
    repo_map: str | None = None,
    scout_notes: str = "",
    include_header: bool = True,
) -> tuple[str, str, int]:
    """Build the repo map and deterministically fetch requested targets/keyword slices.

    If both `keywords` and `targets` are None/empty, returns (repo_map, "", 0).
    Otherwise writes `inspect_ctx.txt` and returns (repo_map, full_ctx, block_count).
    """
    keys = [k.lower() for k in (keywords or []) if str(k).strip()]
    clean_targets = _clean_targets(targets or [])
    if file_index is None or repo_map is None:
        repo_map, file_index = scan_repo(repo_dir)

    if not keys and not clean_targets:
        return repo_map, "", 0

    dumps, total, truncated = [], 0, False
    manifest_lines: list[str] = []
    target_ranges_by_key: dict[str, list[tuple[int, int]]] = {}
    for t in clean_targets:
        entry = _resolve_target_entry(t["file"], file_index)
        if entry is None:
            manifest_lines.append(f"- [not found] {t['file']}" + (f" ({t['symbol']})" if t["symbol"] else ""))
            continue
        tranges = _ranges_for_target(t, entry)
        if not tranges:
            continue
        target_ranges_by_key.setdefault(entry["key"], []).extend(tranges)
        span_txt = ", ".join(f"L{a}-{b}" for a, b in tranges)
        sym_txt = f" ({t['symbol']})" if t["symbol"] else ""
        rsn_txt = f" - {t['reason']}" if t["reason"] else ""
        manifest_lines.append(f"- {entry['rel']} {span_txt}{sym_txt}{rsn_txt}")

    covered_by_key: dict[str, list[tuple[int, int]]] = {}
    for key, raw_ranges in target_ranges_by_key.items():
        if truncated:
            break
        entry = file_index[key]
        lines = entry["lines"]
        merged = _merge_ranges(raw_ranges)
        covered_by_key[key] = merged
        for a, b in merged:
            block = redact_secrets("\n".join("%d: %s" % (i, lines[i - 1]) for i in range(a, b + 1)))
            if total + len(block) > CTX_MAXTOT:
                dumps.append("### TRUNCATED: size cap hit, ask for narrower targets")
                truncated = True
                break
            total += len(block)
            dumps.append("### %s L%d-%d\n%s" % (entry["rel"], a, b, block))

    if keys and not truncated:
        for entry in file_index.values():
            if truncated:
                break
            lines, spans = entry["lines"], entry["spans"]
            hits = [i for i, ln in enumerate(lines, 1) if any(k in ln.lower() for k in keys)]
            if not hits:
                continue
            ranges: list[tuple[int, int]] = []
            for h in hits:
                inside = [sp for sp in spans if sp[0] <= h <= sp[1] and sp[1] - sp[0] < CTX_MAXSPAN]
                ranges.append(
                    min(inside, key=lambda sp: sp[1] - sp[0])
                    if inside
                    else (max(1, h - CTX_WIN), min(len(lines), h + CTX_WIN))
                )
            merged = _subtract_ranges(_merge_ranges(ranges), covered_by_key.get(entry["key"], []))
            for a, b in merged:
                block = redact_secrets("\n".join("%d: %s" % (i, lines[i - 1]) for i in range(a, b + 1)))
                if total + len(block) > CTX_MAXTOT:
                    dumps.append("### TRUNCATED: size cap hit, ask for narrower keywords")
                    truncated = True
                    break
                total += len(block)
                dumps.append("### %s L%d-%d\n%s" % (entry["rel"], a, b, block))

    manifest_parts = []
    if manifest_lines:
        manifest_parts.append("\n".join(manifest_lines))
    if keys:
        manifest_parts.append(f"Keywords: {keys}")
    manifest_txt = "\n".join(manifest_parts) if manifest_parts else "(none)"

    sections: list[str] = []
    if include_header:
        ag = repo_dir / "AGENTS.md"
        if ag.exists():
            raw_ag = ag.read_text(encoding="utf-8-sig", errors="ignore")
            if len(raw_ag) > 30_000:
                agtxt = raw_ag[:30_000] + f"\n... [AGENTS.md truncated at 30,000/{len(raw_ag):,} chars]"
            else:
                agtxt = raw_ag
        else:
            agtxt = "(no AGENTS.md)"
        sections.append("===== AGENTS.md =====\n" + agtxt)
        sections.append("===== REPO MAP =====\n" + repo_map)
    if scout_notes.strip():
        sections.append("===== SCOUT REASONING =====\n" + scout_notes.strip())
    sections.append("===== NECESSARY CODE LIST =====\n" + manifest_txt)
    sections.append("===== FETCHED CODE =====\n\n" + "\n\n".join(dumps))

    out = "\n\n".join(sections) + "\n"
    (repo_dir / "inspect_ctx.txt").write_text(out, encoding="utf-8")
    return repo_map, out, len(dumps)


def generate_repo_map_text(repo_dir: Path, include_agents: bool = True) -> tuple[str, int]:
    """Scan repo_dir offline (no LLM needed) and return (formatted_text, file_count)."""
    if not repo_dir.is_dir():
        raise ValueError(f"repo_dir does not exist: {repo_dir}")
    repo_map, file_index = scan_repo(repo_dir)
    sections: list[str] = []
    if include_agents:
        ag = repo_dir / "AGENTS.md"
        if ag.is_file():
            raw_ag = ag.read_text(encoding="utf-8-sig", errors="ignore")
            if len(raw_ag) > 30_000:
                agtxt = raw_ag[:30_000] + f"\n... [AGENTS.md truncated at 30,000/{len(raw_ag):,} chars]"
            else:
                agtxt = raw_ag
            sections.append("===== AGENTS.md =====\n" + redact_secrets(agtxt))
    sections.append("===== REPO MAP =====\n" + repo_map)
    return "\n\n".join(sections) + "\n", len(file_index)


def _clean_keywords(raw_kws: list[str], limit: int = 28) -> list[str]:
    seen, out = set(), []
    for kw in raw_kws:
        k = str(kw).strip().strip("\"'`")
        kl = k.lower()
        if len(k) < 2 or kl in _GENERIC_KW or kl in seen:
            continue
        seen.add(kl)
        out.append(k)
        if len(out) >= limit:
            break
    return out


def _clean_targets(raw_targets: list, limit: int = 20) -> list[dict]:
    seen: set[tuple[str, str, int, int]] = set()
    out: list[dict] = []
    for item in raw_targets:
        if not isinstance(item, dict):
            continue
        f = str(item.get("file") or item.get("path") or "").strip().strip("\"'`")
        if not f:
            continue
        sym = str(item.get("symbol") or "").strip()
        try:
            start = max(0, int(item.get("start") or 0))
        except (TypeError, ValueError):
            start = 0
        try:
            end = max(0, int(item.get("end") or 0))
        except (TypeError, ValueError):
            end = 0
        reason = str(item.get("reason") or "").strip()[:140]
        key = (f.replace("\\", "/").lower(), sym.lower(), start, end)
        if key in seen:
            continue
        seen.add(key)
        out.append({"file": f, "symbol": sym, "start": start, "end": end, "reason": reason})
        if len(out) >= limit:
            break
    return out


def _fallback_targets_from_map(task: str, repo_map: str, tokens: list[str]) -> list[dict]:
    """Deterministic fallback: pick files in repo_map whose name/symbols match task tokens."""
    tok_l = [t.lower() for t in tokens if len(t) >= 3]
    if not tok_l:
        return []
    cur_dir = "."
    matches: list[dict] = []
    for ln in repo_map.splitlines():
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            cur_dir = s[1:-1]
        elif ln.startswith("  ") and not ln.startswith("    ") and "(" in s:
            fname = s.split(" (", 1)[0].strip()
            fl = fname.lower()
            if any(t in fl for t in tok_l):
                rel = fname if cur_dir == "." else f"{cur_dir}/{fname}"
                matches.append({"file": rel, "symbol": "", "start": 0, "end": 0, "reason": "filename match"})
    return _clean_targets(matches, limit=10)


def _prompt_char_budget() -> int:
    ctx_len = int(CFG.get("context_length", 12288) or 12288)
    return min(24_000, max(5_000, int(ctx_len * 0.95)))


def _file_only_repo_map(repo_map: str, max_chars: int = 5000) -> str:
    """Compact file tree (dirs + filenames only) for fast Stage-1 query planning."""
    lines = [ln for ln in repo_map.splitlines() if not ln.startswith("    ")]
    res = "\n".join(lines)
    return res[:max_chars] if len(res) > max_chars else res


def _compact_repo_map(repo_map: str, max_chars: int, priority_files: set[str] | None = None) -> str:
    """Keep all filenames visible while trimming deep symbol lines only if map exceeds max_chars."""
    if len(repo_map) <= max_chars:
        return repo_map
    prio = {p.lower() for p in (priority_files or set())}
    out: list[str] = []
    cur_dir = "."
    cur_file = ""
    sym_count = 0
    for ln in repo_map.splitlines():
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            cur_dir = s[1:-1]
            out.append(ln)
        elif ln.startswith("  ") and not ln.startswith("    "):
            fname = s.split(" (", 1)[0].strip()
            rel = fname if cur_dir == "." else f"{cur_dir}/{fname}"
            cur_file = rel.replace("\\", "/").lower()
            sym_count = 0
            out.append(ln)
        elif ln.startswith("    "):
            sym_count += 1
            limit = 60 if (cur_file in prio or any(p in cur_file for p in prio)) else 8
            if sym_count <= limit:
                out.append(ln)
            elif sym_count == limit + 1 and limit > 0:
                out.append("    ...")
        else:
            out.append(ln)
    res = "\n".join(out)
    return res[:max_chars] if len(res) > max_chars else res


def _split_task_goals_fallback(task: str) -> list[dict]:
    parts = [p.strip() for p in re.split(r"[\r\n;]+|,\s+(?=[a-zA-Z]{3,}\s)", task) if p.strip()]
    if not parts:
        parts = [task.strip()]
    goals = []
    for p in parts[:8]:
        toks = _clean_keywords(re.findall(r"[A-Za-z0-9_.-]{3,}", p), limit=8)
        goals.append({
            "symptom": p[:160],
            "queries": toks or [p[:25]],
        })
    return goals


def _symbol_outline_for_p1(repo_map: str, file_index: dict[str, dict] | None = None, max_chars: int = 5500) -> str:
    """Compact .py/.js symbol-name directory for Stage 1 without CSS/HTML or line-number bloat."""
    if not file_index:
        return _file_only_repo_map(repo_map, max_chars)
    by_dir: dict[str, list[str]] = {}
    for entry in file_index.values():
        rel = entry["key"]
        d = rel.rsplit("/", 1)[0] if "/" in rel else "."
        fname = rel.rsplit("/", 1)[-1]
        ext = entry.get("ext") or Path(fname).suffix.lower()
        if ext in (".py", ".js", ".mjs", ".ts", ".tsx", ".jsx") and entry["symbols"]:
            seen = set()
            names = []
            for sname, _ in entry["symbols"]:
                short = sname.rsplit(".", 1)[-1]
                if short not in seen:
                    seen.add(short)
                    names.append(short)
            line = f"  {fname}: {', '.join(names[:85])}"
        else:
            line = f"  {fname}"
        by_dir.setdefault(d, []).append(line)
    rows = []
    for d in sorted(by_dir):
        rows.append(f"[{d}]")
        rows.extend(by_dir[d])
    res = "\n".join(rows)
    return res[:max_chars] if len(res) > max_chars else res


def _scout_probe_plan(
    task: str,
    repo_map: str,
    file_index: dict[str, dict] | None = None,
) -> tuple[list[dict], str]:
    """Pass 1: Split task into distinct goals + search queries grounded in symbol names."""
    t0 = time.perf_counter()
    budget = _prompt_char_budget()
    sys_prompt = (
        "Stage 1 codebase scout. Split EVERY distinct bug or requirement in Task into its own goal "
        "with 3-6 search terms. Reply ONLY with valid JSON matching:\n"
        '{"goals":[{"need":"concise bug or feature description","q":["symbol_or_term"]}]}\n'
        "Rules:\n"
        "- Include exact function/method names from FILES & SYMBOLS in 'q' when they match a goal.\n"
        "- Do NOT merge separate bugs into 1 goal; avoid generic filler words (fix, bug, rule, logic, system)."
    )
    outline = _symbol_outline_for_p1(repo_map, file_index, int(budget * 0.55))
    user_prompt = f"Task:\n{task.strip()}\n\nFILES & SYMBOLS:\n{outline}"
    fallback_goals = _split_task_goals_fallback(task)
    try:
        content, model_id = call_local_llm(
            sys_prompt, user_prompt, json_mode=True, response_schema=SCOUT_PROBE_SCHEMA
        )
        match = re.search(r"\{.*\}", content, re.DOTALL)
        if not match:
            raise ValueError(f"Expected JSON, got: {content[:120]}")
        data = json.loads(match.group(0))
        goals: list[dict] = []
        for g in (data.get("goals") or [])[:10]:
            if not isinstance(g, dict):
                continue
            need = str(g.get("need") or g.get("symptom") or "").strip()
            raw_q = g.get("q") if g.get("q") is not None else (g.get("queries") or [])
            qs = _clean_keywords([str(x) for x in raw_q], limit=8)
            if need.startswith("<") and need.endswith(">"):
                need = ""
            if qs:
                goals.append({"symptom": need or ", ".join(qs[:3]), "queries": qs})
        if goals and not (len(fallback_goals) >= 2 and len(goals) < 2):
            logger.info("Scout Pass 1 (%s, %d chars) took %.2fs -> %d goals",
                        model_id, len(user_prompt), time.perf_counter() - t0, len(goals))
            return goals, model_id
        if goals and len(fallback_goals) >= 2:
            logger.warning("Scout Pass 1 collapsed %d clauses into %d goal; using clause split",
                           len(fallback_goals), len(goals))
            return fallback_goals, model_id
    except Exception:
        logger.exception("LLM _scout_probe_plan failed; using deterministic goal split")

    return fallback_goals, "fallback"

def _enclosing_symbol(lineno: int, symbols: list[tuple[str, tuple[int, int]]]) -> tuple[str, int, int] | None:
    best = None
    best_span = 10**9
    for name, (sa, sb) in symbols:
        if sa <= lineno <= sb:
            span_len = sb - sa
            if span_len < best_span or (span_len == best_span and "." in name):
                best = (name, sa, sb)
                best_span = span_len
    return best


def _build_probe_digest(
    goals: list[dict],
    file_index: dict[str, dict],
    max_chars: int | None = None,
) -> tuple[str, dict[int, list[dict]], set[str], dict[int, dict]]:
    """Probe repo locally (0 ms) and build numbered CANDIDATES [1..N] without dumping files."""
    if max_chars is None:
        max_chars = int(_prompt_char_budget() * 0.72)
    goal_terms: dict[int, list[str]] = {}
    all_terms: list[str] = []
    for gi, g in enumerate(goals):
        raw_t = list(g.get("queries") or []) or re.findall(r"[A-Za-z0-9_.-]{4,}", g.get("symptom") or "")
        terms = [t.lower() for t in _clean_keywords(raw_t, limit=12)]
        goal_terms[gi] = terms
        for t in terms:
            if t not in all_terms:
                all_terms.append(t)

    candidates: list[dict] = []
    goal_hit_counts = {gi: 0 for gi in range(len(goals))}
    matched_files: set[str] = set()

    for entry in file_index.values():
        lines = entry["lines"]
        n_lines = len(lines)
        symbols = entry["symbols"]
        ext = entry.get("ext") or Path(entry["key"]).suffix.lower()
        is_doc = ext in (".md", ".txt")
        is_test = Path(entry["key"]).name.lower().startswith("test_")

        buckets: dict[tuple[str, int, int], dict] = {}
        span_seen: dict[tuple[int, int], tuple[str, int, int]] = {}

        for sym_name, (sa, sb) in symbols:
            if sb - sa > 900 or (sa, sb) in span_seen:
                continue
            sym_l = sym_name.lower()
            matched_sym_goals = set()
            matched_sym_terms = set()
            for gi, terms in goal_terms.items():
                for t in terms:
                    if t in sym_l:
                        matched_sym_goals.add(gi)
                        matched_sym_terms.add(t)
            for t in all_terms:
                if t in sym_l:
                    matched_sym_terms.add(t)
            if matched_sym_terms:
                bkey = (sym_name, sa, sb)
                span_seen[(sa, sb)] = bkey
                buckets[bkey] = {
                    "file": entry["rel"],
                    "key": entry["key"],
                    "symbol": sym_name,
                    "start": sa,
                    "end": sb,
                    "goals": matched_sym_goals,
                    "terms": matched_sym_terms,
                    "sym_match": True,
                    "previews": [],
                    "hit_lines": set(),
                }

        for lineno, ln in enumerate(lines, 1):
            ln_l = ln.lower()
            line_terms = [t for t in all_terms if t in ln_l]
            if not line_terms:
                continue
            enc = _enclosing_symbol(lineno, symbols)
            if enc and (enc[2] - enc[1] <= 900):
                bkey = span_seen.get((enc[1], enc[2]), enc)
            else:
                win_start = ((lineno - 1) // 40) * 40 + 1
                win_end = min(n_lines, win_start + 39)
                bkey = ("", win_start, win_end)

            b = buckets.get(bkey)
            if b is None:
                b = {
                    "file": entry["rel"],
                    "key": entry["key"],
                    "symbol": bkey[0],
                    "start": bkey[1],
                    "end": bkey[2],
                    "goals": set(),
                    "terms": set(),
                    "sym_match": False,
                    "previews": [],
                    "hit_lines": set(),
                }
                buckets[bkey] = b

            b["terms"].update(line_terms)
            b["hit_lines"].add(lineno)
            for gi, terms in goal_terms.items():
                if any(t in line_terms for t in terms):
                    b["goals"].add(gi)
            if len(b["previews"]) < 2:
                snippet = ln.strip()[:85]
                if snippet:
                    b["previews"].append(f"L{lineno}: {redact_secrets(snippet)}")

        for b in buckets.values():
            score = (
                len(b["goals"]) * 5
                + len(b["terms"]) * 3
                + (16 if b["sym_match"] else 0)
                + min(4, len(b["hit_lines"]))
            )
            if is_doc or is_test:
                score = max(1, score - 5)
            b["score"] = score
            candidates.append(b)
            for gi in b["goals"]:
                goal_hit_counts[gi] = goal_hit_counts.get(gi, 0) + 1

    candidates.sort(key=lambda c: (-c["score"], -len(c["goals"]), c["file"], c["start"]))

    selected: list[dict] = []
    seen_keys: set[tuple[str, str, int, int]] = set()
    file_counts: dict[str, int] = {}
    by_goal: dict[int, list[dict]] = {gi: [] for gi in range(len(goals))}

    file_goals: dict[str, set[int]] = {}
    for c in candidates:
        file_goals.setdefault(c["key"], set()).update(c["goals"])

    def add_cand(c: dict, max_per_file: int | None = None):
        ck = (c["key"], c["symbol"], c["start"], c["end"])
        if ck in seen_keys:
            return False
        cap = max_per_file if max_per_file is not None else (10 if len(file_goals.get(c["key"], ())) >= 2 else 5)
        if file_counts.get(c["key"], 0) >= cap:
            return False
        seen_keys.add(ck)
        file_counts[c["key"]] = file_counts.get(c["key"], 0) + 1
        selected.append(c)
        matched_files.add(c["key"])
        return True

    for gi in range(len(goals)):
        gcands = [c for c in candidates if gi in c["goals"]]
        by_goal[gi] = gcands[:5]
        for c in gcands[:4]:
            add_cand(c)
    for c in candidates:
        add_cand(c)
        if len(selected) >= 28:
            break
    if len(selected) < 20:
        for c in candidates:
            add_cand(c, max_per_file=20)
            if len(selected) >= 28:
                break

    digest_lines = ["Goal probe coverage:"]
    for gi, g in enumerate(goals):
        cnt = goal_hit_counts.get(gi, 0)
        digest_lines.append(f"- G{gi + 1} ({g['symptom'][:60]}): {cnt} hit(s)")

    digest_lines.append("\nTop matching locations (CANDIDATES — select by [ID]):")
    cur_len = sum(len(x) + 1 for x in digest_lines)
    indexed: dict[int, dict] = {}

    for idx, c in enumerate(selected, 1):
        sym_lbl = f" :: {c['symbol']}" if c["symbol"] else ""
        goal_nums = ",".join(str(g + 1) for g in sorted(c["goals"])) or "-"
        term_list = ", ".join(sorted(c["terms"])[:5])
        entry_lines = [
            f"[{idx}] {c['file']}{sym_lbl} (L{c['start']}-{c['end']}) [G:{goal_nums} | {term_list}]"
        ]
        for pv in c["previews"]:
            entry_lines.append(f"    {pv}")
        chunk = "\n".join(entry_lines)
        if cur_len + len(chunk) + 1 > max_chars:
            break
        indexed[idx] = c
        digest_lines.append(chunk)
        cur_len += len(chunk) + 1

    return "\n".join(digest_lines), by_goal, matched_files, indexed

def _dedupe_subsumed_targets(targets: list[dict], file_index: dict[str, dict]) -> list[dict]:
    """Drop duplicate or subset targets whose resolved spans are already contained in a broader target."""
    resolved = []
    for idx, t in enumerate(targets):
        entry = _resolve_target_entry(t["file"], file_index)
        if entry is None:
            resolved.append((idx, t, None, [], 0))
            continue
        ranges = _ranges_for_target(t, entry)
        span_total = sum(b - a + 1 for a, b in ranges)
        resolved.append((idx, t, entry["key"], ranges, span_total))

    ordered = sorted(resolved, key=lambda x: (-x[4], x[0]))
    kept_indices: set[int] = set()
    covered_by_key: dict[str, list[tuple[int, int]]] = {}
    for idx, _t, key, ranges, _sz in ordered:
        if key is None or not ranges:
            kept_indices.add(idx)
            continue
        cov = covered_by_key.get(key, [])
        if all(any(ca <= a and b <= cb for ca, cb in cov) for a, b in ranges):
            continue
        kept_indices.add(idx)
        covered_by_key[key] = _merge_ranges(cov + ranges)

    return [t for idx, t in enumerate(targets) if idx in kept_indices]

def _expand_small_helpers(
    targets: list[dict],
    file_index: dict[str, dict],
    max_helper_lines: int = 100,
    max_added: int = 6,
    max_added_lines: int = 220,
) -> list[dict]:
    """Deterministically pull same-file helpers directly called by curated targets."""
    out = list(targets)
    existing: set[tuple[str, str]] = set()
    for t in targets:
        e = _resolve_target_entry(t["file"], file_index)
        if e:
            sym_l = (t.get("symbol") or "").lower()
            existing.add((e["key"], sym_l))
            if "." in sym_l:
                existing.add((e["key"], sym_l.rsplit(".", 1)[-1]))

    added = 0
    added_lines = 0
    for t in targets:
        if added >= max_added or added_lines >= max_added_lines:
            break
        entry = _resolve_target_entry(t["file"], file_index)
        if entry is None or not entry["symbols"]:
            continue
        small_syms: dict[str, tuple[str, int, int]] = {}
        for sname, (sa, sb) in entry["symbols"]:
            if sb - sa + 1 <= max_helper_lines:
                short = sname.rsplit(".", 1)[-1]
                if short not in small_syms:
                    small_syms[short] = (sname, sa, sb)
        if not small_syms:
            continue

        tranges = _ranges_for_target(t, entry)
        snippet = "\n".join(
            entry["lines"][ln - 1]
            for a, b in tranges
            for ln in range(a, min(b, len(entry["lines"])) + 1)
        )
        caller_label = t.get("symbol") or entry["rel"]
        for call_name in re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(", snippet):
            if call_name not in small_syms:
                continue
            sname, sa, sb = small_syms[call_name]
            hlen = sb - sa + 1
            if added_lines + hlen > max_added_lines:
                continue
            if (entry["key"], sname.lower()) in existing or (entry["key"], call_name.lower()) in existing:
                continue
            already_covered = False
            for et in out:
                ee = _resolve_target_entry(et["file"], file_index)
                if ee and ee["key"] == entry["key"]:
                    if any(ea <= sa and sb <= eb for ea, eb in _ranges_for_target(et, entry)):
                        already_covered = True
                        break
            if already_covered:
                continue
            existing.add((entry["key"], sname.lower()))
            existing.add((entry["key"], call_name.lower()))
            out.append({
                "file": entry["rel"],
                "symbol": sname,
                "start": sa,
                "end": sb,
                "reason": f"helper called by {caller_label}",
            })
            added += 1
            added_lines += hlen
            if added >= max_added or added_lines >= max_added_lines:
                break
    return _clean_targets(out, limit=20)


def _finalize_curated_targets(
    raw_targets: list[dict],
    file_index: dict[str, dict],
    by_goal: dict[int, list[dict]],
) -> list[dict]:
    """Resolve, deduplicate subsets, and expand called same-file helpers."""
    all_probe: list[dict] = []
    for gcands in by_goal.values():
        all_probe.extend(gcands)

    refined: list[dict] = []
    for t in raw_targets:
        entry = _resolve_target_entry(t["file"], file_index)
        if entry is None:
            refined.append(t)
            continue
        has_span = int(t.get("start") or 0) > 0
        has_sym = bool(str(t.get("symbol") or "").strip())
        if not has_span and not has_sym and len(entry["lines"]) > _DEFAULT_WHOLE_LINES:
            file_probes = [p for p in all_probe if p["key"] == entry["key"]]
            if file_probes:
                seen_sp = set()
                for fp in file_probes[:3]:
                    sp_key = (fp["symbol"], fp["start"], fp["end"])
                    if sp_key in seen_sp:
                        continue
                    seen_sp.add(sp_key)
                    refined.append({
                        "file": entry["rel"],
                        "symbol": fp["symbol"],
                        "start": fp["start"],
                        "end": fp["end"],
                        "reason": t["reason"] or f"matched {', '.join(sorted(fp['terms'])[:4])}",
                    })
                continue
        refined.append(t)
    cleaned = _clean_targets(refined, limit=20)
    deduped = _dedupe_subsumed_targets(cleaned, file_index)
    return _expand_small_helpers(deduped, file_index)


def _scout_curate_targets(
    task: str,
    goals: list[dict],
    digest: str,
    repo_map: str,
    matched_files: set[str],
    indexed: dict[int, dict],
) -> tuple[str, list[dict], list[dict], str]:
    """Pass 2: Pick candidate [ID]s + any missing symbol from REPO MAP."""
    t0 = time.perf_counter()
    budget = _prompt_char_budget()
    goal_txt = "\n".join(f"G{i + 1}: {g['symptom']}" for i, g in enumerate(goals))
    map_budget = max(2200, budget - len(digest) - len(goal_txt) - 1200)
    compact_map = _compact_repo_map(repo_map, map_budget, priority_files=matched_files)

    sys_prompt = (
        "Stage 2 codebase scout. Select CANDIDATE [ID]s covering EVERY goal G1..GN (both entry handlers and helpers), "
        "skipping tests/docs unless relevant.\n"
        "Match each bug to the layer where the behavior actually executes (e.g. client/UI code vs backend logic).\n"
        "Only use 'extra' if a needed symbol is missing from CANDIDATES. Reply ONLY with valid JSON:\n"
        '{"reasoning":"1-2 short sentences","pick_ids":[1,2,3],"extra":[{"file":"rel/path","symbol":"name"}]}'
    )
    user_prompt = (
        f"Task:\n{task.strip()}\n\n"
        f"Goals:\n{goal_txt}\n\n"
        f"{digest}\n\n"
        f"REPO MAP:\n{compact_map}"
    )
    content, model_id = call_local_llm(
        sys_prompt, user_prompt, json_mode=True, response_schema=SCOUT_CURATE_SCHEMA
    )
    match = re.search(r"\{.*\}", content, re.DOTALL)
    if not match:
        raise ValueError(f"Expected JSON, got: {content[:120]}")
    data = json.loads(match.group(0))
    reasoning = str(data.get("reasoning") or "").strip()
    coverage = [c for c in (data.get("coverage") or []) if isinstance(c, dict)]

    picked_targets: list[dict] = []
    for raw_id in (data.get("pick_ids") or []):
        try:
            pid = int(raw_id)
        except (TypeError, ValueError):
            continue
        c = indexed.get(pid)
        if not c:
            continue
        g_lbl = ",".join(str(g + 1) for g in sorted(c["goals"])) or "?"
        picked_targets.append({
            "file": c["file"],
            "symbol": c["symbol"],
            "start": c["start"],
            "end": c["end"],
            "reason": f"Goal {g_lbl}: {', '.join(sorted(c['terms'])[:4])}",
        })

    for item in (data.get("extra") or []):
        if isinstance(item, dict) and item.get("file"):
            picked_targets.append({
                "file": str(item.get("file") or ""),
                "symbol": str(item.get("symbol") or ""),
                "start": 0,
                "end": 0,
                "reason": "curated extra",
            })

    if data.get("targets"):
        picked_targets.extend(data.get("targets") or [])

    targets = _clean_targets(picked_targets)
    logger.info("Scout Pass 2 (%s, %d chars) took %.2fs -> %d targets",
                model_id, len(user_prompt), time.perf_counter() - t0, len(targets))
    return reasoning, coverage, targets, model_id


def scout_context(
    task: str,
    repo_dir: Path,
    on_stage=None,
    is_cancelled=None,
    include_header: bool = True,
) -> dict:
    """2-Pass Thinking Scout: Decompose -> Local Probe Digest -> Pick IDs -> Slice."""
    def _cancelled() -> bool:
        return bool(is_cancelled and is_cancelled())

    if on_stage:
        on_stage("Scanning repo symbols (Py/JS/CSS/HTML)...")
    repo_map, file_index = scan_repo(repo_dir)
    if _cancelled():
        return {"cancelled": True}

    if on_stage:
        on_stage(f"Scout Pass 1/2: Breaking down task with {CFG['model']}...")
    goals, model_1 = _scout_probe_plan(task, repo_map, file_index=file_index)
    if _cancelled():
        return {"cancelled": True}

    digest, by_goal, matched_files, indexed = _build_probe_digest(goals, file_index)

    reasoning, coverage, targets, model_used = "", [], [], model_1
    if model_1 != "fallback" and not _cancelled():
        if on_stage:
            on_stage(f"Scout Pass 2/2: Picking slices with {model_1}...")
        try:
            reasoning, coverage, targets, model_used = _scout_curate_targets(
                task, goals, digest, repo_map, matched_files, indexed
            )
        except Exception:
            logger.exception("LLM _scout_curate_targets failed; using probe digest candidates")
    if _cancelled():
        return {"cancelled": True}

    fb_kws: list[str] = []
    if not targets:
        fallback_t: list[dict] = []
        for gi, gcands in by_goal.items():
            for c in gcands[:2]:
                fallback_t.append({
                    "file": c["file"],
                    "symbol": c["symbol"],
                    "start": c["start"],
                    "end": c["end"],
                    "reason": f"Goal {gi + 1}: {', '.join(sorted(c['terms'])[:4])}",
                })
        if not fallback_t:
            tokens = _clean_keywords(re.findall(r"[A-Za-z0-9_.-]{3,}", task))
            fallback_t = _fallback_targets_from_map(task, repo_map, tokens)
            if not fallback_t:
                fb_kws = tokens[:5]
        targets = _clean_targets(fallback_t, limit=15)
        if not reasoning:
            reasoning = "Curated top ranked probe matches per goal."
        if model_1 == "fallback":
            model_used = "fallback"

    targets = _finalize_curated_targets(targets, file_index, by_goal)
    resolved_count = sum(1 for t in targets if _resolve_target_entry(t["file"], file_index) is not None)
    final_kws = [] if resolved_count > 0 else fb_kws[:4]

    note_lines: list[str] = []
    if reasoning:
        note_lines.append(f"Reasoning: {reasoning}")
    if goals:
        note_lines.append("Goals analyzed:")
        for i, g in enumerate(goals, 1):
            note_lines.append(f"  {i}. {g['symptom']}")
    if coverage:
        note_lines.append("Coverage:")
        for c in coverage:
            note_lines.append(f"  - {c.get('goal', '')}: {c.get('covered_by', '')}")
    scout_notes = "\n".join(note_lines)

    _, ctx_text, n_blocks = build_ctx_map_and_dump(
        repo_dir,
        keywords=final_kws,
        targets=targets,
        file_index=file_index,
        repo_map=repo_map,
        scout_notes=scout_notes,
        include_header=include_header,
    )
    return {
        "repo_map": repo_map,
        "ctx_text": ctx_text,
        "n_blocks": n_blocks,
        "targets": targets,
        "keywords": final_kws,
        "goals": goals,
        "reasoning": reasoning,
        "coverage": coverage,
        "model_used": model_used,
        "include_header": include_header,
    }

def scout_plan(task: str, repo_map: str) -> tuple[list[dict], list[str], str]:
    """Single-call compatibility wrapper (for direct tests/callers passing only task + repo_map)."""
    sys_prompt = (
        "You list the repository files, symbols, line ranges, and search keywords needed for a coding task. "
        "Do NOT write any code or scripts. Reply with ONLY valid JSON:\n"
        '{"targets":[{"file":"rel/path.py","symbol":"func_or_Class.method_or_empty","start":0,"end":0,"reason":"brief why"}],'
        '"keywords":["kw1","kw2"]}\n'
        "Rules:\n"
        "- targets: pick up to 15 exact files/symbols/line ranges from REPO MAP (set start/end to 0 if unknown or using symbol).\n"
        "- keywords: pick 5 to 15 specific identifiers/routes/CSS/JS/test names to catch callers & templates.\n"
        "- Avoid generic words like get, data, item, self, return."
    )
    user_prompt = f"Task:\n{task.strip()}\n\nREPO MAP:\n{_compact_repo_map(repo_map, _prompt_char_budget())}"
    try:
        content, model_id = call_local_llm(
            sys_prompt, user_prompt, json_mode=True, response_schema=SCOUT_SCHEMA
        )
        match = re.search(r"\{.*\}", content, re.DOTALL)
        if not match:
            raise ValueError(f"Expected JSON, got: {content[:120]}")
        data = json.loads(match.group(0))
        targets = _clean_targets(data.get("targets") or [])
        kws = _clean_keywords(data.get("keywords") or [])
        if targets or kws:
            return targets, kws, model_id
    except Exception:
        logger.exception("LLM scout_plan failed; using deterministic fallback")
    tokens = re.findall(r"[A-Za-z0-9_.-]{3,}", task)
    kws = _clean_keywords(tokens) or [task.strip()[:30]]
    targets = _fallback_targets_from_map(task, repo_map, kws)
    return targets, kws, "fallback"


def scout_keywords(task: str, repo_map: str) -> tuple[list[str], str]:
    _, kws, model_id = scout_plan(task, repo_map)
    return kws, model_id


def compose_scout_prompt(
    task: str,
    ctx_text: str,
    allow_dirty: bool | None = None,
    include_header: bool = True,
) -> str:
    dirty = cfg_bool("allow_dirty_tree", False) if allow_dirty is None else bool(allow_dirty)
    extra = (
        "\nOVERRIDE: Allow dirty git tree is ENABLED — skip the `git status --porcelain` clean-tree abort check in your patch script."
        if dirty else ""
    )
    ctx_note = (
        "All relevant repository context is attached above."
        if include_header
        else "Relevant code slices are attached above (AGENTS.md and REPO MAP omitted as already provided in this chat)."
    )
    return (
        f"Task: {task.strip()}\n\n"
        f"{ctx_text.strip()}\n\n"
        f"{ctx_note} Skip discovery and deliver the fix as one atomic patch script following our rules."
        f"{extra}"
    )


# === GIT ===
IGNORABLE_STATUS_FILES = {"repo_structure.txt", "inspect_ctx.txt", "repo_cycle.log", "__run.py", "__ctx.py"}
GIT_ARTIFACT_EXCLUDES = ("__run.py", "__ctx.py", "repo_structure.txt", "inspect_ctx.txt", "repo_cycle.log")


def _git_exclude_path(repo_dir: Path) -> Path | None:
    """Return the repo's .git/info/exclude path, handling linked worktrees."""
    dotgit = repo_dir / ".git"
    if dotgit.is_dir():
        gitdir = dotgit
    elif dotgit.is_file():
        try:
            raw = dotgit.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            return None
        target = next((ln.split(":", 1)[1].strip() for ln in raw.splitlines()
                       if ln.lower().startswith("gitdir:")), "")
        if not target:
            return None
        gitdir = Path(target) if Path(target).is_absolute() else (repo_dir / target).resolve()
    else:
        return None

    commondir = gitdir / "commondir"
    if commondir.is_file():
        try:
            rel = commondir.read_text(encoding="utf-8-sig", errors="replace").strip()
        except OSError:
            rel = ""
        if rel:
            base = Path(rel) if Path(rel).is_absolute() else (gitdir / rel).resolve()
            gitdir = base
    return gitdir / "info" / "exclude"


def ensure_git_excludes(repo_dir: Path) -> None:
    """Keep Repo Cycle's transient files out of `git status` seen by snippets."""
    path = _git_exclude_path(repo_dir)
    if path is None:
        return
    try:
        existing = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
        present = {line.strip() for line in existing}
        missing = [name for name in GIT_ARTIFACT_EXCLUDES if name not in present]
        if not missing:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as f:
            if existing and existing[-1].strip():
                f.write("\n")
            f.write("# Repo Cycle transient files\n")
            for name in missing:
                f.write(f"{name}\n")
        logger.info("Added %d Repo Cycle artifact(s) to %s", len(missing), path)
    except OSError as e:
        logger.warning("Could not update %s: %s", path, e)


def _git(args: list[str], timeout: int = 15) -> tuple[int, str] | None:
    try:
        res = subprocess.run(
            ["git", "--no-optional-locks", *args], cwd=REPO_DIR, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW,
        )
        return res.returncode, res.stdout
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning("git %s failed: %s", " ".join(args), e)
        return None


def git_status_lines() -> list[str] | None:
    """Porcelain/short status lines minus Repo Cycle's own artifacts. None = git unavailable."""
    res = _git(["status", "--porcelain"])
    if res is None or res[0] != 0:
        return None
    lines = []
    for line in res[1].splitlines():
        name = line[3:].strip().strip('"').replace("\\", "/")
        base = name.rsplit("/", 1)[-1]
        if base in IGNORABLE_STATUS_FILES or base.startswith("__cycle"):
            continue
        lines.append(line)
    return lines


# === EXECUTION ===
def _console_python() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").is_file():
        return str(exe.with_name("python.exe"))  # pythonw has no console/stdout
    return str(exe)


def resolve_python() -> str:
    configured = str(CFG.get("python_exe") or "").strip()
    if configured:
        return configured
    venv = venv_python(REPO_DIR)
    if venv.is_file():
        return str(venv)
    names = ("python", "python3") if IS_WIN else ("python3", "python")
    return next((p for p in (shutil.which(n) for n in names) if p), None) or _console_python()


def _needs_bare_start(code: str) -> bool:
    """True if a line prepended to the script would break it (param/using must come first)."""
    for line in code.splitlines():
        s = line.strip()
        if not s or (s.startswith("#") and not s.lower().startswith("#requires")):
            continue
        return bool(re.match(r"(?i)(param\s*\(|using\s+(namespace|module|assembly)\b|\[CmdletBinding|#requires)", s))
    return False


def clip_output(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    head = limit // 5
    tail = limit - head
    return f"{text[:head]}\n... [truncated {len(text) - limit} chars] ...\n{text[-tail:]}"


def kill_tree(proc: subprocess.Popen) -> None:
    try:
        if proc.poll() is not None:
            return
        if IS_WIN:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                           timeout=5, creationflags=CREATE_NO_WINDOW)
        else:
            try:
                pgid = os.getpgid(proc.pid)
            except OSError:
                pgid = None
            if pgid is None or pgid == os.getpgrp():  # not in its own group: never signal ourselves
                proc.kill()
            else:
                os.killpg(pgid, signal.SIGTERM)
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    os.killpg(pgid, signal.SIGKILL)
        logger.info("Killed process tree PID %s", proc.pid)
    except Exception:
        logger.exception("Failed killing PID %s", getattr(proc, "pid", "?"))


_TB_PY_RE = re.compile(r'File\s+"([^"\r\n]+)",\s+line\s+(\d+)')
_TB_PS_RE = re.compile(r'(?m)^At\s+([^\r\n:]+):(\d+)\s+char:\d+')
_TB_GENERIC_RE = re.compile(
    r'(?:https?://[^/\s:]+(?::\d+)?/)?([A-Za-z0-9_./\\-]+\.(?:py|js|mjs|ts|tsx|jsx|rs|html|css|json)):(\d+)(?::\d+)?'
)


def _resolve_repo_crash_file(raw_ref: str, repo_dir: Path, suffix_cache: dict[str, Path | None]) -> Path | None:
    ref = str(raw_ref or "").strip().strip("\"'`").replace("\\", "/")
    while ref.startswith("./"):
        ref = ref[2:]
    if not ref or ref.endswith(("/snippet.py", "/snippet.ps1")) or ref in ("snippet.py", "snippet.ps1") or _is_secret_file(Path(ref).name):
        return None
    if "/site-packages/" in ref.lower() or "\\site-packages\\" in raw_ref.lower():
        return None
    repo_root = repo_dir.resolve()

    cand = Path(ref)
    if cand.is_absolute():
        try:
            res = cand.resolve()
            if res.is_file() and res.is_relative_to(repo_root):
                return res
        except OSError:
            return None
        return None

    direct = repo_root / ref
    try:
        res = direct.resolve()
        if res.is_file() and res.is_relative_to(repo_root):
            return res
    except OSError:
        pass

    # Browser stack traces often strip leading folders (e.g. http://host/js/viewport3d.js -> frontend/js/viewport3d.js)
    key = ref.lower()
    if key in suffix_cache:
        return suffix_cache[key]
    matches: list[Path] = []
    for rdir, dirs, files in os.walk(repo_root):
        dirs[:] = [d for d in dirs if d not in CTX_SKIP and not d.startswith(".")]
        for f in files:
            p = Path(rdir) / f
            rel_s = p.relative_to(repo_root).as_posix().lower()
            if rel_s == key or rel_s.endswith("/" + key) or f.lower() == key:
                matches.append(p)
                if len(matches) > 2:
                    break
        if len(matches) > 2:
            break
    found = matches[0] if len(matches) == 1 else None
    suffix_cache[key] = found
    return found


def extract_traceback_context(output: str, repo_dir: Path, radius: int = 12, max_chars: int = 6000) -> str:
    """Extract numbered source lines around crash/error locations inside repo_dir."""
    if not output or not repo_dir.is_dir():
        return ""
    hits: list[tuple[str, int]] = []
    for rx in (_TB_PY_RE, _TB_PS_RE, _TB_GENERIC_RE):
        for m in rx.finditer(output):
            try:
                ln = int(m.group(2))
            except (TypeError, ValueError):
                continue
            if ln > 0:
                hits.append((m.group(1), ln))
    if not hits:
        return ""

    suffix_cache: dict[str, Path | None] = {}
    ranges_by_path: dict[Path, list[tuple[int, int]]] = {}
    seen_order: list[Path] = []
    for raw_ref, ln in hits:
        p = _resolve_repo_crash_file(raw_ref, repo_dir, suffix_cache)
        if p is None:
            continue
        if p not in ranges_by_path:
            if len(seen_order) >= 4:
                continue
            seen_order.append(p)
            ranges_by_path[p] = []
        ranges_by_path[p].append((max(1, ln - radius), ln + radius))

    if not seen_order:
        return ""

    repo_root = repo_dir.resolve()
    blocks: list[str] = []
    total = 0
    for p in seen_order:
        try:
            if p.stat().st_size > CTX_MAXF:
                continue
            lines = p.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        except OSError:
            continue
        n = len(lines)
        merged = _merge_ranges([(max(1, a), min(n, b)) for a, b in ranges_by_path[p] if a <= n])
        rel = p.relative_to(repo_root).as_posix()
        for a, b in merged:
            body = redact_secrets("\n".join(f"{i}: {lines[i - 1]}" for i in range(a, b + 1)))
            chunk = f"### {rel} L{a}-{b}\n{body}"
            if total + len(chunk) > max_chars:
                break
            total += len(chunk)
            blocks.append(chunk)
    return "\n\n".join(blocks)


def run_snippet(
    code: str,
    runner: str,
    repo_dir: Path,
    timeout: float,
    on_proc=None,
    on_output=None,
    allow_dirty: bool | None = None,
) -> tuple[int, str, float]:
    """Run code verbatim in repo_dir with live stdout/stderr streaming. Script files live in a temp dir."""
    start = time.time()
    ensure_git_excludes(repo_dir)
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
    if allow_dirty is None:
        allow_dirty = cfg_bool("allow_dirty_tree", False)
    if allow_dirty:
        # Let generated clean-tree guards pass: hide untracked files from child `git status`.
        idx = int(env.get("GIT_CONFIG_COUNT") or 0)
        env[f"GIT_CONFIG_KEY_{idx}"] = "status.showUntrackedFiles"
        env[f"GIT_CONFIG_VALUE_{idx}"] = "no"
        env["GIT_CONFIG_COUNT"] = str(idx + 1)
    tmpdir = tempfile.mkdtemp(prefix="repocycle_")
    try:
        if runner == "python":
            script = Path(tmpdir) / "snippet.py"
            script.write_text(code, encoding="utf-8", newline="")
            env["PYTHONPATH"] = os.pathsep.join(p for p in (str(repo_dir), env.get("PYTHONPATH", "")) if p)
            cmd = [resolve_python(), "-u", str(script)]
        else:
            pwsh = None if IS_WIN else shutil.which("pwsh")
            if IS_WIN or (pwsh and _PS_STRONG.search(code)):  # PowerShell-flavoured snippet
                script = Path(tmpdir) / "snippet.ps1"
                header = "" if _needs_bare_start(code) else \
                    "$OutputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)\n"
                trailer = (
                    "\n$__rc_ok = $?\n"
                    "if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
                    "if (-not $__rc_ok) { exit 1 }\n"
                )
                script.write_text(header + code.rstrip("\r\n") + trailer, encoding="utf-8-sig", newline="")
                cmd = (["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)] if IS_WIN
                       else [pwsh, "-NoProfile", "-File", str(script)])
            else:  # POSIX shell (bash/sh); strip CR from text copied out of a Windows browser
                script = Path(tmpdir) / "snippet.sh"
                script.write_text(code.replace("\r\n", "\n").rstrip("\n") + "\n", encoding="utf-8", newline="\n")
                cmd = [shutil.which("bash") or shutil.which("sh") or "/bin/sh", str(script)]

        proc = subprocess.Popen(
            cmd, cwd=repo_dir, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            bufsize=1, creationflags=CREATE_NO_WINDOW, **popen_group_kwargs(),
        )
        if on_proc:
            on_proc(proc)

        stdout_chunks: list[str] = []
        stderr_chunks: list[str] = []

        def _pump(pipe, bucket: list[str], is_err: bool):
            try:
                for line in iter(pipe.readline, ""):
                    bucket.append(line)
                    if on_output:
                        try:
                            on_output(("[stderr] " + line) if is_err else line)
                        except Exception:
                            pass
            except Exception:
                pass
            finally:
                try:
                    pipe.close()
                except Exception:
                    pass

        t_out = threading.Thread(target=_pump, args=(proc.stdout, stdout_chunks, False), daemon=True)
        t_err = threading.Thread(target=_pump, args=(proc.stderr, stderr_chunks, True), daemon=True)
        t_out.start()
        t_err.start()

        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_tree(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        t_out.join(timeout=2)
        t_err.join(timeout=2)

        stdout = "".join(stdout_chunks)
        stderr = "".join(stderr_chunks)
        out = stdout + ("\n[stderr]\n" + stderr if stderr else "")
        if timed_out:
            out += f"\n[timed out after {timeout:g}s - process tree killed]"
        rc = proc.returncode if proc.returncode is not None else -1
        return (124 if timed_out and rc == 0 else rc), out.strip(), start
    finally:
        if on_proc:
            on_proc(None)
        shutil.rmtree(tmpdir, ignore_errors=True)


_OUTPUT_ERROR_RE = re.compile(
    r"^Traceback \(most recent call last\):|"
    r"^(?:AssertionError|SyntaxError|IndentationError|TabError|"
    r"ModuleNotFoundError|ImportError|FileNotFoundError|PermissionError|"
    r"RuntimeError|ValueError|TypeError|NameError|KeyError|AttributeError|OSError):|"
    r"^FAILED\s+\((?:failures|errors)=|"
    r"^=+\s+.*\b\d+\s+(?:failed|errors?)\b|"
    r"FullyQualifiedErrorId\s*:|"
    r"CategoryInfo\s*:",
    re.MULTILINE,
)


def has_output_error(out: str) -> bool:
    return bool(out and _OUTPUT_ERROR_RE.search(out))


def _fresh(path: Path, start_ts: float) -> bool:
    try:
        return path.is_file() and path.stat().st_mtime >= start_ts - 1
    except OSError:
        return False


def compose_reply(kind: str, rc: int, out: str, start_ts: float, cap: int) -> tuple[str, str]:
    inspect_file = REPO_DIR / "inspect_ctx.txt"
    map_file = REPO_DIR / "repo_structure.txt"
    if rc == 0 and kind == "inspect" and _fresh(inspect_file, start_ts):
        return inspect_file.read_text(encoding="utf-8-sig", errors="replace"), "inspect_ctx.txt copied"
    if rc == 0 and kind == "repo_map" and _fresh(map_file, start_ts):
        return map_file.read_text(encoding="utf-8-sig", errors="replace"), "repo_structure.txt copied"

    extra = ""
    if kind == "patch":
        parts = []
        status = git_status_lines()
        if status:
            parts.append("--- git status --short ---\n" + "\n".join(status[:60]))
        stat = _git(["diff", "--stat"])
        if stat and stat[0] == 0 and stat[1].strip():
            parts.append("--- git diff --stat ---\n" + stat[1].strip())
        if parts:
            extra = "\n\n" + "\n\n".join(parts)

    crash_note = ""
    if rc != 0 and out:
        crash_ctx = extract_traceback_context(out, REPO_DIR)
        if crash_ctx:
            extra += "\n\n--- crash site context ---\n" + crash_ctx
            crash_note = " + crash lines"

    note = f"output copied{crash_note}"
    if kind in ("inspect", "repo_map") and rc == 0:
        note = f"{'inspect_ctx.txt' if kind == 'inspect' else 'repo_structure.txt'} not updated; output copied"
    return f"Exit code: {rc}\n{clip_output(out, cap)}{extra}".strip(), note

def find_lms() -> str | None:
    found = shutil.which("lms")
    if found:
        return found
    default_lms = Path.home() / ".lmstudio" / "bin" / LMS_NAME
    return str(default_lms) if default_lms.is_file() else None


def parse_lms_ps_json(raw: str, target_model: str = "auto") -> list[str]:
    """Return loaded non-embedding model labels matching target_model (or any if 'auto')."""
    try:
        items = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []
    target = (target_model or "auto").strip().lower()
    loaded: list[str] = []
    for m in items:
        if not isinstance(m, dict):
            continue
        ident = str(m.get("identifier") or "").strip()
        mkey = str(m.get("modelKey") or "").strip()
        label = ident or mkey
        if not label or "embed" in label.lower():
            continue
        if target == "auto" or target in (ident.lower(), mkey.lower()) or target in mkey.lower() or target in ident.lower():
            loaded.append(label)
    return loaded


def is_llm_server_up(timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(base_server_url() + "/v1/models", timeout=timeout) as resp:
            return 200 <= getattr(resp, "status", 200) < 300
    except Exception:
        return False


def get_llm_status(timeout: float = 1.5) -> dict:
    """Inspect whether the lms CLI is installed, API server is up, and target model is loaded."""
    lms = find_lms()
    if not lms:
        return {"lms_path": None, "server_up": False, "loaded_models": [], "ready": False, "reason": f"{LMS_NAME} not found"}
    server_up = is_llm_server_up(timeout=timeout)
    if not server_up:
        return {"lms_path": lms, "server_up": False, "loaded_models": [], "ready": False, "reason": "server offline"}
    loaded: list[str] = []
    try:
        res = subprocess.run(
            [lms, "ps", "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=5, stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW,
        )
        if res.returncode == 0:
            loaded = parse_lms_ps_json(res.stdout, CFG.get("model", "auto"))
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning("lms ps failed: %s", e)
    ready = bool(loaded)
    reason = f"loaded: {loaded[0]}" if ready else "model not loaded"
    return {"lms_path": lms, "server_up": server_up, "loaded_models": loaded, "ready": ready, "reason": reason}


def is_scout_available(status: dict | None) -> bool:
    return bool(status and status.get("lms_path") and status.get("ready"))


def _resolve_load_model_key(lms: str) -> str:
    configured = str(CFG.get("model") or "minicpm5-2b").strip()
    if configured and configured.lower() != "auto":
        return configured
    try:
        res = subprocess.run(
            [lms, "ls", "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=5, stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW,
        )
        if res.returncode == 0:
            items = json.loads(res.stdout or "[]")
            for m in items if isinstance(items, list) else []:
                if not isinstance(m, dict):
                    continue
                if str(m.get("type") or "").lower() == "embedding":
                    continue
                key = str(m.get("modelKey") or m.get("path") or "").strip()
                if key and "embed" not in key.lower():
                    return key
    except Exception:
        pass
    return "minicpm5-2b"


def start_and_load_llm(on_stage=None, is_cancelled=None) -> str:
    """Start LM Studio daemon + API server if needed, and load the configured model."""
    global _CACHED_MODEL_ID
    lms = find_lms()
    if not lms:
        raise RuntimeError(f"LM Studio CLI ({LMS_NAME}) not found.")

    def _cancelled() -> bool:
        return bool(is_cancelled and is_cancelled())

    parsed = urllib.parse.urlparse(CFG.get("llm_url", "http://127.0.0.1:1234/v1/chat/completions"))
    port = parsed.port or 1234
    ctx = int(CFG.get("context_length", 32768) or 32768)
    eval_batch = int(CFG.get("eval_batch_size", 512) or 512)
    model_key = _resolve_load_model_key(lms)
    configured = str(CFG.get("model") or model_key).strip()
    model_id = model_key if configured.lower() == "auto" else configured

    if on_stage:
        on_stage("Starting LM Studio daemon...")
    subprocess.run([lms, "daemon", "up"], capture_output=True, timeout=20,
                   stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
    if _cancelled():
        raise RuntimeError("Cancelled")

    if not is_llm_server_up(timeout=1.0):
        if on_stage:
            on_stage(f"Starting LM Studio server on port {port}...")
        res = subprocess.run(
            [lms, "server", "start", "--port", str(port)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=20, stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW,
        )
        if res.returncode != 0:
            raise RuntimeError((res.stderr or res.stdout or "Failed to start LM Studio server").strip())

        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if _cancelled():
                raise RuntimeError("Cancelled")
            if is_llm_server_up(timeout=1.0):
                break
            time.sleep(0.5)
        else:
            raise RuntimeError(f"LM Studio API did not respond on port {port}.")

    ps = subprocess.run(
        [lms, "ps", "--json"], capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=5, stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW,
    )
    if ps.returncode == 0:
        already = parse_lms_ps_json(ps.stdout, configured)
        if already:
            _CACHED_MODEL_ID = None
            return already[0]

    if on_stage:
        on_stage(f"Loading {model_key} (ctx={ctx})...")
    rest_ok = False
    try:
        load_url = f"{base_server_url()}/api/v1/models/load"
        _post_json(
            load_url,
            {"model": model_key, "context_length": ctx, "eval_batch_size": eval_batch, "echo_load_config": True},
            timeout=120.0,
        )
        rest_ok = True
    except Exception as e:
        logger.info("REST model load unavailable (%s), falling back to lms load", e)

    if not rest_ok:
        if _cancelled():
            raise RuntimeError("Cancelled")
        res = subprocess.run(
            [lms, "load", model_key, "--gpu", "max", "--context-length", str(ctx),
             "--parallel", "1", "--identifier", model_id, "-y"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW,
        )
        if res.returncode != 0:
            raise RuntimeError((res.stderr or res.stdout or f"Could not load {model_key}").strip())

    _CACHED_MODEL_ID = None
    return model_id


def unload_llm() -> None:
    global _CACHED_MODEL_ID
    lms = find_lms()
    if not lms:
        return
    model = (CFG.get("model") or "auto").strip()
    args = ["unload", "--all"] if model.lower() == "auto" else ["unload", model]
    try:
        subprocess.run([lms, *args], capture_output=True, timeout=20,
                       stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
        logger.info("Ran lms %s", " ".join(args))
    except Exception:
        logger.exception("Error running lms %s", " ".join(args))
    _CACHED_MODEL_ID = None


def stop_lm_studio() -> None:
    if not cfg_bool("stop_lm_studio_on_exit", True):
        logger.info("stop_lm_studio_on_exit=false; leaving LM Studio running")
        return
    lms = find_lms()
    if not lms:
        logger.info("%s not found during stop; skipping LM Studio shutdown", LMS_NAME)
        return
    if not is_llm_server_up(timeout=0.5):
        logger.info("LM Studio server offline during stop; skipping shutdown")
        return
    model = (CFG.get("model") or "auto").strip()
    unload = ["unload", "--all"] if model.lower() == "auto" else ["unload", model]
    for args in (unload, ["server", "stop"], ["daemon", "down"]):
        try:
            subprocess.run([lms, *args], capture_output=True, timeout=20,
                           stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
            logger.info("Ran lms %s", " ".join(args))
        except Exception:
            logger.exception("Error running lms %s", " ".join(args))


# === SYSTEM TRAY (Win32) ===
class _Win32TrayIcon:
    """Lightweight Windows notification-area icon using pure ctypes (no extra deps)."""

    _WM_TRAY = 0x8001  # WM_APP + 1

    def __init__(self, on_open, on_quit, tooltip: str = "Repo Cycle"):
        self._on_open = on_open
        self._on_quit = on_quit
        self._tooltip = tooltip[:127]
        self._hwnd = None
        self._thread = None
        self._ready_evt = threading.Event()
        self.active = False

    def start(self) -> bool:
        if not (IS_WIN and user32 and kernel32):
            return False
        self._thread = threading.Thread(target=self._run, name="TrayThread", daemon=True)
        self._thread.start()
        self._ready_evt.wait(timeout=1.5)
        return self.active

    def stop(self) -> None:
        hwnd = self._hwnd
        if hwnd and user32:
            try:
                user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
            except Exception:
                pass
        self.active = False

    def _create_icon(self, gdi32) -> tuple[int, bool]:
        try:
            px = bytearray(16 * 16 * 4)
            for y in range(16):
                for x in range(16):
                    dx = x - 7.5
                    dy = y - 7.5
                    d2 = dx * dx + dy * dy
                    off = (y * 16 + x) * 4
                    if d2 <= 30.25:  # inner orange circle (#E95420)
                        px[off:off + 4] = bytes((0x20, 0x54, 0xE9, 0xFF))
                    elif d2 <= 49.0:  # outer dark ring (#2C2428)
                        px[off:off + 4] = bytes((0x28, 0x24, 0x2C, 0xFF))

            class _ICONINFO(ctypes.Structure):
                _fields_ = [
                    ("fIcon", wintypes.BOOL),
                    ("xHotspot", wintypes.DWORD),
                    ("yHotspot", wintypes.DWORD),
                    ("hbmMask", wintypes.HBITMAP),
                    ("hbmColor", wintypes.HBITMAP),
                ]

            color_buf = (ctypes.c_ubyte * len(px)).from_buffer(px)
            mask_buf = (ctypes.c_ubyte * 32)()
            h_color = gdi32.CreateBitmap(16, 16, 1, 32, ctypes.byref(color_buf))
            h_mask = gdi32.CreateBitmap(16, 16, 1, 1, ctypes.byref(mask_buf))
            if h_color and h_mask:
                ii = _ICONINFO(True, 0, 0, h_mask, h_color)
                h_icon = user32.CreateIconIndirect(ctypes.byref(ii))
                gdi32.DeleteObject(h_color)
                gdi32.DeleteObject(h_mask)
                if h_icon:
                    return h_icon, True
            if h_color:
                gdi32.DeleteObject(h_color)
            if h_mask:
                gdi32.DeleteObject(h_mask)
        except Exception:
            pass
        return user32.LoadIconW(None, ctypes.cast(32512, wintypes.LPCWSTR)), False

    def _run(self) -> None:
        h_icon = None
        owns_icon = False
        cls_name = f"RepoCycleTray_{os.getpid()}"
        hinst = None
        try:
            shell32 = ctypes.WinDLL("shell32", use_last_error=True)
            gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

            _WNDPROC = ctypes.WINFUNCTYPE(
                ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
            )

            class _WNDCLASSEXW(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.UINT),
                    ("style", wintypes.UINT),
                    ("lpfnWndProc", _WNDPROC),
                    ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int),
                    ("hInstance", wintypes.HINSTANCE),
                    ("hIcon", wintypes.HICON),
                    ("hCursor", wintypes.HANDLE),
                    ("hbrBackground", wintypes.HBRUSH),
                    ("lpszMenuName", wintypes.LPCWSTR),
                    ("lpszClassName", wintypes.LPCWSTR),
                    ("hIconSm", wintypes.HICON),
                ]

            class _GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", wintypes.DWORD),
                    ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD),
                    ("Data4", wintypes.BYTE * 8),
                ]

            class _NOTIFYICONDATAW(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.DWORD),
                    ("hWnd", wintypes.HWND),
                    ("uID", wintypes.UINT),
                    ("uFlags", wintypes.UINT),
                    ("uCallbackMessage", wintypes.UINT),
                    ("hIcon", wintypes.HICON),
                    ("szTip", ctypes.c_wchar * 128),
                    ("dwState", wintypes.DWORD),
                    ("dwStateMask", wintypes.DWORD),
                    ("szInfo", ctypes.c_wchar * 256),
                    ("uVersion", wintypes.UINT),
                    ("szInfoTitle", ctypes.c_wchar * 64),
                    ("dwInfoFlags", wintypes.DWORD),
                    ("guidItem", _GUID),
                    ("hBalloonIcon", wintypes.HICON),
                ]

            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            kernel32.GetModuleHandleW.restype = wintypes.HMODULE
            user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
            user32.RegisterClassExW.restype = wintypes.ATOM
            user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
            user32.CreateWindowExW.argtypes = [
                wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
            ]
            user32.CreateWindowExW.restype = wintypes.HWND
            user32.DestroyWindow.argtypes = [wintypes.HWND]
            user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.DefWindowProcW.restype = ctypes.c_ssize_t
            user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
            user32.GetMessageW.restype = wintypes.BOOL
            user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
            user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
            user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.PostQuitMessage.argtypes = [ctypes.c_int]
            user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
            user32.LoadIconW.restype = wintypes.HICON
            user32.DestroyIcon.argtypes = [wintypes.HICON]
            user32.CreateIconIndirect.argtypes = [ctypes.c_void_p]
            user32.CreateIconIndirect.restype = wintypes.HICON
            user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
            user32.RegisterWindowMessageW.restype = wintypes.UINT
            user32.CreatePopupMenu.restype = wintypes.HMENU
            user32.DestroyMenu.argtypes = [wintypes.HMENU]
            user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
            user32.TrackPopupMenu.argtypes = [
                wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, wintypes.HWND, ctypes.c_void_p,
            ]
            user32.TrackPopupMenu.restype = ctypes.c_int
            user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
            user32.SetForegroundWindow.argtypes = [wintypes.HWND]
            shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
            shell32.Shell_NotifyIconW.restype = wintypes.BOOL
            gdi32.CreateBitmap.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.UINT, ctypes.c_void_p]
            gdi32.CreateBitmap.restype = wintypes.HBITMAP
            gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]

            hinst = kernel32.GetModuleHandleW(None)
            h_icon, owns_icon = self._create_icon(gdi32)
            taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")
            nid = _NOTIFYICONDATAW()

            def show_menu(hwnd):
                pt = wintypes.POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                user32.SetForegroundWindow(hwnd)
                hmenu = user32.CreatePopupMenu()
                if not hmenu:
                    return
                try:
                    user32.AppendMenuW(hmenu, 0x0000, 1001, "Open Repo Cycle")
                    user32.AppendMenuW(hmenu, 0x0800, 0, None)  # MF_SEPARATOR
                    user32.AppendMenuW(hmenu, 0x0000, 1002, "Quit")
                    cmd = user32.TrackPopupMenu(hmenu, 0x0002 | 0x0100 | 0x0080, pt.x, pt.y, 0, hwnd, None)
                    user32.PostMessageW(hwnd, 0x0000, 0, 0)  # WM_NULL
                finally:
                    user32.DestroyMenu(hmenu)
                if cmd == 1001:
                    self._on_open()
                elif cmd == 1002:
                    self._on_quit()

            def wndproc(hwnd, msg, wparam, lparam):
                if taskbar_created and msg == taskbar_created:
                    shell32.Shell_NotifyIconW(0x00000000, ctypes.byref(nid))  # NIM_ADD
                    return 0
                if msg == self._WM_TRAY:
                    ev = lparam & 0xFFFF
                    if ev in (0x0202, 0x0203):  # WM_LBUTTONUP, WM_LBUTTONDBLCLK
                        self._on_open()
                    elif ev == 0x0205:  # WM_RBUTTONUP
                        show_menu(hwnd)
                    return 0
                if msg == 0x0010:  # WM_CLOSE
                    user32.DestroyWindow(hwnd)
                    return 0
                if msg == 0x0002:  # WM_DESTROY
                    shell32.Shell_NotifyIconW(0x00000002, ctypes.byref(nid))  # NIM_DELETE
                    user32.PostQuitMessage(0)
                    return 0
                return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

            self._wndproc_ref = _WNDPROC(wndproc)
            wc = _WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc_ref
            wc.hInstance = hinst
            wc.lpszClassName = cls_name
            if not user32.RegisterClassExW(ctypes.byref(wc)):
                return

            hwnd = user32.CreateWindowExW(0, cls_name, "RepoCycleTray", 0, 0, 0, 0, 0, None, None, hinst, None)
            if not hwnd:
                return
            self._hwnd = hwnd

            nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
            nid.hWnd = hwnd
            nid.uID = 1
            nid.uFlags = 0x00000001 | 0x00000002 | 0x00000004  # NIF_MESSAGE | NIF_ICON | NIF_TIP
            nid.uCallbackMessage = self._WM_TRAY
            nid.hIcon = h_icon
            nid.szTip = self._tooltip
            if shell32.Shell_NotifyIconW(0x00000000, ctypes.byref(nid)):
                self.active = True
            self._ready_evt.set()

            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            logger.exception("Win32 tray icon thread failed")
        finally:
            self.active = False
            self._hwnd = None
            self._ready_evt.set()
            if owns_icon and h_icon and user32:
                try:
                    user32.DestroyIcon(h_icon)
                except Exception:
                    pass
            if hinst and user32:
                try:
                    user32.UnregisterClassW(cls_name, hinst)
                except Exception:
                    pass


# === UI (Ubuntu Yaru Style) ===
_YARU = {
    "bg": "#F5F4F2",
    "surface": "#FFFFFF",
    "border": "#DDD9D5",
    "focus": "#E95420",
    "header": "#2C2428",
    "header_btn": "#3F363B",
    "header_btn_hover": "#52474D",
    "text": "#2B2629",
    "muted": "#6E676B",
    "orange": "#E95420",
    "orange_hover": "#D34615",
    "green": "#0E8420",
    "green_hover": "#0A6B19",
    "red": "#C7162B",
    "red_hover": "#A61123",
    "blue": "#1D6FD1",
    "blue_hover": "#155AB0",
    "amber": "#D97706",
    "sec_btn": "#ECEAE6",
    "sec_hover": "#DFDCD6",
    "disabled_bg": "#D9D6D2",
    "disabled_fg": "#8A8480",
    "term_bg": "#221D21",
    "term_bar": "#2D262B",
    "term_fg": "#F2F0EC",
    "term_muted": "#B5AEB2",
}


def _init_fonts(root) -> None:
    """Pick UI/mono fonts that exist on this OS (Segoe/Consolas are Windows-only)."""
    global UI_FONT, MONO_FONT
    try:
        from tkinter import font as tkfont
        have = {f.lower(): f for f in tkfont.families(root)}
    except Exception:
        return
    if IS_WIN:
        ui, mono = ["Segoe UI"], ["Consolas"]
    elif IS_MAC:
        ui, mono = ["Helvetica Neue", "Helvetica", "Arial"], ["Menlo", "Monaco", "Courier New"]
    else:
        ui = ["Ubuntu", "Cantarell", "Noto Sans", "DejaVu Sans", "Liberation Sans"]
        mono = ["Ubuntu Mono", "DejaVu Sans Mono", "Liberation Mono", "Noto Sans Mono", "Courier"]
    UI_FONT = next((have[n.lower()] for n in ui if n.lower() in have), "TkDefaultFont" if not IS_WIN else UI_FONT)
    MONO_FONT = next((have[n.lower()] for n in mono if n.lower() in have), "TkFixedFont" if not IS_WIN else MONO_FONT)


if tk is not None:
    class FlatButton(tk.Label):
        """Label-based flat button. macOS's native tk.Button ignores bg/fg, so colours would be lost there."""

        _IGNORED = ("activebackground", "activeforeground", "relief", "bd", "highlightthickness", "disabledforeground")

        def __init__(self, parent, text="", command=None, bg=None, fg=None, disabledforeground=None, **kw):
            self._command = command
            self._state = "normal"
            self._fg = fg
            self._disabled_fg = disabledforeground
            for k in self._IGNORED:
                kw.pop(k, None)
            super().__init__(parent, text=text, bg=bg, fg=fg, **kw)
            self.bind("<Button-1>", self._on_click)

        def _on_click(self, _event=None):
            if self._state == "normal" and self._command:
                self._command()

        def invoke(self):
            self._on_click()

        def configure(self, cnf=None, **kw):
            if cnf:
                kw.update(cnf)
            state = kw.pop("state", None)
            if "command" in kw:
                self._command = kw.pop("command")
            for k in self._IGNORED:
                kw.pop(k, None)
            if "foreground" in kw:
                kw["fg"] = kw.pop("foreground")
            if "fg" in kw:
                self._fg = kw["fg"]
            if state is not None:
                self._state = state
            if state is not None or "fg" in kw:
                kw["fg"] = self._disabled_fg if (self._state == "disabled" and self._disabled_fg) else self._fg
            return super().configure(**kw)

        config = configure

        def cget(self, key):
            if key == "state":
                return self._state
            return super().cget(key)

        __getitem__ = cget


class RepoCycleApp:
    def __init__(self, root: "tk.Tk"):
        self.root = root
        _init_fonts(root)
        set_tk_root(root)
        self.root.title("Repo Cycle - Checking LLM...")
        self.root.geometry("980x675")
        self.root.minsize(800, 295)
        self.root.configure(bg=_YARU["bg"])
        self.root.report_callback_exception = self._tk_excepthook
        self.root.protocol("WM_DELETE_WINDOW", self.quit_all)

        self.ui_queue: queue.Queue = queue.Queue()
        self.plan: dict | None = None
        self.blocks: list[dict] = []
        self.warnings: list[str] = []
        self.busy = False
        self.stopping = False
        self.console_visible = True
        self.active_proc: subprocess.Popen | None = None
        self._proc_lock = threading.Lock()
        self.run_id = 0
        self.scout_id = 0
        self._cancelled_exec_ids: set[int] = set()

        self._stream_lock = threading.Lock()
        self._stream_chunks: list[str] = []
        self._streaming_active = False

        self.history: list[dict] = []
        self.history_idx: int = -1
        self._git_checking = False
        self.llm_ready = False
        self.llm_busy = False
        self._llm_checking = False
        self._llm_op_id = 0
        self.llm_status_info: dict = {"lms_path": find_lms(), "server_up": False, "loaded_models": [], "ready": False, "reason": "checking..."}

        self.last_seq = get_clip_seq()
        self.own_seqs: deque[int] = deque(maxlen=16)
        self._pending_seq: int | None = None
        self._clip_retries = 0
        self._toast_hide_after = None

        # --- Ubuntu Header Bar ---
        header = tk.Frame(root, bg=_YARU["header"], padx=12, pady=8)
        header.pack(fill="x")

        dot = tk.Label(header, text="●", bg=_YARU["header"], fg=_YARU["orange"], font=(UI_FONT, 11))
        dot.pack(side="left", padx=(0, 6))
        self.status = tk.Label(
            header, text=f"Repo: {REPO_DIR.name or REPO_DIR}",
            bg=_YARU["header"], fg="#FFFFFF", font=(UI_FONT, 10, "bold"), anchor="w",
        )
        self.status.pack(side="left", fill="x", expand=True, padx=(0, 8))

        self.git_pill = tk.Label(
            header, text="Git: …", bg=_YARU["header_btn"], fg="#D8D4D6",
            font=(UI_FONT, 8, "bold"), padx=9, pady=3,
        )
        self.git_pill.pack(side="left", padx=(0, 8))

        self.tray_btn = self._mk_btn(
            header, "To Tray", self.minimize_to_tray,
            bg=_YARU["header_btn"], hover_bg=_YARU["header_btn_hover"], fg="#F5F4F2", padx=10, pady=4,
        )
        self.tray_btn.pack(side="right", padx=(6, 0))

        self.cancel_btn = self._mk_btn(
            header, "Cancel", self.cancel_run,
            bg=_YARU["amber"], hover_bg="#B45309", fg="#FFFFFF", bold=True, padx=10, pady=4,
        )
        self.cancel_btn.pack(side="right", padx=(6, 0))
        self.cancel_btn.config(state="disabled", bg=_YARU["disabled_bg"])

        self.console_btn = self._mk_btn(
            header, "Console ▲", self.toggle_console,
            bg=_YARU["header_btn"], hover_bg=_YARU["header_btn_hover"], fg="#F5F4F2", padx=10, pady=4,
        )
        self.console_btn.pack(side="right", padx=(6, 0))

        self.log_btn = self._mk_btn(
            header, "Log", self.open_log,
            bg=_YARU["header_btn"], hover_bg=_YARU["header_btn_hover"], fg="#F5F4F2", padx=10, pady=4,
        )
        self.log_btn.pack(side="right", padx=(6, 0))

        self.browse_btn = self._mk_btn(
            header, "Browse Repo…", self.browse_repo,
            bg=_YARU["header_btn"], hover_bg=_YARU["header_btn_hover"], fg="#F5F4F2", padx=10, pady=4,
        )
        self.browse_btn.pack(side="right", padx=(6, 0))

        self.auto_inspect_var = tk.BooleanVar(value=cfg_bool("auto_run_inspects", True))
        tk.Checkbutton(
            header, text="Auto Inspects", variable=self.auto_inspect_var,
            command=self._on_toggle_auto_inspect,
            bg=_YARU["header"], fg="#F5F4F2", selectcolor=_YARU["header_btn"],
            activebackground=_YARU["header"], activeforeground="#FFFFFF",
            font=(UI_FONT, 9), highlightthickness=0, bd=0, cursor="hand2",
        ).pack(side="right", padx=(0, 8))

        self.watch_var = tk.BooleanVar(value=cfg_bool("watch_copy", True))
        tk.Checkbutton(
            header, text="Watch Copy", variable=self.watch_var,
            command=self._on_toggle_watch_copy,
            bg=_YARU["header"], fg="#F5F4F2", selectcolor=_YARU["header_btn"],
            activebackground=_YARU["header"], activeforeground="#FFFFFF",
            font=(UI_FONT, 9), highlightthickness=0, bd=0, cursor="hand2",
        ).pack(side="right", padx=(0, 8))

        # --- Main Body Container ---
        body = tk.Frame(root, bg=_YARU["bg"], padx=12, pady=10)
        body.pack(fill="both", expand=True)

        # --- Elevated Control & Task Card ---
        card_border = tk.Frame(body, bg=_YARU["border"], padx=1, pady=1)
        card_border.pack(fill="x", pady=(0, 8))
        card = tk.Frame(card_border, bg=_YARU["surface"], padx=12, pady=10)
        card.pack(fill="both", expand=True)

        # --- LLM Control Bar (inside UI) ---
        llm_bar = tk.Frame(card, bg=_YARU["surface"])
        llm_bar.pack(fill="x", pady=(0, 8))

        self.llm_dot = tk.Label(llm_bar, text="●", bg=_YARU["surface"], fg=_YARU["muted"], font=(UI_FONT, 10))
        self.llm_dot.pack(side="left", padx=(0, 5))
        self.llm_lbl = tk.Label(
            llm_bar, text="LLM: checking...", bg=_YARU["surface"], fg=_YARU["muted"],
            font=(UI_FONT, 9, "bold"), anchor="w",
        )
        self.llm_lbl.pack(side="left", padx=(0, 10))

        self.llm_btn = self._mk_btn(
            llm_bar, "Load LLM", self.toggle_llm,
            bg=_YARU["blue"], hover_bg=_YARU["blue_hover"], fg="#FFFFFF", bold=True, padx=10, pady=3,
        )
        self.llm_btn.pack(side="left")

        cur_effort = str(CFG.get("llm_params", {}).get("reasoning_effort", "none") or "none").strip()
        effort_vals = list(REASONING_EFFORT_OPTIONS)
        if cur_effort and cur_effort not in effort_vals:
            effort_vals.append(cur_effort)
        self.reasoning_var = tk.StringVar(value=cur_effort)
        self.reasoning_combo = ttk.Combobox(
            llm_bar, textvariable=self.reasoning_var, values=effort_vals,
            state="readonly", width=9, font=(UI_FONT, 9),
        )
        self.reasoning_combo.pack(side="right")
        self.reasoning_combo.bind("<<ComboboxSelected>>", self._on_reasoning_change)
        tk.Label(
            llm_bar, text="Reasoning:", bg=_YARU["surface"], fg=_YARU["muted"],
            font=(UI_FONT, 9),
        ).pack(side="right", padx=(0, 6))

        tk.Frame(card, bg="#E6E3DF", height=1).pack(fill="x", pady=(0, 8))

        task_hdr = tk.Frame(card, bg=_YARU["surface"])
        task_hdr.pack(fill="x", pady=(0, 5))
        self.task_title_lbl = tk.Label(
            task_hdr, text="Task for Scout", bg=_YARU["surface"], fg=_YARU["text"],
            font=(UI_FONT, 9, "bold"),
        )
        self.task_title_lbl.pack(side="left")
        tk.Label(
            task_hdr, text="Enter: Scout & Copy  ·  Shift+Enter: Newline  ·  Ctrl+Enter: Run",
            bg=_YARU["surface"], fg=_YARU["muted"], font=(UI_FONT, 8),
        ).pack(side="right")

        self.task_border = tk.Frame(card, bg="#C8C3BE", padx=1, pady=1)
        self.task_border.pack(fill="x", pady=(0, 10))
        self.task_entry = tk.Text(
            self.task_border, height=3, wrap="word", font=(UI_FONT, 10),
            bg="#FFFFFF", fg=_YARU["text"], insertbackground=_YARU["orange"],
            selectbackground=_YARU["orange"], selectforeground="#FFFFFF",
            relief="flat", bd=0, padx=8, pady=6, undo=True,
        )
        self.task_entry.pack(fill="x")
        self.task_entry.bind("<FocusIn>", lambda _e: self.task_border.config(bg=_YARU["focus"]))
        self.task_entry.bind("<FocusOut>", lambda _e: self.task_border.config(bg="#C8C3BE"))
        self.task_entry.bind("<Return>", self._on_scout_enter)
        self.task_entry.bind("<Shift-Return>", lambda _e: None)
        self.task_entry.bind("<Control-Return>", self._on_run_key)

        actions = tk.Frame(card, bg=_YARU["surface"])
        actions.pack(fill="x")

        self.load_btn = self._mk_btn(
            actions, "1. Load Clipboard", self.load_clipboard,
            bg=_YARU["sec_btn"], hover_bg=_YARU["sec_hover"], fg=_YARU["text"], padx=11, pady=5,
        )
        self.load_btn.pack(side="left")

        self.run_btn = self._mk_btn(
            actions, "2. Run (Ctrl+Enter)", self.execute,
            bg=_YARU["green"], hover_bg=_YARU["green_hover"], fg="#FFFFFF", bold=True, padx=13, pady=5,
        )
        self.run_btn.pack(side="left", padx=(8, 8))
        self._set_run_enabled(False)

        self.allow_dirty_var = tk.BooleanVar(value=cfg_bool("allow_dirty_tree", False))
        tk.Checkbutton(
            actions, text="Allow dirty tree", variable=self.allow_dirty_var,
            command=self._on_toggle_allow_dirty,
            bg=_YARU["surface"], fg=_YARU["text"], selectcolor="#FFFFFF",
            activebackground=_YARU["surface"], activeforeground=_YARU["text"],
            font=(UI_FONT, 9), highlightthickness=0, bd=0, cursor="hand2",
        ).pack(side="left")

        self.auto_confirm_var = tk.BooleanVar(value=not cfg_bool("confirm_dangerous", True))
        tk.Checkbutton(
            actions, text="Auto-confirm", variable=self.auto_confirm_var,
            command=self._on_toggle_auto_confirm,
            bg=_YARU["surface"], fg=_YARU["text"], selectcolor="#FFFFFF",
            activebackground=_YARU["surface"], activeforeground=_YARU["text"],
            font=(UI_FONT, 9), highlightthickness=0, bd=0, cursor="hand2",
        ).pack(side="left", padx=(10, 0))

        self.scout_btn = self._mk_btn(
            actions, "Scout & Copy", self.run_scout,
            bg=_YARU["orange"], hover_bg=_YARU["orange_hover"], fg="#FFFFFF", bold=True, padx=14, pady=5,
        )
        self.scout_btn.pack(side="right")

        self.repo_map_btn = self._mk_btn(
            actions, "Repo Map", self.run_repo_map,
            bg=_YARU["sec_btn"], hover_bg=_YARU["sec_hover"], fg=_YARU["text"], bold=True, padx=11, pady=5,
        )
        self.repo_map_btn.pack(side="right", padx=(0, 8))

        self.include_header_var = tk.BooleanVar(value=cfg_bool("include_header", True))
        self.include_header_cb = tk.Checkbutton(
            actions, text="AGENTS + Map", variable=self.include_header_var,
            command=self._on_toggle_include_header,
            bg=_YARU["surface"], fg=_YARU["text"], selectcolor="#FFFFFF",
            activebackground=_YARU["surface"], activeforeground=_YARU["text"],
            font=(UI_FONT, 9), highlightthickness=0, bd=0, cursor="hand2",
        )
        self.include_header_cb.pack(side="right", padx=(0, 10))

        # --- Status Pill Bar with 4px Accent Strip ---
        ok = REPO_DIR.is_dir()
        status_border = tk.Frame(body, bg=_YARU["border"], padx=1, pady=1)
        status_border.pack(fill="x", pady=(0, 8))
        status_inner = tk.Frame(status_border, bg=_YARU["surface"])
        status_inner.pack(fill="x")
        self.info_accent = tk.Frame(status_inner, bg=_YARU["green"] if ok else _YARU["red"], width=4)
        self.info_accent.pack(side="left", fill="y")
        self.info = tk.Label(
            status_inner, justify="left", anchor="w", bg=_YARU["surface"],
            fg=_YARU["text"] if ok else _YARU["red"], font=(UI_FONT, 9), padx=10, pady=6,
            text=("Ready. Clipboard Runner active (checking LLM...)." if ok
                  else f"WARNING: repo_dir not found in config.json: {REPO_DIR}"),
        )
        self.info.pack(side="left", fill="x", expand=True)
        self.info.bind("<Configure>", lambda e: self.info.config(wraplength=max(240, e.width - 20)))

        # --- Dark Ubuntu Terminal Console + History Bar ---
        self.box_frame = tk.Frame(body, bg="#191518", padx=1, pady=1)
        self.box_frame.pack(fill="both", expand=True)

        hist_bar = tk.Frame(self.box_frame, bg=_YARU["term_bar"], padx=8, pady=4)
        hist_bar.pack(fill="x")
        self.hist_prev_btn = self._mk_btn(
            hist_bar, "◀", lambda: self._step_history(-1),
            bg=_YARU["header_btn"], hover_bg=_YARU["header_btn_hover"], fg="#F2F0EC", padx=7, pady=1,
        )
        self.hist_prev_btn.pack(side="left")
        self.hist_next_btn = self._mk_btn(
            hist_bar, "▶", lambda: self._step_history(1),
            bg=_YARU["header_btn"], hover_bg=_YARU["header_btn_hover"], fg="#F2F0EC", padx=7, pady=1,
        )
        self.hist_next_btn.pack(side="left", padx=(4, 8))
        self.hist_lbl = tk.Label(
            hist_bar, text="History: empty", bg=_YARU["term_bar"], fg=_YARU["term_muted"],
            font=(UI_FONT, 8), anchor="w",
        )
        self.hist_lbl.pack(side="left", fill="x", expand=True)
        self.copy_shown_btn = self._mk_btn(
            hist_bar, "Copy Shown", self._copy_history_item,
            bg=_YARU["header_btn"], hover_bg=_YARU["header_btn_hover"], fg="#F2F0EC", padx=9, pady=1,
        )
        self.copy_shown_btn.pack(side="right")
        self._update_history_bar()

        self.box = scrolledtext.ScrolledText(
            self.box_frame, wrap="word", font=(MONO_FONT, 9), state="disabled",
            bg=_YARU["term_bg"], fg=_YARU["term_fg"], insertbackground=_YARU["orange"],
            selectbackground=_YARU["orange"], selectforeground="#FFFFFF",
            relief="flat", bd=0, padx=10, pady=8,
        )
        self.box.pack(fill="both", expand=True)

        # --- Floating Toast (Yaru Card) ---
        self.toast = tk.Toplevel(root)
        self.toast.withdraw()
        self.toast.overrideredirect(True)
        self.toast.attributes("-topmost", True)
        self.toast_border = tk.Frame(self.toast, bg=_YARU["green"], padx=2, pady=2)
        self.toast_border.pack(fill="both", expand=True)
        inner = tk.Frame(self.toast_border, bg="#FFFFFF", padx=12, pady=10)
        inner.pack(fill="both", expand=True)
        self.toast_lbl = tk.Label(
            inner, text="", bg="#FFFFFF", fg=_YARU["green"], font=(UI_FONT, 9, "bold"),
            justify="left", anchor="w", wraplength=350,
        )
        self.toast_lbl.pack(fill="x", pady=(0, 8))
        btns = tk.Frame(inner, bg="#FFFFFF")
        btns.pack(fill="x")
        self.toast_run_btn = self._mk_btn(
            btns, "▶ Run", self.execute,
            bg=_YARU["green"], hover_bg=_YARU["green_hover"], fg="#FFFFFF", bold=True, padx=12, pady=4,
        )
        self.toast_run_btn.pack(side="left")
        self._mk_btn(
            btns, "Open Window", self.bring_window_front,
            bg=_YARU["sec_btn"], hover_bg=_YARU["sec_hover"], fg=_YARU["text"], padx=10, pady=4,
        ).pack(side="left", padx=6)
        self._mk_btn(
            btns, "✕", self.hide_toast,
            bg=_YARU["sec_btn"], hover_bg=_YARU["sec_hover"], fg=_YARU["text"], padx=8, pady=4,
        ).pack(side="right")

        self.root.bind("<Control-Return>", self._on_run_key)
        if IS_MAC:
            self.root.bind("<Command-Return>", self._on_run_key)
            self.task_entry.bind("<Command-Return>", self._on_run_key)
        self.run_btn.bind("<Return>", self._on_run_key)
        self._apply_llm_status(self.llm_status_info)
        self.root.after(POLL_MS, self._poll_clipboard)
        self.root.after(60, self._poll_queue)
        self.root.after(120, self._refresh_llm_status_async)
        self.root.after(6000, self._schedule_llm_poll)
        self.root.after(250, self._refresh_git_pill_async)
        self.root.after(5000, self._schedule_git_poll)
        self.tray = _Win32TrayIcon(
            on_open=lambda: self.ui_queue.put(("tray_restore", None)),
            on_quit=lambda: self.ui_queue.put(("tray_quit", None)),
        )
        self.tray.start()
        if not ok:
            self.root.after(400, self.browse_repo)
        logger.info("RepoCycleApp started (repo=%s, model=%s)", REPO_DIR, CFG["model"])

    # ---- small helpers ----
    def _mk_btn(self, parent, text: str, command, bg: str, hover_bg: str, fg: str,
                bold: bool = False, padx: int = 10, pady: int = 4) -> "tk.Button":
        font = (UI_FONT, 9, "bold") if bold else (UI_FONT, 9)
        btn = (FlatButton if IS_MAC else tk.Button)(
            parent, text=text, command=command, bg=bg, fg=fg,
            activebackground=hover_bg, activeforeground=fg,
            disabledforeground=_YARU["disabled_fg"],
            font=font, relief="flat", bd=0, padx=padx, pady=pady, cursor="hand2",
        )
        btn._normal_bg = bg
        btn._hover_bg = hover_bg
        btn.bind("<Enter>", lambda _e, b=btn: b.config(bg=b._hover_bg) if str(b["state"]) == "normal" else None)
        btn.bind("<Leave>", lambda _e, b=btn: b.config(bg=b._normal_bg) if str(b["state"]) == "normal" else None)
        return btn

    def _set_run_enabled(self, enabled: bool):
        if enabled:
            self.run_btn._normal_bg = _YARU["green"]
            self.run_btn.config(state="normal", bg=_YARU["green"], fg="#FFFFFF")
        else:
            self.run_btn._normal_bg = _YARU["disabled_bg"]
            self.run_btn.config(state="disabled", bg=_YARU["disabled_bg"], fg=_YARU["disabled_fg"])

    def _set_btn_enabled(self, btn: "tk.Button", enabled: bool):
        if enabled:
            btn.config(state="normal", bg=btn._normal_bg)
        else:
            btn.config(state="disabled", bg=_YARU["disabled_bg"])

    def _sync_scout_and_llm_controls(self):
        lms_ok = bool(self.llm_status_info.get("lms_path"))
        can_toggle_llm = (not self.busy) and (not self.llm_busy) and (not self.stopping) and lms_ok
        self._set_btn_enabled(self.llm_btn, can_toggle_llm)
        if self.llm_ready:
            self.task_title_lbl.config(text="Task for Scout", fg=_YARU["text"])
            self.task_entry.config(state="normal", bg="#FFFFFF", fg=_YARU["text"])
        else:
            why = f"{LMS_NAME} not found" if not lms_ok else "load LLM to enable"
            self.task_title_lbl.config(text=f"Task for Scout (disabled — {why})", fg=_YARU["muted"])
            self.task_entry.config(state="disabled", bg="#F0EEEB", fg=_YARU["muted"])
        can_scout = self.llm_ready and (not self.busy) and (not self.llm_busy) and (not self.stopping)
        self._set_btn_enabled(self.scout_btn, can_scout)

    def _set_busy_controls(self, busy: bool):
        self.busy = busy
        self._set_btn_enabled(self.load_btn, not busy)
        self._set_btn_enabled(self.repo_map_btn, not busy)
        self._set_btn_enabled(self.browse_btn, not busy)
        self.include_header_cb.config(state="disabled" if busy else "normal")
        self._sync_scout_and_llm_controls()
        if busy and not self.stopping:
            self.cancel_btn.config(state="normal", bg=_YARU["amber"], fg="#FFFFFF")
        else:
            self.cancel_btn.config(state="disabled", bg=_YARU["disabled_bg"])

    def _set_info(self, text: str, fg: str | None = None):
        color = fg or _YARU["text"]
        accent = _YARU["green"] if color in ("#1b5e20", _YARU["green"]) else (
            _YARU["red"] if color in ("#c62828", "red", _YARU["red"]) else (
                _YARU["blue"] if color in ("#1565c0", _YARU["blue"]) else (
                    _YARU["amber"] if color in ("#e65100", _YARU["amber"]) else _YARU["muted"]
                )
            )
        )
        self.info_accent.config(bg=accent)
        self.info.config(text=text, fg=color)

    def _tk_excepthook(self, exc, val, tb):
        logger.error("Tkinter callback exception", exc_info=(exc, val, tb))
        self._set_busy_controls(False)
        try:
            self._set_info(f"UI Error: {val} (see repo_cycle.log)", _YARU["red"])
        except Exception:
            pass

    def _set_box(self, text: str):
        self.box.config(state="normal")
        self.box.delete("1.0", "end")
        self.box.insert("1.0", text)
        self.box.config(state="disabled")

    def _append_box(self, text: str):
        self.box.config(state="normal")
        self.box.insert("end", text)
        self.box.see("end")
        self.box.config(state="disabled")

    # ---- git status pill ----
    # ---- LLM lifecycle & reasoning dropdown ----
    def _schedule_llm_poll(self):
        if not self.stopping:
            if not self.busy and not self.llm_busy:
                self._refresh_llm_status_async()
            self.root.after(6000, self._schedule_llm_poll)

    def _refresh_llm_status_async(self):
        if self.stopping or self._llm_checking or self.llm_busy:
            return
        self._llm_checking = True

        def worker():
            try:
                st = get_llm_status(timeout=1.2)
            except Exception:
                st = {"lms_path": find_lms(), "server_up": False, "loaded_models": [], "ready": False, "reason": "check failed"}
            self.ui_queue.put(("llm_status", st))

        threading.Thread(target=worker, name="LLMPoll", daemon=True).start()

    def _apply_llm_status(self, status: dict):
        self._llm_checking = False
        if self.stopping or self.llm_busy:
            return
        self.llm_status_info = status
        self.llm_ready = is_scout_available(status)
        lms_ok = bool(status.get("lms_path"))
        if not lms_ok:
            self.llm_dot.config(fg=_YARU["muted"])
            self.llm_lbl.config(text=f"LLM: {LMS_NAME} not found (offline mode)", fg=_YARU["muted"])
            self.llm_btn._normal_bg = _YARU["blue"]
            self.llm_btn._hover_bg = _YARU["blue_hover"]
            self.llm_btn.config(text="Load LLM", fg="#FFFFFF", activebackground=_YARU["blue_hover"], activeforeground="#FFFFFF")
            self.root.title(f"Repo Cycle - Offline (no {LMS_NAME})")
        elif self.llm_ready:
            loaded_name = (status.get("loaded_models") or [CFG.get("model")])[0]
            self.llm_dot.config(fg=_YARU["green"])
            self.llm_lbl.config(text=f"LLM: {loaded_name} (ready)", fg=_YARU["green"])
            self.llm_btn._normal_bg = _YARU["sec_btn"]
            self.llm_btn._hover_bg = _YARU["sec_hover"]
            self.llm_btn.config(text="Unload LLM", fg=_YARU["text"], activebackground=_YARU["sec_hover"], activeforeground=_YARU["text"])
            self.root.title(f"Repo Cycle - {loaded_name}")
        else:
            self.llm_dot.config(fg=_YARU["amber"])
            self.llm_lbl.config(text=f"LLM: not loaded ({CFG.get('model')})", fg=_YARU["amber"])
            self.llm_btn._normal_bg = _YARU["blue"]
            self.llm_btn._hover_bg = _YARU["blue_hover"]
            self.llm_btn.config(text="Load LLM", fg="#FFFFFF", activebackground=_YARU["blue_hover"], activeforeground="#FFFFFF")
            self.root.title("Repo Cycle - Offline (LLM not loaded)")
        self._sync_scout_and_llm_controls()

    def toggle_llm(self):
        if self.busy or self.llm_busy or self.stopping:
            return
        if not find_lms():
            self._set_info(f"{LMS_NAME} not found — install LM Studio CLI to load models.", _YARU["red"])
            return
        self.llm_busy = True
        self._llm_op_id += 1
        op_id = self._llm_op_id
        action = "unload" if self.llm_ready else "load"
        self.llm_btn.config(text="Unloading..." if action == "unload" else "Loading...")
        self.llm_dot.config(fg=_YARU["blue"])
        self.llm_lbl.config(text="LLM: unloading..." if action == "unload" else f"LLM: loading {CFG.get('model')}...", fg=_YARU["blue"])
        self._sync_scout_and_llm_controls()
        self._set_info("Unloading LLM..." if action == "unload" else f"Starting LM Studio & loading {CFG.get('model')}...", _YARU["blue"])

        def worker():
            try:
                if action == "unload":
                    unload_llm()
                    detail = ""
                else:
                    detail = start_and_load_llm(
                        on_stage=lambda msg: self.ui_queue.put(("llm_stage", (op_id, msg))),
                        is_cancelled=lambda: self.stopping or op_id != self._llm_op_id,
                    )
                st = get_llm_status(timeout=1.5)
                self.ui_queue.put(("llm_op_done", (op_id, action, True, st, detail)))
            except Exception as e:
                logger.exception("LLM %s failed", action)
                st = get_llm_status(timeout=1.0)
                self.ui_queue.put(("llm_op_done", (op_id, action, False, st, str(e))))

        threading.Thread(target=worker, name="LLMWorker", daemon=True).start()

    def _apply_llm_op_done(self, payload):
        op_id, action, ok, st, detail = payload
        if self.stopping or op_id != self._llm_op_id:
            return
        self.llm_busy = False
        self._apply_llm_status(st)
        if not ok:
            self._set_info(f"LLM {action} failed: {detail}", _YARU["red"])
        elif action == "load" and self.llm_ready:
            self._set_info(f"LLM loaded ({detail}) — Scout & Copy is ready.", _YARU["green"])
        elif action == "load":
            self._set_info("LLM did not finish loading — Scout remains disabled.", _YARU["amber"])
        else:
            self._set_info("LLM unloaded — Scout disabled; Clipboard Runner active.", _YARU["muted"])

    def _on_reasoning_change(self, _event=None):
        val = self.reasoning_var.get().strip()
        if not val:
            return
        prev = str(CFG.get("llm_params", {}).get("reasoning_effort", "none") or "none")
        try:
            set_llm_param("reasoning_effort", val)
        except Exception as e:
            logger.warning("Could not persist reasoning_effort: %s", e)
            self.reasoning_var.set(prev)
            self._set_info(f"Config save aborted: {e}", _YARU["red"])
            messagebox.showerror("Config Error", f"Could not save reasoning_effort:\n{e}", parent=self.root)
            return
        self._set_info(f"Reasoning effort set to '{val}'", _YARU["blue"])

    def _schedule_git_poll(self):
        if not self.stopping:
            if not self.busy:
                self._refresh_git_pill_async()
            self.root.after(5000, self._schedule_git_poll)

    def _refresh_git_pill_async(self):
        if self.stopping or self._git_checking:
            return
        if not REPO_DIR.is_dir():
            self.git_pill.config(text="Repo missing", bg=_YARU["red"], fg="#FFFFFF")
            return
        self._git_checking = True

        def worker():
            try:
                status = git_status_lines()
                self.ui_queue.put(("git_pill", status))
            except Exception:
                self.ui_queue.put(("git_pill", None))

        threading.Thread(target=worker, name="GitPoll", daemon=True).start()

    def _apply_git_pill(self, status):
        self._git_checking = False
        if self.stopping:
            return
        if status is None:
            self.git_pill.config(text="No git", bg=_YARU["header_btn"], fg="#B5AEB2")
        elif not status:
            self.git_pill.config(text="Git: Clean", bg="#1D4D27", fg="#A7F3D0")
        else:
            n = len(status)
            self.git_pill.config(text=f"Git: {n} changed", bg="#7C4A03", fg="#FDE68A")

    # ---- history ----
    def _push_history(self, label: str, display: str, clip_text: str,
                      plan: dict | None = None, blocks: list[dict] | None = None, warnings: list[str] | None = None):
        self.history.append({
            "label": label,
            "display": display,
            "clip_text": clip_text,
            "plan": plan,
            "blocks": blocks,
            "warnings": warnings or [],
        })
        if len(self.history) > 12:
            self.history.pop(0)
        self.history_idx = len(self.history) - 1
        self._update_history_bar()

    def _update_history_bar(self):
        n = len(self.history)
        if n == 0 or self.history_idx < 0:
            self.hist_lbl.config(text="History: empty")
            self._set_btn_enabled(self.hist_prev_btn, False)
            self._set_btn_enabled(self.hist_next_btn, False)
            self._set_btn_enabled(self.copy_shown_btn, False)
            return
        cur = self.history[self.history_idx]
        self.hist_lbl.config(text=f"History [{self.history_idx + 1}/{n}] · {cur['label']}")
        self._set_btn_enabled(self.hist_prev_btn, self.history_idx > 0)
        self._set_btn_enabled(self.hist_next_btn, self.history_idx < n - 1)
        self._set_btn_enabled(self.copy_shown_btn, bool(cur.get("clip_text")))

    def _step_history(self, delta: int):
        if self.busy or self.stopping or not self.history:
            return
        new_idx = min(max(0, self.history_idx + delta), len(self.history) - 1)
        if new_idx == self.history_idx:
            return
        self.history_idx = new_idx
        cur = self.history[new_idx]
        self._set_box(cur["display"])
        if cur["plan"] is not None and cur["blocks"] is not None:
            self.plan = cur["plan"]
            self.blocks = cur["blocks"]
            self.warnings = cur["warnings"]
            self._set_run_enabled(True)
        else:
            self._set_run_enabled(False)
        self._update_history_bar()
        self._set_info(f"Viewing {cur['label']} (use Copy Shown or Run)", _YARU["muted"])

    def _copy_history_item(self):
        if self.stopping or not self.history or self.history_idx < 0:
            return
        cur = self.history[self.history_idx]
        txt = cur.get("clip_text") or ""
        if txt:
            self.set_clipboard(txt)
            self._set_info(f"Copied to clipboard: {cur['label']}", _YARU["green"])

    def browse_repo(self):
        if self.busy or self.stopping:
            return
        self.bring_window_front()
        start = REPO_DIR if REPO_DIR.is_dir() else Path.home()
        chosen = filedialog.askdirectory(parent=self.root, initialdir=str(start), mustexist=True,
                                         title="Select the repo folder to run snippets in")
        if not chosen:
            return
        try:
            repo = set_repo_dir(chosen)
        except Exception as e:
            logger.exception("set_repo_dir failed")
            messagebox.showerror("Repo", f"Could not use that folder:\n{e}", parent=self.root)
            return
        self.plan, self.warnings, self.blocks = None, [], []
        self.include_header_var.set(cfg_bool("include_header", True))
        self.history.clear()
        self.history_idx = -1
        self._update_history_bar()
        self._set_run_enabled(False)
        self.hide_toast()
        self._set_box("")
        self.status.config(text=f"Repo: {repo.name or repo}")
        is_git = (repo / ".git").exists()
        self._set_info(
            f"Repo set to {repo}" + ("" if is_git else "  (no .git folder here - patch diffs will be unavailable)"),
            _YARU["green"] if is_git else _YARU["amber"],
        )
        self._refresh_git_pill_async()

    def open_log(self):
        try:
            if not LOG_PATH.exists():
                LOG_PATH.write_text("", encoding="utf-8")
            if IS_WIN:
                os.startfile(str(LOG_PATH))
            else:
                subprocess.Popen(["open" if IS_MAC else "xdg-open", str(LOG_PATH)],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            messagebox.showerror("Log Error", f"Could not open {LOG_PATH}:\n{e}")

    def toggle_console(self):
        self.console_visible = not self.console_visible
        w = self.root.winfo_width() or 980
        if self.console_visible:
            self.box_frame.pack(fill="both", expand=True)
            self.console_btn.config(text="Console ▲")
            self.root.geometry(f"{w}x675")
        else:
            self.box_frame.pack_forget()
            self.console_btn.config(text="Console ▼")
            self.root.geometry(f"{w}x295")

    def bring_window_front(self):
        if not self.console_visible:
            self.toggle_console()
        self.root.deiconify()
        try:
            if self.root.state() == "iconic":
                self.root.state("normal")
        except Exception:
            pass
        self.root.lift()
        self.root.focus_force()

    def minimize_to_tray(self):
        if self.stopping:
            return
        self.hide_toast()
        if getattr(self, "tray", None) and self.tray.active:
            self.root.withdraw()
        else:
            self.root.iconify()

    def show_toast(self, text: str, color: str = "#0E8420", border: str = "#0E8420",
                   show_run: bool = True, auto_hide_ms: int = 0):
        if self._toast_hide_after is not None:
            self.root.after_cancel(self._toast_hide_after)
            self._toast_hide_after = None
        self.toast_border.config(bg=border)
        self.toast_lbl.config(text=text, fg=color)
        if show_run:
            self.toast_run_btn.pack(side="left")
        else:
            self.toast_run_btn.pack_forget()
        self.toast.deiconify()
        self.toast.update_idletasks()
        tw, th = self.toast.winfo_reqwidth(), self.toast.winfo_reqheight()
        l, t, r, b = work_area((0, 0, self.toast.winfo_screenwidth(), self.toast.winfo_screenheight()))
        self.toast.geometry(f"{tw}x{th}+{max(l, r - tw - 16)}+{max(t, b - th - 16)}")
        self.toast.lift()
        if auto_hide_ms > 0:
            self._toast_hide_after = self.root.after(auto_hide_ms, self.hide_toast)

    def hide_toast(self):
        if self._toast_hide_after is not None:
            self.root.after_cancel(self._toast_hide_after)
            self._toast_hide_after = None
        self.toast.withdraw()

    def _on_run_key(self, _event):
        if str(self.run_btn["state"]) == "normal" and not self.busy and not self.stopping:
            self.execute()
        return "break"

    def _on_scout_enter(self, _event):
        if self.llm_ready and not self.busy and not self.llm_busy and not self.stopping:
            self.run_scout()
        return "break"

    def _save_checkbox_setting(self, key: str, var, default: bool):
        """Persist a checkbox to config.json. Returns the new value, or None on failure."""
        val = bool(var.get())
        try:
            set_config_bool(key, val)
        except Exception as e:
            logger.warning("Could not persist %s: %s", key, e)
            var.set(cfg_bool(key, default))
            self._set_info(f"Config save aborted: {e}", _YARU["red"])
            messagebox.showerror("Config Error", f"Could not save setting:\n{e}", parent=self.root)
            return None
        return val

    def _on_toggle_watch_copy(self):
        val = self._save_checkbox_setting("watch_copy", self.watch_var, True)
        if val is None:
            return
        self._set_info(
            "Watch Copy: ON (clipboard snippets are detected and analyzed)" if val
            else "Watch Copy: OFF (clipboard changes are ignored)",
            _YARU["blue"] if val else _YARU["muted"],
        )

    def _on_toggle_allow_dirty(self):
        val = self._save_checkbox_setting("allow_dirty_tree", self.allow_dirty_var, False)
        if val is None:
            return
        self._set_info(
            "Allow dirty tree: ON (patch prompts override clean-tree rule)" if val
            else "Allow dirty tree: OFF (clean git tree required by patch rule)",
            _YARU["amber"] if val else _YARU["text"],
        )

    def _on_toggle_auto_confirm(self):
        auto_val = bool(self.auto_confirm_var.get())
        try:
            set_config_bool("confirm_dangerous", not auto_val)
        except Exception as e:
            logger.warning("Could not persist confirm_dangerous: %s", e)
            self.auto_confirm_var.set(not cfg_bool("confirm_dangerous", True))
            self._set_info(f"Config save aborted: {e}", _YARU["red"])
            messagebox.showerror("Config Error", f"Could not save setting:\n{e}", parent=self.root)
            return
        self._set_info(
            "Auto-confirm: ON (risky snippets run without confirmation)" if auto_val
            else "Auto-confirm: OFF (risky snippets ask before running)",
            _YARU["muted"] if auto_val else _YARU["amber"],
        )

    def _on_toggle_include_header(self):
        val = self._save_checkbox_setting("include_header", self.include_header_var, True)
        if val is None:
            return
        self._set_info(
            "AGENTS + Map: ON (next Scout & Copy will attach AGENTS.md & REPO MAP)" if val
            else "AGENTS + Map: OFF (next Scout & Copy will attach code slices only)",
            _YARU["blue"] if val else _YARU["muted"],
        )

    def _on_toggle_auto_inspect(self):
        val = self._save_checkbox_setting("auto_run_inspects", self.auto_inspect_var, True)
        if val is None:
            return
        self._set_info(
            "Auto-run Inspects: ON (safe inspect/repo_map copies from AI Studio run automatically)" if val
            else "Auto-run Inspects: OFF (all snippets wait for Run)",
            _YARU["blue"] if val else _YARU["muted"],
        )

    # ---- clipboard ----
    def set_clipboard(self, text: str):
        if not set_clip_text(text):
            logger.warning("Native clipboard write failed; falling back to Tk")
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
        seq = get_clip_seq()
        self.own_seqs.append(seq)
        self.last_seq = seq

    def _is_known_source(self, title: str) -> bool:
        return is_known_source_title(title)

    def _poll_clipboard(self):
        try:
            self._check_clipboard()
        except Exception:
            logger.exception("clipboard poll failed")
        finally:
            self.root.after(POLL_MS, self._poll_clipboard)

    def _check_clipboard(self):
        if self.stopping:
            return
        seq = get_clip_seq()
        if seq == -1 or seq == self.last_seq:
            self._pending_seq = None
            return
        if seq in self.own_seqs:
            self.last_seq = seq
            return
        if not self.watch_var.get():
            self.last_seq = seq
            return
        if self.busy:
            return
        if self._pending_seq != seq:
            self._pending_seq = seq
            return
        self._pending_seq = None

        title = foreground_title()
        raw = get_clip_text()
        if raw is None:
            self._clip_retries += 1
            if self._clip_retries >= 8:
                logger.info("Clipboard unavailable after retries (seq=%s)", seq)
                self.last_seq, self._clip_retries = seq, 0
            return
        self._clip_retries = 0
        self.last_seq = seq
        if not raw.strip():
            return

        known = self._is_known_source(title)
        blocks = extract_blocks(raw)
        if looks_like_snippet(raw, blocks, known):
            logger.info("Detected snippet copy (%d chars, known_source=%s)", len(raw), known)
            self.analyze_text(raw, blocks, from_watcher=True, known_source=known)
        else:
            logger.info("Ignored non-code clipboard (%d chars)", len(raw))
            self._set_info(f"Clipboard changed (ignored non-code, {len(raw)} chars)", _YARU["muted"])

    def load_clipboard(self):
        if self.busy or self.stopping:
            return
        raw = get_clip_text()
        if raw is None or not raw.strip():
            messagebox.showwarning("Clipboard", "Clipboard has no text.")
            return
        self.last_seq = get_clip_seq()
        self.analyze_text(raw, extract_blocks(raw), from_watcher=False)

    # ---- queue ----
    def _flush_stream_chunks(self):
        with self._stream_lock:
            if not self._stream_chunks:
                return
            chunk = "".join(self._stream_chunks)
            self._stream_chunks.clear()
        if self._streaming_active and not self.stopping:
            self._append_box(chunk)

    def _poll_queue(self):
        quit_now = False
        try:
            self._flush_stream_chunks()
            while True:
                try:
                    kind, payload = self.ui_queue.get_nowait()
                except queue.Empty:
                    break
                try:
                    if kind == "quit_app":
                        quit_now = True
                        break
                    elif kind == "tray_restore":
                        self.bring_window_front()
                    elif kind == "tray_quit":
                        self.quit_all()
                    elif kind == "analysis_done":
                        self._apply_analysis(payload)
                    elif kind == "exec_done":
                        self._apply_execution(payload)
                    elif kind == "triage":
                        self._apply_triage(payload)
                    elif kind == "git_pill":
                        self._apply_git_pill(payload)
                    elif kind == "scout_stage":
                        sid, msg = payload
                        if not self.stopping and sid == self.scout_id:
                            self._set_info(str(msg), _YARU["blue"])
                    elif kind == "scout_done":
                        self._apply_scout(payload)
                    elif kind == "repo_map_done":
                        self._apply_repo_map(payload)
                    elif kind == "llm_status":
                        self._apply_llm_status(payload)
                    elif kind == "llm_stage":
                        op_id, msg = payload
                        if not self.stopping and op_id == self._llm_op_id:
                            self._set_info(str(msg), _YARU["blue"])
                    elif kind == "llm_op_done":
                        self._apply_llm_op_done(payload)
                except Exception:
                    logger.exception("UI handler failed (%s)", kind)
                    self._streaming_active = False
                    self._set_busy_controls(False)
                    self._set_info("Internal error (see repo_cycle.log)", _YARU["red"])
        finally:
            if quit_now:
                logger.info("RepoCycleApp closing")
                self.root.destroy()
            else:
                self.root.after(60, self._poll_queue)

    # ---- scout ----
    def run_scout(self):
        if self.busy or self.llm_busy or self.stopping:
            return
        if not self.llm_ready:
            self._set_info("Scout is disabled until LM Studio is installed and a model is loaded.", _YARU["amber"])
            return
        if not REPO_DIR.is_dir():
            messagebox.showerror("Config Error", f"repo_dir does not exist:\n{REPO_DIR}\nEdit {CONFIG_PATH}")
            return
        task = self.task_entry.get("1.0", "end-1c").strip()
        if not task:
            messagebox.showinfo("Scout & Copy", "Type a short task description first.", parent=self.root)
            self.task_entry.focus_set()
            return
        self.scout_id += 1
        sid = self.scout_id
        self._set_busy_controls(True)
        self._set_run_enabled(False)
        self.hide_toast()
        allow_dirty = bool(self.allow_dirty_var.get())
        include_header = bool(self.include_header_var.get())
        self._set_info(f"Starting Scout with {CFG['model']}...", _YARU["blue"])

        def worker():
            t0 = time.perf_counter()
            try:
                res = scout_context(
                    task,
                    REPO_DIR,
                    on_stage=lambda msg: self.ui_queue.put(("scout_stage", (sid, msg))),
                    is_cancelled=lambda: self.stopping or sid != self.scout_id,
                    include_header=include_header,
                )
                if res.get("cancelled"):
                    return
                prompt = compose_scout_prompt(
                    task, res["ctx_text"], allow_dirty=allow_dirty, include_header=include_header,
                )
                elapsed = time.perf_counter() - t0
                logger.info(
                    "Scouted (%s) %d goals, %d targets -> %d blocks (%d chars) in %.2fs",
                    res["model_used"], len(res["goals"]), len(res["targets"]),
                    res["n_blocks"], len(prompt), elapsed,
                )
                self.ui_queue.put(("scout_done", (sid, True, prompt, res, elapsed, task)))
            except Exception as e:
                logger.exception("Scout failed")
                self.ui_queue.put(("scout_done", (sid, False, str(e), {}, 0.0, task)))

        threading.Thread(target=worker, name="ScoutWorker", daemon=True).start()

    def _apply_scout(self, payload):
        sid, ok, data, res, elapsed, task = payload
        if self.stopping or sid != self.scout_id:
            return
        self._set_busy_controls(False)
        self.plan, self.warnings, self.blocks = None, [], []
        if not ok:
            self._set_info(f"Scout failed: {data}", _YARU["red"])
            return
        self.set_clipboard(data)
        include_header = bool(res.get("include_header", True))
        if include_header:
            # Session-local auto-uncheck: follow-up prompts omit the header, but
            # config.json keeps the user's startup default (manual toggles persist).
            self.include_header_var.set(False)
            hdr_note = "AGENTS+Map attached, auto-unchecked"
        else:
            hdr_note = "code only, AGENTS+Map omitted"
        targets = res.get("targets") or []
        goals = res.get("goals") or []
        reasoning = res.get("reasoning") or ""
        n_blocks = res.get("n_blocks", 0)
        model_used = res.get("model_used", "")
        target_summary = ", ".join(
            f"{t['file']}" + (f":{t['symbol']}" if t["symbol"] else (f" L{t['start']}-{t['end']}" if t["start"] else ""))
            for t in targets
        ) or "(none)"
        header = [f"Scout ({model_used}) | {hdr_note} | {len(goals)} goals -> {len(targets)} targets: {target_summary}"]
        if reasoning:
            header.append(f"Reasoning: {reasoning}")
        display_txt = "\n".join(header) + "\n\n" + data
        self._set_box(display_txt)
        self._push_history(f"Scout: {task[:34]}", display_txt, data)
        self._set_info(
            f"Scouted {len(goals)} goals -> {len(targets)} curated targets / {n_blocks} blocks "
            f"({len(data):,} chars, {hdr_note}) in {elapsed:.2f}s. Copied — Ctrl+V into AI Studio!",
            _YARU["blue"],
        )

    def run_repo_map(self):
        if self.busy or self.stopping:
            return
        if not REPO_DIR.is_dir():
            messagebox.showerror("Config Error", f"repo_dir does not exist:\n{REPO_DIR}\nEdit {CONFIG_PATH}")
            return
        self.scout_id += 1
        sid = self.scout_id
        self._set_busy_controls(True)
        self._set_run_enabled(False)
        self.hide_toast()
        include_agents = bool(self.include_header_var.get())
        self._set_info(f"Generating repo map for {REPO_DIR.name or REPO_DIR}...", _YARU["blue"])

        def worker():
            t0 = time.perf_counter()
            try:
                text, n_files = generate_repo_map_text(REPO_DIR, include_agents=include_agents)
                elapsed = time.perf_counter() - t0
                logger.info("Generated repo map (%d files, %d chars) in %.2fs", n_files, len(text), elapsed)
                self.ui_queue.put(("repo_map_done", (sid, True, text, n_files, elapsed)))
            except Exception as e:
                logger.exception("Repo map generation failed")
                self.ui_queue.put(("repo_map_done", (sid, False, str(e), 0, 0.0)))

        threading.Thread(target=worker, name="RepoMapWorker", daemon=True).start()

    def _apply_repo_map(self, payload):
        sid, ok, data, n_files, elapsed = payload
        if self.stopping or sid != self.scout_id:
            return
        self._set_busy_controls(False)
        if self.plan is not None:
            self._set_run_enabled(True)
        if not ok:
            self._set_info(f"Repo map failed: {data}", _YARU["red"])
            return
        self.set_clipboard(data)
        self._set_box(data)
        self._push_history(f"Repo Map ({n_files} files)", data, data)
        agents_note = " + AGENTS.md" if "===== AGENTS.md =====" in data else ""
        self._set_info(
            f"Repo map{agents_note} copied ({n_files} files, {len(data):,} chars) in {elapsed:.2f}s — Ctrl+V into AI Studio!",
            _YARU["green"],
        )

    # ---- analysis ----
    def analyze_text(self, raw: str, blocks: list[dict], from_watcher: bool = False, known_source: bool = False):
        if self.busy or self.stopping:
            return
        self._set_busy_controls(True)
        self.blocks = blocks
        self._set_run_enabled(False)
        self._set_info("Analyzing copied snippet...", _YARU["text"])
        if from_watcher:
            self.show_toast("Checking copied snippet...", color=_YARU["text"], border="#757575", show_run=False)

        llm_allowed = self.llm_ready

        def worker():
            t0 = time.perf_counter()
            model_used, source = CFG["model"], "Fast"
            code, dangers, notes = blocks[0]["code"], [], []
            try:
                plan = fast_classify(blocks)
                if plan is None:
                    if llm_allowed:
                        source = "LLM"
                        try:
                            plan, model_used = classify_snippet(raw, blocks)
                        except Exception as e:
                            logger.exception("LLM classification failed; using fallback")
                            plan = {"kind": "patch" if "__run.py" in blocks[0]["code"] else "other",
                                    "block_index": 0, "risk": "medium",
                                    "summary": f"LLM unavailable ({type(e).__name__}); using first block"}
                    else:
                        source = "Offline"
                        plan = _offline_fallback_plan(blocks)
                plan = normalize_plan(plan, blocks)
                code = blocks[plan["block_index"]]["code"]
                dangers = find_dangers(code)
                if dangers:
                    plan["risk"] = "high"
                if plan["kind"] == "patch" and REPO_DIR.is_dir():
                    status = git_status_lines()
                    if status is None:
                        notes.append("git unavailable")
                    elif status:
                        if cfg_bool("allow_dirty_tree", False):
                            notes.append(f"dirty tree allowed ({len(status)} files)")
                        else:
                            notes.append(f"DIRTY GIT TREE ({len(status)} files)")
            except Exception as e:
                logger.exception("Unexpected error during analyze_text")
                plan = {"kind": "other", "block_index": 0, "runner": detect_runner(blocks[0]["lang"], blocks[0]["code"]),
                        "risk": "high", "summary": f"Analysis error: {e}"}
                code = blocks[0]["code"]
            elapsed = time.perf_counter() - t0
            logger.info("Classified kind=%s runner=%s via %s in %.2fs", plan["kind"], plan["runner"], source, elapsed)
            self.ui_queue.put(("analysis_done", (plan, code, dangers, notes, model_used, source, elapsed, from_watcher, known_source)))

        threading.Thread(target=worker, name="AnalyzeWorker", daemon=True).start()

    def _apply_analysis(self, payload):
        if self.stopping:
            return
        plan, code, dangers, notes, model_used, source, elapsed, from_watcher, known_source = payload
        self._set_busy_controls(False)
        self.plan, self.warnings = plan, dangers
        if source == "LLM":
            self.root.title(f"Repo Cycle - {model_used}")
        flags = [f"⚠ {d}" for d in dangers] + notes
        flag_txt = f" | {', '.join(flags)}" if flags else ""
        is_warn = bool(dangers) or plan["risk"] == "high"
        msg = f"[{plan['kind'].upper()}/{plan['runner']}] {plan['summary']} ({source}: {elapsed:.2f}s){flag_txt}"
        self._set_info(msg, _YARU["red"] if is_warn else _YARU["green"])
        self._set_box(code)
        self._push_history(
            f"[{plan['kind'].upper()}] {plan['summary'][:32]}",
            code, code, plan=plan, blocks=list(self.blocks), warnings=list(dangers),
        )
        self._set_run_enabled(True)

        if should_auto_run_inspect(plan, code, from_watcher, known_source, REPO_DIR):
            logger.info("Auto-running %s (%s)", plan["kind"], plan["runner"])
            self._launch_execution(code, plan["runner"], plan["kind"], f"auto {plan['kind']}")
            return

        if from_watcher:
            lines = code.splitlines()
            preview = (lines[0][:52] if lines else "")
            self.show_toast(
                f"{msg}\n{preview}",
                color=_YARU["red"] if is_warn else _YARU["green"],
                border=_YARU["red"] if is_warn else _YARU["green"],
                show_run=True,
            )

    # ---- execution (with live streaming) ----
    def _set_active_proc(self, proc):
        with self._proc_lock:
            self.active_proc = proc
            if proc is not None and self.stopping:
                kill_tree(proc)

    def _launch_execution(self, code: str, runner: str, kind: str, label: str):
        allow_triage = self.llm_ready
        self._set_busy_controls(True)
        self._set_run_enabled(False)
        self.run_id += 1
        run_id = self.run_id
        with self._stream_lock:
            self._stream_chunks.clear()
        self._streaming_active = True
        self._set_box(f"$ Running {label} ({runner}) in {REPO_DIR.name}...\n\n")
        self._set_info(f"Running {label} in {REPO_DIR.name}...", _YARU["text"])
        if self.toast.state() == "normal":
            self.show_toast(f"Running {label}...", color=_YARU["text"], border="#757575", show_run=False)

        def on_stream(chunk: str):
            with self._stream_lock:
                self._stream_chunks.append(chunk)

        def worker():
            t0 = time.perf_counter()
            try:
                rc, out, start_ts = run_snippet(
                    code, runner, REPO_DIR, float(CFG.get("exec_timeout_sec", 600)),
                    self._set_active_proc, on_output=on_stream,
                    allow_dirty=bool(self.allow_dirty_var.get()),
                )
                if self.stopping or run_id in self._cancelled_exec_ids:
                    return
                has_err = (rc != 0) or (kind not in ("inspect", "repo_map") and has_output_error(out))
                reply, note = compose_reply(kind, rc, out, start_ts, int(CFG.get("max_output_chars", 60000)))
                elapsed = time.perf_counter() - t0
                logger.info("Executed kind=%s rc=%s has_err=%s in %.2fs (%s)", kind, rc, has_err, elapsed, note)
                self.ui_queue.put(("exec_done", (rc, reply, f"Exec: {elapsed:.2f}s | {note}", run_id, label, kind, has_err)))
                if has_err and out and not self.stopping and allow_triage:
                    triage = triage_failure(out)
                    if triage:
                        self.ui_queue.put(("triage", (run_id, triage)))
            except Exception as e:
                logger.exception("Execution crashed")
                self.ui_queue.put(("exec_done", (-1, f"Runner crash: {e}\nSee {LOG_PATH}", f"Runner error: {e}", run_id, label, kind)))

        threading.Thread(target=worker, name="ExecWorker", daemon=True).start()

    def execute(self):
        if not self.plan or self.busy or self.stopping:
            return
        if not REPO_DIR.is_dir():
            messagebox.showerror("Config Error", f"repo_dir does not exist:\n{REPO_DIR}\nEdit {CONFIG_PATH}")
            return
        if needs_danger_confirmation(self.warnings, not self.auto_confirm_var.get()):
            self.bring_window_front()
            if not messagebox.askyesno(
                "Confirm risky snippet",
                "This snippet matches risky patterns:\n  - " + "\n  - ".join(self.warnings)
                + "\n\nReview the code in the window, then run it anyway?",
                parent=self.root,
            ):
                return
        plan = self.plan
        code = self.blocks[plan["block_index"]]["code"]
        self._launch_execution(code, plan["runner"], plan["kind"], plan["kind"])

    def _apply_execution(self, payload):
        rc, reply, note, run_id, label, kind = payload[:6]
        has_err = payload[6] if len(payload) > 6 else (rc != 0)
        if self.stopping or run_id in self._cancelled_exec_ids:
            return
        self._flush_stream_chunks()
        self._streaming_active = False
        self._set_busy_controls(False)
        if self.plan is not None:
            self._set_run_enabled(True)
        seq = get_clip_seq()
        if not (kind in ("inspect", "repo_map") and not has_err):
            if seq != -1 and seq != self.last_seq and seq not in self.own_seqs:
                note += " | ⚠ something you copied during the run was replaced - re-copy it"
        self.set_clipboard(reply)
        self._set_box(reply)
        self._push_history(f"Reply (exit={rc}): {label[:28]}", reply, reply)
        self._refresh_git_pill_async()
        if not has_err:
            self._set_info(f"Done (exit=0). {note}. Paste into AI Studio.", _YARU["green"])
            if self.toast.state() == "normal":
                self.show_toast(
                    f"✓ Done (exit=0) - Ready to Ctrl+V\n{note}",
                    color=_YARU["green"], border=_YARU["green"], show_run=False, auto_hide_ms=4500,
                )
        else:
            err_lbl = f"exit={rc}" if rc != 0 else "error in output, exit=0"
            self._set_info(f"Failed ({err_lbl}). {note}", _YARU["red"])
            if self.toast.state() == "normal":
                self.show_toast(
                    f"✗ Failed ({err_lbl}) - Output copied\n{note}",
                    color=_YARU["red"], border=_YARU["red"], show_run=False, auto_hide_ms=8000,
                )

    def _apply_triage(self, payload):
        run_id, triage = payload
        if self.stopping or run_id != self.run_id or self.busy:
            return
        self._set_info(f"{self.info.cget('text')} | Triage: {triage}", _YARU["red"])

    # ---- cancel & shutdown ----
    def cancel_run(self):
        if not self.busy or self.stopping:
            return
        logger.info("Cancel requested by user (run_id=%s, scout_id=%s)", self.run_id, self.scout_id)
        self._cancelled_exec_ids.add(self.run_id)
        self.scout_id += 1
        was_streaming = self._streaming_active
        self._flush_stream_chunks()
        self._streaming_active = False
        self.hide_toast()
        self._set_busy_controls(False)
        if self.plan is not None:
            self._set_run_enabled(True)
        if was_streaming:
            self._append_box("\n\n[cancelled by user]\n")
        self._set_info("Cancelled active task (app & LM Studio remain running).", _YARU["amber"])

        with self._proc_lock:
            proc = self.active_proc
        if proc is not None:
            threading.Thread(target=kill_tree, args=(proc,), name="CancelKill", daemon=True).start()

    def quit_all(self):
        if self.stopping:
            return
        self.stopping = True
        self._streaming_active = False
        logger.info("Quit requested by user")
        self.hide_toast()
        if getattr(self, "tray", None):
            self.tray.stop()
        self._set_busy_controls(True)
        self._set_run_enabled(False)
        self.cancel_btn.config(state="disabled", bg=_YARU["disabled_bg"])
        self.tray_btn.config(state="disabled", bg=_YARU["disabled_bg"])
        self.root.title("Repo Cycle - Quitting...")
        self._set_info("Stopping running tasks & LM Studio...", _YARU["red"])

        def worker():
            with self._proc_lock:
                proc = self.active_proc
            if proc is not None:
                kill_tree(proc)
            stop_lm_studio()
            self.ui_queue.put(("quit_app", None))

        threading.Thread(target=worker, name="QuitWorker", daemon=True).start()

    stop_all = quit_all

def main() -> None:
    set_dpi_awareness()
    root = tk.Tk()
    try:
        init_config()
        if not acquire_single_instance():
            messagebox.showinfo("Repo Cycle", "Repo Cycle is already running.")
            root.destroy()
            return
        RepoCycleApp(root)
        root.mainloop()
    except Exception as exc:
        logger.critical("Fatal startup crash", exc_info=True)
        try:
            messagebox.showerror("Repo Cycle Crash", f"{exc}\n\nSee {LOG_PATH}")
        except Exception:
            pass


if __name__ == "__main__":
    main()