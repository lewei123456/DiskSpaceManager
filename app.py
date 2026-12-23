"""
磁盘空间管理工具 —— tkinter 桌面 GUI（Python 3.8 原生，零第三方 UI 依赖）。

功能：
1. 磁盘概览：每个盘符带可点击复选框，启动时仅加载磁盘列表、不扫描
2. 勾选盘符后点「扫描」统计该盘所有文件夹实际占用（树形结构，+ 逐级展开）
3. 流式展示：前两层目录边扫描边累加；排序按可配置间隔定时执行（默认 20 秒，0=仅完成时排序）
4. 系统盘上的可安全清理文件夹用粗体标注；其他盘标注文字但不加粗
5. 一键清理：弹出目录清单，逐项勾选/全选，可选是否走回收站（默认回收站，可恢复）

性能架构（第 N 次重构，解决"卡死"）：
- 扫描数据与界面节点彻底分离：worker 把完整结果写入内存字典 self.usage_map / children_map，
  树只创建用户实际看到的节点（盘符根 + 第一层 + 已展开分支），不再一次性建几万个 Tk 节点。
- 懒加载：绑定 <<TreeviewOpen>>，展开某目录时才从 children_map 取它的直接子节点建行。
- 父子守恒：展开时局部计算"父 − Σ子"差额，补一个〈本目录文件〉虚拟节点，
  保证任意一级"子节点之和 = 本级占用"。
"""

from __future__ import annotations

import os
import queue
import threading
import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext

import rules
import scanner
import cleaner

UI_QUEUE: queue.Queue = queue.Queue()
EMIT_STEP = 1024 * 1024        # 父目录累计增长达到 1MB 才推送一次（减少回调风暴）


def system_drive() -> str:
    """系统盘盘符，规范为 'C:'。"""
    return os.path.splitdrive(os.environ.get("SystemDrive", "C:"))[0].upper()


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _is_drive_root(path: str) -> bool:
    drive, tail = os.path.splitdrive(path)
    return bool(drive) and (not tail or tail.strip("\\/") == "")


