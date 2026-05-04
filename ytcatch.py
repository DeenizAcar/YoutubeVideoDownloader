"""
YTCATCH — Personal YouTube Downloader
=====================================

A single-file desktop app for downloading YouTube videos for personal,
offline viewing. Built for Creative Commons content, your own uploads,
and fair-use scenarios.

DISCLAIMER
----------
This tool is for personal use. You are responsible for complying with
YouTube's Terms of Service and applicable copyright law in your
jurisdiction. Do not redistribute copyrighted material you do not own
or have a license to share. The authors provide this software "as is"
with no warranty.

USAGE
-----
    python ytcatch.py

Paste one or more YouTube URLs (one per line), pick a format and an
output folder, and click "Download". The clipboard watcher can
auto-append URLs you copy.

DEPENDENCIES
------------
    pip install yt-dlp customtkinter
Optional (for desktop notifications):
    pip install plyer
ffmpeg must be installed separately and available on PATH.
"""

from __future__ import annotations

import json
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable, Optional
from urllib.request import urlopen

try:
    import customtkinter as ctk
except ImportError:
    sys.stderr.write(
        "customtkinter is required. Install with: pip install customtkinter\n"
    )
    raise

try:
    import yt_dlp
except ImportError:
    sys.stderr.write("yt-dlp is required. Install with: pip install yt-dlp\n")
    raise

try:
    from plyer import notification as _plyer_notification  # type: ignore
except Exception:
    _plyer_notification = None


# ---------------------------------------------------------------------------
# Constants and theme
# ---------------------------------------------------------------------------

APP_NAME = "YTCATCH"
APP_SUBTITLE = "PERSONAL DOWNLOADER"

CONFIG_DIR = Path.home() / ".ytcatch"
CONFIG_FILE = CONFIG_DIR / "config.json"
HISTORY_FILE = CONFIG_DIR / "history.json"
DEFAULT_OUTPUT = Path.home() / "Downloads" / "ytcatch"

YOUTUBE_URL_REGEX = re.compile(
    r"(https?://(?:www\.|m\.)?(?:youtube\.com/(?:watch\?v=|playlist\?list=|shorts/)[^\s&]+(?:&[^\s]*)?|youtu\.be/[^\s?]+(?:\?[^\s]*)?))",
    re.IGNORECASE,
)

# CODEX-ish palette
COLOR_BG = "#0a0a0c"
COLOR_SURFACE = "#14141a"
COLOR_SURFACE_2 = "#1c1c24"
COLOR_BORDER = "#26262e"
COLOR_BORDER_HI = "#3a3a44"
COLOR_TEXT = "#fafafa"
COLOR_TEXT_MUTED = "#8a8a94"
COLOR_ACCENT = "#e63946"
COLOR_ACCENT_HOVER = "#c92e3b"
COLOR_OK = "#4ade80"
COLOR_WARN = "#f59e0b"
COLOR_ERR = "#ef4444"

FORMATS = [
    "Best video (MP4, highest available)",
    "1080p MP4",
    "720p MP4",
    "480p MP4",
    "Audio only (MP3, 192kbps)",
    "Audio only (M4A, original quality)",
]

DEFAULT_TEMPLATE = "%(title)s.%(ext)s"

# Windows-illegal filename characters
WIN_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------


def ensure_config_dir() -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass


def detect_ffmpeg() -> bool:
    exe = shutil.which("ffmpeg")
    if not exe:
        return False
    try:
        subprocess.run(
            [exe, "-version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=True,
        )
        return True
    except (subprocess.SubprocessError, OSError):
        return False


def open_file_location(path: Path) -> None:
    """Cross-platform reveal-in-folder."""
    if not path.exists():
        return
    system = platform.system()
    try:
        if system == "Windows":
            subprocess.Popen(["explorer", "/select,", str(path)])
        elif system == "Darwin":
            subprocess.Popen(["open", "-R", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path.parent)])
    except OSError:
        pass


def humanize_bytes(n: float) -> str:
    if n is None:
        return "—"
    units = ["B", "KB", "MB", "GB", "TB"]
    i = 0
    while n >= 1024 and i < len(units) - 1:
        n /= 1024
        i += 1
    return f"{n:.1f} {units[i]}"


def humanize_seconds(s: Optional[float]) -> str:
    if s is None:
        return "—"
    s = int(s)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{sec:02d}"
    return f"{m}:{sec:02d}"


def sanitize_for_windows(name: str) -> str:
    return WIN_BAD_CHARS.sub("_", name).strip().rstrip(".")


def is_youtube_url(s: str) -> bool:
    return bool(YOUTUBE_URL_REGEX.search(s.strip()))


def extract_youtube_urls(text: str) -> list[str]:
    return [m.group(1) for m in YOUTUBE_URL_REGEX.finditer(text)]


def pick_best_font(candidates: list[str], size: int, *, slant: str = "roman",
                   weight: str = "normal") -> tuple[str, int, str, str]:
    """Pick first installed font from candidates; return tuple usable as font spec."""
    try:
        installed = set(tkfont.families())
    except Exception:
        installed = set()
    for c in candidates:
        if c in installed:
            return (c, size, weight, slant)
    return (candidates[-1], size, weight, slant)


def font_spec(name: str, size: int, *, slant: str = "roman",
              weight: str = "normal") -> tuple:
    if slant == "italic" and weight == "bold":
        return (name, size, "bold italic")
    if slant == "italic":
        return (name, size, "italic")
    if weight == "bold":
        return (name, size, "bold")
    return (name, size)


# ---------------------------------------------------------------------------
# Config and history
# ---------------------------------------------------------------------------


DEFAULT_CONFIG: dict[str, Any] = {
    "output_folder": str(DEFAULT_OUTPUT),
    "concurrent_downloads": 2,
    "default_format": FORMATS[0],
    "filename_template": DEFAULT_TEMPLATE,
    "embed_thumbnails_mp3": True,
    "download_subtitles": False,
    "skip_if_exists": True,
}


def load_config() -> dict[str, Any]:
    ensure_config_dir()
    if not CONFIG_FILE.exists():
        return dict(DEFAULT_CONFIG)
    try:
        with CONFIG_FILE.open("r", encoding="utf-8") as f:
            data = json.load(f)
        merged = dict(DEFAULT_CONFIG)
        merged.update({k: v for k, v in data.items() if k in DEFAULT_CONFIG})
        return merged
    except (OSError, json.JSONDecodeError):
        return dict(DEFAULT_CONFIG)


