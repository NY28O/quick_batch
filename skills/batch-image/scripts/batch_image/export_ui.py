"""查看、勾选并导出本地生图结果。"""
from collections import Counter, OrderedDict
from datetime import datetime
from io import BytesIO
import os
from pathlib import Path
from queue import Empty, Queue
import sys
from threading import Event, Thread
import tkinter as tk
from tkinter import filedialog, ttk
from types import SimpleNamespace
import webbrowser

from .catalog import discover_batches
from .export import export_results, get_image


BG, PANEL, INK, MUTED = "#151619", "#191a1f", "#f1f1f4", "#a7a9b5"
RAIL, ACTIVE, CONTROL, LINE = "#111216", "#242333", "#222329", "#2c2e36"
ACCENT, FOCUS, WALL, DISABLED = "#6059cf", "#a6a0ff", "#222328", "#80828f"
FONT = "Microsoft YaHei UI"
PAGE = 24
THUMB_SIZE = (184, 146)
CARD_PADDING = 4


def batch_runs_dir():
    base = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[4]
    return base / "runs"


def image_key(image):
    return image.batch, image.task_id, image.relative, image.sha256


def selection_groups(batches, selected, active_path):
    """当前批次排在最前；同一任务的不同输出独立保留。"""
    groups = [(batch, tuple(image for image in batch.images if image_key(image) in selected))
              for batch in batches]
    return tuple(sorted((pair for pair in groups if pair[1]), key=lambda pair: pair[0].path != active_path))


def label(parent, text="", size=10, fg=INK, bg=BG, bold=False, **kwargs):
    return tk.Label(parent, text=text, font=(FONT, size, "bold" if bold else "normal"),
                    bg=bg, fg=fg, **kwargs)


def button(parent, text, action, primary=False, **kwargs):
    bg = ACCENT if primary else kwargs.pop("bg", CONTROL)
    return tk.Button(parent, text=text, command=action, font=(FONT, 10 if primary else 9, "bold" if primary else "normal"),
                     bg=bg, fg=INK, disabledforeground=DISABLED, activebackground="#736be7" if primary else LINE,
                     activeforeground=INK, highlightthickness=1, highlightbackground=bg, highlightcolor=FOCUS,
                     borderwidth=0, relief="flat", cursor="hand2", padx=kwargs.pop("padx", 8),
                     pady=kwargs.pop("pady", 4), **kwargs)


class ScrollPanel(tk.Frame):
    def __init__(self, parent, bg):
        super().__init__(parent, bg=bg)
        self.canvas = tk.Canvas(self, bg=bg, bd=0, highlightthickness=0, yscrollincrement=18)
        scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview, style="Work.Vertical.TScrollbar")
        self.canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.content = tk.Frame(self.canvas, bg=bg)
        self.frame = self.canvas.create_window(0, 0, window=self.content, anchor="nw")
        self.content.bind("<Configure>", lambda _: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self.frame, width=e.width))

    def reveal(self, widget):
        canvas = self.canvas
        total = self.content.winfo_height()
        if total <= 1:
            return
        y = widget.winfo_rooty() - self.content.winfo_rooty()
        top, bottom = canvas.canvasy(0), canvas.canvasy(canvas.winfo_height())
        end = y + widget.winfo_height()
        if y < top:
            canvas.yview_moveto(y / total)
        elif end > bottom:
            canvas.yview_moveto((end - canvas.winfo_height()) / total)


