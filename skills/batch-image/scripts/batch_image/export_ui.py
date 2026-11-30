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


BG, WHITE, INK, MUTED = "#f5f5fa", "#ffffff", "#1e2138", "#5e647e"
RAIL, ACTIVE, ON_RAIL = "#191c31", "#34395a", "#eef0fb"
ACCENT, TINT, LINE, WALL = "#4c43b7", "#efedff", "#dddfeb", "#e9eaf3"
FONT = "Microsoft YaHei UI"
PAGE = 24


def batch_runs_dir():
    base = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[4]
    return base / "runs"


def image_key(image):
    return image.batch, image.task_id, image.relative, image.sha256


def label(parent, text="", size=10, fg=INK, bg=BG, bold=False, **kwargs):
    return tk.Label(parent, text=text, font=(FONT, size, "bold" if bold else "normal"),
                    bg=bg, fg=fg, **kwargs)


def button(parent, text, action, primary=False, **kwargs):
    bg, fg = (ACCENT, WHITE) if primary else (TINT, ACCENT)
    return tk.Button(parent, text=text, command=action, font=(FONT, 10, "bold"), bg=bg, fg=fg,
                     disabledforeground="#8685a0", activebackground="#d9d4ff", activeforeground=INK,
                     relief="flat", cursor="hand2", padx=11, pady=5, **kwargs)