def save_config(cfg: dict[str, Any]) -> None:
    ensure_config_dir()
    try:
        with CONFIG_FILE.open("w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


def load_history() -> list[dict[str, Any]]:
    ensure_config_dir()
    if not HISTORY_FILE.exists():
        return []
    try:
        with HISTORY_FILE.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return []


def append_history(entry: dict[str, Any]) -> None:
    ensure_config_dir()
    items = load_history()
    items.append(entry)
    try:
        with HISTORY_FILE.open("w", encoding="utf-8") as f:
            json.dump(items, f, indent=2)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Format option mapping (for yt-dlp)
# ---------------------------------------------------------------------------


def ytdlp_options_for_format(label: str, has_ffmpeg: bool) -> dict[str, Any]:
    """Translate UI format label into yt-dlp options."""
    opts: dict[str, Any] = {}
    if label.startswith("Best video"):
        opts["format"] = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"
        if has_ffmpeg:
            opts["merge_output_format"] = "mp4"
    elif label == "1080p MP4":
        opts["format"] = (
            "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/"
            "best[height<=1080][ext=mp4]/best"
        )
        if has_ffmpeg:
            opts["merge_output_format"] = "mp4"
    elif label == "720p MP4":
        opts["format"] = (
            "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/"
            "best[height<=720][ext=mp4]/best"
        )
        if has_ffmpeg:
            opts["merge_output_format"] = "mp4"
    elif label == "480p MP4":
        opts["format"] = (
            "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/"
            "best[height<=480][ext=mp4]/best"
        )
        if has_ffmpeg:
            opts["merge_output_format"] = "mp4"
    elif label.startswith("Audio only (MP3"):
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ]
    elif label.startswith("Audio only (M4A"):
        opts["format"] = "bestaudio[ext=m4a]/bestaudio/best"
    return opts


# ---------------------------------------------------------------------------
# Download job state
# ---------------------------------------------------------------------------


@dataclass
class DownloadJob:
    url: str
    row_id: str  # treeview iid
    status: str = "queued"  # queued | downloading | done | failed | cancelled
    title: str = ""
    duration: Optional[float] = None
    progress: float = 0.0  # 0..1
    speed: Optional[float] = None
    eta: Optional[float] = None
    error: str = ""
    final_path: Optional[str] = None
    cancel_flag: threading.Event = field(default_factory=threading.Event)
    format_label: str = ""


class CancelledByUser(Exception):
    pass


# ---------------------------------------------------------------------------
# Main App
# ---------------------------------------------------------------------------


