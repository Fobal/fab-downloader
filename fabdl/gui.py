# Copyright (C) 2026 Fobal - https://github.com/Fobal/fab-downloader
# SPDX-License-Identifier: GPL-3.0-only
"""Window for browsing the Fab library and saving builds to a folder, a project or an engine.

Network work runs on a background thread. Results come back through a queue that the Tk
main loop drains, because Tk widgets may only be touched from the main thread.
"""

from __future__ import annotations

import ctypes
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
import webbrowser
from functools import partial
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont
from typing import Any, Callable

from . import __version__, auth, workflow
from .auth import Session, SessionStore
from .download import DownloadCancelled
from .fab import LibraryItem, engine_sort_key, find_items
from .jobs import CANCELLED, DONE, FAILED, Job, JobQueue
from .install import ContentResult, InstallResult, PluginTarget, installed_plugins, project_builds
from .manifest import Manifest
from .net import HttpClient
from .project import Engine, Project, ProjectError, engine_from_folder, find_engines, load_project
from .records import BuildRecord, PlacedBuild, records_in_subfolders
from .settings import SETTINGS_PATH, Settings
from .workflow import EXPECTED_ERRORS, UpdateStatus

TITLE = "Fab Downloader"
ICON_PATH = Path(__file__).with_name("icon.ico")
ICON_PNG_PATH = Path(__file__).with_name("icon.png")  # For Tk on X11 and macOS, which cannot read .ico files.
_REPO_URL = "https://github.com/Fobal/fab-downloader"
_SPONSOR_URL = f"{_REPO_URL}#sponsor"
_MACOS = sys.platform == "darwin"
_COPY_PAGE_KEYS = "⌘A, ⌘C" if _MACOS else "Ctrl+A, Ctrl+C"
_HAND_CURSOR = "pointinghand" if _MACOS else "hand2"  # The native pointing hand on macOS.
FOLDER, PROJECT, ENGINE = "folder", "project", "engine"
_ACTION_LABELS = {FOLDER: "Download", PROJECT: "Add to project", ENGINE: "Install to engine"}
_PROJECT_HINT = "Choose your .uproject with the ... button next to Project."
_ENGINE_HINT = "No Unreal Engine installs were found. Choose an engine folder with the ... button."
_POLL_MS = 50
_LIBRARY_COLUMNS = ("title", "seller", "category", "type", "engines", "present")
_ALL_COLUMNS = (*_LIBRARY_COLUMNS, "status")  # Status joins once something has been queued.
_HEADINGS = {
    "title": "Title", "seller": "Seller", "category": "Category", "type": "Type", "engines": "Engines",
    "status": "Status",
}
_PRESENT_HEADINGS = {FOLDER: "Downloaded", PROJECT: "Installed", ENGINE: "Installed"}  # By destination.
_COLUMN_LIMITS = {  # Fitted widths stay in these bounds, in pixels at 96 dpi.
    "title": (200, 520), "seller": (80, 220), "category": (80, 200), "type": (70, 180), "engines": (70, 140), "present": (90, 260), "status": (90, 200),
}
_SORT_ARROWS = (" \u25b2", " \u25bc")  # Ascending, descending.
_CELL_PADDING = 24  # Pixels at 96 dpi around a cell's text.
_TIP_DELAY_MS = 500

# The window's light theme.
_BACKGROUND = "#FFFFFF"
_HEADER = "#F6F8FA"  # Header bar, list headings, striped rows and inactive fields.
_BORDER = "#D0D7DE"
_TEXT = "#1F2328"
_MUTED = "#59636E"
_DISABLED = "#8C959F"
_HOVER = "#EEF1F4"
_ACCENT = "#0969DA"
_ACCENT_HOVER = "#0757BA"
_SELECTED = "#DDF4FF"
_SPONSOR = "#BF3989"


class SignInRequired(Exception):
    """The saved Epic session ended."""

    def __init__(self) -> None:
        super().__init__("Your Epic session ended. Sign in again.")


def main() -> None:
    _enable_dpi_awareness()
    root = tk.Tk()
    App(root)
    root.mainloop()


def default_engine(versions: list[str], preferred: str | None) -> str:
    """Use the preferred engine version when the item has it, otherwise the newest."""
    return preferred if preferred in versions else versions[-1]


def fallback_engine(versions: list[str], picked: str) -> str | None:
    """The picked version, or else the newest one before it; None when every build is newer.

    Content saved in a newer engine can't be opened in an older one, so a newer build is no substitute.
    """
    older = [version for version in versions if engine_sort_key(version) <= engine_sort_key(picked)]
    return older[-1] if older else None


def engine_versions_of(items: list[LibraryItem]) -> list[str]:
    """Every engine version that at least one of the items has a build for, oldest first."""
    return sorted({version for item in items for version in item.engine_versions}, key=engine_sort_key)