class ScrollPanel(tk.Frame):
    def __init__(self, parent, bg):
        super().__init__(parent, bg=bg)
        self.canvas = tk.Canvas(self, bg=bg, bd=0, highlightthickness=0, yscrollincrement=18)
        scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.content = tk.Frame(self.canvas, bg=bg)
        self.frame = self.canvas.create_window(0, 0, window=self.content, anchor="nw")
        self.content.bind("<Configure>", lambda _: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self.frame, width=e.width))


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
        style = ttk.Style(root)
        style.configure("Gallery.TCombobox", padding=(5, 6))

        header = tk.Frame(root, bg=BG, padx=23, pady=13)
        header.pack(fill="x")
        mark = label(header, "BI", 14, WHITE, ACCENT, True, padx=10, pady=8)
        mark.pack(side="left", padx=(0, 12))
        heading = tk.Frame(header, bg=BG)
        heading.pack(side="left")
        label(heading, "批次图库", 21, bold=True).pack(anchor="w")
        label(heading, "查看已生成的图片，选好后集中导出。", fg=MUTED).pack(anchor="w")
        self.badge = label(header, "正在读取批次…", 10, ACCENT, TINT, True, padx=12, pady=7)
        self.badge.pack(side="right")

        body = tk.Frame(root, bg=BG, padx=22)
        body.pack(fill="both", expand=True)
        rail = tk.Frame(body, bg=RAIL, width=286)
        rail.pack_propagate(False)
        rail.pack(side="left", fill="y", padx=(0, 18))
        rail_head = tk.Frame(rail, bg=RAIL, padx=12, pady=11)
        rail_head.pack(fill="x")
        label(rail_head, "01  运行批次", 12, ON_RAIL, RAIL, True).pack(side="left")
        self.refresh_button = button(rail_head, "刷新", self.refresh)
        self.refresh_button.pack(side="right")
        self.batch_search = tk.StringVar()
        label(rail, "搜索批次名称", 9, "#c1c6dd", RAIL).pack(anchor="w", padx=15)
        tk.Entry(rail, textvariable=self.batch_search, font=(FONT, 10), relief="flat",
                 bg=ACTIVE, fg=WHITE, insertbackground=WHITE).pack(fill="x", padx=14, pady=(4, 9), ipady=5)
        self.batch_list = ScrollPanel(rail, RAIL)
        self.batch_list.pack(fill="both", expand=True, padx=(7, 3), pady=(0, 7))
        self.batch_search.trace_add("write", lambda *_: self.render_batches())

        main = tk.Frame(body, bg=BG)
        main.pack(side="left", fill="both", expand=True)
        self.title = label(main, "02  挑选图片", 16, bold=True, anchor="w")
        self.title.pack(fill="x")
        self.subtitle = label(main, "正在读取批次和图片记录…", fg=MUTED, anchor="w")
        self.subtitle.pack(fill="x", pady=(2, 8))
        filters = self.filters = tk.Frame(main, bg=BG)
        filters.pack(fill="x")
        label(filters, "图片范围", 10, MUTED).pack(side="left", padx=(0, 5))
        self.group = ttk.Combobox(filters, state="readonly", style="Gallery.TCombobox", width=20, font=(FONT, 10))
        self.group.pack(side="left")
        self.group.bind("<<ComboboxSelected>>", self.apply_filter)
        self.all_button = button(filters, "全选此范围", lambda: self.set_range(True))
        self.all_button.pack(side="left", padx=(8, 5))
        self.none_button = button(filters, "取消此范围", lambda: self.set_range(False))
        self.none_button.pack(side="left")
        self.range_text = label(filters, fg=MUTED)
        self.range_text.pack(side="right")
        self.bounds = tk.Frame(main, bg=BG, pady=4)
        label(self.bounds, "起始组", fg=MUTED).pack(side="left", padx=(0, 5))
        self.first_group = ttk.Combobox(self.bounds, state="readonly", width=7)
        self.first_group.pack(side="left")
        label(self.bounds, "结束组", fg=MUTED).pack(side="left", padx=(10, 5))
        self.last_group = ttk.Combobox(self.bounds, state="readonly", width=7)
        self.last_group.pack(side="left")
        for field in (self.first_group, self.last_group):
            field.bind("<<ComboboxSelected>>", self.change_bounds)

        self.gallery = ScrollPanel(main, BG)
        self.gallery.pack(fill="both", expand=True, pady=(8, 0))
        self.gallery.canvas.bind("<Configure>", self.resize_cards, add=True)
        pages = tk.Frame(main, bg=BG)
        pages.pack(fill="x", pady=(6, 7))
        self.next_button = button(pages, "下一页", lambda: self.move_page(1))
        self.next_button.pack(side="right")
        self.prev_button = button(pages, "上一页", lambda: self.move_page(-1))
        self.prev_button.pack(side="right", padx=(0, 6))
        self.page_text = label(pages, fg=MUTED)
        self.page_text.pack(side="right", padx=9)
        self.cross_selection = label(pages, fg=MUTED)
        self.cross_selection.pack(side="left")

        footer = tk.Frame(root, bg=WHITE, padx=22, pady=10)
        footer.pack(side="bottom", fill="x", before=body)
        footer.columnconfigure(0, weight=1)
        self.dest = label(footer, self.destination_text(), 9, MUTED, WHITE, anchor="w")
        self.dest.grid(row=0, column=0, sticky="ew")
        self.dest.bind("<Configure>", lambda e: self.dest.configure(wraplength=e.width))
        button(footer, "更改目录", self.pick_output).grid(row=0, column=1, sticky="e", padx=7)
        self.thumbnails = tk.BooleanVar(value=True)
        tk.Checkbutton(footer, text="生成缩略图总览", variable=self.thumbnails, bg=WHITE, fg=INK,
                       activebackground=WHITE, font=(FONT, 10)).grid(row=0, column=2, sticky="e", padx=4)
        self.export_button = button(footer, "导出 0 张", self.start_export, primary=True)
        self.export_button.grid(row=0, column=3, sticky="e", padx=(7, 0))
        self.notice = label(footer, "", 9, MUTED, WHITE, anchor="w")
        self.notice.grid(row=1, column=0, sticky="ew", pady=(3, 0))
        self.result_button = button(footer, "打开结果", lambda: self.open_result("output_dir"), state="disabled")
        self.result_button.grid(row=1, column=2, sticky="e", pady=(3, 0))
        self.gallery_button = button(footer, "打开总览", lambda: self.open_result("gallery"), state="disabled")
        self.gallery_button.grid(row=1, column=3, sticky="e", pady=(3, 0))

        root.bind("<MouseWheel>", self.scroll)
        self.apply_filter()
        self.refresh()
        root.after(30, self.drain)

    def scroll(self, event):
        for panel in (self.batch_list, self.gallery):
            c = panel.canvas
            if (c.winfo_rootx() <= event.x_root < c.winfo_rootx() + c.winfo_width()
                    and c.winfo_rooty() <= event.y_root < c.winfo_rooty() + c.winfo_height()):
                c.yview_scroll(-3 if event.delta > 0 else 3, "units")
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
        for child in panel.winfo_children():
            child.destroy()
        term = self.batch_search.get().strip().casefold()
        shown = [batch for batch in self.batches if term in batch.name.casefold()]
        if not shown:
            msg = "没有匹配的批次" if term else "未发现运行批次"
            label(panel, msg, 10, ON_RAIL, RAIL, padx=8, pady=10).pack(anchor="w")
        for batch in shown:
            chosen = self.active is not None and self.active.path == batch.path
            picked = sum(image_key(image) in self.selected for image in batch.images)
            when = datetime.fromtimestamp(batch.modified).strftime("%Y-%m-%d  %H:%M")
            desc = f"{when}   ·   {len(batch.images)} 张"
            if picked:
                desc += f"   ·   已选 {picked}"
            item = tk.Button(panel, text=f"{batch.name}\n{desc}", anchor="w", justify="left", wraplength=232,
                             font=(FONT, 10, "bold" if chosen else "normal"), relief="flat", padx=9, pady=7,
                             fg=WHITE if chosen else ON_RAIL, bg=ACTIVE if chosen else RAIL,
                             activebackground=ACTIVE, activeforeground=WHITE, cursor="hand2",
                             command=lambda b=batch: self.show_batch(b))
            item.pack(fill="x", pady=2)

    def show_batch(self, batch):
        self.active = batch
        self.render_batches()
        images = batch.images if batch else ()
        self.title.configure(text=batch.name if batch else "02  挑选图片")
        self.subtitle.configure(text=(f"02  挑选图片   ·   本批次有 {len(images)} 张图片，点图勾选。" if batch
                                      else f"在应用同目录的 runs 中生成结果后，点击「刷新」。"))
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
            self.bounds.pack(fill="x", after=self.filters)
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
        self.gallery.canvas.yview_moveto(0)
        jobs = []
        for i, image in enumerate(self.filtered[self.page * PAGE:(self.page + 1) * PAGE]):
            key = image_key(image)
            card = tk.Frame(panel, bg=WHITE, highlightthickness=2)
            surface = tk.Frame(card, bg=WALL, width=145, height=117, cursor="hand2")
            surface.pack(fill="x", padx=5, pady=(5, 0))
            surface.pack_propagate(False)
            thumb = label(surface, "预览加载中…", 9, MUTED, WALL, cursor="hand2")
            thumb.pack(fill="both", expand=True)
            variable = tk.BooleanVar(value=key in self.selected)
            name = image.task_id
            if len(name) > 19:
                name = name[:18] + "…"
            check = tk.Checkbutton(card, text=name, variable=variable, bg=WHITE, fg=INK, activebackground=TINT,
                                   font=(FONT, 9), anchor="w", cursor="hand2", padx=5, pady=4,
                                   command=lambda k=key, var=variable: self.toggle(k, var.get()))
            check.pack(fill="x")
            thumb.bind("<Button-1>", lambda _e, c=check: c.invoke())
            surface.bind("<Button-1>", lambda _e, c=check: c.invoke())
            group_name = f"第 {image.group} 组" if image.group is not None else "其他任务"
            note = f"图 {image.source.stem} · {group_name}"
            if image.state != "done":
                note += " · 待核查"
            label(card, note, 8, MUTED, WHITE, anchor="w", padx=8).pack(fill="x", pady=(0, 5))
            self.cards.append((card, thumb, variable, key))
            if key in self.cache:
                self.cache.move_to_end(key)
                self.set_thumb(i, self.cache[key])
            else:
                jobs.append((i, image))
        if not self.cards:
            message = ("正在载入图片记录…" if self.scanning else
                       "这个批次还没有可挑选的图片。" if self.active else "从左侧选择一个批次开始。")
            panel.columnconfigure(0, weight=1)
            label(panel, message, 11, MUTED, WHITE, pady=34).grid(row=0, column=0, sticky="ew")
        self.resize_cards()
        pages = self.page_count()
        self.page_text.configure(text=f"{self.page + 1} / {pages}" if pages > 1 else "")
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
        columns = max(1, min(6, width // 155))
        if columns == self.columns:
            return
        self.columns = columns
        for col in range(6):
            self.gallery.content.columnconfigure(col, weight=int(col < columns), uniform="gallery")
        for i, (card, _, _, _) in enumerate(self.cards):
            card.grid(row=i // columns, column=i % columns, sticky="new", padx=4, pady=4)

    @staticmethod
    def read_thumbnails(generation, cancel, jobs, events):
        try:
            from PIL import Image
        except ImportError:
            for i, image in jobs:
                events.put(("thumb", (generation, i, image_key(image), None)))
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
                        preview.thumbnail((145, 117), Image.Resampling.LANCZOS)
            except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
                preview = None
            if not cancel.is_set():
                events.put(("thumb", (generation, i, image_key(image), preview)))

    def set_thumb(self, index, image):
        thumb = self.cards[index][1]
        if image is not None:
            try:
                from PIL import ImageTk
                thumb.preview = ImageTk.PhotoImage(image, master=self.root)
                thumb.configure(image=thumb.preview, text="")
                return
            except (ImportError, RuntimeError, tk.TclError):
                pass
        thumb.configure(text="无法预览")

    def set_range(self, value):
        keys = {image_key(i) for i in self.filtered}
        if value:
            self.selected.update(keys)
        else:
            self.selected.difference_update(keys)
        self.update_selection()
        self.render_batches()

    def toggle(self, key, value):
        if value:
            self.selected.add(key)
        else:
            self.selected.discard(key)
        self.update_selection()
        self.render_batches()

    def update_selection(self):
        count = len(self.selected)
        shown = sum(image_key(i) in self.selected for i in self.filtered)
        for card, _, variable, key in self.cards:
            checked = key in self.selected
            variable.set(checked)
            card.configure(highlightbackground=ACCENT if checked else LINE, highlightcolor=ACCENT if checked else LINE)
        self.range_text.configure(text=f"本范围 {shown} / {len(self.filtered)} 张")
        self.cross_selection.configure(text=f"另有 {count - shown} 张在其他范围或批次" if count > shown else "")
        self.all_button.configure(state="normal" if shown < len(self.filtered) else "disabled")
        self.none_button.configure(state="normal" if shown else "disabled")
        self.export_button.configure(text="正在导出…" if self.exporting else f"导出 {count} 张",
                                     state="normal" if count and not (self.scanning or self.exporting) else "disabled")

    def next_output(self):
        base = self.target_parent / datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        target = base
        index = 2
        while target.exists():
            target = base.with_name(f"{base.name}-{index}")
            index += 1
        return target

    def destination_text(self):
        return f"保存到  {self.target_parent}  ·  自动新建导出文件夹"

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
                    self.result_button.configure(state="normal")
                    self.gallery_button.configure(state="normal" if value.get("gallery") else "disabled")

    def close(self):
        if self.exporting:
            self.notice.configure(text="正在导出，请等待当前操作完成。")
            return
        self.cancel.set()
        self.root.destroy()


def launch(batches=()):
    try:
        root = tk.Tk()
    except tk.TclError as error:
        raise ValueError(f"无法打开图形窗口：{error}") from None
    ExportWindow(root, batches)
    root.mainloop()