def _display_name(path: str) -> str:
    if _is_drive_root(path):
        return os.path.splitdrive(path)[0].upper() + os.sep
    return os.path.basename(path.rstrip("\\/")) or path


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("磁盘空间管理工具 V1.1 — 占用明细与安全清理")
        self.root.geometry("1180x820")
        self.root.minsize(960, 700)

        self.drive_vars: dict[str, tk.BooleanVar] = {}
        self.safe_map: dict[str, dict] = {}      # normpath -> rule（可安全清理目录）

        # ---- 扫描数据（内存，与界面解耦）----
        self.usage_map: dict[str, dict] = {}     # normpath -> 行数据（完整，含所有目录）
        self.children_map: dict[str, list[str]] = {}  # normpath -> 直接子目录 normpath 列表（按 size 降序）
        self.live_children: dict[str, set[str]] = {}  # 扫描中增量维护的"父 -> 子"索引，供即时展开

        # ---- 界面节点（懒加载，只含可见节点）----
        self.row_rules: dict[str, dict] = {}     # iid -> 行数据
        self.row_index: dict[str, str] = {}      # normpath -> iid
        self.loaded: set[str] = set()            # 已加载过子节点的 iid
        self.node_seq = 0

        # 性能：worker 写共享字典（覆盖同路径旧值），UI 线程批量取走
        self.pending: dict[str, dict] = {}
        self.pending_lock = threading.Lock()
        self.scan_stop = threading.Event()
        self.clean_stop = threading.Event()
        self.busy = False
        self.sort_interval_var = tk.StringVar(value="20")
        self.sort_dirty = False
        self._sort_timer: str | None = None

        self._build_ui()
        self._poll_queue()
        self._schedule_sort()
        self.load_drives()

    # ---------------- UI ----------------
    def _build_ui(self):
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("Treeview", rowheight=26, font=("Microsoft YaHei", 9))
        style.configure("Treeview.Heading", font=("Microsoft YaHei", 10, "bold"))
        style.configure("Title.TLabel", font=("Microsoft YaHei", 16, "bold"))
        style.configure("Sub.TLabel", font=("Microsoft YaHei", 9), foreground="#6b7280")
        style.configure("Danger.TButton", foreground="white", background="#dc2626")
        style.configure("Go.TButton", foreground="white", background="#2563eb")

        main = ttk.Frame(self.root, padding=12)
        main.pack(fill=tk.BOTH, expand=True)

        ttk.Label(main, text="磁盘空间管理工具 V1.1", style="Title.TLabel").pack(anchor=tk.W)
        ttk.Label(main, text="勾选磁盘 → 扫描占用明细（点 + 逐级展开，子目录按需加载）→ 系统盘安全项粗体 → 一键清理",
                  style="Sub.TLabel").pack(anchor=tk.W, pady=(0, 10))

        disk_frame = ttk.LabelFrame(main, text="磁盘概览（点击复选框选择要扫描的磁盘）", padding=6)
        disk_frame.pack(fill=tk.X, pady=(0, 10))
        dcols = ("sel", "device", "type", "total", "used", "free", "percent")
        self.disk_tree = ttk.Treeview(disk_frame, columns=dcols, show="headings", height=5)
        dheads = {"sel": "选择", "device": "盘符", "type": "类型", "total": "总容量",
                  "used": "已用", "free": "可用", "percent": "使用率"}
        dwidth = {"sel": 56, "device": 90, "type": 110, "total": 130,
                  "used": 130, "free": 130, "percent": 100}
        for c in dcols:
            self.disk_tree.heading(c, text=dheads[c])
            self.disk_tree.column(c, anchor=tk.CENTER, width=dwidth[c])
        self.disk_tree.pack(fill=tk.X)
        self._bind_checkbox(self.disk_tree, self.drive_vars)

        bar = ttk.Frame(main)
        bar.pack(fill=tk.X, pady=(0, 6))
        self.scan_btn = ttk.Button(bar, text="扫描选中磁盘", command=self.start_scan, style="Go.TButton")
        self.scan_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.stop_btn = ttk.Button(bar, text="停止扫描", command=self.stop_scan, state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=(0, 6))
        ttk.Label(bar, text="排序间隔(秒):").pack(side=tk.LEFT, padx=(12, 2))
        self.sort_spin = tk.Spinbox(bar, from_=0, to=3600, width=5,
                                    textvariable=self.sort_interval_var)
        self.sort_spin.pack(side=tk.LEFT, padx=(0, 2))
        for evt in ("<Return>", "<FocusOut>", "<<Increment>>", "<<Decrement>>"):
            self.sort_spin.bind(evt, lambda e: self._restart_sort(), add="+")
        ttk.Label(bar, text="0=仅完成排一次", style="Sub.TLabel").pack(side=tk.LEFT)
        self.clean_btn = ttk.Button(bar, text="一键清理可安全清理项", style="Danger.TButton",
                                    command=self.start_clean)
        self.clean_btn.pack(side=tk.RIGHT)

        self.progress = ttk.Progressbar(main, mode="indeterminate", length=200)
        self.progress.pack(fill=tk.X, pady=(0, 2))
        self.clean_status_var = tk.StringVar()
        ttk.Label(main, textvariable=self.clean_status_var,
                  style="Sub.TLabel").pack(anchor=tk.W, pady=(0, 6))

        clean_frame = ttk.LabelFrame(main, text="文件夹占用明细（树形，点 + 展开；子目录按需加载；粗体=系统盘可安全清理项）", padding=6)
        clean_frame.pack(fill=tk.BOTH, expand=True)
        ccols = ("size", "count", "status", "path")
        self.clean_tree = ttk.Treeview(clean_frame, columns=ccols, show="tree headings", height=18)
        self.clean_tree.heading("#0", text="文件夹")
        self.clean_tree.column("#0", anchor=tk.W, width=380, stretch=True)
        cheads = {"size": "占用空间", "count": "文件数", "status": "状态", "path": "完整路径"}
        cwidth = {"size": 120, "count": 80, "status": 120, "path": 260}
        for c in ccols:
            self.clean_tree.heading(c, text=cheads[c])
            self.clean_tree.column(c, anchor=tk.CENTER if c != "path" else tk.W,
                                   width=cwidth[c], stretch=(c == "path"))
        # 懒加载核心：展开节点时才创建它的子节点。
        # 注意：<<TreeviewOpen>> 触发时 focus() 未必是被展开的节点（点箭头不改 focus），
        # 故在 <Button-1> 先记录鼠标下的行，展开事件优先用它。
        self._open_candidate: str | None = None
        self.clean_tree.bind("<Button-1>", self._on_tree_click, add="+")
        self.clean_tree.bind("<<TreeviewOpen>>", self._on_tree_open)
        self.clean_tree.tag_configure("safe_bold", font=("Microsoft YaHei", 9, "bold"),
                                      foreground="#b91c1c")
        self.clean_tree.tag_configure("safe_plain", foreground="#b91c1c")
        self.clean_tree.tag_configure("virtual", font=("Microsoft YaHei", 9, "italic"),
                                      foreground="#9ca3af")
        scroll = ttk.Scrollbar(clean_frame, orient=tk.VERTICAL, command=self.clean_tree.yview)
        self.clean_tree.configure(yscroll=scroll.set)
        self.clean_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.clean_tree.bind("<Double-1>", self.show_detail)
        # 右键菜单：懒加载节点需显式触发加载，故提供展开/递归展开/折叠
        self._context_iid = None
        self.ctx_menu = tk.Menu(self.root, tearoff=0)
        self.ctx_menu.add_command(label="展开此目录", command=self._expand_context)
        self.ctx_menu.add_command(label="展开全部子目录", command=self._expand_all_context)
        self.ctx_menu.add_separator()
        self.ctx_menu.add_command(label="折叠此目录", command=self._collapse_context)
        self.clean_tree.bind("<Button-3>", self._on_tree_right_click)

        log_frame = ttk.LabelFrame(main, text="日志", padding=4)
        log_frame.pack(fill=tk.X, pady=(10, 0))
        self.log = scrolledtext.ScrolledText(log_frame, height=6, font=("Consolas", 9))
        self.log.pack(fill=tk.X)
        self.log.configure(state=tk.DISABLED)

    def _bind_checkbox(self, tree, var_dict):
        def on_click(event):
            if tree.identify_region(event.x, event.y) != "cell":
                return
            if tree.identify_column(event.x) != "#1":
                return
            row = tree.identify_row(event.y)
            if not row or row not in var_dict:
                return
            var = var_dict[row]
            var.set(not var.get())
            vals = list(tree.item(row, "values"))
            vals[0] = "☑" if var.get() else "☐"
            tree.item(row, values=vals)
        tree.bind("<Button-1>", on_click)

    def _append_log(self, msg: str):
        self.log.configure(state=tk.NORMAL)
        self.log.insert(tk.END, msg + "\n")
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    # ---------------- 主循环（UI 线程）----------------
    def _poll_queue(self):
        # 1) 批量取走扫描更新
        with self.pending_lock:
            batch = self.pending
            self.pending = {}
        if batch:
            for data in batch.values():
                self._apply_folder_update(data)
            self.sort_dirty = True

        # 2) 控制类消息每轮限量；任何异常都不得终止轮询，否则 UI 会永久停在「准备清理」
        handled = 0
        try:
            while handled < 200:
                kind, payload = UI_QUEUE.get_nowait()
                handled += 1
                if kind in ("log", "scan_progress"):
                    self._append_log(payload)
                elif kind == "clean_progress":
                    try:
                        text, pct = payload.rsplit("|", 1)
                    except (ValueError, AttributeError):
                        text, pct = str(payload), "0"
                    self.clean_status_var.set(text)
                    try:
                        self.progress.configure(value=max(0.0, min(100.0, float(pct))))
                    except (ValueError, tk.TclError):
                        pass
                elif kind == "scan_reset":
                    self._append_log(f"--- {payload} ---")
                elif kind == "scan_done":
                    self._on_scan_done(payload)
                elif kind == "scan_stopped":
                    self._reset_buttons()
                    self._append_log("扫描已停止。")
                elif kind == "clean_done":
                    self._on_clean_done(payload)
        except queue.Empty:
            pass
        except Exception as exc:
            self._append_log(f"界面消息处理异常: {exc}")
        finally:
            self.root.after(120, self._poll_queue)

    # ---------------- 定时排序 ----------------
    def _get_sort_interval(self) -> int:
        try:
            secs = int(float(self.sort_interval_var.get()))
            return secs if secs >= 0 else 20
        except (ValueError, tk.TclError):
            return 20

    def _schedule_sort(self):
        secs = self._get_sort_interval()
        if secs > 0:
            self._sort_timer = self.root.after(secs * 1000, self._sort_tick)

    def _restart_sort(self):
        if self._sort_timer is not None:
            try:
                self.root.after_cancel(self._sort_timer)
            except tk.TclError:
                pass
            self._sort_timer = None
        self._schedule_sort()

    def _sort_tick(self):
        self._sort_timer = None
        if self.sort_dirty:
            self._sort_loaded_nodes()
            self.sort_dirty = False
        self._schedule_sort()

    def _sort_loaded_nodes(self):
        """只对已加载（可见）节点排序，节点数量级为几十~几百，成本可忽略。"""
        parents = {""} | {self.clean_tree.parent(i) for i in self.row_rules}
        for parent in parents:
            kids = list(self.clean_tree.get_children(parent))
            if len(kids) < 2:
                continue
            ordered = sorted(kids, key=lambda iid: (
                1 if self.row_rules.get(iid, {}).get("virtual") else 0,
                -self.row_rules.get(iid, {}).get("size", 0),
            ))
            for pos, iid in enumerate(ordered):
                if kids[pos] != iid:
                    self.clean_tree.move(iid, parent, pos)
                    kids = list(self.clean_tree.get_children(parent))

    # ---------------- 磁盘 ----------------
    def load_drives(self):
        for item in self.disk_tree.get_children():
            self.disk_tree.delete(item)
        self.drive_vars.clear()
        for d in scanner.list_drives():
            iid = d["device"]
            var = tk.BooleanVar(value=False)
            self.drive_vars[iid] = var
            self.disk_tree.insert("", tk.END, iid=iid, values=(
                "☐", d["device"], d["type"], scanner.format_bytes(d["total"]),
                scanner.format_bytes(d["used"]), scanner.format_bytes(d["free"]),
                f"{d['percent']}%",
            ))
        self._append_log("磁盘列表已加载。勾选磁盘后点击「扫描选中磁盘」。")

    def get_selected_drives(self) -> set:
        return set(self.drive_vars.keys()) - {d for d, v in self.drive_vars.items() if not v.get()}

    # ---------------- 扫描 ----------------
    def start_scan(self):
        if self.busy:
            return
        drives = self.get_selected_drives()
        if not drives:
            messagebox.showwarning("提示", "请先勾选至少一个磁盘。", parent=self.root)
            return
        self.busy = True
        self.scan_stop.clear()
        self.scan_btn.configure(state=tk.DISABLED)
        self.stop_btn.configure(state=tk.NORMAL)
        self.clean_btn.configure(state=tk.DISABLED)
        self.progress.start(12)
        self.log.configure(state=tk.NORMAL)
        self.log.delete("1.0", tk.END)
        self.log.configure(state=tk.DISABLED)

        # 清空上一轮：数据字典 + 界面节点
        for item in self.clean_tree.get_children():
            self.clean_tree.delete(item)
        self.usage_map.clear()
        self.children_map.clear()
        self.live_children.clear()
        self.loaded.clear()
        self.row_rules.clear()
        self.row_index.clear()
        self.node_seq = 0
        with self.pending_lock:
            self.pending.clear()
        self.sort_dirty = False
        self._append_log(f"开始扫描文件夹占用: {', '.join(sorted(drives))}")
        threading.Thread(target=self._scan_worker, args=(drives,), daemon=True).start()

    def stop_scan(self):
        if self.busy:
            self.scan_stop.set()
            self.clean_stop.set()
            self._append_log("已请求停止当前操作，正在中止 ...")
            self.stop_btn.configure(state=tk.DISABLED)

    def _scan_worker(self, drives: set):
        import time
        try:
            safe_map = rules.get_safe_dir_map()
            self.safe_map = safe_map
            sys_drive = system_drive()
            all_rows = []
            last_push: dict[str, tuple[float, int]] = {}
            MIN_SHOW = 1024 * 1024

            def make_update(is_sys):
                def on_update(path, size, count, done):
                    if self.scan_stop.is_set():
                        return
                    rule = rules.match_safe_dir(path, safe_map)
                    safe = bool(rule)
                    if not done and size < MIN_SHOW and not safe:
                        return
                    now = time.monotonic()
                    prev = last_push.get(path)
                    if prev and not done:
                        pt, ps = prev
                        if now - pt < 0.10 or (size - ps) < EMIT_STEP:
                            return
                    last_push[path] = (now, size)
                    # 覆盖式写入：同路径只保留最新值，队列不堆积
                    with self.pending_lock:
                        self.pending[_norm(path)] = {
                            "path": path, "size": size, "count": count,
                            "safe": safe, "bold": safe and is_sys, "done": done,
                        }
                return on_update

            for drive in sorted(drives):
                if self.scan_stop.is_set():
                    UI_QUEUE.put(("scan_stopped", None))
                    return
                is_sys = os.path.splitdrive(drive)[0].upper() == sys_drive
                UI_QUEUE.put(("scan_progress", f"正在统计 {drive} 的文件夹占用（实时更新）..."))
                usage = scanner.scan_folder_usage(
                    drive, min_size=0, stop_event=self.scan_stop,
                    on_update=make_update(is_sys),
                )
                if self.scan_stop.is_set():
                    UI_QUEUE.put(("scan_stopped", None))
                    return
                for path, size, count in usage:
                    rule = rules.match_safe_dir(path, safe_map)
                    all_rows.append({
                        "path": path, "size": size, "count": count,
                        "safe": bool(rule), "bold": bool(rule) and is_sys,
                        "rule": rule,
                    })
            all_rows.sort(key=lambda r: -r["size"])
            # 在 worker 线程构建内存索引（8 万目录约 1 秒），避免阻塞 UI 线程
            final_usage = {}
            for data in all_rows:
                final_usage[_norm(data["path"])] = data
            final_children = self._build_children_index(final_usage)
            UI_QUEUE.put(("scan_done", (final_usage, final_children, len(drives))))
        except Exception as exc:
            UI_QUEUE.put(("log", f"扫描异常: {exc}"))
            UI_QUEUE.put(("scan_stopped", None))

    def _reset_buttons(self):
        self.progress.stop()
        self.progress.configure(mode="indeterminate")
        self.busy = False
        self.scan_btn.configure(state=tk.NORMAL)
        self.stop_btn.configure(text="停止扫描", state=tk.DISABLED)
        self.clean_btn.configure(state=tk.NORMAL)
        self.clean_status_var.set("")

    # ------------ 数据 → 行 ------------
    @staticmethod
    def _values(data: dict) -> tuple:
        status = "可安全清理" if data.get("safe") else ""
        return (scanner.format_bytes(data.get("size", 0)), data.get("count", 0),
                status, data.get("path", ""))

    @staticmethod
    def _tags(data: dict) -> tuple:
        if data.get("bold"):
            return ("safe_bold",)
        if data.get("safe"):
            return ("safe_plain",)
        return ()

    def _insert_node(self, parent_iid: str, norm: str, data: dict) -> str:
        """在指定父节点下创建一个树节点（调用方保证 parent_iid 已存在）。"""
        if norm in self.row_index:
            return self.row_index[norm]
        iid = f"n{self.node_seq}"
        self.node_seq += 1
        self.row_index[norm] = iid
        self.row_rules[iid] = dict(data)
        self.clean_tree.insert(parent_iid, tk.END, iid=iid,
                               text=_display_name(data["path"]),
                               tags=self._tags(data), values=self._values(data))
        return iid

    def _ensure_visible_path(self, data: dict) -> str | None:
        """
        流式阶段只为"盘符根 + 其第一层子目录"创建节点（可见层），
        更深层只写入 usage_map，等用户展开时再建。返回 iid 或 None。
        """
        path = data["path"]
        norm = _norm(path)
        parent_path = os.path.dirname(path.rstrip("\\/"))
        if not (_is_drive_root(path) or (parent_path and _is_drive_root(parent_path))):
            return None
        if norm in self.row_index:
            return self.row_index[norm]
        if _is_drive_root(path):
            parent_iid = ""
        else:
            pnorm = _norm(parent_path)
            parent_iid = self.row_index.get(pnorm)
            if parent_iid is None:
                # 父尚未出现：用占位数据补建盘符根
                parent_iid = self._insert_node("", pnorm, {
                    "path": parent_path, "size": 0, "count": 0,
                    "safe": False, "bold": False, "rule": None,
                })
        return self._insert_node(parent_iid, norm, data)

    def _apply_folder_update(self, data):
        """写入完整数据集；只刷新可见层节点，避免边扫边建几万个节点。"""
        norm = _norm(data["path"])
        rule = self.safe_map.get(norm)
        enriched = {
            "path": data["path"], "size": data["size"], "count": data["count"],
            "safe": bool(data["safe"]), "bold": bool(data["bold"]),
            "rule": rule,
        }
        self.usage_map[norm] = enriched
        # 扫描中增量维护"父 -> 直接子目录"索引，让展开不必等索引定稿
        p = enriched["path"]
        if not _is_drive_root(p):
            parent = os.path.dirname(p.rstrip("\\/"))
            if parent:
                self.live_children.setdefault(_norm(parent), set()).add(norm)
        iid = self._ensure_visible_path(enriched)
        if iid is None:
            return None
        self.row_rules[iid] = dict(enriched)
        self.clean_tree.item(iid, tags=self._tags(enriched), values=self._values(enriched))
        return iid

    # ------------ 定稿：构建索引 + 顶层 ------------
    def _on_scan_done(self, payload):
        final_usage, final_children, drive_count = payload
        # 1) 接收 worker 线程构建好的完整数据索引（纯引用赋值，UI 线程零计算）
        self.usage_map = final_usage
        self.children_map = final_children
        # 2) 把流式阶段已建的可见节点刷新为最终值（流式中间态可能是累计过程中的快照）
        for norm, iid in list(self.row_index.items()):
            data = self.usage_map.get(norm)
            if data:
                self.row_rules[iid] = dict(data)
                self.clean_tree.item(iid, tags=self._tags(data), values=self._values(data))
        # 3) 只创建各盘符根及其第一层子节点（几十个 Tk 节点）
        for norm, data in self.usage_map.items():
            if _is_drive_root(data["path"]):
                iid = self.row_index.get(norm)
                if iid is None:
                    iid = self._insert_node("", norm, data)
                self._load_children(iid)
        # 4) 扫描中用户已展开的节点：用定稿索引重载，补齐后扫到的子目录。
        #    扫描中加载时可能已落定 loaded，这里强制清除再加载；
        #    _load_children 会跳过已建节点，不会重复创建。
        for iid in list(self.row_rules):
            if iid.startswith("v") and self.row_rules[iid].get("virtual"):
                continue
            try:
                if self.clean_tree.item(iid, "open"):
                    self.loaded.discard(iid)
                    self._load_children(iid)
            except tk.TclError:
                pass
        self._sort_loaded_nodes()
        self._reset_buttons()
        safe_count = sum(1 for d in self.usage_map.values() if d.get("safe"))
        interval = self._get_sort_interval()
        sort_note = f"每 {interval} 秒自动排序" if interval > 0 else "自动排序关闭（仅完成时排序）"
        self._append_log(
            f"扫描完成：{drive_count} 个磁盘，{len(self.usage_map)} 个目录，"
            f"当前界面 {len(self.row_rules)} 个节点（展开时按需加载），"
            f"其中 {safe_count} 个可安全清理。[{sort_note}]"
        )

    @staticmethod
    def _build_children_index(usage_map: dict) -> dict:
        """构建"父 -> 直接子"索引；在 worker 线程调用，不阻塞 UI。"""
        children: dict[str, list[str]] = {}
        for norm, data in usage_map.items():
            path = data["path"]
            if _is_drive_root(path):
                continue
            parent_path = os.path.dirname(path.rstrip("\\/"))
            if not parent_path:
                continue
            children.setdefault(_norm(parent_path), []).append(norm)
        for lst in children.values():
            lst.sort(key=lambda n: -usage_map.get(n, {}).get("size", 0))
        return children

    # ------------ 懒加载展开 ------------
    def _on_tree_click(self, event):
        """记录鼠标点击的行，供 <<TreeviewOpen>> 精确定位被展开的节点。"""
        row = self.clean_tree.identify_row(event.y)
        self._open_candidate = row or None

    def _on_tree_open(self, event):
        # 优先用点击时记录的行；回退到 focus；两者都取不到时用选中项
        iid = self._open_candidate or self.clean_tree.focus()
        if not iid:
            sel = self.clean_tree.selection()
            iid = sel[0] if sel else ""
        self._open_candidate = None
        if iid:
            self._load_children(iid)

    def _on_tree_right_click(self, event):
        iid = self.clean_tree.identify_row(event.y)
        if not iid:
            return
        self._context_iid = iid
        self.clean_tree.selection_set(iid)
        try:
            self.ctx_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.ctx_menu.grab_release()

    def _expand_context(self):
        iid = self._context_iid
        if not iid:
            return
        self._load_children(iid)
        self.clean_tree.item(iid, open=True)

    def _collapse_context(self):
        iid = self._context_iid
        if iid:
            self.clean_tree.item(iid, open=False)

    def _expand_all_context(self):
        """递归展开当前分支；限制节点上限，避免超大目录一次建树卡死。"""
        iid = self._context_iid
        if not iid:
            return
        limit = 1000
        count = [0]

        def rec(node):
            if count[0] >= limit:
                return
            self._load_children(node)
            self.clean_tree.item(node, open=True)
            count[0] += 1
            for child in self.clean_tree.get_children(node):
                cd = self.row_rules.get(child)
                if cd and not cd.get("virtual"):
                    rec(child)

        rec(iid)
        if count[0] >= limit:
            self._append_log("展开已达 1000 个节点上限，可继续手动展开剩余目录。")

    def _load_children(self, iid: str):
        """展开节点时才创建它的直接子节点 + 补虚拟守恒节点（扫描中也可展开）。"""
        if iid in self.loaded:
            return
        data = self.row_rules.get(iid)
        if not data or data.get("virtual"):
            return
        norm = _norm(data["path"])
        # 扫描中 children_map 尚未定稿：用增量索引即时取子节点，实现边扫边展开。
        # 定稿后会切换到完整索引，并对已展开节点重载补齐后扫到的子目录。
        if self.children_map:
            child_norms = self.children_map.get(norm, [])
        else:
            child_norms = list(self.live_children.get(norm, ()))
        if not child_norms:
            return  # 暂无子目录：不落定 loaded，定稿后仍会补建
        # 批量建节点（数量为该目录的直接子目录数，通常几十个）
        for cn in child_norms:
            if cn in self.row_index:
                continue
            cdata = self.usage_map.get(cn)
            if not cdata:
                continue
            self._insert_node(iid, cn, cdata)
        self._balance_node(iid)
        self.loaded.add(iid)

    def _balance_node(self, iid: str):
        """
        父子守恒：本节点占用 − Σ(已加载子目录占用) 的差额，
        用〈本目录文件〉虚拟节点承载（直属文件 + 极小目录等）。
        """
        parent_size = self.row_rules.get(iid, {}).get("size", 0)
        children_sum = 0
        virtual_iid = None
        for child_iid in self.clean_tree.get_children(iid):
            cd = self.row_rules.get(child_iid)
            if not cd:
                continue
            if cd.get("virtual"):
                virtual_iid = child_iid
            else:
                children_sum += cd.get("size", 0)
        diff = parent_size - children_sum
        if diff <= 0:
            if virtual_iid is not None:
                self.clean_tree.delete(virtual_iid)
                self.row_rules.pop(virtual_iid, None)
            return
        path = self.row_rules[iid].get("path", "")
        if virtual_iid is None:
            viid = f"v{self.node_seq}"
            self.node_seq += 1
            self.row_rules[viid] = {
                "path": path, "size": diff, "count": 0,
                "safe": False, "bold": False, "rule": None, "virtual": True,
            }
            self.clean_tree.insert(iid, tk.END, iid=viid, text="〈本目录文件〉",
                                   tags=("virtual",), values=(scanner.format_bytes(diff), 0, "", path))
        else:
            self.row_rules[virtual_iid]["size"] = diff
            self.clean_tree.item(virtual_iid, values=(scanner.format_bytes(diff), 0, "", path))

    def show_detail(self, event):
        sel = self.clean_tree.selection()
        if not sel:
            return
        data = self.row_rules.get(sel[0])
        if not data:
            return
        msg = f"文件夹：{data['path']}\n占用：{scanner.format_bytes(data['size'])}\n文件数：{data['count']}"
        if data.get("virtual"):
            msg += ("\n\n这是汇总项：该文件夹直属文件及未单独列出的极小目录所占空间。"
                    "展开该文件夹的全部子目录后，『子项之和 = 本级占用』严格成立。")
            if data.get("size", 0) > 1024 * 1024 * 1024:
                msg += "\n提示：若此值很大，说明该目录下仍有大量子目录尚未加载，请继续展开。"
        if data.get("rule"):
            msg += f"\n\n可安全清理\n来源规则：{data['rule']['name']}\n说明：{data['rule']['description']}"
        messagebox.showinfo("文件夹详情", msg, parent=self.root)

    # ---------------- 清理 ----------------
    def _ask_clean_targets(self, targets):
        """
        弹出目录选择对话框：列出全部可安全清理目录及大小，默认全选。
        用户可逐项勾选、全选/取消全选，并选择是否走回收站（默认走）。
        返回 (选中的 norm 集合, 是否走回收站)；取消返回 None。
        """
        dialog = tk.Toplevel(self.root)
        dialog.title("选择要清理的安全目录")
        dialog.geometry("900x580")
        dialog.minsize(720, 460)
        dialog.transient(self.root)
        dialog.resizable(True, True)

        ttk.Label(
            dialog,
            text="下列目录已通过安全校验，请勾选要清理的目录：",
            font=("Microsoft YaHei", 9),
        ).pack(anchor=tk.W, padx=12, pady=(12, 6))

        bar = ttk.Frame(dialog)
        bar.pack(fill=tk.X, padx=12, pady=(0, 6))
        ttk.Button(bar, text="全选", command=lambda: set_all(True)).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(bar, text="取消全选", command=lambda: set_all(False)).pack(side=tk.LEFT, padx=(0, 6))
        summary_var = tk.StringVar()
        ttk.Label(bar, textvariable=summary_var, foreground="#6b7280").pack(side=tk.LEFT, padx=(12, 0))
        cancel_btn = ttk.Button(bar, text="取消")
        cancel_btn.pack(side=tk.RIGHT)
        ok_btn = ttk.Button(bar, text="确认清理", style="Danger.TButton")
        ok_btn.pack(side=tk.RIGHT, padx=(6, 0))

        # 回收站选项放在「全选」按钮下方，用 ☑/☐ 字符显示
        opt = ttk.Frame(dialog)
        opt.pack(fill=tk.X, padx=12, pady=(0, 6))
        recycle_var = tk.BooleanVar(value=True)
        recycle_label = ttk.Label(opt, cursor="hand2")

        def refresh_recycle():
            mark = "☑" if recycle_var.get() else "☐"
            recycle_label.configure(text=mark + " 清理时移入回收站（可恢复）")

        def toggle_recycle(_event=None):
            recycle_var.set(not recycle_var.get())
            refresh_recycle()

        recycle_label.bind("<Button-1>", toggle_recycle)
        recycle_label.pack(side=tk.LEFT)
        refresh_recycle()
        ttk.Label(opt, text="取消勾选将永久删除，不可恢复",
                  foreground="#dc2626").pack(side=tk.LEFT, padx=(8, 0))

        cols = ("sel", "path", "size", "rule")
        tree = ttk.Treeview(dialog, columns=cols, show="headings", height=20)
        tree.heading("sel", text="选择")
        tree.heading("path", text="文件夹路径")
        tree.heading("size", text="占用空间")
        tree.heading("rule", text="来源规则")
        tree.column("sel", width=64, anchor=tk.CENTER, stretch=False)
        tree.column("path", width=470, anchor=tk.W, stretch=True)
        tree.column("size", width=130, anchor=tk.CENTER, stretch=False)
        tree.column("rule", width=170, anchor=tk.W, stretch=False)
        vsb = ttk.Scrollbar(dialog, orient=tk.VERTICAL, command=tree.yview)
        tree.configure(yscroll=vsb.set)
        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(12, 0), pady=(0, 12))
        vsb.pack(side=tk.RIGHT, fill=tk.Y, pady=(0, 12))

        checked: set[str] = set()
        item_to_norm: dict[str, str] = {}
        for norm, data in targets:
            iid = tree.insert("", tk.END, values=(
                "☑", data["path"], scanner.format_bytes(data["size"]),
                data["rule"]["name"] if data.get("rule") else "",
            ))
            item_to_norm[iid] = norm
            checked.add(norm)

        def refresh_summary():
            total = sum(d.get("size", 0) for n, d in targets if n in checked)
            summary_var.set(f"已选 {len(checked)} / {len(targets)} 项，合计 {scanner.format_bytes(total)}")

        def toggle_item(event):
            if tree.identify_region(event.x, event.y) != "cell":
                return
            if tree.identify_column(event.x) != "#1":
                return
            iid = tree.identify_row(event.y)
            if not iid or iid not in item_to_norm:
                return
            norm = item_to_norm[iid]
            vals = list(tree.item(iid, "values"))
            if norm in checked:
                checked.discard(norm)
                vals[0] = "☐"
            else:
                checked.add(norm)
                vals[0] = "☑"
            tree.item(iid, values=vals)
            refresh_summary()

        def set_all(selected: bool):
            checked.clear()
            if selected:
                checked.update(n for n, _ in targets)
            for iid in tree.get_children():
                vals = list(tree.item(iid, "values"))
                vals[0] = "☑" if selected else "☐"
                tree.item(iid, values=vals)
            refresh_summary()

        tree.bind("<Button-1>", toggle_item)
        refresh_summary()

        result: dict = {"value": None}

        def on_ok():
            result["value"] = (set(checked), recycle_var.get())
            dialog.destroy()

        def on_cancel():
            result["value"] = None
            dialog.destroy()

        ok_btn.configure(command=on_ok)
        cancel_btn.configure(command=on_cancel)
        dialog.protocol("WM_DELETE_WINDOW", on_cancel)

        dialog.grab_set()
        dialog.lift()
        dialog.focus_force()
        self.root.wait_window(dialog)
        return result["value"]

    def start_clean(self):
        if self.busy:
            return
        # 基于完整数据集（含未展开目录），而非可见节点
        targets = [(norm, d) for norm, d in self.usage_map.items() if d.get("rule")]
        if not targets:
            messagebox.showwarning("提示", "当前结果中没有可安全清理的文件夹。", parent=self.root)
            return
        targets.sort(key=lambda item: -item[1].get("size", 0))

        choice = self._ask_clean_targets(targets)
        if choice is None:
            return
        chosen, use_recycle = choice
        if not chosen:
            return
        if not use_recycle:
            reply = messagebox.askyesno(
                "永久删除确认",
                "你取消了「移入回收站」，选中的目录将被永久删除，无法恢复。\n\n确定继续吗？",
                parent=self.root,
            )
            if not reply:
                return
        chosen_targets = [(norm, d) for norm, d in targets if norm in chosen]
        total_size = sum(d.get("size", 0) for _, d in chosen_targets)

        # 按规则分组后交给清理模块（clean_rule 依赖 rule.target 决定清理方式）
        grouped: dict[str, list[str]] = {}
        rule_by_id: dict[str, dict] = {}
        for _, d in chosen_targets:
            rule = d["rule"]
            rid = rule["id"]
            grouped.setdefault(rid, []).append(d["path"])
            rule_by_id[rid] = rule
        selections = [(rule_by_id[rid], paths) for rid, paths in grouped.items()]

        self.busy = True
        self.clean_stop.clear()
        self.scan_btn.configure(state=tk.DISABLED)
        self.clean_btn.configure(state=tk.DISABLED)
        self.stop_btn.configure(text="停止清理", state=tk.NORMAL)
        self.progress.configure(mode="determinate", maximum=100, value=0)
        self.clean_status_var.set("准备清理 ...")
        mode = "移入回收站（可恢复）" if use_recycle else "永久删除（不可恢复）"
        self._append_log(
            f"开始清理 {len(chosen_targets)} 个可安全清理文件夹，"
            f"合计 {scanner.format_bytes(total_size)}，方式：{mode} ..."
        )
        threading.Thread(target=self._clean_worker,
                         args=(selections, use_recycle), daemon=True).start()

    def _clean_worker(self, selections, use_recycle):
        def progress(msg):
            UI_QUEUE.put(("clean_progress", msg))
        UI_QUEUE.put(("clean_progress", "正在准备清理 ...|0"))
        try:
            results = cleaner.clean_selected(selections, dry_run=False,
                                             progress=progress, recycle_bin=use_recycle,
                                             stop_event=self.clean_stop)
            UI_QUEUE.put(("clean_done", results))
        except Exception as exc:
            UI_QUEUE.put(("log", f"清理异常: {exc}"))
            UI_QUEUE.put(("clean_done", []))

    def _on_clean_done(self, results):
        self._reset_buttons()
        ok = sum(1 for r in results if r.ok)
        items = sum(r.item_count for r in results)
        freed = sum(r.freed_bytes for r in results)
        failed = sum(r.failed_count for r in results)
        freed_text = scanner.format_bytes(freed)
        self._append_log(
            f"清理完成：{ok}/{len(results)} 项成功，共 {items} 个条目，"
            f"释放空间 {freed_text}。"
        )
        for r in results:
            self._append_log(f"  {'OK ' if r.ok else 'FAIL'} {r.rule_name}: {r.message}")
            if r.skipped:
                self._append_log(f"      跳过 {len(r.skipped)} 项（安全拦截或占用）")
        note = f"另有 {failed} 个条目被占用或权限不足，未能删除。\n" if failed else ""
        messagebox.showinfo("清理完成",
                            f"清理完成：{ok}/{len(results)} 项成功，共处理 {items} 个条目。\n"
                            f"释放空间总量：{freed_text}\n"
                            f"{note}\n"
                            "如需查看最新占用，请点击「扫描选中磁盘」。详情见日志。",
                            parent=self.root)


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