class App:
    def __init__(
        self,
        root: tk.Tk,
        *,
        http: HttpClient | None = None,
        store: SessionStore | None = None,
        settings_path: Path = SETTINGS_PATH,
        start_thread: Callable[[Callable[[], None]], None] | None = None,
        engines: list[Engine] | None = None,
    ):
        self.root = root
        self.http = http or HttpClient()
        self.store = store or SessionStore.default()
        self.settings_path = settings_path
        self.settings = Settings.load(settings_path)
        self.start_thread = start_thread or (lambda task: threading.Thread(target=task, daemon=True).start())
        self.engines = _with_custom_engines(find_engines() if engines is None else engines, self.settings.custom_engines)
        self.session: Session | None = None
        self.project: Project | None = None
        self.items: list[LibraryItem] = []
        sort_column = self.settings.sort_column
        self.sort_column = sort_column if sort_column in _ALL_COLUMNS else "title"
        self.sort_reverse = self.settings.sort_descending
        self.dragged_column: str | None = None  # The column whose separator is being dragged.
        self.rows: dict[str, LibraryItem] = {}
        self.present: dict[str, list[PlacedBuild]] = {}  # The builds saved at the destination, by Fab asset id.
        self.unfinished: set[str] = set()  # Output folders in the download folder whose download stopped.
        self.scanned_folder = ""  # The download folder that present and unfinished describe.
        self.updates: dict[BuildRecord, UpdateStatus] = {}
        self.engine_selection: frozenset[str] | None = None  # Asset ids of the items the engine box was filled for.
        self.result_folder: Path | None = None
        self.jobs = JobQueue()
        self.job_text = ""  # What the running job is doing, for the status line.
        self.row_ids: dict[str, str] = {}  # Tree rows by Fab asset id; rows are recreated on every redraw.
        self.busy = False
        self.stop_event: threading.Event | None = None  # Set to cancel the running download.
        self.events: queue.Queue[Callable[[], None]] = queue.Queue()

        self._build()
        root.protocol("WM_DELETE_WINDOW", self._close)
        if _MACOS:
            # Quit in the app menu (Cmd+Q) would otherwise exit without asking about a running task,
            # and About would describe Tcl/Tk.
            root.createcommand("::tk::mac::Quit", self._close)
            root.createcommand("tkAboutDialog", self._show_about)
        root.bind("<Destroy>", self._destroyed, add="+")
        self._poll_job = root.after(_POLL_MS, self._poll)
        self._open_saved_project()
        self._apply_destination()
        self._run(
            "Checking the saved session...",
            lambda: auth.load_session(self.http, self.store),
            self._session_checked,
            on_error=lambda: self._set_session(None),
        )

    @property
    def destination(self) -> str:
        return self.destination_var.get()

    def selected_engine(self) -> Engine | None:
        """The engine picked for Install to engine."""
        index = self.engine_choice.current()
        return self.engines[index] if 0 <= index < len(self.engines) else None

    # Layout

    def _build(self) -> None:
        root = self.root
        root.title(TITLE)
        set_window_icon(root)
        scale = ui_scale(root)
        root.minsize(round(760 * scale), round(640 * scale))
        # A set size keeps the window still when the Status column or the sign-in steps appear;
        # otherwise Tk resizes it to fit whatever its widgets ask for. It has room for every list
        # column at its usual fitted width, but takes at most nine tenths of a small or scaled-up screen.
        width = min(round(1200 * scale), root.winfo_screenwidth() * 9 // 10)
        root.geometry(f"{width}x{round(720 * scale)}")
        root.columnconfigure(0, weight=1)
        root.rowconfigure(3, weight=1)
        self.fonts = _apply_theme(root)
        _use_select_all_shortcut(root)
        self.entry_menu = tk.Menu(root, tearoff=False)
        for label, event in (("Cut", "<<Cut>>"), ("Copy", "<<Copy>>"), ("Paste", "<<Paste>>"), ("Select all", "<<SelectAll>>")):
            self.entry_menu.add_command(label=label, command=partial(self._entry_menu_command, event))
        self.entry_menu_widget: ttk.Entry | None = None  # The field the menu was opened on.
        # Tk 8.6 on macOS reports the right button as button 2 and Tk 9 as button 3; Control-click
        # means the same there.
        for sequence in ("<Button-2>", "<Button-3>", "<Control-Button-1>") if _MACOS else ("<Button-3>",):
            root.bind_class("TEntry", sequence, self._show_entry_menu, add="+")

        header = ttk.Frame(root, style="Header.TFrame", padding=(16, 10))
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(1, weight=1)
        ttk.Label(header, text=TITLE, style="Title.TLabel").grid(row=0, column=0, sticky="w")
        self.account_label = ttk.Label(header, text="Checking the saved session...", style="Header.TLabel")
        self.account_label.grid(row=0, column=1, sticky="e", padx=(0, 10))
        self.sign_out_button = ttk.Button(header, text="Sign out", command=self._sign_out)
        self.sign_out_button.grid(row=0, column=2)
        self.sign_out_button.grid_remove()
        ttk.Frame(root, style="Border.TFrame", height=1).grid(row=1, column=0, sticky="ew")

        self.sign_in_frame = ttk.LabelFrame(root, text="Sign in to Epic", padding=12)
        self.sign_in_frame.grid(row=2, column=0, sticky="ew", padx=16, pady=(14, 0))
        self.sign_in_frame.columnconfigure(0, weight=1)
        ttk.Label(
            self.sign_in_frame, text="1. Open the Epic login page and sign in. The page then shows JSON text."
        ).grid(row=0, column=0, columnspan=2, sticky="w")
        self.login_button = ttk.Button(
            self.sign_in_frame, text="Open Epic login", style="Accent.TButton", command=self._open_login
        )
        self.login_button.grid(row=1, column=0, sticky="w", pady=(8, 0))
        ttk.Label(
            self.sign_in_frame,
            text=f'2. Copy the whole page ({_COPY_PAGE_KEYS}) or just the "authorizationCode" value, paste it here and sign in:',
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(14, 0))
        self.code_var = tk.StringVar()
        self.code_entry = ttk.Entry(self.sign_in_frame, textvariable=self.code_var)
        self.code_entry.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        self.code_entry.bind("<Return>", lambda _: self._sign_in())
        self.code_entry.bind("<<Paste>>", lambda _: self._paste_code())
        self.sign_in_button = ttk.Button(self.sign_in_frame, text="Sign in", command=self._sign_in)
        self.sign_in_button.grid(row=3, column=1, padx=(8, 0), pady=(8, 0))
        self.sign_in_frame.grid_remove()

        library = ttk.Frame(root, padding=(16, 14, 16, 0))
        library.grid(row=3, column=0, sticky="nsew")
        library.columnconfigure(1, weight=1)
        library.rowconfigure(1, weight=1)
        ttk.Label(library, text="Search").grid(row=0, column=0, sticky="w")
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self._show_items(fit=False))
        ttk.Entry(library, textvariable=self.search_var).grid(row=0, column=1, sticky="ew", padx=8)
        self.refresh_button = ttk.Button(library, text="Refresh", command=self._load_library)
        self.refresh_button.grid(row=0, column=2)
        self.updates_button = ttk.Button(library, text="Check for updates", command=self._check_updates)
        self.updates_button.grid(row=0, column=3, padx=(8, 0))
        # The list and its scrollbar share one border.
        listing = ttk.Frame(library, style="Border.TFrame", padding=1)
        listing.grid(row=1, column=0, columnspan=4, sticky="nsew", pady=(10, 0))
        listing.columnconfigure(0, weight=1)
        listing.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(listing, columns=_ALL_COLUMNS, show="headings", selectmode="extended")
        for column in _ALL_COLUMNS:
            self.tree.heading(column, anchor="w", command=partial(self._sort_by, column))
            self.tree.column(column, width=_COLUMN_LIMITS[column][0], stretch=False)
        # The heading texts are set by _apply_destination, as one of them depends on the destination.
        self.tree.tag_configure("stripe", background=_HEADER)
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.bind("<<TreeviewSelect>>", lambda _: self._item_selected())
        self.tree.bind("<Button-1>", self._tree_pressed, add="+")
        self.tree.bind("<ButtonRelease-1>", self._tree_released, add="+")
        self.tree.bind("<Double-Button-1>", self._tree_double_clicked)
        for button in ("<Button-2>", "<Control-Button-1>", "<Button-3>") if _MACOS else ("<Button-3>",):
            self.tree.bind(button, self._show_column_menu, add="+")
            self.tree.bind(button, self._show_row_menu, add="+")
        self.column_menu = tk.Menu(root, tearoff=False)
        self.row_menu = tk.Menu(root, tearoff=False)
        self.row_menu.add_command(label="Open on Fab")  # Its command is set for the row clicked.
        # Kept for as long as the menu: an entry loses its tick when its variable is garbage-collected.
        self.column_shown = {column: tk.BooleanVar(root) for column in _ALL_COLUMNS if column != "title"}
        self.cell_tip = Tooltip(self.tree, self._cell_tip_text)
        scrollbar = ttk.Scrollbar(listing, orient="vertical", command=self.tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=partial(_set_scrollbar, scrollbar))
        # Shown over the list while the library loads; placed on top of the tree, not in the grid.
        self.loading_overlay = ttk.Frame(library, style="Border.TFrame", padding=1)
        loading = ttk.Frame(self.loading_overlay, padding=16)
        loading.pack()
        ttk.Label(loading, text="Loading your Fab library...", style="Muted.TLabel").pack()
        self.loading_bar = ttk.Progressbar(loading, mode="indeterminate", length=220)
        self.loading_bar.pack(pady=(10, 0))

        actions = ttk.Frame(root, padding=(16, 14, 16, 0))
        actions.grid(row=4, column=0, sticky="ew")
        actions.columnconfigure(2, weight=1)
        ttk.Label(actions, text="Engine version").grid(row=0, column=0, sticky="w", padx=(0, 12))
        self.engine_var = tk.StringVar()
        self.engine_box = ttk.Combobox(actions, textvariable=self.engine_var, state="disabled", width=12)
        self.engine_box.grid(row=0, column=1, columnspan=2, sticky="w")
        self.engine_box.bind("<<ComboboxSelected>>", lambda _: self._engine_selected())
        self.engine_tip = Tooltip(self.engine_box, lambda _x, _y: self._engine_tip_text())

        destination = self.settings.destination if self.settings.destination in _ACTION_LABELS else FOLDER
        self.destination_var = tk.StringVar(value=destination)
        ttk.Label(actions, text="Save to").grid(row=1, column=0, sticky="w", padx=(0, 12), pady=(12, 0))
        self.folder_radio = ttk.Radiobutton(
            actions, text="Folder (recommended)", value=FOLDER, variable=self.destination_var, command=self._destination_changed
        )
        self.folder_radio.grid(row=1, column=1, sticky="w", padx=(0, 12), pady=(12, 0))
        self.folder_var = tk.StringVar(value=self.settings.download_folder or str(_downloads_folder()))
        self.folder_var.trace_add("write", lambda *_: self._update_controls())
        self.folder_entry = ttk.Entry(actions, textvariable=self.folder_var)
        # Scanned once the typing is done, not on every keystroke.
        self.folder_entry.bind("<FocusOut>", lambda _: self._folder_typed())
        self.folder_entry.bind("<Return>", lambda _: self._folder_typed())
        self.folder_entry.grid(row=1, column=2, sticky="ew", pady=(12, 0))
        self.folder_button = ttk.Button(actions, text="...", width=3, style="Browse.TButton", command=self._browse_folder)
        self.folder_button.grid(row=1, column=3, padx=(8, 0), pady=(12, 0))

        self.project_radio = ttk.Radiobutton(
            actions, text="Project", value=PROJECT, variable=self.destination_var, command=self._destination_changed
        )
        self.project_radio.grid(row=2, column=1, sticky="w", padx=(0, 12), pady=(8, 0))
        self.project_var = tk.StringVar()
        self.project_entry = ttk.Entry(actions, textvariable=self.project_var, state="readonly", cursor=_HAND_CURSOR)
        self.project_entry.grid(row=2, column=2, sticky="ew", pady=(8, 0))
        # The path is read-only, so a click opens the picker instead of placing a caret.
        self.project_entry.bind("<Button-1>", lambda _: self._project_field_clicked())
        self.project_button = ttk.Button(actions, text="...", width=3, style="Browse.TButton", command=self._choose_project)
        self.project_button.grid(row=2, column=3, padx=(8, 0), pady=(8, 0))
        # The project's engine; hidden until a project is open.
        self.engine_label = ttk.Label(actions, text="", style="Muted.TLabel")
        self.engine_label.grid(row=3, column=2, columnspan=2, sticky="w", pady=(4, 0))
        self.engine_label.grid_remove()

        self.engine_radio = ttk.Radiobutton(
            actions, text="Engine", value=ENGINE, variable=self.destination_var, command=self._destination_changed
        )
        self.engine_radio.grid(row=4, column=1, sticky="w", padx=(0, 12), pady=(8, 0))
        self.engine_choice = ttk.Combobox(
            actions, state="readonly", values=[engine.describe() for engine in self.engines]
        )
        self.engine_choice.grid(row=4, column=2, sticky="ew", pady=(8, 0))
        self.engine_button = ttk.Button(actions, text="...", width=3, style="Browse.TButton", command=self._browse_engine)
        self.engine_button.grid(row=4, column=3, padx=(8, 0), pady=(8, 0))
        self.engine_choice.bind("<<ComboboxSelected>>", lambda _: self._engine_dir_selected())
        # Clicking a greyed-out row's field selects that destination.
        self.folder_entry.bind("<Button-1>", lambda _: self._select_destination(FOLDER), add="+")
        self.engine_choice.bind("<Button-1>", lambda _: self._select_destination(ENGINE), add="+")
        saved_engine = next(
            (i for i, engine in enumerate(self.engines) if str(engine.root) == self.settings.engine_dir), 0
        )
        if self.engines:
            self.engine_choice.current(saved_engine)

        ttk.Frame(root, style="Border.TFrame", height=1).grid(row=5, column=0, sticky="ew", padx=16, pady=(16, 0))
        status = ttk.Frame(root, padding=(16, 12, 16, 0))
        status.grid(row=6, column=0, sticky="ew")
        status.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(status, mode="determinate")
        self.progress.grid(row=0, column=0, columnspan=3, sticky="ew")
        self.status_var = tk.StringVar()
        ttk.Label(status, textvariable=self.status_var, style="Muted.TLabel", wraplength=520, justify="left").grid(
            row=1, column=0, sticky="w", pady=(10, 0)
        )
        self.open_button = ttk.Button(status, text="Open folder", command=self._open_result)
        self.open_button.grid(row=1, column=1, sticky="ne", padx=(8, 0), pady=(10, 0))
        self.open_button.grid_remove()
        # Shown in Open folder's place while a download runs.
        self.cancel_button = ttk.Button(status, text="Cancel", command=self._cancel)
        self.cancel_button.grid(row=1, column=1, sticky="ne", padx=(8, 0), pady=(10, 0))
        self.cancel_button.grid_remove()
        self.action_button = ttk.Button(status, text="Download", style="Accent.TButton", command=self._start_action)
        self.action_button.grid(row=1, column=2, sticky="ne", padx=(8, 0), pady=(10, 0))
        # A greyed-out button says what it is waiting for when the pointer rests on it.
        self.action_tip = Tooltip(self.action_button, lambda _x, _y: self._action_blocker())

        footer = ttk.Frame(root, padding=(16, 14, 16, 8))
        footer.grid(row=7, column=0, sticky="ew")
        self.sponsor_button = ttk.Button(
            footer, text="♥ Support the dev", style="Link.TButton", cursor=_HAND_CURSOR, command=self._open_sponsor
        )
        self.sponsor_button.pack(side="right")
        ttk.Label(footer, text=f"v{__version__} ·", style="Muted.TLabel").pack(side="left")
        self.repo_button = ttk.Button(
            footer, text="github.com/Fobal/fab-downloader", style="Repo.Link.TButton", cursor=_HAND_CURSOR,
            command=self._open_repo,
        )
        self.repo_button.pack(side="left", padx=(4, 0))

    # Background work

    def _run(
        self,
        status: str,
        work: Callable[[], Any],
        on_success: Callable[[Any], None],
        *,
        on_error: Callable[[], None] | None = None,
    ) -> None:
        """Run work off the main thread, then call on_success with its result on the main thread."""
        self.busy = True
        self.status_var.set(status)
        self._update_controls()

        def task() -> None:
            try:
                result = work()
            except Exception as error:  # Every failure is reported in the window.
                self.events.put(partial(self._failed, error, on_error))
            else:
                self.events.put(partial(self._succeeded, on_success, result))

        self.start_thread(task)

    def _succeeded(self, on_success: Callable[[Any], None], result: Any) -> None:
        self._task_ended()
        on_success(result)
        self._update_controls()

    def _failed(self, error: Exception, on_error: Callable[[], None] | None) -> None:
        self._task_ended()
        if isinstance(error, DownloadCancelled):
            self.status_var.set("Cancelled.")
            self.progress.configure(value=0, maximum=1)
            self._update_controls()
            return
        message = _error_message(error)
        self.status_var.set(f"Error: {message}")
        if isinstance(error, SignInRequired):
            self._set_session(None)
        elif on_error:
            on_error()
        self._update_controls()
        messagebox.showerror(TITLE, message, parent=self.root)

    def _task_ended(self) -> None:
        self.busy = False
        self.stop_event = None
        self.cancel_button.grid_remove()

    def process_events(self) -> None:
        while True:
            try:
                callback = self.events.get_nowait()
            except queue.Empty:
                return
            callback()

    def _poll(self) -> None:
        try:
            self.process_events()
        finally:
            self._poll_job = self.root.after(_POLL_MS, self._poll)

    def _destroyed(self, event: tk.Event) -> None:
        # Children's <Destroy> events also reach the root's bindings.
        if event.widget is self.root:
            self.root.after_cancel(self._poll_job)

    def _fresh_session(self) -> Session:
        """Runs on the worker thread: refresh the session if it is about to expire."""
        session = auth.load_session(self.http, self.store)
        if session is None:
            raise SignInRequired()
        return session

    # Session

    def _session_checked(self, session: Session | None) -> None:
        self._set_session(session)
        if session:
            self._load_library()
        else:
            self.status_var.set(self._library_status())

    def _set_session(self, session: Session | None) -> None:
        self.session = session
        if session:
            self.account_label.configure(text=f"Signed in as {session.display_name or session.account_id}")
            self.sign_out_button.grid()
            self.sign_in_frame.grid_remove()
        else:
            self.account_label.configure(text="Not signed in")
            self.sign_out_button.grid_remove()
            self.sign_in_frame.grid()
            self._show_loading(False)
            self.items = []
            self._show_items()
        self._update_controls()

    def _open_login(self) -> None:
        webbrowser.open(auth.LOGIN_URL)
        self.code_entry.focus_set()  # Ready for the user to paste the page.

    def _open_repo(self) -> None:
        webbrowser.open(_REPO_URL)

    def _open_sponsor(self) -> None:
        webbrowser.open(_SPONSOR_URL)

    def _show_about(self) -> None:
        messagebox.showinfo(TITLE, f"{TITLE} {__version__}\n\n{_REPO_URL}", parent=self.root)

    def _paste_code(self) -> None:
        """Make a paste replace the field, then cut what was pasted down to the code.

        The field is emptied here and Tk's own binding then pastes, so the app itself still
        never reads the clipboard.
        """
        self.code_var.set("")
        self.root.after_idle(self._keep_only_code)

    def _keep_only_code(self) -> None:
        try:
            code = auth.parse_authorization_code(self.code_var.get())
        except auth.AuthError:
            return  # Keep the pasted text; Sign in then says what is wrong with it.
        self.code_var.set(code)
        self.code_entry.icursor("end")

    def _show_entry_menu(self, event: tk.Event) -> None:
        widget = event.widget
        if not isinstance(widget, ttk.Entry) or widget.instate(["disabled"]):
            return
        editable = not widget.instate(["readonly"])
        has_selection = bool(widget.selection_present())
        self.entry_menu_widget = widget
        widget.focus_set()
        for label, enabled in (("Cut", editable and has_selection), ("Copy", has_selection), ("Paste", editable)):
            self.entry_menu.entryconfigure(label, state="normal" if enabled else "disabled")
        self.entry_menu.tk_popup(event.x_root, event.y_root)

    def _entry_menu_command(self, event: str) -> None:
        if self.entry_menu_widget is not None and self.entry_menu_widget.winfo_exists():
            self.entry_menu_widget.event_generate(event)

    def _sign_in(self) -> None:
        if self.busy:
            return
        code = self.code_var.get()
        self._run("Signing in...", lambda: auth.sign_in(self.http, self.store, code), self._signed_in)

    def _signed_in(self, session: Session) -> None:
        self.code_var.set("")
        self._set_session(session)
        self._load_library()

    def _sign_out(self) -> None:
        self._run("Signing out...", lambda: auth.logout(self.http, self.store), self._signed_out)

    def _signed_out(self, _ended: bool) -> None:
        self._set_session(None)
        self.status_var.set("Signed out.")

    # Destination

    def _destination_changed(self) -> None:
        self.settings.destination = self.destination
        self._save_settings()
        self._apply_destination()
        self._show_destination_hint()

    def _show_destination_hint(self) -> None:
        """Say what the destination still needs, or replace a hint that no longer applies."""
        if self.busy:
            return
        if self.destination == PROJECT and self.project is None:
            self.status_var.set(_PROJECT_HINT)
        elif self.destination == ENGINE and not self.engines:
            self.status_var.set(_ENGINE_HINT)
        elif self.status_var.get() in (_PROJECT_HINT, _ENGINE_HINT):
            self.status_var.set(self._library_status())

    def _apply_destination(self) -> None:
        """Match the columns, button caption and saved builds to the destination."""
        self._set_columns()
        self._show_sort_arrow()  # The Downloaded or Installed heading follows the destination.
        self.action_button.configure(text=_ACTION_LABELS[self.destination])
        self.updates = {}
        self.engine_selection = None  # The default engine version depends on the destination.
        self._scan_present()

    def _set_columns(self) -> None:
        """The library columns the user has not hidden, and Status once something has been queued."""
        columns = self._available_columns()
        columns = tuple(c for c in columns if c == "title" or c not in self.settings.hidden_columns)
        if tuple(self.tree["displaycolumns"]) == columns:
            return  # Keep widths the user may have dragged.
        self.tree.configure(displaycolumns=columns)
        self._fit_columns()

    def _available_columns(self) -> tuple[str, ...]:
        """The columns that fit the queue, hidden ones included."""
        return _ALL_COLUMNS if self.jobs.has_jobs else _LIBRARY_COLUMNS

    def _scale(self) -> float:
        return self.root.winfo_fpixels("1i") / 96

    def _content_width(self, column: str) -> int:
        """The width that shows the column's heading and every cell, within its limits."""
        style = ttk.Style(self.tree)
        cell_font = tkfont.nametofont(style.lookup("Treeview", "font") or "TkDefaultFont", root=self.root)
        heading_font = tkfont.Font(root=self.root, font=style.lookup("Treeview.Heading", "font") or "TkHeadingFont")
        scale = self._scale()
        index = _ALL_COLUMNS.index(column)
        # Every item counts, not only the rows a search shows, so the widths hold while searching.
        texts = [self._row_values(item)[index] for item in self.items]
        heading = heading_font.measure(self._heading(column) + _SORT_ARROWS[0])
        text = max((cell_font.measure(t) for t in texts), default=0)
        low, high = (round(limit * scale) for limit in _COLUMN_LIMITS[column])
        return max(low, min(high, max(heading, text) + round(_CELL_PADDING * scale)))

    def _fit_columns(self) -> None:
        """Size each shown column to its heading and text, and give Title what is left.

        Only the last column stretches with the list. If Title stretched, it would take back the
        space from any separator the user drags, so the separators would snap back.
        """
        if not self.tree.winfo_ismapped():
            # Before the list is on screen it has no width to share out; fit again once it is.
            self.tree.bind("<Map>", lambda _: (self.tree.unbind("<Map>"), self._fit_columns()))
        columns = tuple(self.tree["displaycolumns"])
        scale = self._scale()
        saved = self.settings.column_widths
        # A width the user set is kept; the others fit their text.
        widths = {c: round(saved[c] * scale) if c in saved else self._content_width(c) for c in columns}
        room = self.tree.winfo_width() - sum(width for column, width in widths.items() if column != "title")
        if self.tree.winfo_ismapped():
            # Title takes the rest of the list, down to its least width; the border keeps 2 pixels.
            title_low = round(_COLUMN_LIMITS["title"][0] * scale)
            widths["title"] = max(title_low, room - 2)
            # Still too wide: take the excess from the other columns, each down to its least width.
            excess = sum(widths.values()) - (self.tree.winfo_width() - 2)
            slack = {c: widths[c] - round(_COLUMN_LIMITS[c][0] * scale) for c in columns if c != "title"}
            total = sum(slack.values())
            if excess > 0 and total > 0:
                for column, spare in slack.items():
                    widths[column] -= min(spare, -(-excess * spare // total))
        for column in columns:
            self.tree.column(column, width=widths[column], stretch=column == columns[-1])

    def _sort_by(self, column: str) -> None:
        """Sort by the clicked heading; a second click on the same heading reverses the order."""
        if self.sort_column == column:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_column, self.sort_reverse = column, False
        self.settings.sort_column, self.settings.sort_descending = self.sort_column, self.sort_reverse
        self._save_settings()
        self._show_sort_arrow()
        self._show_items(fit=False)

    def _tree_pressed(self, event: tk.Event) -> None:
        self.cell_tip.hide()
        on_separator = self.tree.identify_region(event.x, event.y) == "separator"
        self.dragged_column = self._separator_column(event.x) if on_separator else None

    def _tree_released(self, _event: tk.Event) -> None:
        """Remember the width of the column whose separator was dragged; the others still fit their text."""
        if self.dragged_column is not None:
            column, self.dragged_column = self.dragged_column, None
            self._remember_widths((column,))

    def _remember_widths(self, columns: tuple[str, ...]) -> None:
        # Title and the last column take what is left, so only the others are remembered.
        shown = tuple(self.tree["displaycolumns"])
        scale = self._scale()
        for column in columns:
            if column not in ("title", shown[-1]):
                self.settings.column_widths[column] = max(1, round(int(self.tree.column(column, "width")) / scale))
        self._save_settings()

    def _separator_column(self, x: int) -> str | None:
        """The column whose right edge is at x."""
        edge = 0
        best, distance = None, None
        for column in self.tree["displaycolumns"]:
            edge += int(self.tree.column(column, "width"))
            if distance is None or abs(edge - x) < distance:
                best, distance = column, abs(edge - x)
        return best

    def _tree_double_clicked(self, event: tk.Event) -> str | None:
        """Double-clicking a row opens its page on Fab; a separator fits the column to its left to its text."""
        region = self.tree.identify_region(event.x, event.y)
        if region == "cell":
            self._open_listing(self.rows.get(self.tree.identify_row(event.y)))
            return "break"
        if region != "separator":
            return None
        column = self._separator_column(event.x)
        if column and column != tuple(self.tree["displaycolumns"])[-1]:
            self.tree.column(column, width=self._content_width(column))
            self._remember_widths((column,))
        return "break"

    def _show_column_menu(self, event: tk.Event) -> str | None:
        """Right-clicking a heading lists the columns, to hide or show them."""
        if self.tree.identify_region(event.x, event.y) != "heading":
            return None
        menu = self.column_menu
        menu.delete(0, "end")  # The columns on offer depend on the destination and the queue.
        for column in self._available_columns():
            if column == "title":
                continue  # Always shown: it is how a row is told apart.
            shown = self.column_shown[column]
            shown.set(column not in self.settings.hidden_columns)
            menu.add_checkbutton(label=self._heading(column), variable=shown, command=partial(self._toggle_column, column))
        menu.add_separator()
        menu.add_command(label="Reset column widths", command=self._reset_widths)
        _popup(menu, event)
        return "break"

    def _show_row_menu(self, event: tk.Event) -> str | None:
        """Right-clicking a row offers to open its page on Fab."""
        if self.tree.identify_region(event.x, event.y) != "cell":
            return None
        row = self.tree.identify_row(event.y)
        item = self.rows.get(row)
        if item is None:
            return None
        if row not in self.tree.selection():
            self.tree.selection_set(row)  # Shows which row the menu is for.
        state = "normal" if item.listing_url else "disabled"
        self.row_menu.entryconfigure(0, state=state, command=partial(self._open_listing, item))
        _popup(self.row_menu, event)
        return "break"

    def _open_listing(self, item: LibraryItem | None) -> None:
        if item is not None and item.listing_url:
            webbrowser.open(item.listing_url)

    def _toggle_column(self, column: str) -> None:
        hidden = self.settings.hidden_columns
        if column in hidden:
            hidden.remove(column)
        else:
            hidden.append(column)
        self._save_settings()
        self._set_columns()

    def _reset_widths(self) -> None:
        self.settings.column_widths.clear()
        self._save_settings()
        self._fit_columns()

    def _cell_tip_text(self, x: int, y: int) -> str:
        """A cell's whole text, when the column is too narrow to show it."""
        row, column = self.tree.identify_row(y), self.tree.identify_column(x)
        if not row or not column.startswith("#") or column == "#0":
            return ""
        shown = tuple(self.tree["displaycolumns"])
        position = int(column[1:]) - 1
        if not 0 <= position < len(shown):
            return ""
        name = shown[position]
        values = self.tree.item(row, "values")
        index = _ALL_COLUMNS.index(name)
        text = str(values[index]) if len(values) > index else ""
        font = tkfont.nametofont(ttk.Style(self.tree).lookup("Treeview", "font") or "TkDefaultFont", root=self.root)
        room = int(self.tree.column(name, "width")) - round(_CELL_PADDING * self._scale() / 2)
        return text if text and font.measure(text) > room else ""

    def _action_blocker(self) -> str:
        """Why the action button is greyed out, or nothing when it is not."""
        if "disabled" not in self.action_button.state():
            return ""
        if self.busy and not self.jobs.active:
            return "Wait for the current task to finish."
        if self.session is None:
            return "Sign in first."
        if not self.selected_items():
            return "Select an item in the list."
        if self.destination == FOLDER and not self.folder_var.get().strip():
            return "Choose a folder to save to."
        if self.destination == PROJECT and self.project is None:
            return _PROJECT_HINT
        if self.destination == ENGINE and self.selected_engine() is None:
            return _ENGINE_HINT
        if not self.engine_var.get():
            return "Pick an engine version."
        return ""

    def _show_sort_arrow(self) -> None:
        for column in _ALL_COLUMNS:
            arrow = _SORT_ARROWS[self.sort_reverse] if column == self.sort_column else ""
            self.tree.heading(column, text=self._heading(column) + arrow)

    def _heading(self, column: str) -> str:
        return _PRESENT_HEADINGS[self.destination] if column == "present" else _HEADINGS[column]

    def _select_destination(self, destination: str) -> None:
        if not self.busy and self.destination != destination:
            self.destination_var.set(destination)
            self._destination_changed()

    def _project_field_clicked(self) -> str | None:
        if self.busy:
            return None
        self._select_destination(PROJECT)
        self._choose_project()
        return "break"  # Skip the entry's own click handling; the dialog has focus now.

    def _browse_engine(self) -> None:
        current = self.selected_engine()
        chosen = filedialog.askdirectory(
            parent=self.root,
            title="Choose an Unreal Engine folder",
            initialdir=str(current.root if current else Path.home()),
        )
        if not chosen:
            return
        try:
            engine = engine_from_folder(Path(chosen))
        except ProjectError as error:
            messagebox.showerror(TITLE, str(error), parent=self.root)
            return
        index = _engine_index(self.engines, engine.root)
        if index is None:
            self.engines.append(engine)
            index = len(self.engines) - 1
            self.engine_choice.configure(values=[e.describe() for e in self.engines])
            self.settings.custom_engines.append(str(engine.root))
        self.engine_choice.current(index)
        self._select_destination(ENGINE)
        self._engine_dir_selected()

    def _engine_dir_selected(self) -> None:
        engine = self.selected_engine()
        if engine:
            self.settings.engine_dir = str(engine.root)
            self._save_settings()
        self._apply_destination()
        self._show_destination_hint()

    def _browse_folder(self) -> None:
        chosen = filedialog.askdirectory(
            parent=self.root, title="Save downloads in", initialdir=self.folder_var.get() or str(_downloads_folder())
        )
        if chosen:
            self.folder_var.set(str(Path(chosen)))
            self.settings.download_folder = self.folder_var.get()
            self._save_settings()
            self._scan_present()

    def _folder_typed(self) -> None:
        if self.destination == FOLDER and self.folder_var.get().strip() != self.scanned_folder:
            self._scan_present()

    def _open_saved_project(self) -> None:
        if not self.settings.project:
            return
        try:
            self._set_project(load_project(Path(self.settings.project)))
        except ProjectError as error:
            self.engine_label.configure(text=f"Could not open the last project: {error}")
            self.engine_label.grid()

    def _choose_project(self) -> None:
        current = Path(self.settings.project).parent if self.settings.project else Path.home()
        chosen = filedialog.askopenfilename(
            parent=self.root,
            title="Choose your Unreal project",
            initialdir=str(current),
            filetypes=[("Unreal project", "*.uproject")],
        )
        if not chosen:
            return
        try:
            project = load_project(Path(chosen))
        except ProjectError as error:
            messagebox.showerror(TITLE, str(error), parent=self.root)
            return
        self._set_project(project)
        self.settings.project = str(project.path)
        self._save_settings()
        self._apply_destination()
        self._show_destination_hint()

    def _set_project(self, project: Project) -> None:
        self.project = project
        self.project_var.set(str(project.path))
        self.engine_label.configure(text=f"Engine: {project.engine.describe()}")
        self.engine_label.grid()

    def _scan_present(self) -> None:
        """Find the builds this tool saved at the destination, and the downloads that stopped there."""
        builds: list[PlacedBuild] = []
        self.unfinished, self.scanned_folder = set(), ""
        if self.destination == FOLDER and self.folder_var.get().strip():
            self.scanned_folder = self.folder_var.get().strip()
            builds = records_in_subfolders(Path(self.scanned_folder))
            self.unfinished = workflow.unfinished_downloads(Path(self.scanned_folder))
        elif self.destination == PROJECT and self.project:
            builds = project_builds(self.project)
        elif self.destination == ENGINE and (engine := self.selected_engine()):
            builds = installed_plugins(PluginTarget.for_engine(engine).plugins_dir)
        self.present = {}
        for build in builds:
            self.present.setdefault(build.record.asset_id, []).append(build)
        self._show_items()

    # Library

    def _load_library(self) -> None:
        self._show_loading(True)
        self._run(
            "Loading your Fab library...",
            lambda: workflow.unreal_library(self.http, self._fresh_session()),
            self._library_loaded,
            on_error=lambda: self._show_loading(False),
        )

    def _show_loading(self, loading: bool) -> None:
        if loading:
            self.loading_overlay.place(in_=self.tree, relx=0.5, rely=0.5, anchor="center")
            self.loading_bar.start(15)
        else:
            self.loading_bar.stop()
            self.loading_overlay.place_forget()

    def _library_loaded(self, items: list[LibraryItem]) -> None:
        self._show_loading(False)
        self.items = sorted(items, key=lambda item: item.title.casefold())
        self._show_items()
        self.status_var.set(self._library_status())

    def _library_status(self) -> str:
        if self.session is None:
            return "Sign in to see your Fab library."
        return f"{len(self.items)} items with Unreal Engine builds."

    def _show_items(self, *, fit: bool = True) -> None:
        """Fill the list; fit=False keeps the column widths, as when only the order or the search changes.

        Fitting measures every cell, so it is left for when the items or their texts change.
        """
        selected = {item.asset_id for item in self.selected_items()}
        search = self.search_var.get().strip()
        visible = _search(self.items, search) if search else self.items
        self.tree.delete(*self.tree.get_children())
        self.rows, self.row_ids = {}, {}
        rows = [(self._row_values(item), item) for item in visible]
        rows = _sorted_rows(rows, _ALL_COLUMNS.index(self.sort_column), self.sort_reverse)
        for index, (values, item) in enumerate(rows):
            row = self.tree.insert("", "end", values=values, tags=("stripe",) if index % 2 else ())
            self.rows[row] = item
            self.row_ids[item.asset_id] = row
            if item.asset_id in selected:
                self.tree.selection_add(row)
        if fit:
            self._fit_columns()
        self._item_selected()

    def _row_values(self, item: LibraryItem) -> tuple[str, ...]:
        """The item's cell texts, in the order of _ALL_COLUMNS."""
        job = self.jobs.latest(item.asset_id)
        return (
            item.title, item.seller, ", ".join(item.categories), _type_text(item), _engines_text(item),
            self._present_text(item), _job_text(job) if job else "",
        )

    def _present_text(self, item: LibraryItem) -> str:
        """The engine versions of the item saved at the destination, with their update status once checked."""
        records = {build.record.engine_version: build.record for build in self.present.get(item.asset_id, [])}
        parts = []
        for engine in sorted(records, key=engine_sort_key):
            status = self.updates.get(records[engine])
            parts.append(f"{engine} - {status.describe()}" if status else engine)
        if self.destination == FOLDER:
            parts += [
                f"{engine} (unfinished)" for engine in item.engine_versions
                if engine not in records and workflow.output_folder_name(item, engine) in self.unfinished
            ]
        return ", ".join(parts)

    def selected_items(self) -> list[LibraryItem]:
        return [self.rows[row] for row in self.tree.selection() if row in self.rows]

    def _item_selected(self) -> None:
        items = self.selected_items()
        selection = frozenset(item.asset_id for item in items)
        # With several items selected, the box offers every version any of them has; see _engine_for.
        versions = engine_versions_of(items)
        self.engine_box.configure(values=versions)
        # Keep the engine picked for this selection when the list is redrawn; pick a default for a new one.
        if not versions:
            self.engine_var.set("")
        elif selection != self.engine_selection or self.engine_var.get() not in versions:
            self.engine_var.set(default_engine(versions, self._preferred_engine()))
        self.engine_selection = selection
        self._update_controls()

    def _preferred_engine(self) -> str | None:
        """The engine version the destination needs, or for folders the one picked last."""
        engine = self.selected_engine()
        if self.destination == PROJECT and self.project:
            return self.project.engine.version
        if self.destination == ENGINE and engine:
            return engine.version
        return self.settings.engine_version or None

    def _engine_selected(self) -> None:
        if self.destination == FOLDER:
            self.settings.engine_version = self.engine_var.get()
            self._save_settings()

    def _engine_for(self, item: LibraryItem) -> str | None:
        """The engine version to get the item for; None when it only has builds newer than the picked one."""
        return fallback_engine(item.engine_versions, self.engine_var.get())

    def _engine_tip_text(self) -> str:
        """Say how many selected items get an older build than the picked one, and how many are skipped."""
        picked = self.engine_var.get()
        if not picked:
            return ""
        items = self.selected_items()
        engines = [self._engine_for(item) for item in items]
        older = sum(engine not in (picked, None) for engine in engines)
        skipped = engines.count(None)
        lines = []
        if older:
            lines.append(f"No {picked} build, so the newest older one is used: {older} of the {len(items)} selected items.")
        if skipped:
            lines.append(f"Only builds newer than {picked}, so skipped: {skipped} of the {len(items)} selected items.")
        return "\n".join(lines)

    # Download, install and updates

    def _start_action(self) -> None:
        """Queue the selected items for the destination; the first starts at once when nothing else runs."""
        items = self.selected_items()
        if (self.busy and not self.jobs.active) or self.session is None or not items:
            return
        picks, too_new = [], []
        for item in items:
            engine = self._engine_for(item)
            version = item.version_for(engine) if engine else None
            if version is not None:
                picks.append((item, engine, version))
            else:
                too_new.append(item.title)
        target = self._target_engine()
        if target is not None:
            mismatched = [(item, engine) for item, engine, _ in picks if engine != target[0]]
            if mismatched and not self._confirm_engines(mismatched, *target):
                picks = [pick for pick in picks if (pick[0], pick[1]) not in mismatched]
        prepare = {FOLDER: self._folder_job, PROJECT: self._project_job, ENGINE: self._engine_job}[self.destination]
        added, problems = [], []
        if too_new:
            problems.append(
                f"Skipped, as they only have builds newer than {self.engine_var.get()}:\n" + "\n".join(too_new) + "\n"
            )
        for item, engine, version in picks:
            job, problem = prepare(item, engine, version)
            if job is not None and not self.jobs.add(job):
                problem = f"{item.title} ({engine}) is already in the queue."
            elif job is not None:
                added.append(job)
            if problem:
                problems.append(problem)
        if added:
            self._set_columns()
            for job in added:
                self._show_job(job)
            if self.jobs.current is None:
                self._start_next()
            else:
                self._show_job_text()
                self._update_controls()
        if problems:
            messagebox.showerror(TITLE, "\n".join(problems), parent=self.root)

    def _target_engine(self) -> tuple[str, str] | None:
        """The engine version a project or engine destination uses, and how to name it."""
        engine = self.selected_engine()
        if self.destination == PROJECT and self.project:
            return self.project.engine.version, self.project.name
        if self.destination == ENGINE and engine:
            return engine.version, f"the engine at {engine.root}"
        return None

    def _confirm_engines(self, mismatched: list[tuple[LibraryItem, str]], target_version: str, target_name: str) -> bool:
        """Ask once before installing builds made for another engine version."""
        if len(mismatched) == 1:
            item, build_version = mismatched[0]
            return self._confirm_engine(item, build_version, target_version, target_name)
        lines = "\n".join(f"{item.title} ({build_version})" for item, build_version in mismatched)
        return messagebox.askyesno(
            TITLE,
            f"{target_name} uses {target_version}, but these builds are for another version:\n\n{lines}\n\n"
            "They may not compile. Install them anyway? No queues only the matching builds.",
            parent=self.root,
        )

    def _folder_job(self, item: LibraryItem, engine: str, version: Any) -> tuple[Job | None, str]:
        folder = self.folder_var.get().strip()
        if not folder:
            return None, ""
        self.settings.download_folder = folder
        self._save_settings()
        out_dir = workflow.output_folder(Path(folder), item, engine)
        if out_dir.exists():
            return None, f"{out_dir} already exists. Delete it or choose another folder."

        def work(session: Session, callbacks: dict[str, Any]) -> list[Path]:
            return workflow.download_item(self.http, session, item, version, engine, out_dir, **callbacks)

        key = (FOLDER, os.path.normcase(os.path.normpath(out_dir)))
        return Job(item.asset_id, item.title, engine, key, Path(folder), work, partial(self._download_finished, out_dir)), ""

    def _project_job(self, item: LibraryItem, engine: str, version: Any) -> tuple[Job | None, str]:
        project = self.project
        if project is None:
            return None, ""

        def work(session: Session, callbacks: dict[str, Any]) -> InstallResult | ContentResult:
            return workflow.add_to_project(self.http, session, item, version, engine, project, **callbacks)

        key = (PROJECT, str(project.path), item.asset_id)
        return Job(item.asset_id, item.title, engine, key, project.root, work, self._install_finished), ""

    def _engine_job(self, item: LibraryItem, engine: str, version: Any) -> tuple[Job | None, str]:
        target = self.selected_engine()
        if target is None:
            return None, ""

        def work(session: Session, callbacks: dict[str, Any]) -> InstallResult:
            return workflow.install_to_engine(self.http, session, item, version, target, **callbacks)

        key = (ENGINE, str(target.root), item.asset_id)
        place = PluginTarget.for_engine(target).plugins_dir
        return Job(item.asset_id, item.title, engine, key, place, work, self._install_finished), ""

    def _start_next(self) -> None:
        job = self.jobs.start_next()
        if job is None:
            return
        self.busy = True
        stop = self._prepare_progress()
        self.job_text = f"Preparing {job.title} ({job.engine})..."
        self._show_job_text()
        self._show_job(job)
        self._update_controls()
        callbacks = self._progress_callbacks(job, stop)

        def task() -> None:
            try:
                result = job.work(self._fresh_session(), callbacks)
            except Exception as error:  # Every failure is reported in the window.
                self.events.put(partial(self._job_failed, job, error))
            else:
                self.events.put(partial(self._job_succeeded, job, result))

        self.start_thread(task)

    def _job_succeeded(self, job: Job, result: Any) -> None:
        self.jobs.finish(job, DONE)
        job.notes = job.on_done(result)
        self._job_ended(job)

    def _job_failed(self, job: Job, error: Exception) -> None:
        if isinstance(error, DownloadCancelled):
            self.jobs.finish(job, CANCELLED)
        else:
            self.jobs.finish(job, FAILED, _error_message(error))
            if isinstance(error, SignInRequired):
                for waiting in self.jobs.cancel_waiting():
                    self._show_job(waiting)
                self._set_session(None)
        self._job_ended(job)

    def _job_ended(self, job: Job) -> None:
        self.stop_event = None
        self.cancel_button.grid_remove()
        # Redraws every row, this job's included: it may have saved a build or left an unfinished one.
        self._scan_present()
        if self.jobs.waiting:
            self._start_next()
            return
        self.busy = False
        self._update_controls()  # Before the summary, whose dialog may wait for the user.
        self._run_finished()

    def _run_finished(self) -> None:
        """Say how the run went: as before for a single job, as a summary for several."""
        run = self.jobs.run
        failed = [job for job in run if job.state == FAILED]
        done = [job for job in run if job.state == DONE]
        if len(run) == 1:
            if run[0].state == CANCELLED:
                self.status_var.set("Cancelled.")
                self.progress.configure(value=0, maximum=1)
            elif failed:
                self.status_var.set(f"Error: {failed[0].error}")
                messagebox.showerror(TITLE, failed[0].error, parent=self.root)
            return
        cancelled = sum(job.state == CANCELLED for job in run)
        parts = [f"{len(done)} of {len(run)} done"]
        if failed:
            parts.append(f"{len(failed)} failed")
        if cancelled:
            parts.append(f"{cancelled} cancelled")
        self.status_var.set(", ".join(parts) + ".")
        if len(done) > 1:
            self.result_folder = done[0].place  # Every job of a run saves to the same destination.
        if done:
            self.progress.configure(value=1, maximum=1)
            self.open_button.grid()
        else:
            self.progress.configure(value=0, maximum=1)
        if failed:
            lines = [f"{job.title} ({job.engine}): {job.error}" for job in failed]
            messagebox.showerror(TITLE, "These could not be saved:\n\n" + "\n".join(lines), parent=self.root)
        # A single job leaves its notes in the status line; here the summary has replaced them.
        notes = [f"{job.title} ({job.engine}): {note}" for job in done for note in job.notes]
        if notes:
            messagebox.showinfo(TITLE, "Done, with this left to know:\n\n" + "\n".join(notes), parent=self.root)

    def _show_job_text(self) -> None:
        """What the running job is doing, and how many wait behind it."""
        if self.stop_event is not None and self.stop_event.is_set():
            return  # Keep showing that it is cancelling.
        waiting = self.jobs.waiting
        self.status_var.set(self.job_text + (f" {waiting} more queued." if waiting else ""))

    def _show_job(self, job: Job) -> None:
        row = self.row_ids.get(job.asset_id)
        if row is not None and self.jobs.latest(job.asset_id) is job:
            self.tree.set(row, "status", _job_text(job))

    def _download_finished(self, out_dir: Path, paths: list[Path]) -> list[str]:
        folders = workflow.folders_with_plugins(paths)
        lines = [f"Saved to {out_dir}", *(f"Plugin folder: {folder}" for folder in folders)]
        self._show_result(folders[0] if len(folders) == 1 else out_dir, lines)
        return []  # A download leaves nothing to do.

    def _confirm_engine(self, item: LibraryItem, build_version: str, target_version: str, target_name: str) -> bool:
        """Ask before installing a build made for another engine version."""
        return build_version == target_version or messagebox.askyesno(
            TITLE,
            f"This is the {build_version} build of {item.title}, but {target_name} uses "
            f"{target_version}. It may not compile. Install it anyway?",
            parent=self.root,
        )

    def _install_finished(self, result: InstallResult | ContentResult) -> list[str]:
        """Show what the install did. Returns its notes: what was backed up, and what to build or enable."""
        if isinstance(result, ContentResult):
            folder = result.folders[0] if len(result.folders) == 1 else result.project.root / "Content"
        else:
            folder = result.plugin.folder
            record = result.plugin.record
            self.updates[record] = UpdateStatus(record, record.artifact_id, record.build_version)
        lines = workflow.result_lines(result)
        self._show_result(folder, lines)
        return lines[1:]  # The first line only says where it went.

    def _check_updates(self) -> None:
        records = list(dict.fromkeys(build.record for builds in self.present.values() for build in builds))
        items = list(self.items)
        if self.busy or not records:
            return
        self._run(
            f"Checking {len(records)} saved builds for updates...",
            lambda: workflow.check_updates(self.http, self._fresh_session(), records, items),
            self._updates_checked,
        )

    def _updates_checked(self, statuses: list[UpdateStatus]) -> None:
        self.updates = {status.record: status for status in statuses}
        count = sum(status.update_available for status in statuses)
        if count == 0:
            self.status_var.set("Every saved build is up to date.")
        else:
            self.status_var.set(f"{count} update{'s' if count > 1 else ''} available. Select the item and save it again.")
        self._show_items()

    def _prepare_progress(self) -> threading.Event:
        """Reset the progress bar and offer Cancel. Returns the event that Cancel sets."""
        self.open_button.grid_remove()
        self.cancel_button.grid()
        self.progress.configure(value=0, maximum=1)
        self.stop_event = threading.Event()
        return self.stop_event

    def _progress_callbacks(self, job: Job, stop: threading.Event) -> dict[str, Any]:
        """Callbacks for the worker thread that forward progress to the main thread, and the stop event."""
        return {
            "on_manifest": lambda manifest: self.events.put(partial(self._download_started, job, manifest)),
            "report": lambda done, total: self.events.put(partial(self._show_progress, job, done, total)),
            "stop": stop,
        }

    def _cancel(self) -> None:
        """Stop the running job and drop the ones still waiting."""
        if self.stop_event is not None and not self.stop_event.is_set():
            self.stop_event.set()
            for job in self.jobs.cancel_waiting():
                self._show_job(job)
            self.status_var.set("Cancelling...")
            self._update_controls()

    def _download_started(self, job: Job, manifest: Manifest) -> None:
        if self.stop_event is not None and self.stop_event.is_set():
            return  # Keep showing that it is cancelling.
        size_mb = sum(entry.size for entry in manifest.files) / 2**20
        self.job_text = f"Downloading {job.title} ({job.engine}): {len(manifest.files)} files, {size_mb:.1f} MB"
        self._show_job_text()

    def _show_progress(self, job: Job, done: int, total: int) -> None:
        self.progress.configure(value=done, maximum=total)
        before = job.describe()
        job.done, job.total = done, total
        if job.describe() != before:  # Redraw the row only when its percentage changes.
            self._show_job(job)

    def _show_result(self, folder: Path, lines: list[str]) -> None:
        self.result_folder = folder
        self.status_var.set("\n".join(lines))
        self.progress.configure(value=1, maximum=1)
        self.open_button.grid()

    def _open_result(self) -> None:
        if self.result_folder and self.result_folder.exists():
            try:
                _open_folder(self.result_folder)
            except OSError as error:
                messagebox.showerror(TITLE, f"Could not open {self.result_folder}: {error}", parent=self.root)

    # State

    def _save_settings(self) -> None:
        try:
            self.settings.save(self.settings_path)
        except OSError:
            pass  # Remembering choices is a convenience; the current action still works.

    def _update_controls(self) -> None:
        idle = not self.busy
        signed_in = self.session is not None
        destination = self.destination
        selected = len(self.selected_items())
        destination_ready = {
            FOLDER: bool(self.folder_var.get().strip()),
            PROJECT: self.project is not None,
            ENGINE: self.selected_engine() is not None,
        }[destination]
        _enable(self.login_button, idle)
        _enable(self.sign_in_button, idle)
        _enable(self.sign_out_button, idle)
        _enable(self.refresh_button, idle and signed_in)
        # Only builds this tool saved can be checked, so the button waits until there is one.
        if self.present:
            self.updates_button.grid()
        else:
            self.updates_button.grid_remove()
        _enable(self.updates_button, idle and signed_in and bool(self.items))
        for radio in (self.folder_radio, self.project_radio, self.engine_radio):
            _enable(radio, idle)
        _enable(self.folder_entry, idle and destination == FOLDER)
        _enable(self.folder_button, idle and destination == FOLDER)
        _enable(self.project_entry, idle and destination == PROJECT)
        _enable(self.project_button, idle and destination == PROJECT)
        _enable(self.engine_choice, idle and destination == ENGINE and bool(self.engines))
        _enable(self.engine_button, idle and destination == ENGINE)
        # While the queue runs, more items can be added to it; everything else waits for it.
        can_queue = idle or self.jobs.active
        _enable(
            self.action_button,
            can_queue and signed_in and destination_ready and bool(selected and self.engine_var.get()),
        )
        self.action_button.configure(text=self._action_label(selected))
        _enable(self.cancel_button, self.stop_event is not None and not self.stop_event.is_set())
        self.engine_box.configure(state="readonly" if can_queue and selected else "disabled")

    def _action_label(self, selected: int) -> str:
        if self.jobs.active:
            return f"Add {selected} to queue" if selected > 1 else "Add to queue"
        if selected > 1:
            return {FOLDER: f"Download {selected} items", PROJECT: f"Add {selected} to project",
                    ENGINE: f"Install {selected} to engine"}[self.destination]
        return _ACTION_LABELS[self.destination]

    def _close(self) -> None:
        if self.busy:
            message = "A task is still running. Quit anyway?"
            if self.stop_event is not None:
                waiting = self.jobs.waiting
                queued = f" and {waiting} more {'are' if waiting > 1 else 'is'} queued" if waiting else ""
                message = (
                    f"A download is still running{queued}. Quit anyway?\n\nWhat it has downloaded so far is kept, "
                    "and starting the same download again continues from there."
                )
            if not messagebox.askokcancel(TITLE, message, parent=self.root):
                return
        self.root.destroy()


class Tooltip:
    """A small note shown when the pointer rests on a widget; text_at(x, y) gives the text, or "" for none."""

    def __init__(self, widget: tk.Widget, text_at: Callable[[int, int], str]):
        self.widget, self.text_at = widget, text_at
        self.window: tk.Toplevel | None = None
        self.text = ""
        self.pending: str | None = None
        widget.bind("<Motion>", self._moved, add="+")
        widget.bind("<Leave>", lambda _: self.hide(), add="+")

    def _moved(self, event: tk.Event) -> None:
        text = self.text_at(event.x, event.y)
        if text == self.text and (self.window or self.pending):
            return  # Still over the same cell: leave the note where it is.
        self.hide()
        self.text = text
        if text:
            self.pending = self.widget.after(_TIP_DELAY_MS, partial(self.show, event.x_root, event.y_root))

    def show(self, x: int, y: int) -> None:
        self.pending = None
        self.window = tk.Toplevel(self.widget)
        self.window.wm_overrideredirect(True)
        tk.Label(
            self.window, text=self.text, background=_BACKGROUND, foreground=_TEXT, relief="solid", borderwidth=1,
            padx=6, pady=3, justify="left", wraplength=480,
        ).pack()
        self.window.wm_geometry(f"+{x + 12}+{y + 18}")

    def hide(self) -> None:
        if self.pending:
            self.widget.after_cancel(self.pending)
            self.pending = None
        if self.window:
            self.window.destroy()
            self.window = None
        self.text = ""


def _job_text(job: Job) -> str:
    """The Status column: the job's state and the engine version it was queued with."""
    return f"{job.describe()} · {job.engine}"


def _error_message(error: Exception) -> str:
    """Expected failures in plain words; anything else with its type, to help a bug report."""
    return str(error) if isinstance(error, (SignInRequired, *EXPECTED_ERRORS)) else f"{type(error).__name__}: {error}"


def _engine_index(engines: list[Engine], root: Path) -> int | None:
    key = os.path.normcase(os.path.normpath(root))
    return next((i for i, e in enumerate(engines) if os.path.normcase(os.path.normpath(e.root)) == key), None)


def _with_custom_engines(engines: list[Engine], folders: list[str]) -> list[Engine]:
    """Add the engine folders the user picked by hand, skipping ones that moved or are already listed."""
    engines = list(engines)
    for folder in folders:
        try:
            engine = engine_from_folder(Path(folder))
        except ProjectError:
            continue
        if _engine_index(engines, engine.root) is None:
            engines.append(engine)
    return engines


def _set_scrollbar(scrollbar: ttk.Scrollbar, first: str, last: str) -> None:
    """Show the scrollbar only while the list is longer than it can show."""
    if float(first) <= 0 and float(last) >= 1:
        scrollbar.grid_remove()
    else:
        scrollbar.grid()
    scrollbar.set(first, last)


def _popup(menu: tk.Menu, event: tk.Event) -> None:
    """Show the menu at the pointer."""
    try:
        menu.tk_popup(event.x_root, event.y_root)
    finally:
        menu.grab_release()


def _search(items: list[LibraryItem], search: str) -> list[LibraryItem]:
    """Like find_items, but a seller's name finds their items too."""
    found = {item.asset_id for item in find_items(items, search)}
    needle = search.casefold()
    return [item for item in items if item.asset_id in found or needle in item.seller.casefold()]


def _engines_text(item: LibraryItem) -> str:
    """UE_5.1 to UE_5.4 reads as 5.1-5.4; one version as 5.3."""
    versions = [version.removeprefix("UE_") for version in item.engine_versions]
    if not versions:
        return ""
    return versions[0] if len(versions) == 1 else f"{versions[0]}\u2013{versions[-1]}"


def _sorted_rows(rows: list[tuple[tuple[str, ...], Any]], index: int, reverse: bool) -> list:
    """Order rows by one column, ties by title; empty cells go last whichever way it is sorted.

    Engines sort by the newest version, as numbers, so 5.10 comes after 5.9.
    """
    def key(row):
        values, item = row
        if _ALL_COLUMNS[index] == "engines" and isinstance(item, LibraryItem) and item.engine_versions:
            return (engine_sort_key(item.engine_versions[-1]), values[0].casefold())
        return (values[index].casefold(), values[0].casefold())

    filled = sorted((row for row in rows if row[0][index]), key=key, reverse=reverse)
    return filled + sorted((row for row in rows if not row[0][index]), key=key)


def _type_text(item: LibraryItem) -> str:
    """CODE_PLUGIN reads as Code plugin."""
    return item.distribution_method.replace("_", " ").capitalize() or "-"


def _apply_theme(root: tk.Tk) -> list[tkfont.Font]:
    """Style the ttk widgets as a flat light theme, and return the fonts it created.

    Built on clam, the one standard theme whose colors can all be changed. Sizes are given in
    pixels at 96 DPI and scaled, because clam draws its arrows and indicators in pixels.
    """
    scale = ui_scale(root)

    def px(size: float) -> int:
        return round(size * scale)

    default_font = tkfont.nametofont("TkDefaultFont", root=root)
    for name in ("TkDefaultFont", "TkTextFont", "TkHeadingFont"):
        tkfont.nametofont(name, root=root).configure(size=font_size(10))
    title_font = default_font.copy()
    title_font.configure(size=font_size(13), weight="bold")
    bold_font = default_font.copy()
    bold_font.configure(weight="bold")
    link_font = default_font.copy()
    link_font.configure(size=font_size(12))

    style = ttk.Style(root)
    style.theme_use("clam")
    root.configure(background=_BACKGROUND)
    style.configure(
        ".",
        background=_BACKGROUND,
        foreground=_TEXT,
        bordercolor=_BORDER,
        lightcolor=_BACKGROUND,
        darkcolor=_BACKGROUND,
        troughcolor=_HEADER,
        focuscolor=_ACCENT,
        selectbackground=_ACCENT,
        selectforeground="#FFFFFF",
        fieldbackground=_BACKGROUND,
        insertcolor=_TEXT,
        arrowcolor=_MUTED,
        font=default_font,
    )
    style.map(".", foreground=[("disabled", _DISABLED)])

    style.configure("Header.TFrame", background=_HEADER)
    style.configure("Border.TFrame", background=_BORDER)  # Shows as a border around a padded child.
    style.configure("Header.TLabel", background=_HEADER, foreground=_MUTED)
    style.configure("Title.TLabel", background=_HEADER, font=title_font)
    style.configure("Section.TLabel", font=bold_font)
    style.configure("Muted.TLabel", foreground=_MUTED)
    style.configure("TLabelframe", bordercolor=_BORDER, lightcolor=_BORDER, darkcolor=_BORDER)
    style.configure("TLabelframe.Label", font=bold_font)

    style.configure("TButton", background=_BACKGROUND, padding=(px(12), px(4)), anchor="center")
    style.configure("Browse.TButton", padding=(px(4), px(4)))
    style.map(
        "TButton",
        background=[("disabled", _BACKGROUND), ("pressed", _BORDER), ("active", _HOVER)],
        lightcolor=[("disabled", _BACKGROUND), ("pressed", _BORDER), ("active", _HOVER)],
        darkcolor=[("disabled", _BACKGROUND), ("pressed", _BORDER), ("active", _HOVER)],
        bordercolor=[("focus", _ACCENT)],
    )
    style.configure(
        "Accent.TButton", background=_ACCENT, foreground="#FFFFFF", bordercolor=_ACCENT,
        lightcolor=_ACCENT, darkcolor=_ACCENT, font=bold_font, padding=(px(20), px(5)),
    )
    accent = [("disabled", _HEADER), ("pressed", _ACCENT_HOVER), ("active", _ACCENT_HOVER)]
    style.map(
        "Accent.TButton",
        background=accent,
        lightcolor=accent,
        darkcolor=accent,
        bordercolor=[("disabled", _BORDER), ("focus", _ACCENT_HOVER)],
        foreground=[("disabled", _DISABLED)],
    )
    # A button drawn as a link: only its focus ring and label, no border.
    style.layout(
        "Link.TButton",
        [("Button.focus", {"sticky": "nswe", "children": [("Button.label", {"sticky": "nswe"})]})],
    )
    style.configure("Link.TButton", foreground=_SPONSOR, font=link_font, padding=0)
    style.configure("Repo.Link.TButton", foreground=_ACCENT, font=default_font)  # Sits inline with muted text.

    field = {"fieldbackground": [("disabled", _HEADER), ("readonly", _BACKGROUND)],
             "bordercolor": [("focus", _ACCENT)],
             "lightcolor": [("focus", _ACCENT)]}
    style.configure("TEntry", padding=(px(6), px(4)))
    style.map("TEntry", **field)
    style.configure("TCombobox", padding=(px(6), px(4)), background=_BACKGROUND, arrowsize=px(14))
    style.map(
        "TCombobox",
        **field,
        background=[("disabled", _HEADER), ("active", _HOVER)],
        # A readonly combobox highlights its text when focused; keep it plain.
        selectbackground=[("readonly", _BACKGROUND)],
        selectforeground=[("readonly", _TEXT)],
    )
    root.option_add("*TCombobox*Listbox.background", _BACKGROUND)
    root.option_add("*TCombobox*Listbox.foreground", _TEXT)
    root.option_add("*TCombobox*Listbox.selectBackground", _SELECTED)
    root.option_add("*TCombobox*Listbox.selectForeground", _TEXT)
    root.option_add("*TCombobox*Listbox.font", default_font)

    style.configure(
        "TRadiobutton", indicatorsize=px(14), indicatormargin=(0, 0, px(6), 0),
        indicatorbackground=_BACKGROUND, indicatorforeground=_ACCENT,
        upperbordercolor=_DISABLED, lowerbordercolor=_DISABLED,
    )
    style.map(
        "TRadiobutton",
        background=[("active", _BACKGROUND)],
        indicatorbackground=[("disabled", _HEADER), ("pressed", _HOVER)],
        indicatorforeground=[("disabled", _DISABLED)],
        upperbordercolor=[("selected", "!disabled", _ACCENT)],
        lowerbordercolor=[("selected", "!disabled", _ACCENT)],
    )

    # Treeview rows have a fixed pixel height; size them from the font so high-DPI text fits.
    style.configure("Treeview", rowheight=default_font.metrics("linespace") + px(10), borderwidth=0)
    style.map("Treeview", background=[("selected", _SELECTED)], foreground=[("selected", _TEXT)])
    style.configure(
        "Treeview.Heading", background=_HEADER, foreground=_MUTED, font=bold_font,
        bordercolor=_BORDER, lightcolor=_HEADER, darkcolor=_HEADER, padding=(px(6), px(5)), relief="flat",
    )
    style.map("Treeview.Heading", background=[("active", _HOVER)])

    # A slim scrollbar without arrow buttons.
    style.layout(
        "Vertical.TScrollbar",
        [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
            ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"}),
        ]})],
    )
    style.configure(
        "Vertical.TScrollbar", troughcolor=_BACKGROUND, background=_BORDER, bordercolor=_BACKGROUND,
        lightcolor=_BORDER, darkcolor=_BORDER, arrowsize=px(10), gripcount=0,
    )
    style.map("Vertical.TScrollbar", background=[("active", _DISABLED)])

    style.configure(
        "Horizontal.TProgressbar", background=_ACCENT, troughcolor=_HEADER, bordercolor=_HEADER,
        lightcolor=_ACCENT, darkcolor=_ACCENT, arrowsize=px(6),  # Clam draws the bar as a scrollbar thumb.
    )
    # Keep references: Tk deletes a named font once its Python object is collected.
    return [title_font, bold_font, link_font]


