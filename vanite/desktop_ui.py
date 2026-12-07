"""Shared desktop workspace, navigation and full node controls."""
from pathlib import Path
import tkinter as tk
from tkinter import font, ttk

from .sdk_mining import PUBLIC_V3

BG, CARD, FIELD = "#f1f5f4", "#ffffff", "#f7faf9"
FG, MUTED, LINE = "#152f37", "#49646b", "#c5d3d3"
ACCENT, INK, WARNING = "#155c66", "#ffffff", "#904b0c"
RAIL, RAIL_ACTIVE = "#07131e", "#244753"


def workspace(window):
    root = window.root
    root.title("Vanite Desktop")
    root.configure(bg=BG)
    families = set(font.families(root))
    sans = next((n for n in ("Inter", "Segoe UI", "DejaVu Sans") if n in families), "TkDefaultFont")
    mono = next((n for n in ("IBM Plex Mono", "Consolas", "DejaVu Sans Mono") if n in families), sans)
    font.nametofont("TkDefaultFont", root).configure(family=sans, size=10)
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(".", font=(sans, 10), background=BG, foreground=FG)
    style.configure("Panel.TFrame", background=CARD)
    style.configure("Panel.TLabel", background=CARD, foreground=MUTED)
    style.configure("Muted.TLabel", foreground=MUTED)
    style.configure("Balance.TLabel", background=CARD, foreground=FG, font=(sans, 25, "bold"))
    style.configure("Value.TLabel", background=CARD, foreground=FG, font=(sans, 17, "bold"))
    style.configure("Section.TLabel", font=(sans, 14, "bold"))
    style.configure("Workspace.TNotebook", background=BG, bordercolor=BG, lightcolor=BG, darkcolor=BG,
                    borderwidth=0, tabmargins=0)
    style.layout("Workspace.TNotebook.Tab", [])
    for widget in ("TEntry", "TCombobox"):
        style.configure(widget, fieldbackground=CARD, foreground=FG, padding=(8, 5), bordercolor=LINE,
                        lightcolor=CARD, darkcolor=CARD, insertcolor=FG, arrowcolor=FG)
        style.map(widget, bordercolor=[("focus", ACCENT)], fieldbackground=[("disabled", BG), ("readonly", FIELD)],
                  foreground=[("disabled", MUTED)], selectbackground=[("focus", ACCENT)])
    style.configure("Code.TEntry", font=(mono, 10))
    root.option_add("*TCombobox*Listbox.background", CARD)
    root.option_add("*TCombobox*Listbox.foreground", FG)
    for widget in ("TRadiobutton", "TCheckbutton"):
        style.configure(widget, background=BG, foreground=FG, focuscolor=ACCENT)
        style.map(widget, background=[("active", BG)], foreground=[("disabled", MUTED)])
    for widget in ("TButton", "TMenubutton"):
        style.configure(widget, background=CARD, foreground=FG, bordercolor=LINE, lightcolor=CARD,
                        darkcolor=CARD, focuscolor=ACCENT, padding=(10, 6))
        style.map(widget, background=[("active", "#e1eeec")], foreground=[("disabled", "#728383")])
    style.configure("Go.TButton", background=ACCENT, foreground=INK, bordercolor=ACCENT, lightcolor=ACCENT,
                    darkcolor=ACCENT, focuscolor=INK, font=(sans, 10, "bold"), padding=(14, 7))
    style.map("Go.TButton", background=[("disabled", "#d7e2e0"), ("active", "#104a53")],
              foreground=[("disabled", MUTED), ("!disabled", INK)])
    style.configure("Treeview", background=CARD, fieldbackground=CARD, foreground=FG, borderwidth=0,
                    bordercolor=CARD, lightcolor=CARD, darkcolor=CARD,
                    font=(sans, 10), rowheight=30)
    style.map("Treeview", background=[("selected", "#cbe5e3")], foreground=[("selected", FG)])
    style.configure("Treeview.Heading", background="#e3eceb", foreground=FG, relief="flat",
                    font=(sans, 9, "bold"), padding=(6, 6))
    style.configure("TScrollbar", background=LINE, troughcolor=FIELD, bordercolor=FIELD,
                    lightcolor=LINE, darkcolor=LINE, arrowcolor=MUTED, arrowsize=12, gripcount=0)
    style.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor="#deebea", bordercolor="#deebea",
                    lightcolor=ACCENT, darkcolor=ACCENT, borderwidth=0, thickness=6)
    root.columnconfigure(1, weight=1)
    root.rowconfigure(0, weight=1)
    rail = tk.Frame(root, bg=RAIL, width=151)
    rail.grid(row=0, column=0, sticky="ns")
    rail.grid_propagate(False)
    rail.columnconfigure(0, weight=1)
    rail.rowconfigure(2, weight=1)
    brand = tk.Frame(rail, bg=RAIL)
    brand.grid(row=0, sticky="ew", padx=14, pady=(22, 27))
    for path in (Path(__file__).with_name("vanite.png"), Path(__file__).parents[1] / "web/static/vanite.png"):
        if path.is_file():
            window.icon = tk.PhotoImage(file=str(path))
            root.iconphoto(True, window.icon)
            window.logo = window.icon.subsample(max(1, window.icon.width() // 30))
            tk.Label(brand, image=window.logo, bg=RAIL).pack(side="left", padx=(0, 5))
            break
    tk.Label(brand, text="Vanite", fg="white", bg=RAIL, font=(sans, 18, "bold")).pack(side="left")
    window.nav = tk.Frame(rail, bg=RAIL)
    window.nav.grid(row=1, sticky="ew", padx=9)
    footer = tk.Frame(rail, bg=RAIL)
    footer.grid(row=3, sticky="sw", padx=14, pady=16)
    network = "Public testnet v3" if window.network == PUBLIC_V3 else "Local testnet v3"
    tk.Label(footer, text=network, fg="#c4d8da", bg=RAIL, font=(sans, 9)).pack(anchor="w")
    main = tk.Frame(root, bg=BG, padx=20, pady=14)
    main.grid(row=0, column=1, sticky="nsew")
    main.columnconfigure(0, weight=1)
    main.rowconfigure(1, weight=1)
    header = tk.Frame(main, bg=BG)
    header.grid(row=0, sticky="ew", pady=(1, 12))
    window.page_title = tk.StringVar(root)
    tk.Label(header, textvariable=window.page_title, bg=BG, fg=FG, font=(sans, 24, "bold")).pack(side="left")
    window.connection_label = tk.StringVar(root)
    tk.Label(header, textvariable=window.connection_label, bg=BG, fg=ACCENT, font=(sans, 10, "bold")).pack(side="right")
    tabs = ttk.Notebook(main, style="Workspace.TNotebook", takefocus=False)
    tabs.grid(row=1, column=0, sticky="nsew")
    width = min(1120, root.winfo_screenwidth() - 36)
    height = min(770, root.winfo_screenheight() - 76)
    root.geometry(f"{width}x{height}")
    root.minsize(min(width, 840), min(height, 550))
    return tabs, sans, mono


def navigation(window, pages):
    window.nav_items = {}
    for index, (title, page) in enumerate(pages, 1):
        if page is None:
            continue
        def select(_, view=page):
            window.tabs.select(view)
            return "break"
        button = tk.Button(window.nav, text=title, anchor="w", padx=13, pady=9, relief="flat", bd=0,
                           background=RAIL, fg="#c9dcdf", activebackground=RAIL_ACTIVE, activeforeground="white",
                           highlightthickness=1, highlightbackground=RAIL, highlightcolor="#a4e4e5",
                           command=lambda view=page: window.tabs.select(view), cursor="hand2")
        button.pack(fill="x", pady=2)
        window.root.bind(f"<Alt-Key-{index}>", select)
        window.nav_items[str(page)] = title, button


def scrollable_miner(tabs):
    page = ttk.Frame(tabs)
    page.columnconfigure(0, weight=1)
    page.rowconfigure(0, weight=1)
    canvas = tk.Canvas(page, bg=BG, highlightthickness=0)
    canvas.grid(row=0, column=0, sticky="nsew")
    scroll = ttk.Scrollbar(page, command=canvas.yview)
    scroll.grid(row=0, column=1, sticky="ns")
    canvas.configure(yscrollcommand=scroll.set)
    body = tk.Frame(canvas, bg=BG, padx=2, pady=2)
    frame = canvas.create_window((0, 0), anchor="nw", window=body)

    def fit(_):
        width = canvas.winfo_width()
        height = max(body.winfo_reqheight(), canvas.winfo_height())
        canvas.itemconfigure(frame, width=width, height=height)
        canvas.configure(scrollregion=(0, 0, width, height))
        if height > canvas.winfo_height():
            scroll.grid()
        else:
            scroll.grid_remove()

    def wheel(event):
        if (0.0, 1.0) == canvas.yview() or not str(event.widget).startswith(str(page)):
            return
        if event.widget.winfo_class() in ("Treeview", "TCombobox"):
            return
        up = getattr(event, "num", 0) == 4 or getattr(event, "delta", 0) > 0
        canvas.yview_scroll(-2 if up else 2, "units")

    for event in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
        page.winfo_toplevel().bind(event, wheel, add="+")
    canvas.bind("<Configure>", fit)
    body.bind("<Configure>", fit)
    return page, body


class NodePane(ttk.Frame):
    def __init__(self, parent, window):
        super().__init__(parent)
        self.window = window
        self.columnconfigure(0, weight=1)
        self.rowconfigure(5, weight=1)
        self.phase = tk.StringVar(self)
        self.note = tk.StringVar(self)
        panel = ttk.Frame(self, style="Panel.TFrame", padding=14)
        panel.grid(sticky="ew")
        panel.columnconfigure(0, weight=1)
        ttk.Label(panel, textvariable=self.phase, style="Value.TLabel").grid(row=0, column=0, sticky="w")
        self.action = ttk.Button(panel, style="Go.TButton", command=window.toggle_node)
        self.action.grid(row=0, column=1, rowspan=2, sticky="e")
        self.description = ttk.Label(panel, textvariable=self.note, style="Panel.TLabel", wraplength=430)
        self.description.grid(row=1, column=0, sticky="w", pady=(4, 8))
        self.progress = ttk.Progressbar(panel, maximum=100)
        self.progress.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(5, 0))
        stats = ttk.Frame(self)
        stats.grid(row=1, sticky="ew", pady=(10, 12))
        self.values = []
        for i, key in enumerate(("Validated block", "Peer target", "Connected peers")):
            stats.columnconfigure(i, weight=1, uniform="node")
            tile = ttk.Frame(stats, style="Panel.TFrame", padding=(12, 8))
            tile.grid(row=0, column=i, sticky="ew", padx=(0, 6 if i < 2 else 0))
            ttk.Label(tile, text=key, style="Panel.TLabel").pack(anchor="w")
            v = tk.StringVar(self)
            self.values.append(v)
            ttk.Label(tile, textvariable=v, style="Value.TLabel").pack(anchor="w")
        details = ttk.Frame(self, style="Panel.TFrame", padding=12)
        details.grid(row=2, sticky="ew")
        details.columnconfigure(1, weight=1)
        self.url, self.path = tk.StringVar(self), tk.StringVar(self)
        for i, (name, variable) in enumerate((("Local RPC", self.url), ("Chain data", self.path))):
            ttk.Label(details, text=name, style="Panel.TLabel").grid(row=i, column=0, sticky="w", padx=(0, 10), pady=4)
            ttk.Entry(details, textvariable=variable, state="readonly", width=28).grid(row=i, column=1, sticky="ew", pady=4)
        self.choose = ttk.Button(details, text="Choose folder…", command=window.choose_node_folder)
        self.choose.grid(row=1, column=2, padx=(8, 0))
        ttk.Button(details, text="Connections…", command=window.node_settings).grid(row=0, column=2, padx=(8, 0))
        heading = ttk.Frame(self)
        heading.grid(row=4, sticky="ew", pady=(12, 6))
        ttk.Label(heading, text="Node activity", style="Section.TLabel").pack(side="left")
        self.verbose = tk.BooleanVar(self)
        ttk.Checkbutton(heading, text="Detailed log", variable=self.verbose, command=self.change_log).pack(side="right")
        log_frame = ttk.Frame(self)
        log_frame.grid(row=5, sticky="nsew")
        self.log = tk.Text(log_frame, height=4, width=24, font="TkFixedFont", bg=CARD, fg=MUTED,
                           wrap="word", relief="flat", padx=8, pady=7, state="disabled")
        scrollbar = ttk.Scrollbar(log_frame, command=self.log.yview)
        scrollbar.pack(side="right", fill="y")
        self.log.configure(yscrollcommand=scrollbar.set)
        self.log.pack(fill="both", expand=True)
        self.previous = None

    def change_log(self):
        self.previous = None
        self.window._node_tick()

    def render(self, state, lines, running):
        view = (state, lines, running, self.window.full_node.directory)
        if view == self.previous:
            return
        self.phase.set(state.phase)
        self.note.set(state.note)
        self.action.configure(text="Stop node" if running else "Start node")
        self.action.state(["disabled"] if state.phase == "Stopping" else ["!disabled"])
        self.choose.state(["disabled"] if running else ["!disabled"])
        for variable, value in zip(self.values, (state.height, state.target, state.peers)):
            variable.set("—" if value is None else f"{value:,}")
        self.progress.configure(value=100 if state.ready else (100 * (state.height or 0) / state.target if state.target else 0))
        self.url.set(state.url or "Available after startup")
        self.path.set(str(self.window.full_node.directory))
        if self.previous is None or self.previous[1] != lines:
            tail = self.log.yview()[1] >= .99
            self.log.configure(state="normal")
            self.log.delete("1.0", "end")
            self.log.insert("end", "\n".join(lines) or "No node activity in this session.")
            if tail:
                self.log.see("end")
            self.log.configure(state="disabled")
        self.previous = view