class App(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()

        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("dark-blue")

        self.title(f"{APP_NAME} — {APP_SUBTITLE}")
        self.geometry("900x680")
        self.minsize(720, 560)
        self.configure(fg_color=COLOR_BG)

        # State
        self.config_data: dict[str, Any] = load_config()
        self.has_ffmpeg: bool = detect_ffmpeg()
        self.jobs: dict[str, DownloadJob] = {}
        self.work_queue: "queue.Queue[DownloadJob]" = queue.Queue()
        self.active_workers: list[threading.Thread] = []
        self.shutdown_flag = threading.Event()
        self.clipboard_watching = False
        self.last_clipboard_text = ""
        self.completed_count = 0
        self.total_count = 0

        # Fonts
        self.f_display = pick_best_font(
            ["Fraunces", "Georgia"], 28, slant="italic", weight="bold"
        )
        self.f_subtitle = pick_best_font(
            ["JetBrains Mono", "Consolas", "Menlo", "Courier New"], 10
        )
        self.f_body = pick_best_font(
            ["Manrope", "Segoe UI", "SF Pro Text", "Cantarell", "Helvetica"], 12
        )
        self.f_body_bold = (self.f_body[0], self.f_body[1], "bold")
        self.f_mono = pick_best_font(
            ["JetBrains Mono", "Consolas", "Menlo", "Courier New"], 11
        )
        self.f_heading = pick_best_font(
            ["Fraunces", "Georgia"], 14, slant="italic", weight="bold"
        )

        # ttk style for the queue Treeview (customtkinter doesn't ship a tree)
        self._init_ttk_style()

        self._build_ui()
        self._start_workers()
        self._poll_clipboard()

        if not self.has_ffmpeg:
            self.after(300, self._show_ffmpeg_warning)

        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------- Styling ----------

    def _init_ttk_style(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "Queue.Treeview",
            background=COLOR_SURFACE,
            fieldbackground=COLOR_SURFACE,
            foreground=COLOR_TEXT,
            rowheight=28,
            borderwidth=0,
            font=self.f_body,
        )
        style.configure(
            "Queue.Treeview.Heading",
            background=COLOR_SURFACE_2,
            foreground=COLOR_TEXT_MUTED,
            relief="flat",
            borderwidth=0,
            font=(self.f_subtitle[0], 9, "bold"),
        )
        style.map(
            "Queue.Treeview",
            background=[("selected", COLOR_BORDER_HI)],
            foreground=[("selected", COLOR_TEXT)],
        )
        style.layout("Queue.Treeview", [
            ("Queue.Treeview.treearea", {"sticky": "nswe"})
        ])

    # ---------- UI build ----------

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        self._build_header()
        self._build_body()
        self._build_footer()

    def _build_header(self) -> None:
        header = ctk.CTkFrame(self, fg_color=COLOR_BG, corner_radius=0,
                              height=80)
        header.grid(row=0, column=0, sticky="ew", padx=24, pady=(20, 8))
        header.grid_columnconfigure(1, weight=1)

        title_lbl = ctk.CTkLabel(
            header,
            text=APP_NAME,
            text_color=COLOR_TEXT,
            font=font_spec(self.f_display[0], 32, slant="italic", weight="bold"),
        )
        title_lbl.grid(row=0, column=0, sticky="w")

        sub_lbl = ctk.CTkLabel(
            header,
            text="  " + APP_SUBTITLE,
            text_color=COLOR_TEXT_MUTED,
            font=font_spec(self.f_subtitle[0], 10),
        )
        sub_lbl.grid(row=0, column=1, sticky="sw", pady=(0, 8))

        gear_btn = ctk.CTkButton(
            header,
            text="⚙  Settings",
            width=110,
            height=32,
            fg_color=COLOR_SURFACE,
            hover_color=COLOR_SURFACE_2,
            border_color=COLOR_BORDER,
            border_width=1,
            text_color=COLOR_TEXT,
            font=self.f_body,
            command=self._open_settings,
        )
        gear_btn.grid(row=0, column=2, sticky="e", padx=(8, 0))

    def _build_body(self) -> None:
        body = ctk.CTkFrame(self, fg_color=COLOR_BG, corner_radius=0)
        body.grid(row=1, column=0, sticky="nsew", padx=24, pady=8)
        body.grid_columnconfigure(0, weight=2, minsize=320)  # ~40%
        body.grid_columnconfigure(1, weight=3)               # ~60%
        body.grid_rowconfigure(0, weight=1)

        self._build_left_panel(body)
        self._build_right_panel(body)

    def _build_left_panel(self, parent: ctk.CTkFrame) -> None:
        left = ctk.CTkFrame(parent, fg_color=COLOR_SURFACE,
                            border_color=COLOR_BORDER, border_width=1,
                            corner_radius=8)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        left.grid_columnconfigure(0, weight=1)
        left.grid_rowconfigure(1, weight=1)

        # URL header + clipboard toggle
        url_head = ctk.CTkFrame(left, fg_color="transparent")
        url_head.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 4))
        url_head.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            url_head,
            text="URLs",
            text_color=COLOR_TEXT,
            font=font_spec(self.f_heading[0], 14, slant="italic", weight="bold"),
        ).grid(row=0, column=0, sticky="w")

        self.clip_indicator = ctk.CTkLabel(
            url_head, text="●", text_color=COLOR_TEXT_MUTED,
            font=(self.f_body[0], 14, "bold"),
        )
        self.clip_indicator.grid(row=0, column=1, padx=(0, 6))

        self.clip_btn = ctk.CTkButton(
            url_head, text="Auto-paste OFF", width=130, height=28,
            fg_color=COLOR_SURFACE_2, hover_color=COLOR_BORDER,
            border_color=COLOR_BORDER, border_width=1,
            text_color=COLOR_TEXT, font=self.f_body,
            command=self._toggle_clipboard,
        )
        self.clip_btn.grid(row=0, column=2, sticky="e")

        # URL textarea
        self.url_text = ctk.CTkTextbox(
            left,
            fg_color=COLOR_SURFACE_2,
            border_color=COLOR_BORDER,
            border_width=1,
            text_color=COLOR_TEXT,
            font=self.f_mono,
            corner_radius=6,
            wrap="none",
        )
        self.url_text.grid(row=1, column=0, sticky="nsew",
                           padx=16, pady=(0, 8))
        self.url_text.insert(
            "1.0",
            "")  # empty by default

        # Format picker
        fmt_frame = ctk.CTkFrame(left, fg_color="transparent")
        fmt_frame.grid(row=2, column=0, sticky="ew", padx=16, pady=(8, 4))
        fmt_frame.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            fmt_frame, text="Format",
            text_color=COLOR_TEXT,
            font=font_spec(self.f_heading[0], 13, slant="italic", weight="bold"),
        ).grid(row=0, column=0, sticky="w", pady=(0, 4))

        self.format_var = tk.StringVar(value=self.config_data["default_format"])
        for i, fmt in enumerate(FORMATS):
            disabled = (
                "Audio only (MP3" in fmt or "Best video" in fmt
                or "1080p" in fmt or "720p" in fmt or "480p" in fmt
            ) and not self.has_ffmpeg and "Audio only (MP3" in fmt
            rb = ctk.CTkRadioButton(
                fmt_frame, text=fmt, variable=self.format_var, value=fmt,
                fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT_HOVER,
                border_color=COLOR_BORDER_HI, text_color=COLOR_TEXT,
                font=self.f_body,
            )
            rb.grid(row=i + 1, column=0, sticky="w", pady=2)
            if disabled:
                rb.configure(state="disabled",
                             text=fmt + "  (needs ffmpeg)")

        # Output folder picker
        out_frame = ctk.CTkFrame(left, fg_color="transparent")
        out_frame.grid(row=3, column=0, sticky="ew", padx=16, pady=(10, 4))
        out_frame.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(
            out_frame, text="Folder",
            text_color=COLOR_TEXT,
            font=font_spec(self.f_heading[0], 13, slant="italic", weight="bold"),
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))

        ctk.CTkButton(
            out_frame, text="Choose folder…", width=120, height=30,
            fg_color=COLOR_SURFACE_2, hover_color=COLOR_BORDER,
            border_color=COLOR_BORDER, border_width=1,
            text_color=COLOR_TEXT, font=self.f_body,
            command=self._choose_folder,
        ).grid(row=1, column=0, sticky="w")

        self.folder_lbl = ctk.CTkLabel(
            out_frame, text=self.config_data["output_folder"],
            text_color=COLOR_TEXT_MUTED, font=self.f_mono, anchor="w",
            wraplength=240, justify="left",
        )
        self.folder_lbl.grid(row=1, column=1, sticky="ew", padx=(8, 0))

        # Filename template
        tpl_frame = ctk.CTkFrame(left, fg_color="transparent")
        tpl_frame.grid(row=4, column=0, sticky="ew", padx=16, pady=(10, 4))
        tpl_frame.grid_columnconfigure(0, weight=1)

        tpl_head = ctk.CTkFrame(tpl_frame, fg_color="transparent")
        tpl_head.grid(row=0, column=0, sticky="ew")
        tpl_head.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            tpl_head, text="Filename template",
            text_color=COLOR_TEXT,
            font=font_spec(self.f_heading[0], 13, slant="italic", weight="bold"),
        ).grid(row=0, column=0, sticky="w")
        tpl_help = ctk.CTkButton(
            tpl_head, text="?", width=24, height=24,
            fg_color=COLOR_SURFACE_2, hover_color=COLOR_BORDER,
            text_color=COLOR_TEXT_MUTED, font=self.f_body,
            border_color=COLOR_BORDER, border_width=1,
            command=self._show_template_help,
        )
        tpl_help.grid(row=0, column=1, sticky="e")

        self.template_var = tk.StringVar(value=self.config_data["filename_template"])
        self.template_entry = ctk.CTkEntry(
            tpl_frame, textvariable=self.template_var,
            fg_color=COLOR_SURFACE_2, border_color=COLOR_BORDER,
            text_color=COLOR_TEXT, font=self.f_mono, height=30,
        )
        self.template_entry.grid(row=1, column=0, sticky="ew", pady=(4, 0))

        # Action buttons
        actions = ctk.CTkFrame(left, fg_color="transparent")
        actions.grid(row=5, column=0, sticky="ew", padx=16, pady=(14, 16))
        actions.grid_columnconfigure(0, weight=1)
        actions.grid_columnconfigure(1, weight=1)

        self.download_btn = ctk.CTkButton(
            actions, text="Download", height=38,
            fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT_HOVER,
            text_color="#ffffff",
            font=(self.f_body[0], 13, "bold"),
            command=self._on_download_click,
        )
        self.download_btn.grid(row=0, column=0, sticky="ew", padx=(0, 4))

        self.cancel_all_btn = ctk.CTkButton(
            actions, text="Cancel all", height=38,
            fg_color=COLOR_SURFACE_2, hover_color=COLOR_BORDER,
            border_color=COLOR_BORDER, border_width=1,
            text_color=COLOR_TEXT,
            font=self.f_body,
            command=self._cancel_all,
        )
        self.cancel_all_btn.grid(row=0, column=1, sticky="ew", padx=(4, 0))

    def _build_right_panel(self, parent: ctk.CTkFrame) -> None:
        right = ctk.CTkFrame(parent, fg_color=COLOR_SURFACE,
                             border_color=COLOR_BORDER, border_width=1,
                             corner_radius=8)
        right.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(2, weight=1)

        # Tabs: Queue / History
        tabs = ctk.CTkFrame(right, fg_color="transparent")
        tabs.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 4))
        tabs.grid_columnconfigure(2, weight=1)

        self.queue_tab_btn = ctk.CTkButton(
            tabs, text="Queue", width=90, height=28,
            fg_color=COLOR_SURFACE_2, hover_color=COLOR_BORDER,
            border_color=COLOR_BORDER, border_width=1,
            text_color=COLOR_TEXT, font=self.f_body,
            command=lambda: self._switch_tab("queue"),
        )
        self.queue_tab_btn.grid(row=0, column=0, padx=(0, 4))

        self.history_tab_btn = ctk.CTkButton(
            tabs, text="History", width=90, height=28,
            fg_color="transparent", hover_color=COLOR_SURFACE_2,
            border_color=COLOR_BORDER, border_width=1,
            text_color=COLOR_TEXT_MUTED, font=self.f_body,
            command=lambda: self._switch_tab("history"),
        )
        self.history_tab_btn.grid(row=0, column=1)

        self.tab_info_lbl = ctk.CTkLabel(
            tabs, text="0 in queue", text_color=COLOR_TEXT_MUTED,
            font=font_spec(self.f_subtitle[0], 10),
        )
        self.tab_info_lbl.grid(row=0, column=2, sticky="e")

        # Queue container (Treeview)
        self.queue_container = ctk.CTkFrame(right, fg_color=COLOR_SURFACE,
                                            corner_radius=0)
        self.queue_container.grid(row=2, column=0, sticky="nsew",
                                  padx=14, pady=(8, 12))
        self.queue_container.grid_columnconfigure(0, weight=1)
        self.queue_container.grid_rowconfigure(0, weight=1)

        cols = ("title", "duration", "format", "status", "progress")
        self.queue_tree = ttk.Treeview(
            self.queue_container, columns=cols, show="headings",
            style="Queue.Treeview", selectmode="browse",
        )
        self.queue_tree.heading("title", text="TITLE")
        self.queue_tree.heading("duration", text="DURATION")
        self.queue_tree.heading("format", text="FORMAT")
        self.queue_tree.heading("status", text="STATUS")
        self.queue_tree.heading("progress", text="PROGRESS")
        self.queue_tree.column("title", anchor="w", width=240, stretch=True)
        self.queue_tree.column("duration", anchor="w", width=80, stretch=False)
        self.queue_tree.column("format", anchor="w", width=120, stretch=False)
        self.queue_tree.column("status", anchor="w", width=110, stretch=False)
        self.queue_tree.column("progress", anchor="w", width=90, stretch=False)
        self.queue_tree.grid(row=0, column=0, sticky="nsew")

        vsb = ttk.Scrollbar(self.queue_container, orient="vertical",
                            command=self.queue_tree.yview)
        vsb.grid(row=0, column=1, sticky="ns")
        self.queue_tree.configure(yscrollcommand=vsb.set)

        self.queue_tree.bind("<Button-3>", self._on_queue_right_click)
        self.queue_tree.bind("<Double-1>", self._on_queue_double_click)

        # History container (hidden initially)
        self.history_container = ctk.CTkFrame(right, fg_color=COLOR_SURFACE,
                                              corner_radius=0)
        self.history_container.grid_columnconfigure(0, weight=1)
        self.history_container.grid_rowconfigure(0, weight=1)

        self.history_tree = ttk.Treeview(
            self.history_container,
            columns=("title", "format", "date", "path"),
            show="headings", style="Queue.Treeview", selectmode="browse",
        )
        self.history_tree.heading("title", text="TITLE")
        self.history_tree.heading("format", text="FORMAT")
        self.history_tree.heading("date", text="DATE")
        self.history_tree.heading("path", text="PATH")
        self.history_tree.column("title", anchor="w", width=240, stretch=True)
        self.history_tree.column("format", anchor="w", width=120, stretch=False)
        self.history_tree.column("date", anchor="w", width=140, stretch=False)
        self.history_tree.column("path", anchor="w", width=160, stretch=True)
        self.history_tree.grid(row=0, column=0, sticky="nsew")
        hvsb = ttk.Scrollbar(self.history_container, orient="vertical",
                             command=self.history_tree.yview)
        hvsb.grid(row=0, column=1, sticky="ns")
        self.history_tree.configure(yscrollcommand=hvsb.set)
        self.history_tree.bind("<Double-1>", self._on_history_double_click)

        # Overall progress bar above queue
        prog_frame = ctk.CTkFrame(right, fg_color="transparent")
        prog_frame.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 4))
        prog_frame.grid_columnconfigure(0, weight=1)

        self.overall_lbl = ctk.CTkLabel(
            prog_frame, text="Idle", text_color=COLOR_TEXT_MUTED,
            font=font_spec(self.f_subtitle[0], 10), anchor="w",
        )
        self.overall_lbl.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        self.overall_progress = ctk.CTkProgressBar(
            prog_frame, height=4, fg_color=COLOR_SURFACE_2,
            progress_color=COLOR_ACCENT, corner_radius=2,
        )
        self.overall_progress.grid(row=1, column=0, sticky="ew")
        self.overall_progress.set(0)

    def _build_footer(self) -> None:
        footer = ctk.CTkFrame(self, fg_color=COLOR_SURFACE_2,
                              corner_radius=0, height=32,
                              border_color=COLOR_BORDER, border_width=0)
        footer.grid(row=2, column=0, sticky="ew")
        footer.grid_columnconfigure(1, weight=1)

        ff_text = "✓ ffmpeg detected" if self.has_ffmpeg else "✗ ffmpeg missing"
        ff_color = COLOR_OK if self.has_ffmpeg else COLOR_ERR
        self.ffmpeg_lbl = ctk.CTkLabel(
            footer, text=ff_text, text_color=ff_color,
            font=font_spec(self.f_subtitle[0], 10),
        )
        self.ffmpeg_lbl.grid(row=0, column=0, padx=14, pady=6)

        self.stats_lbl = ctk.CTkLabel(
            footer, text="", text_color=COLOR_TEXT_MUTED,
            font=font_spec(self.f_subtitle[0], 10),
        )
        self.stats_lbl.grid(row=0, column=1, sticky="e", padx=14)

    # ---------- Tabs ----------

    def _switch_tab(self, name: str) -> None:
        if name == "queue":
            self.history_container.grid_forget()
            self.queue_container.grid(row=2, column=0, sticky="nsew",
                                      padx=14, pady=(8, 12))
            self.queue_tab_btn.configure(fg_color=COLOR_SURFACE_2,
                                         text_color=COLOR_TEXT)
            self.history_tab_btn.configure(fg_color="transparent",
                                           text_color=COLOR_TEXT_MUTED)
            self._refresh_queue_info()
        else:
            self.queue_container.grid_forget()
            self.history_container.grid(row=2, column=0, sticky="nsew",
                                        padx=14, pady=(8, 12))
            self.queue_tab_btn.configure(fg_color="transparent",
                                         text_color=COLOR_TEXT_MUTED)
            self.history_tab_btn.configure(fg_color=COLOR_SURFACE_2,
                                           text_color=COLOR_TEXT)
            self._reload_history_tree()

    def _reload_history_tree(self) -> None:
        for iid in self.history_tree.get_children():
            self.history_tree.delete(iid)
        items = load_history()
        for entry in reversed(items):
            self.history_tree.insert(
                "", "end",
                values=(
                    entry.get("title", "—"),
                    entry.get("format", "—"),
                    entry.get("date", "—"),
                    entry.get("path", "—"),
                ),
            )
        self.tab_info_lbl.configure(text=f"{len(items)} in history")

    def _refresh_queue_info(self) -> None:
        active = sum(1 for j in self.jobs.values()
                     if j.status in ("queued", "downloading"))
        total = len(self.jobs)
        if total:
            self.tab_info_lbl.configure(text=f"{active} active / {total} total")
        else:
            self.tab_info_lbl.configure(text="0 in queue")

    # ---------- Clipboard watcher ----------

    def _toggle_clipboard(self) -> None:
        self.clipboard_watching = not self.clipboard_watching
        if self.clipboard_watching:
            self.clip_btn.configure(text="Auto-paste ON",
                                    fg_color=COLOR_SURFACE,
                                    border_color=COLOR_ACCENT)
            self.clip_indicator.configure(text_color=COLOR_OK)
        else:
            self.clip_btn.configure(text="Auto-paste OFF",
                                    fg_color=COLOR_SURFACE_2,
                                    border_color=COLOR_BORDER)
            self.clip_indicator.configure(text_color=COLOR_TEXT_MUTED)

    def _poll_clipboard(self) -> None:
        if self.clipboard_watching:
            try:
                text = self.clipboard_get()
            except tk.TclError:
                text = ""
            if text and text != self.last_clipboard_text:
                self.last_clipboard_text = text
                if is_youtube_url(text):
                    current = self.url_text.get("1.0", "end")
                    if text.strip() not in current:
                        # pulse indicator
                        self.clip_indicator.configure(text_color="#7eff9f")
                        self.after(250, lambda: self.clip_indicator.configure(
                            text_color=COLOR_OK))
                        if current.strip():
                            self.url_text.insert("end", "\n" + text.strip())
                        else:
                            self.url_text.insert("1.0", text.strip())
        self.after(1000, self._poll_clipboard)

    # ---------- Helpers ----------

    def _show_template_help(self) -> None:
        msg = (
            "yt-dlp filename templates use Python-style fields:\n\n"
            "  %(title)s     Video title\n"
            "  %(uploader)s  Channel name\n"
            "  %(id)s        YouTube video ID\n"
            "  %(ext)s       File extension (auto-set)\n"
            "  %(upload_date)s  YYYYMMDD\n"
            "  %(playlist_index)s  Index in playlist\n\n"
            "Default: %(title)s.%(ext)s\n"
            "Example: %(uploader)s - %(title)s [%(id)s].%(ext)s"
        )
        messagebox.showinfo("Filename template", msg, parent=self)

    def _show_ffmpeg_warning(self) -> None:
        sysname = platform.system()
        if sysname == "Windows":
            install = "winget install --id=Gyan.FFmpeg -e"
        elif sysname == "Darwin":
            install = "brew install ffmpeg"
        else:
            install = "sudo apt install ffmpeg   (or your distro's equivalent)"
        msg = (
            "ffmpeg was not found on your PATH.\n\n"
            "MP3 conversion and merged-stream MP4 downloads will be disabled.\n\n"
            f"Install with:\n    {install}\n\n"
            "Then restart YTCATCH."
        )
        messagebox.showwarning("ffmpeg missing", msg, parent=self)

    def _choose_folder(self) -> None:
        current = self.config_data.get("output_folder", str(DEFAULT_OUTPUT))
        chosen = filedialog.askdirectory(
            initialdir=current, parent=self,
            title="Choose output folder",
        )
        if chosen:
            self.config_data["output_folder"] = chosen
            self.folder_lbl.configure(text=chosen)
            save_config(self.config_data)

    # ---------- Settings dialog ----------

    def _open_settings(self) -> None:
        win = ctk.CTkToplevel(self)
        win.title("Settings")
        win.geometry("520x520")
        win.configure(fg_color=COLOR_BG)
        win.transient(self)
        try:
            win.grab_set()
        except tk.TclError:
            pass

        frame = ctk.CTkFrame(win, fg_color=COLOR_SURFACE,
                             border_color=COLOR_BORDER, border_width=1)
        frame.pack(fill="both", expand=True, padx=20, pady=20)
        frame.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            frame, text="Settings",
            font=font_spec(self.f_heading[0], 18, slant="italic", weight="bold"),
            text_color=COLOR_TEXT,
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=16, pady=(14, 12))

        # Output folder
        ctk.CTkLabel(frame, text="Output folder", text_color=COLOR_TEXT,
                     font=self.f_body).grid(row=1, column=0, sticky="w",
                                            padx=16, pady=4)
        out_var = tk.StringVar(value=self.config_data["output_folder"])
        out_entry = ctk.CTkEntry(frame, textvariable=out_var,
                                 fg_color=COLOR_SURFACE_2,
                                 border_color=COLOR_BORDER,
                                 text_color=COLOR_TEXT, font=self.f_mono)
        out_entry.grid(row=1, column=1, sticky="ew", padx=(0, 16), pady=4)

        # Concurrent
        ctk.CTkLabel(frame, text="Concurrent downloads", text_color=COLOR_TEXT,
                     font=self.f_body).grid(row=2, column=0, sticky="w",
                                            padx=16, pady=4)
        conc_var = tk.IntVar(value=self.config_data["concurrent_downloads"])
        conc_combo = ctk.CTkOptionMenu(
            frame, variable=conc_var,
            values=["1", "2", "3", "4", "5"],
            fg_color=COLOR_SURFACE_2, button_color=COLOR_BORDER,
            text_color=COLOR_TEXT, font=self.f_body,
            command=lambda v: conc_var.set(int(v)),
        )
        conc_combo.set(str(conc_var.get()))
        conc_combo.grid(row=2, column=1, sticky="w", padx=(0, 16), pady=4)

        # Default format
        ctk.CTkLabel(frame, text="Default format", text_color=COLOR_TEXT,
                     font=self.f_body).grid(row=3, column=0, sticky="w",
                                            padx=16, pady=4)
        fmt_var = tk.StringVar(value=self.config_data["default_format"])
        fmt_menu = ctk.CTkOptionMenu(
            frame, variable=fmt_var, values=FORMATS,
            fg_color=COLOR_SURFACE_2, button_color=COLOR_BORDER,
            text_color=COLOR_TEXT, font=self.f_body,
        )
        fmt_menu.grid(row=3, column=1, sticky="ew", padx=(0, 16), pady=4)

        # Filename template
        ctk.CTkLabel(frame, text="Filename template", text_color=COLOR_TEXT,
                     font=self.f_body).grid(row=4, column=0, sticky="w",
                                            padx=16, pady=4)
        tpl_var = tk.StringVar(value=self.config_data["filename_template"])
        ctk.CTkEntry(frame, textvariable=tpl_var,
                     fg_color=COLOR_SURFACE_2,
                     border_color=COLOR_BORDER,
                     text_color=COLOR_TEXT, font=self.f_mono).grid(
            row=4, column=1, sticky="ew", padx=(0, 16), pady=4
        )

        # Toggles
        embed_var = tk.BooleanVar(value=self.config_data["embed_thumbnails_mp3"])
        ctk.CTkCheckBox(frame, text="Embed thumbnails into MP3",
                        variable=embed_var, fg_color=COLOR_ACCENT,
                        text_color=COLOR_TEXT, font=self.f_body,
                        border_color=COLOR_BORDER_HI).grid(
            row=5, column=0, columnspan=2, sticky="w", padx=16, pady=8
        )
        sub_var = tk.BooleanVar(value=self.config_data["download_subtitles"])
        ctk.CTkCheckBox(frame, text="Download subtitles (auto + manual, .srt)",
                        variable=sub_var, fg_color=COLOR_ACCENT,
                        text_color=COLOR_TEXT, font=self.f_body,
                        border_color=COLOR_BORDER_HI).grid(
            row=6, column=0, columnspan=2, sticky="w", padx=16, pady=8
        )
        skip_var = tk.BooleanVar(value=self.config_data["skip_if_exists"])
        ctk.CTkCheckBox(frame, text="Skip if file exists",
                        variable=skip_var, fg_color=COLOR_ACCENT,
                        text_color=COLOR_TEXT, font=self.f_body,
                        border_color=COLOR_BORDER_HI).grid(
            row=7, column=0, columnspan=2, sticky="w", padx=16, pady=8
        )

        # Save / Cancel
        btn_row = ctk.CTkFrame(frame, fg_color="transparent")
        btn_row.grid(row=8, column=0, columnspan=2, sticky="ew", padx=16,
                     pady=(16, 16))
        btn_row.grid_columnconfigure(0, weight=1)

        def save_and_close() -> None:
            self.config_data["output_folder"] = out_var.get()
            try:
                self.config_data["concurrent_downloads"] = max(
                    1, min(5, int(conc_var.get()))
                )
            except (TypeError, ValueError):
                self.config_data["concurrent_downloads"] = 2
            self.config_data["default_format"] = fmt_var.get()
            self.config_data["filename_template"] = tpl_var.get() or DEFAULT_TEMPLATE
            self.config_data["embed_thumbnails_mp3"] = embed_var.get()
            self.config_data["download_subtitles"] = sub_var.get()
            self.config_data["skip_if_exists"] = skip_var.get()
            save_config(self.config_data)
            self.folder_lbl.configure(text=self.config_data["output_folder"])
            self.template_var.set(self.config_data["filename_template"])
            self._restart_workers_if_needed()
            win.destroy()

        ctk.CTkButton(btn_row, text="Cancel",
                      fg_color=COLOR_SURFACE_2, hover_color=COLOR_BORDER,
                      text_color=COLOR_TEXT, font=self.f_body,
                      border_color=COLOR_BORDER, border_width=1,
                      command=win.destroy).grid(row=0, column=1, padx=(0, 8))
        ctk.CTkButton(btn_row, text="Save",
                      fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT_HOVER,
                      text_color="#ffffff", font=(self.f_body[0], 12, "bold"),
                      command=save_and_close).grid(row=0, column=2)

    # ---------- Download click flow ----------

    def _on_download_click(self) -> None:
        raw = self.url_text.get("1.0", "end").strip()
        if not raw:
            messagebox.showinfo("YTCATCH", "Paste at least one URL first.",
                                parent=self)
            return
        urls: list[str] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            if is_youtube_url(line):
                urls.append(line)
        if not urls:
            messagebox.showwarning(
                "YTCATCH",
                "No valid YouTube URLs detected. Please check your input.",
                parent=self)
            return

        # Ensure output folder exists
        out = Path(self.config_data["output_folder"]).expanduser()
        try:
            out.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            messagebox.showerror("Folder error",
                                 f"Could not create folder:\n{out}\n{e}",
                                 parent=self)
            return

        fmt = self.format_var.get()
        # Process each URL: detect playlist and ask
        for url in urls:
            self._handle_url_submission(url, fmt)

        # Clear URL box once dispatched
        self.url_text.delete("1.0", "end")

    def _handle_url_submission(self, url: str, fmt: str) -> None:
        # Heuristic: if the URL has list= or /playlist, probe it for entries
        is_playlist_url = ("list=" in url) or ("playlist" in url)
        if not is_playlist_url:
            self._enqueue(url, fmt)
            return

        # Probe playlist info in background to avoid blocking UI
        threading.Thread(
            target=self._probe_playlist_then_prompt, args=(url, fmt),
            daemon=True,
        ).start()

    def _probe_playlist_then_prompt(self, url: str, fmt: str) -> None:
        try:
            with yt_dlp.YoutubeDL({
                "quiet": True, "skip_download": True,
                "extract_flat": "in_playlist", "ignoreerrors": True,
            }) as ydl:
                info = ydl.extract_info(url, download=False)
        except Exception as e:
            self.after(0, lambda: messagebox.showerror(
                "Playlist probe failed",
                f"Could not read playlist:\n{e}", parent=self))
            return
        if not info or info.get("_type") != "playlist":
            # Not actually a playlist response; treat as single
            self.after(0, lambda: self._enqueue(url, fmt))
            return
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            self.after(0, lambda: self._enqueue(url, fmt))
            return
        self.after(0, lambda: self._prompt_playlist(url, fmt, entries))

    def _prompt_playlist(self, url: str, fmt: str,
                         entries: list[dict[str, Any]]) -> None:
        win = ctk.CTkToplevel(self)
        win.title("Playlist detected")
        win.geometry("420x200")
        win.configure(fg_color=COLOR_BG)
        win.transient(self)
        try:
            win.grab_set()
        except tk.TclError:
            pass

        ctk.CTkLabel(
            win,
            text=f"Download all {len(entries)} videos in this playlist?",
            text_color=COLOR_TEXT,
            font=font_spec(self.f_heading[0], 14, slant="italic", weight="bold"),
            wraplength=380,
        ).pack(padx=20, pady=(20, 12))

        btn_frame = ctk.CTkFrame(win, fg_color="transparent")
        btn_frame.pack(pady=8)

        def yes_all() -> None:
            win.destroy()
            for e in entries:
                vid_url = e.get("url") or e.get("webpage_url")
                if vid_url and not vid_url.startswith("http"):
                    vid_url = f"https://www.youtube.com/watch?v={vid_url}"
                if vid_url:
                    self._enqueue(vid_url, fmt, prefetched_title=e.get("title"))

        def first_only() -> None:
            win.destroy()
            e = entries[0]
            vid_url = e.get("url") or e.get("webpage_url")
            if vid_url and not vid_url.startswith("http"):
                vid_url = f"https://www.youtube.com/watch?v={vid_url}"
            if vid_url:
                self._enqueue(vid_url, fmt, prefetched_title=e.get("title"))

        def pick_which() -> None:
            win.destroy()
            self._open_playlist_picker(entries, fmt)

        ctk.CTkButton(btn_frame, text="Yes, all",
                      fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT_HOVER,
                      text_color="#ffffff",
                      font=(self.f_body[0], 12, "bold"),
                      command=yes_all).pack(side="left", padx=4)
        ctk.CTkButton(btn_frame, text="Pick which ones",
                      fg_color=COLOR_SURFACE_2, hover_color=COLOR_BORDER,
                      border_color=COLOR_BORDER, border_width=1,
                      text_color=COLOR_TEXT, font=self.f_body,
                      command=pick_which).pack(side="left", padx=4)
        ctk.CTkButton(btn_frame, text="Just first video",
                      fg_color=COLOR_SURFACE_2, hover_color=COLOR_BORDER,
                      border_color=COLOR_BORDER, border_width=1,
                      text_color=COLOR_TEXT, font=self.f_body,
                      command=first_only).pack(side="left", padx=4)

    def _open_playlist_picker(self, entries: list[dict[str, Any]],
                              fmt: str) -> None:
        win = ctk.CTkToplevel(self)
        win.title("Pick videos")
        win.geometry("560x520")
        win.configure(fg_color=COLOR_BG)
        win.transient(self)
        try:
            win.grab_set()
        except tk.TclError:
            pass

        ctk.CTkLabel(
            win, text=f"Pick which of the {len(entries)} videos to download",
            text_color=COLOR_TEXT,
            font=font_spec(self.f_heading[0], 14, slant="italic", weight="bold"),
        ).pack(padx=16, pady=(14, 8), anchor="w")

        scroll = ctk.CTkScrollableFrame(
            win, fg_color=COLOR_SURFACE, border_color=COLOR_BORDER,
            border_width=1,
        )
        scroll.pack(fill="both", expand=True, padx=16, pady=8)

        vars_: list[tuple[tk.BooleanVar, dict[str, Any]]] = []
        for i, e in enumerate(entries, start=1):
            v = tk.BooleanVar(value=True)
            vars_.append((v, e))
            label = f"{i:>3}. {e.get('title') or e.get('id') or 'untitled'}"
            ctk.CTkCheckBox(scroll, text=label, variable=v,
                            fg_color=COLOR_ACCENT, text_color=COLOR_TEXT,
                            font=self.f_body,
                            border_color=COLOR_BORDER_HI).pack(
                anchor="w", padx=8, pady=2
            )

        btn_frame = ctk.CTkFrame(win, fg_color="transparent")
        btn_frame.pack(fill="x", padx=16, pady=(8, 14))

        def confirm() -> None:
            win.destroy()
            for v, e in vars_:
                if not v.get():
                    continue
                vid_url = e.get("url") or e.get("webpage_url")
                if vid_url and not vid_url.startswith("http"):
                    vid_url = f"https://www.youtube.com/watch?v={vid_url}"
                if vid_url:
                    self._enqueue(vid_url, fmt, prefetched_title=e.get("title"))

        ctk.CTkButton(btn_frame, text="Cancel",
                      fg_color=COLOR_SURFACE_2, hover_color=COLOR_BORDER,
                      border_color=COLOR_BORDER, border_width=1,
                      text_color=COLOR_TEXT, font=self.f_body,
                      command=win.destroy).pack(side="right", padx=4)
        ctk.CTkButton(btn_frame, text="Download selected",
                      fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT_HOVER,
                      text_color="#ffffff",
                      font=(self.f_body[0], 12, "bold"),
                      command=confirm).pack(side="right", padx=4)

    # ---------- Queue management ----------

    def _enqueue(self, url: str, fmt: str,
                 prefetched_title: Optional[str] = None) -> None:
        # Skip duplicates already in active queue
        for j in self.jobs.values():
            if j.url == url and j.status in ("queued", "downloading"):
                return
        title = prefetched_title or url
        row_id = self.queue_tree.insert(
            "", "end",
            values=(title, "—", fmt, "queued", "0%"),
        )
        job = DownloadJob(url=url, row_id=row_id, title=title,
                         format_label=fmt)
        self.jobs[row_id] = job
        self.work_queue.put(job)
        self.total_count += 1
        self._refresh_queue_info()
        self._update_overall()

    def _on_queue_right_click(self, event: tk.Event) -> None:
        iid = self.queue_tree.identify_row(event.y)
        if not iid:
            return
        job = self.jobs.get(iid)
        if not job:
            return
        menu = tk.Menu(self, tearoff=0, bg=COLOR_SURFACE_2,
                       fg=COLOR_TEXT, activebackground=COLOR_ACCENT,
                       activeforeground="#ffffff", bd=0)
        if job.status in ("queued", "downloading"):
            menu.add_command(label="Cancel",
                             command=lambda: self._cancel_job(iid))
        if job.status == "done" and job.final_path:
            menu.add_command(
                label="Open file location",
                command=lambda: open_file_location(Path(job.final_path)),
            )
        if job.status == "failed":
            menu.add_command(
                label=f"Error: {job.error[:60]}…" if len(job.error) > 60
                else f"Error: {job.error or 'unknown'}",
                state="disabled",
            )
        menu.add_separator()
        menu.add_command(label="Remove from list",
                         command=lambda: self._remove_job(iid))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _on_queue_double_click(self, _event: tk.Event) -> None:
        sel = self.queue_tree.selection()
        if not sel:
            return
        job = self.jobs.get(sel[0])
        if job and job.status == "done" and job.final_path:
            open_file_location(Path(job.final_path))
        elif job and job.status == "failed" and job.error:
            messagebox.showerror("Download failed", job.error, parent=self)

    def _on_history_double_click(self, _event: tk.Event) -> None:
        sel = self.history_tree.selection()
        if not sel:
            return
        vals = self.history_tree.item(sel[0], "values")
        if vals and len(vals) >= 4:
            p = Path(vals[3])
            open_file_location(p)

    def _cancel_job(self, row_id: str) -> None:
        job = self.jobs.get(row_id)
        if not job:
            return
        job.cancel_flag.set()
        if job.status == "queued":
            job.status = "cancelled"
            self._update_row(job)

    def _cancel_all(self) -> None:
        for job in self.jobs.values():
            if job.status in ("queued", "downloading"):
                job.cancel_flag.set()
                if job.status == "queued":
                    job.status = "cancelled"
                    self._update_row(job)

    def _remove_job(self, row_id: str) -> None:
        job = self.jobs.get(row_id)
        if job and job.status in ("queued", "downloading"):
            job.cancel_flag.set()
        try:
            self.queue_tree.delete(row_id)
        except tk.TclError:
            pass
        self.jobs.pop(row_id, None)
        self._refresh_queue_info()
        self._update_overall()

    # ---------- Worker pool ----------

    def _start_workers(self) -> None:
        n = max(1, min(5, int(self.config_data.get("concurrent_downloads", 2))))
        self.active_workers = []
        for _ in range(n):
            t = threading.Thread(target=self._worker_loop, daemon=True)
            t.start()
            self.active_workers.append(t)

    def _restart_workers_if_needed(self) -> None:
        # Simple approach: if more workers needed, start additional ones.
        # We do not kill existing workers (they idle on queue.get).
        target = max(1, min(5, int(self.config_data.get("concurrent_downloads", 2))))
        current = len(self.active_workers)
        for _ in range(max(0, target - current)):
            t = threading.Thread(target=self._worker_loop, daemon=True)
            t.start()
            self.active_workers.append(t)

    def _worker_loop(self) -> None:
        while not self.shutdown_flag.is_set():
            try:
                job = self.work_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if job.cancel_flag.is_set():
                job.status = "cancelled"
                self._safe_update(job)
                self.work_queue.task_done()
                continue
            self._run_job(job)
            self.work_queue.task_done()

    def _run_job(self, job: DownloadJob) -> None:
        job.status = "downloading"
        self._safe_update(job)

        out_dir = Path(self.config_data["output_folder"]).expanduser()
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            job.status = "failed"
            job.error = f"Could not create output folder: {e}"
            self._safe_update(job)
            return

        template = self.config_data.get("filename_template") or DEFAULT_TEMPLATE
        outtmpl = str(out_dir / template)

        ydl_opts: dict[str, Any] = {
            "outtmpl": outtmpl,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "ignoreerrors": False,
            "progress_hooks": [lambda d: self._progress_hook(job, d)],
            "restrictfilenames": False,
            "windowsfilenames": platform.system() == "Windows",
        }

        if self.config_data.get("skip_if_exists", True):
            ydl_opts["overwrites"] = False
            ydl_opts["nooverwrites"] = True

        if self.config_data.get("download_subtitles", False):
            ydl_opts["writesubtitles"] = True
            ydl_opts["writeautomaticsub"] = True
            ydl_opts["subtitleslangs"] = ["en", "en-US", "en-GB"]
            ydl_opts["subtitlesformat"] = "srt/best"

        # format-specific
        ydl_opts.update(ytdlp_options_for_format(job.format_label,
                                                 self.has_ffmpeg))

        # mp3 thumbnail embedding
        if (job.format_label.startswith("Audio only (MP3")
                and self.config_data.get("embed_thumbnails_mp3", True)
                and self.has_ffmpeg):
            ydl_opts.setdefault("postprocessors", []).extend([
                {"key": "EmbedThumbnail"},
                {"key": "FFmpegMetadata"},
            ])
            ydl_opts["writethumbnail"] = True

        # Cancellation: yt-dlp doesn't have a direct "cancel" API for the
        # main download; we raise from progress hook to bail mid-stream.
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(job.url, download=True)
            if isinstance(info, dict):
                # Determine final file path
                if "requested_downloads" in info and info["requested_downloads"]:
                    rd = info["requested_downloads"][0]
                    final_path = rd.get("filepath") or rd.get("_filename")
                else:
                    final_path = info.get("_filename") or info.get("filepath")
                if final_path:
                    job.final_path = final_path
                if not job.title or job.title == job.url:
                    job.title = info.get("title") or job.title
                job.duration = info.get("duration") or job.duration
            job.status = "done"
            job.progress = 1.0
            self._safe_update(job)
            self._record_history(job)
            self._maybe_notify_complete()
        except CancelledByUser:
            job.status = "cancelled"
            self._safe_update(job)
        except yt_dlp.utils.DownloadError as e:
            msg = str(e)
            job.status = "failed"
            # Friendlier messages for common cases
            low = msg.lower()
            if "private video" in low or "members-only" in low:
                job.error = "Video is private or members-only."
            elif "age" in low and "restrict" in low:
                job.error = "Video is age-restricted (login not supported)."
            elif "video unavailable" in low or "removed" in low:
                job.error = "Video is unavailable or has been removed."
            elif "not available in your country" in low or "geo" in low:
                job.error = "Video is region-blocked."
            else:
                job.error = msg.splitlines()[0][:240] if msg else "Download error"
            self._safe_update(job)
        except Exception as e:  # last-resort safety net
            job.status = "failed"
            job.error = f"{type(e).__name__}: {e}"
            self._safe_update(job)

    def _progress_hook(self, job: DownloadJob, d: dict[str, Any]) -> None:
        if job.cancel_flag.is_set():
            raise CancelledByUser()
        status = d.get("status")
        if status == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            downloaded = d.get("downloaded_bytes") or 0
            if total:
                job.progress = max(0.0, min(1.0, downloaded / total))
            job.speed = d.get("speed")
            job.eta = d.get("eta")
            info = d.get("info_dict") or {}
            t = info.get("title")
            if t and (not job.title or job.title == job.url):
                job.title = t
            dur = info.get("duration")
            if dur and not job.duration:
                job.duration = dur
            self._safe_update(job)
        elif status == "finished":
            job.progress = 1.0
            self._safe_update(job)

    # ---------- Threadsafe UI updates ----------

    def _safe_update(self, job: DownloadJob) -> None:
        try:
            self.after(0, lambda: self._update_row(job))
            self.after(0, self._update_overall)
        except RuntimeError:
            pass

    def _update_row(self, job: DownloadJob) -> None:
        if job.row_id not in self.queue_tree.get_children():
            return
        pct = f"{int(job.progress * 100)}%"
        dur = humanize_seconds(job.duration) if job.duration else "—"
        status_text = job.status
        if job.status == "downloading" and job.speed:
            status_text = f"⬇ {humanize_bytes(job.speed)}/s"
        try:
            self.queue_tree.item(
                job.row_id,
                values=(job.title or job.url, dur, job.format_label,
                        status_text, pct),
            )
        except tk.TclError:
            pass
        self._refresh_queue_info()

    def _update_overall(self) -> None:
        total = len(self.jobs)
        if total == 0:
            self.overall_lbl.configure(text="Idle")
            self.overall_progress.set(0)
            self.stats_lbl.configure(text="")
            return
        done = sum(1 for j in self.jobs.values() if j.status == "done")
        active = [j for j in self.jobs.values() if j.status == "downloading"]
        overall = sum(j.progress for j in self.jobs.values()) / total
        self.overall_progress.set(overall)
        speed = sum((j.speed or 0) for j in active)
        eta = max((j.eta or 0) for j in active) if active else 0
        if active:
            self.overall_lbl.configure(
                text=(
                    f"Downloading {done + len(active)} / {total}  ·  "
                    f"{int(overall*100)}%  ·  "
                    f"{humanize_bytes(speed)}/s  ·  "
                    f"ETA {humanize_seconds(eta)}"
                )
            )
        else:
            self.overall_lbl.configure(
                text=f"{done} / {total} complete  ·  {int(overall*100)}%"
            )
        self.stats_lbl.configure(text=f"{done}/{total} done")

    # ---------- History + notifications ----------

    def _record_history(self, job: DownloadJob) -> None:
        entry = {
            "title": job.title,
            "url": job.url,
            "format": job.format_label,
            "date": time.strftime("%Y-%m-%d %H:%M"),
            "path": job.final_path or "",
        }
        append_history(entry)

    def _maybe_notify_complete(self) -> None:
        active = [j for j in self.jobs.values()
                  if j.status in ("queued", "downloading")]
        if active:
            return
        # All done — notify (best-effort)
        try:
            self.bell()
        except tk.TclError:
            pass
        if _plyer_notification:
            try:
                _plyer_notification.notify(
                    title="YTCATCH",
                    message="All downloads complete.",
                    timeout=5,
                )
            except Exception:
                pass

    # ---------- Shutdown ----------

    def _on_close(self) -> None:
        self.shutdown_flag.set()
        for j in self.jobs.values():
            j.cancel_flag.set()
        save_config(self.config_data)
        self.destroy()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    ensure_config_dir()
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()


# ===========================================================================
# PACKAGING NOTES
# ===========================================================================
#
# Install dependencies:
#     pip install yt-dlp customtkinter
#     pip install plyer        # optional: desktop notifications
#
# ffmpeg is required for MP3 conversion and merged-MP4 downloads.
# Install ffmpeg separately:
#     Windows:   winget install --id=Gyan.FFmpeg -e
#     macOS:     brew install ffmpeg
#     Linux:     sudo apt install ffmpeg   (or your distro's package manager)
#
# Build a Windows one-file binary with PyInstaller:
#     pip install pyinstaller
#     pyinstaller --onefile --windowed --name YTCatch --icon=icon.ico ytcatch.py
#
# After building, place ffmpeg.exe alongside YTCatch.exe (or keep ffmpeg on
# the system PATH) so format conversion and stream merging work.
# ===========================================================================