def ui_scale(root: tk.Misc) -> float:
    """Screen pixels per layout pixel. The layout is drawn in pixels at 96 DPI.

    macOS lays windows out in points, which look about the size of a 96-DPI pixel, and draws
    them sharply on Retina displays itself. Tk reports 72 points per inch there, which would
    shrink the window to three quarters.
    """
    return 1.0 if _MACOS else root.winfo_fpixels("1i") / 96


def font_size(points: int) -> int:
    """The Tk font size that looks like the given size does on Windows.

    Tk font sizes are in points. Windows draws a point as 96/72 pixels; macOS draws it as one
    screen point, the unit its windows are laid out in, so the same size would be three quarters
    as tall there. 10 becomes 13, the macOS system font size.
    """
    return round(points * 96 / 72) if _MACOS else points


def _use_select_all_shortcut(root: tk.Tk) -> None:
    """Make Ctrl+A select all text in fields on Linux, as it does on Windows.

    Tk on X11 follows Emacs there: Ctrl+A moves to the start of the line and select all is
    Ctrl+/, so Ctrl+A then Ctrl+V pastes in front of the old text instead of replacing it.
    Home still moves to the start.
    """
    if root.tk.call("tk", "windowingsystem") != "x11":
        return
    keys = ("<Control-Key-a>", "<Control-Lock-Key-A>")
    root.event_delete("<<LineStart>>", *keys)
    root.event_add("<<SelectAll>>", *keys)