class ExportWindow:
    def __init__(self, root, batches=()):
        self.root = root
        self.runs = batch_runs_dir()
        self.extra = tuple(Path(p).resolve() for p in batches)
        self.batches = ()
        self.active = None
        self.selected = set()
        self.filtered = ()
        self.groups = ()
        self.cards = []
        self.page = 0
        self.columns = 0
        self.cache = OrderedDict()
        self.generation = 0
        self.cancel = Event()
        self.review_cancel = Event()
        self.review_generation = 0
        self.review_signature = None
        self.review_rows = {}
        self.review_cache = {}
        self.events = Queue()
        self.scanning = self.exporting = False
        self.last_report = None
        self.target_parent = self.runs.parent / "导出结果"

        root.title("Batch Image · 批次图库")
        width = min(1230, root.winfo_screenwidth() - 64)
        height = min(805, root.winfo_screenheight() - 90)
        root.geometry(f"{width}x{height}")
        root.minsize(min(920, width), min(650, height))
        root.configure(bg=BG)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.option_add("*TCombobox*Listbox.font", f"{{{FONT}}} 10")
        for option, color in (("background", PANEL), ("foreground", INK),
                              ("selectBackground", ACTIVE), ("selectForeground", INK)):
            root.option_add(f"*TCombobox*Listbox.{option}", color)
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("Gallery.TCombobox", padding=(6, 4), foreground=INK, fieldbackground=CONTROL,
                        background=CONTROL, bordercolor=LINE, arrowcolor=MUTED, lightcolor=CONTROL,
                        darkcolor=CONTROL, insertcolor=INK)
        style.map("Gallery.TCombobox", fieldbackground=[("readonly", CONTROL)],
                  bordercolor=[("focus", FOCUS)], arrowcolor=[("disabled", DISABLED), ("readonly", MUTED)])
        style.configure("Work.Vertical.TScrollbar", width=9, arrowsize=9, troughcolor=BG,
                        background=LINE, lightcolor=LINE, darkcolor=LINE, bordercolor=BG, arrowcolor=MUTED)
        style.map("Work.Vertical.TScrollbar", background=[("disabled", BG), ("active", "#444651")],
                  lightcolor=[("disabled", BG), ("active", "#444651")],
                  darkcolor=[("disabled", BG), ("active", "#444651")],
                  arrowcolor=[("disabled", BG), ("active", INK)])

        header = tk.Frame(root, bg=RAIL, padx=15, pady=7)
        header.pack(fill="x")
        label(header, "BI", 9, INK, ACCENT, True, padx=6, pady=3).pack(side="left", padx=(0, 8))
        label(header, "Batch Image", 10, INK, RAIL, True).pack(side="left")
        label(header, " /  批次图库", 9, MUTED, RAIL).pack(side="left")
        self.badge = label(header, "正在读取批次…", 9, MUTED, RAIL)
        self.badge.pack(side="right", padx=(12, 0))
        tk.Frame(root, bg=LINE, height=1).pack(fill="x")

        body = tk.Frame(root, bg=LINE)
        body.pack(fill="both", expand=True)
        body.rowconfigure(0, weight=1)
        body.columnconfigure(1, weight=1)
        rail = tk.Frame(body, bg=RAIL, width=186)
        rail.grid_propagate(False)
        rail.pack_propagate(False)
        rail.grid(row=0, column=0, sticky="nsew", padx=(0, 1))
        self.batch_search = tk.StringVar()
        label(rail, "搜索批次", 9, MUTED, RAIL).pack(anchor="w", padx=12, pady=(12, 3))
        self.search_entry = tk.Entry(rail, textvariable=self.batch_search, font=(FONT, 10), relief="flat",
                                     bg=CONTROL, fg=INK, insertbackground=INK, selectbackground=ACCENT,
                                     highlightthickness=1, highlightcolor=FOCUS, highlightbackground=LINE)
        self.search_entry.pack(fill="x", padx=11, ipady=4)
        rail_head = tk.Frame(rail, bg=RAIL, padx=11, pady=8)
        rail_head.pack(fill="x")
        label(rail_head, "运行批次", 9, MUTED, RAIL, True).pack(side="left")
        self.refresh_button = button(rail_head, "刷新", self.refresh, bg=RAIL)
        self.refresh_button.pack(side="right")
        self.batch_list = ScrollPanel(rail, RAIL)
        self.batch_list.pack(fill="both", expand=True, padx=(8, 2))
        tk.Frame(rail, bg=LINE, height=1).pack(fill="x", padx=10)
        label(rail, "●  本地批次", 9, "#8ab5a6", RAIL, pady=8).pack(anchor="w", padx=12)
        self.batch_search.trace_add("write", lambda *_: self.render_batches())

        main = tk.Frame(body, bg=BG, padx=14, pady=9)
        main.grid(row=0, column=1, sticky="nsew", padx=(0, 1))
        label(main, "运行批次  /  挑选图片", 9, MUTED, anchor="w").pack(fill="x")
        self.title = label(main, "挑选图片", 16, bold=True, anchor="w")
        self.title.pack(fill="x")
        self.subtitle = label(main, "正在读取批次和图片记录…", 9, MUTED, anchor="w")
        self.subtitle.pack(fill="x", pady=(1, 7))
        self.title.bind("<Configure>", lambda event: self.title.configure(wraplength=max(100, event.width - 2)))
        filters = self.filters = tk.Frame(main, bg=BG)
        filters.pack(fill="x")
        label(filters, "图片范围", 10, MUTED).pack(side="left", padx=(0, 5))
        self.group = ttk.Combobox(filters, state="readonly", style="Gallery.TCombobox", width=16, font=(FONT, 9))
        self.group.pack(side="left")
        self.group.bind("<<ComboboxSelected>>", self.apply_filter)
        self.all_button = button(filters, "全选此范围", lambda: self.set_range(True))
        self.all_button.pack(side="left", padx=(8, 5))
        self.none_button = button(filters, "取消此范围", lambda: self.set_range(False))
        self.none_button.pack(side="left")
        self.bounds = tk.Frame(main, bg=BG, pady=4)
        label(self.bounds, "起始组", fg=MUTED).pack(side="left", padx=(0, 5))
        self.first_group = ttk.Combobox(self.bounds, state="readonly", width=6, style="Gallery.TCombobox")
        self.first_group.pack(side="left")
        label(self.bounds, "结束组", fg=MUTED).pack(side="left", padx=(10, 5))
        self.last_group = ttk.Combobox(self.bounds, state="readonly", width=6, style="Gallery.TCombobox")
        self.last_group.pack(side="left")
        for field in (self.first_group, self.last_group):
            field.bind("<<ComboboxSelected>>", self.change_bounds)

        pages = tk.Frame(main, bg=BG)
        pages.pack(side="bottom", fill="x", pady=(6, 0))
        self.next_button = button(pages, "下一页", lambda: self.move_page(1))
        self.next_button.pack(side="right")
        self.prev_button = button(pages, "上一页", lambda: self.move_page(-1))
        self.prev_button.pack(side="right", padx=(0, 6))
        self.page_text = label(pages, size=9, fg=MUTED)
        self.page_text.pack(side="right", padx=9)
        self.range_text = label(pages, size=9, fg=MUTED)
        self.range_text.pack(side="left")
        self.gallery = ScrollPanel(main, BG)
        self.gallery.pack(fill="both", expand=True, pady=(7, 0))
        self.gallery.canvas.bind("<Configure>", self.resize_cards, add=True)

        inspect = tk.Frame(body, width=252, bg=PANEL)
        inspect.pack_propagate(False)
        inspect.grid(row=0, column=2, sticky="nsew")
        review_head = tk.Frame(inspect, bg=PANEL, padx=12, pady=10)
        review_head.pack(fill="x")
        label(review_head, "已选图片", 12, INK, PANEL, True).pack(side="left")
        self.review_count = label(review_head, "0", 10, FOCUS, ACTIVE, True, padx=7, pady=2)
        self.review_count.pack(side="right")
        self.clear_selection_button = button(review_head, "清空已选", self.clear_selection, bg=PANEL)
        self.clear_selection_button.pack(side="right", padx=(0, 6))
        tk.Frame(inspect, bg=LINE, height=1).pack(fill="x")
        self.review_list = ScrollPanel(inspect, PANEL)

        footer = tk.Frame(inspect, bg=PANEL, padx=12, pady=9, highlightthickness=1, highlightbackground=LINE)
        footer.pack(side="bottom", fill="x")
        self.cross_selection = label(footer, size=9, fg=MUTED, bg=PANEL, anchor="w", justify="left")
        self.cross_selection.pack(fill="x", pady=(0, 6))
        path_header = tk.Frame(footer, bg=PANEL)
        path_header.pack(fill="x")
        label(path_header, "导出位置", 9, INK, PANEL, True).pack(side="left")
        self.output_button = button(path_header, "更改目录", self.pick_output, bg=PANEL)
        self.output_button.pack(side="right")
        self.dest = label(footer, self.destination_text(), 9, MUTED, PANEL, anchor="w", justify="left",
                          wraplength=220)
        self.dest.pack(fill="x", pady=(1, 5))
        self.thumbnails = tk.BooleanVar(value=True)
        self.overview_button = self.checkbox(footer, "生成缩略图总览", self.thumbnails, PANEL)
        self.overview_button.pack(anchor="w", pady=(0, 6))
        self.export_button = button(footer, "导出 0 张", self.start_export, primary=True)
        self.export_button.pack(fill="x")
        self.notice = label(footer, "", 9, MUTED, PANEL, anchor="w", justify="left", wraplength=220)
        self.notice.pack(fill="x", pady=(5, 0))
        self.result_links = tk.Frame(footer, bg=PANEL)
        self.result_button = button(self.result_links, "打开结果", lambda: self.open_result("output_dir"), state="disabled")
        self.result_button.pack(side="left", padx=(0, 5))
        self.gallery_button = button(self.result_links, "打开总览", lambda: self.open_result("gallery"), state="disabled")
        self.gallery_button.pack(side="left")
        self.review_list.pack(fill="both", expand=True, padx=(8, 3), pady=(3, 4))

        root.bind("<MouseWheel>", self.scroll)
        root.bind("<Control-f>", self.focus_search)
        root.bind("<F5>", lambda _: self.refresh())
        self.apply_filter()
        self.refresh()
        root.after(30, self.drain)

    def scroll(self, event):
        for panel in (self.batch_list, self.gallery, self.review_list):
            c = panel.canvas
            if (c.winfo_rootx() <= event.x_root < c.winfo_rootx() + c.winfo_width()
                    and c.winfo_rooty() <= event.y_root < c.winfo_rooty() + c.winfo_height()):
                c.yview_scroll(-3 if event.delta > 0 else 3, "units")
                return "break"

    @staticmethod
    def checkbox(parent, text, variable, bg, **kwargs):
        return tk.Checkbutton(parent, text=text, variable=variable, bg=bg, fg=INK, activebackground=bg,
                              activeforeground=INK, selectcolor=BG, disabledforeground=DISABLED,
                              font=(FONT, 9), anchor="w", cursor="hand2", highlightthickness=1,
                              highlightbackground=bg, highlightcolor=FOCUS, **kwargs)

    def focus_search(self, _event):
        self.search_entry.focus_set()
        self.search_entry.selection_range(0, "end")
        return "break"

    def refresh(self):
        if self.scanning or self.exporting:
            return
        self.scanning = True
        self.refresh_button.configure(state="disabled")
        self.badge.configure(text="正在读取批次…")

        def work(runs, extra, out):
            try:
                out.put(("catalog", discover_batches(runs, extra)))
            except (OSError, ValueError) as error:
                out.put(("catalog_error", str(error)))

        Thread(target=work, args=(self.runs, self.extra, self.events), daemon=True).start()
        self.update_selection()

    def use_catalog(self, catalog):
        previous = self.active.path if self.active else None
        self.batches = catalog.batches
        self.cache.clear()
        self.review_cache.clear()
        self.review_signature = None
        live = {image_key(i) for batch in self.batches for i in batch.images}
        before = len(self.selected)
        self.selected.intersection_update(live)
        missing = before - len(self.selected)
        self.badge.configure(text=f"{len(self.batches)} 个批次  /  {len(live)} 张图片")
        note = f"有 {catalog.skipped} 项记录未载入。" if catalog.skipped else ""
        if missing:
            note += f"已移除 {missing} 张失效的选择。"
        self.notice.configure(text=note)
        order = ((previous,) if previous else ()) + self.extra
        by_path = {batch.path: batch for batch in self.batches}
        active = next((by_path[p] for p in order if p in by_path), None)
        if active is None:
            active = next((batch for batch in self.batches if batch.images), next(iter(self.batches), None))
        self.show_batch(active)

    def render_batches(self):
        panel = self.batch_list.content
        focus = self.root.focus_get()
        focused_path = getattr(focus, "batch_path", None)
        for child in panel.winfo_children():
            child.destroy()
        term = self.batch_search.get().strip().casefold()
        shown = [batch for batch in self.batches if term in batch.name.casefold()]
        if not shown:
            msg = "没有匹配的批次" if term else "未发现运行批次"
            label(panel, msg, 9, MUTED, RAIL, padx=8, pady=10).pack(anchor="w")
        for batch in shown:
            chosen = self.active is not None and self.active.path == batch.path
            picked = sum(image_key(image) in self.selected for image in batch.images)
            when = datetime.fromtimestamp(batch.modified).strftime("%Y-%m-%d  %H:%M")
            desc = f"{when}   ·   {len(batch.images)} 张"
            if picked:
                desc += f"   ·   已选 {picked}"
            item = button(panel, f"{batch.name}\n{desc}", lambda b=batch: self.show_batch(b),
                          bg=ACTIVE if chosen else RAIL, anchor="w", justify="left", wraplength=154,
                          padx=7, pady=7)
            item.batch_path = batch.path
            item.bind("<FocusIn>", lambda _e, row=item: self.batch_list.reveal(row))
            item.pack(fill="x", pady=2)
            if batch.path == focused_path:
                item.focus_set()

    def show_batch(self, batch):
        self.active = batch
        self.render_batches()
        images = batch.images if batch else ()
        self.title.configure(text=batch.name if batch else "挑选图片")
        self.subtitle.configure(text=(f"{len(images)} 张图片 · 点击缩略图勾选" if batch
                                      else "将批次放入 runs 后，点击「刷新」。"))
        counts = Counter(image.group for image in images)
        self.groups = tuple(sorted(group for group in counts if group is not None))
        if counts[None]:
            self.groups += (None,)
        options = [f"全部图片 · {len(images)} 张"]
        options += [f"{'其他任务' if group is None else f'第 {group} 组'} · {counts[group]} 张" for group in self.groups]
        numbered = [group for group in self.groups if group is not None]
        if len(numbered) > 1:
            options.append("自选组号区间…")
            self.first_group.configure(values=numbered)
            self.last_group.configure(values=numbered)
            self.first_group.current(0)
            self.last_group.current(len(numbered) - 1)
        self.group.configure(values=options)
        self.group.current(0)
        self.apply_filter()

    def change_bounds(self, event):
        if int(self.first_group.get()) > int(self.last_group.get()):
            if event.widget is self.first_group:
                self.last_group.set(self.first_group.get())
            else:
                self.first_group.set(self.last_group.get())
        self.apply_filter()

    def apply_filter(self, _=None):
        index = self.group.current()
        images = self.active.images if self.active else ()
        if index == len(self.groups) + 1:
            self.bounds.pack(fill="x", after=self.filters, pady=(3, 0))
            start, end = int(self.first_group.get()), int(self.last_group.get())
            self.filtered = tuple(i for i in images if i.group is not None and start <= i.group <= end)
        else:
            self.bounds.pack_forget()
            self.filtered = tuple(i for i in images if index <= 0 or i.group == self.groups[index - 1])
        self.page = 0
        self.render_page()

    def move_page(self, change):
        target = self.page + change
        if 0 <= target < self.page_count():
            self.page = target
            self.render_page()

    def page_count(self):
        return max(1, (len(self.filtered) + PAGE - 1) // PAGE)

    def render_page(self):
        self.cancel.set()
        self.cancel = Event()
        self.generation += 1
        self.cards = []
        self.columns = 0
        panel = self.gallery.content
        for child in panel.winfo_children():
            child.destroy()
        for col in range(5):
            panel.columnconfigure(col, weight=0, uniform="")
        self.gallery.canvas.yview_moveto(0)
        jobs = []
        for i, image in enumerate(self.filtered[self.page * PAGE:(self.page + 1) * PAGE]):
            key = image_key(image)
            card = tk.Frame(panel, bg=PANEL, highlightthickness=1)
            surface = tk.Frame(card, bg=WALL, width=140, height=THUMB_SIZE[1], cursor="hand2")
            surface.pack(fill="x")
            surface.pack_propagate(False)
            thumb = label(surface, "预览加载中…", 9, MUTED, WALL, cursor="hand2")
            thumb.pack(fill="both", expand=True)
            variable = tk.BooleanVar(value=key in self.selected)
            name = image.task_id
            if len(name) > 19:
                name = name[:18] + "…"
            check = self.checkbox(card, name, variable, PANEL, padx=4, pady=1,
                                  command=lambda k=key, var=variable: self.toggle(k, var.get()))
            check.bind("<FocusIn>", lambda _e, tile=card: self.gallery.reveal(tile))
            check.pack(fill="x")
            thumb.bind("<Button-1>", lambda _e, c=check: c.invoke())
            surface.bind("<Button-1>", lambda _e, c=check: c.invoke())
            group_name = f"第 {image.group} 组" if image.group is not None else "其他任务"
            note = f"图 {image.source.stem} · {group_name}"
            if image.state != "done":
                note += " · 待核查"
            label(card, note, 8, MUTED, PANEL, anchor="w", padx=7).pack(fill="x", pady=(0, 4))
            self.cards.append((card, thumb, variable, key, check))
            if key in self.cache:
                self.cache.move_to_end(key)
                self.set_thumb(i, self.cache[key])
            else:
                jobs.append((i, image))
        if not self.cards:
            message = ("正在载入图片记录…" if self.scanning else
                       "这个批次还没有可挑选的图片。" if self.active else "从左侧选择一个批次开始。")
            panel.columnconfigure(0, weight=1)
            label(panel, message, 10, MUTED, BG, pady=34).grid(row=0, column=0, sticky="ew")
        self.resize_cards()
        pages = self.page_count()
        self.page_text.configure(text=f"{self.page + 1} / {pages} 页" if self.filtered else "")
        self.prev_button.configure(state="normal" if self.page else "disabled")
        self.next_button.configure(state="normal" if self.page + 1 < pages else "disabled")
        self.update_selection()
        if jobs:
            Thread(target=self.read_thumbnails, args=(self.generation, self.cancel, jobs, self.events),
                   daemon=True).start()

    def resize_cards(self, event=None):
        if not self.cards:
            return
        width = event.width if event else self.gallery.canvas.winfo_width()
        columns = max(1, min(5, width // (THUMB_SIZE[0] + 2 * CARD_PADDING + 2)))
        if columns == self.columns:
            return
        self.columns = columns
        for col in range(5):
            self.gallery.content.columnconfigure(col, weight=int(col < columns),
                                                 uniform="gallery" if col < columns else "")
        for i, (card, *_) in enumerate(self.cards):
            card.grid(row=i // columns, column=i % columns, sticky="new", padx=CARD_PADDING, pady=CARD_PADDING)

    @staticmethod
    def read_thumbnails(generation, cancel, jobs, events, kind="thumb", size=THUMB_SIZE):
        try:
            from PIL import Image
        except ImportError:
            for i, image in jobs:
                if cancel.is_set():
                    return
                events.put((kind, (generation, i, image_key(image), None)))
            return
        for i, image in jobs:
            if cancel.is_set():
                return
            preview = None
            try:
                batch = SimpleNamespace(folder=image.batch)
                _, payload, reason = get_image(batch, image.task_id, {"path": image.relative, "sha256": image.sha256})
                if not reason:
                    with Image.open(BytesIO(payload)) as original:
                        preview = original.convert("RGBA")
                        if preview.width > size[0] or preview.height > size[1]:
                            preview.thumbnail(size, Image.Resampling.LANCZOS)
            except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
                preview = None
            if not cancel.is_set():
                events.put((kind, (generation, i, image_key(image), preview)))

    def set_thumb(self, index, image):
        self.display_thumb(self.cards[index][1], image, "无法预览")

    def display_thumb(self, thumb, image, fallback="·"):
        if image is not None:
            try:
                from PIL import ImageTk
                thumb.preview = ImageTk.PhotoImage(image, master=self.root)
                thumb.configure(image=thumb.preview, text="")
                return
            except (ImportError, RuntimeError, tk.TclError):
                pass
        thumb.configure(text=fallback)

    def render_review(self):
        active = self.active.path if self.active else None
        signature = active, frozenset(self.selected)
        if signature == self.review_signature:
            return
        self.review_signature = signature
        panel = self.review_list.content
        scroll = self.review_list.canvas.yview()[0]
        focus = self.root.focus_get()
        old_keys = list(self.review_rows)
        focused = next((key for key in old_keys if self.review_rows[key][1] == focus), None)
        self.review_cancel.set()
        self.review_cancel = Event()
        self.review_generation += 1
        self.review_cache = {key: preview for key, preview in self.review_cache.items() if key in self.selected}
        self.review_rows.clear()
        for child in panel.winfo_children():
            child.destroy()
        jobs = []
        for batch, items in selection_groups(self.batches, self.selected, active):
            group_name = "当前批次" if batch.path == active else batch.name
            label(panel, f"{group_name} · {len(items)} 张", 9, MUTED, PANEL, anchor="w", justify="left",
                  wraplength=207).pack(fill="x", padx=4, pady=(7, 3))
            for image in items:
                key = image_key(image)
                row = tk.Frame(panel, bg=PANEL, padx=4, pady=4)
                row.pack(fill="x")
                tile = tk.Frame(row, bg=WALL, width=36, height=36)
                tile.pack(side="left", padx=(0, 7))
                tile.pack_propagate(False)
                thumb = label(tile, "·", 9, MUTED, WALL)
                thumb.pack(fill="both", expand=True)
                remove = button(row, "移除", lambda k=key: self.toggle(k, False), bg=PANEL, padx=5, pady=3)
                remove.pack(side="right")
                remove.bind("<FocusIn>", lambda _e, line=row: self.review_list.reveal(line))
                details = tk.Frame(row, bg=PANEL)
                details.pack(side="left", fill="x", expand=True)
                task = image.task_id if len(image.task_id) <= 18 else image.task_id[:17] + "…"
                label(details, task, 9, INK, PANEL, True, anchor="w").pack(fill="x")
                name = image.source.name + (" · 待核查" if image.state != "done" else "")
                label(details, name, 8, MUTED, PANEL, anchor="w").pack(fill="x")
                tk.Frame(panel, bg=LINE, height=1).pack(fill="x", padx=4)
                self.review_rows[key] = thumb, remove
                if key in self.review_cache:
                    self.display_thumb(thumb, self.review_cache[key])
                elif key in self.cache:
                    preview = self.cache[key].copy()
                    preview.thumbnail((36, 36))
                    self.review_cache[key] = preview
                    self.display_thumb(thumb, preview)
                else:
                    jobs.append((None, image))
        if not self.review_rows:
            label(panel, "还没有选中图片\n点击中间的缩略图添加", 9, MUTED, PANEL,
                  justify="left", pady=12, padx=4).pack(anchor="w")
        position = 0 if not self.review_rows else scroll
        generation = self.review_generation

        def restore_position():
            if generation != self.review_generation:
                return
            self.review_list.canvas.yview_moveto(position)
            if focused is not None:
                keys = list(self.review_rows)
                next_key = focused if focused in self.review_rows else (
                    keys[min(old_keys.index(focused), len(keys) - 1)] if keys else None)
                target = self.review_rows[next_key][1] if next_key is not None else self.group
                target.focus_set()
                if next_key is not None:
                    self.review_list.reveal(target.master)

        self.root.after_idle(restore_position)
        if jobs:
            Thread(target=self.read_thumbnails, args=(generation, self.review_cancel, jobs, self.events,
                                                       "review_thumb", (36, 36)), daemon=True).start()

    def set_range(self, value):
        if self.scanning or self.exporting:
            return
        keys = {image_key(i) for i in self.filtered}
        if value:
            self.selected.update(keys)
        else:
            self.selected.difference_update(keys)
        self.update_selection()
        self.render_batches()

    def toggle(self, key, value):
        if self.scanning or self.exporting:
            return
        if value:
            self.selected.add(key)
        else:
            self.selected.discard(key)
        self.update_selection()
        self.render_batches()

    def clear_selection(self):
        if self.scanning or self.exporting or not self.selected:
            return
        had_focus = self.root.focus_get() is self.clear_selection_button
        self.selected.clear()
        self.update_selection()
        self.render_batches()
        if had_focus:
            self.group.focus_set()

    def update_selection(self):
        count = len(self.selected)
        shown = sum(image_key(i) in self.selected for i in self.filtered)
        busy = self.scanning or self.exporting
        for card, _, variable, key, check in self.cards:
            checked = key in self.selected
            variable.set(checked)
            card.configure(highlightbackground=FOCUS if checked else LINE)
            check.configure(state="disabled" if busy else "normal", bg=ACTIVE if checked else PANEL,
                            activebackground=ACTIVE if checked else PANEL,
                            highlightbackground=ACTIVE if checked else PANEL)
        self.render_review()
        self.review_count.configure(text=str(count))
        self.clear_selection_button.configure(state="normal" if count and not busy else "disabled")
        for _, remove in self.review_rows.values():
            remove.configure(state="disabled" if busy else "normal")
        self.range_text.configure(text=f"本范围 {shown} / {len(self.filtered)} 张")
        self.cross_selection.configure(text=f"本范围 {shown} 张 · 其他范围或批次 {count - shown} 张"
                                       if count > shown else f"本范围已选 {shown} 张")
        self.all_button.configure(state="normal" if not busy and shown < len(self.filtered) else "disabled")
        self.none_button.configure(state="normal" if not busy and shown else "disabled")
        self.output_button.configure(state="disabled" if self.exporting else "normal")
        self.overview_button.configure(state="disabled" if self.exporting else "normal")
        self.export_button.configure(text="正在导出…" if self.exporting else f"导出 {count} 张",
                                     state="normal" if count and not busy else "disabled")

    def next_output(self):
        base = self.target_parent / datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        target = base
        index = 2
        while target.exists():
            target = base.with_name(f"{base.name}-{index}")
            index += 1
        return target

    def destination_text(self):
        path = str(self.target_parent)
        return path if len(path) <= 56 else path[:18] + " … " + path[-34:]

    def pick_output(self):
        if self.exporting:
            return
        initial = self.target_parent if self.target_parent.is_dir() else self.runs.parent
        chosen = filedialog.askdirectory(parent=self.root, title="选择导出位置", initialdir=str(initial))
        if chosen:
            self.target_parent = Path(chosen)
            self.dest.configure(text=self.destination_text())

    def start_export(self):
        if not self.selected or self.scanning or self.exporting:
            return
        target = self.next_output()
        wanted = set(self.selected)
        folders = {key[0] for key in wanted}
        args = SimpleNamespace(batches=[b.path for b in self.batches if b.path in folders],
                               selected_images=wanted, output_dir=target, preview=False, range=None,
                               groups=None, ids=None, thumbnails=self.thumbnails.get(),
                               no_gallery=not self.thumbnails.get())
        self.exporting = True
        self.last_report = None
        self.result_links.pack_forget()
        self.result_button.configure(state="disabled")
        self.gallery_button.configure(state="disabled")
        self.notice.configure(text=f"正在校验并导出 {len(wanted)} 张图片…")
        self.refresh_button.configure(state="disabled")
        self.update_selection()

        def work(options, out):
            try:
                out.put(("export", export_results(options)))
            except (OSError, ValueError, TypeError, KeyError, RuntimeError) as error:
                out.put(("export_error", str(error)))

        Thread(target=work, args=(args, self.events)).start()

    def open_result(self, key):
        if self.last_report and self.last_report.get(key):
            path = Path(self.last_report[key])
            try:
                if hasattr(os, "startfile"):
                    os.startfile(str(path))
                else:
                    webbrowser.open(path.as_uri())
            except OSError as error:
                self.notice.configure(text=f"打开失败：{error}")

    def drain(self):
        self.root.after(35, self.drain)
        for _ in range(12):
            try:
                kind, value = self.events.get_nowait()
            except Empty:
                break
            if kind == "thumb":
                generation, index, key, image = value
                if generation == self.generation:
                    if image is not None:
                        self.cache[key] = image
                        if len(self.cache) > 144:
                            self.cache.popitem(last=False)
                    self.set_thumb(index, image)
            elif kind == "review_thumb":
                generation, _, key, image = value
                if generation == self.review_generation and key in self.review_rows:
                    self.review_cache[key] = image
                    self.display_thumb(self.review_rows[key][0], image)
            elif kind.startswith("catalog"):
                self.scanning = False
                self.refresh_button.configure(state="normal")
                if kind == "catalog":
                    self.use_catalog(value)
                else:
                    self.badge.configure(text="批次读取失败")
                    self.notice.configure(text=f"读取失败：{value}")
                self.update_selection()
            else:
                self.exporting = False
                self.refresh_button.configure(state="normal")
                self.update_selection()
                if kind == "export_error":
                    self.notice.configure(text=f"导出失败：{value}")
                    continue
                copied = value["copied_images"]
                skipped = len(value["skipped_images"])
                thumb_errors = len(value.get("thumbnail_errors", []))
                self.notice.configure(text=f"已导出 {copied} 张" + (f" · 已跳过失效图片 {skipped} 张" if skipped else "")
                                      + (f" · {thumb_errors} 张未能生成缩略图" if thumb_errors else ""))
                if copied:
                    self.last_report = value
                    self.result_links.pack(fill="x", pady=(5, 0))
                    self.result_button.configure(state="normal")
                    self.gallery_button.configure(state="normal" if value.get("gallery") else "disabled")

    def close(self):
        if self.exporting:
            self.notice.configure(text="正在导出，请等待当前操作完成。")
            return
        self.cancel.set()
        self.review_cancel.set()
        self.root.destroy()


def launch(batches=()):
    try:
        root = tk.Tk()
    except tk.TclError as error:
        raise ValueError(f"无法打开图形窗口：{error}") from None
    ExportWindow(root, batches)
    root.mainloop()