def _enable(widget: ttk.Widget, enabled: bool) -> None:
    widget.state(["!disabled"] if enabled else ["disabled"])


def set_window_icon(root: tk.Tk) -> None:
    """Give the window and the dialogs it opens the app icon."""
    if sys.platform == "win32":
        root.iconbitmap(default=str(ICON_PATH))
    else:
        # Tk copies the image into the icon, so the PhotoImage need not be kept.
        root.iconphoto(True, tk.PhotoImage(master=root, file=str(ICON_PNG_PATH)))


def _open_folder(folder: Path) -> None:
    if sys.platform == "win32":
        os.startfile(folder)
    else:
        opener = "open" if sys.platform == "darwin" else "xdg-open"  # open shows the folder in Finder.
        subprocess.Popen([opener, str(folder)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _downloads_folder() -> Path:
    downloads = Path.home() / "Downloads"
    return downloads if downloads.is_dir() else Path.home()


def _enable_dpi_awareness() -> None:
    """Render sharply on high-DPI displays instead of letting Windows scale a blurry bitmap.

    IDLE does the same at startup.
    """
    if sys.platform == "win32":
        try:
            ctypes.OleDLL("shcore").SetProcessDpiAwareness(1)  # PROCESS_SYSTEM_DPI_AWARE
        except OSError:
            pass


if __name__ == "__main__":
    main()
