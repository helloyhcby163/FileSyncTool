# -*- coding: utf-8 -*-
"""脏文件清单对话框。

- 决策模式：应用级模态（transient → wait_visibility → grab_set → wait_window），
  返回 {"action": ..., "selection": {abs_path: "force_rollback"|"skip"}}。
- 只读模式：全局单例、非模态，仅展示冲突详情，不创建任何可修改策略的控件。
"""
import os
import subprocess
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional

import customtkinter as ctk

from backend.language_manager import get_font

_ORANGE = "#E6A23C"
_MAX_COLLAPSED_ROWS = 6

_readonly_instance: Optional["DirtyFilesDialog"] = None


def _format_ts(value) -> str:
    try:
        return datetime.fromtimestamp(float(value)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return "—"


def _format_size(value) -> str:
    try:
        size = int(value)
    except (TypeError, ValueError):
        return "—"
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


class DirtyFilesDialog(ctk.CTkToplevel):
    """脏文件清单；read_only=True 时复用全局单例、非模态展示。"""

    def __init__(self, app, dirty_files: Optional[List[Dict[str, Any]]] = None,
                 read_only: bool = False):
        super().__init__(app)
        self.app = app
        self.read_only = bool(read_only)
        self.files: List[Dict[str, Any]] = [
            dict(item) for item in (dirty_files or []) if isinstance(item, dict)
        ]
        self.result: Dict[str, Any] = {"action": "cancel", "selection": {}}
        self._checked: Dict[str, bool] = {
            self._path_of(item): True for item in self.files
        }
        self._filtered_paths: List[str] = [self._path_of(item) for item in self.files]
        self._rows: List[Dict[str, Any]] = []
        self._expanded = False
        self._closed = False
        self._relayout_job = None

        if self.read_only:
            global _readonly_instance
            try:
                if _readonly_instance is not None and _readonly_instance.winfo_exists():
                    self.withdraw()
                    _readonly_instance.refresh(self.files)
                    _readonly_instance.deiconify()
                    _readonly_instance.lift()
                    _readonly_instance.focus_force()
                    self.after(0, self.destroy)
                    return
            except Exception:  # noqa: BLE001
                _readonly_instance = None
            _readonly_instance = self
            self.title("冲突文件")
            self.geometry("760x520")
            self._build()
            self.protocol("WM_DELETE_WINDOW", self._on_readonly_close)
            return

        self.title("文件已被修改")
        self.geometry("780x560")
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._on_cancel)
        # 严格顺序：transient → wait_visibility → grab_set → wait_window
        try:
            self.transient(app)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.wait_visibility()
        except Exception:  # noqa: BLE001
            pass
        self._grab_attempts = 0
        self._ensure_grab()
        try:
            self.wait_window()
        except Exception:  # noqa: BLE001
            pass

    def _ensure_grab(self) -> None:
        """确保模态抓取；窗口尚未 viewable 时短暂重试，避免 grab 泄漏或模态失效。"""
        if self._closed:
            return
        try:
            self.grab_set()
            return
        except Exception:  # noqa: BLE001
            pass
        self._grab_attempts += 1
        if self._grab_attempts < 20:
            try:
                self.after(50, self._ensure_grab)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------
    # 构建
    # ------------------------------------------------------------------
    def _build(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        self.summary_label = ctk.CTkLabel(
            self,
            text=self._summary_text(),
            font=get_font(size=13, weight="bold"),
            text_color=("black", "white"),
            anchor="w",
            justify="left",
            wraplength=720,
        )
        self.summary_label.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 8))

        controls = ctk.CTkFrame(self, fg_color="transparent")
        controls.grid(row=1, column=0, sticky="ew", padx=20, pady=(0, 8))

        if not self.read_only:
            self.select_all_var = ctk.BooleanVar(value=True)
            self.select_all_box = ctk.CTkCheckBox(
                controls, text="全选", variable=self.select_all_var,
                command=self._on_select_all, font=get_font(size=12),
            )
            self.select_all_box.pack(side="left", padx=(0, 12))

        self.search_var = ctk.StringVar(value="")
        self.search_entry = ctk.CTkEntry(
            controls, textvariable=self.search_var, width=260,
            placeholder_text="搜索文件…", font=get_font(size=12),
        )
        self.search_entry.pack(side="left", fill="x", expand=True)
        self.search_var.trace_add("write", lambda *_: self._schedule_relayout())

        self.expand_btn = ctk.CTkButton(
            controls, text=self._expand_text(), width=110,
            fg_color="transparent", border_width=1,
            border_color=("gray60", "gray40"),
            text_color=("black", "white"), hover_color=("gray85", "gray25"),
            command=self._toggle_expand, font=get_font(size=12),
        )
        self.expand_btn.pack(side="left", padx=(10, 0))

        self.list_frame = ctk.CTkScrollableFrame(self)
        self.list_frame.grid(row=2, column=0, sticky="nsew", padx=16, pady=(0, 8))

        if not self.read_only:
            self.stats_label = ctk.CTkLabel(
                self, text=self._stats_text(), font=get_font(size=12),
                text_color=_ORANGE, anchor="w",
            )
            self.stats_label.grid(row=3, column=0, sticky="ew", padx=20, pady=(0, 6))

            buttons = ctk.CTkFrame(self, fg_color="transparent")
            buttons.grid(row=4, column=0, sticky="ew", padx=20, pady=(0, 16))
            ctk.CTkButton(
                buttons, text="全部强制回滚（丢失本地修改）", width=210,
                command=self._all_force, font=get_font(size=12),
            ).pack(side="left", padx=(0, 8))
            ctk.CTkButton(
                buttons, text="全部跳过（保留本地修改）", width=190,
                command=self._all_skip, font=get_font(size=12),
            ).pack(side="left", padx=(0, 8))
            ctk.CTkButton(
                buttons, text="按勾选提交", width=130,
                command=self._submit_selected, font=get_font(size=12),
            ).pack(side="left", padx=(0, 8))
            ctk.CTkButton(
                buttons, text="取消", width=90,
                fg_color="transparent", border_width=1,
                border_color=("gray60", "gray40"),
                text_color=("black", "white"), hover_color=("gray85", "gray25"),
                command=self._on_cancel, font=get_font(size=12),
            ).pack(side="right")

        self._rebuild_rows()

    # ------------------------------------------------------------------
    # 行渲染
    # ------------------------------------------------------------------
    def _path_of(self, item: Dict[str, Any]) -> str:
        # 原样透传预扫描给出的绝对路径，不做规范化
        return str(item.get("absolute_path", "") or "")

    def _summary_text(self) -> str:
        total = len(self.files)
        if self.read_only:
            return f"有 {total} 个文件在你确认期间被其他程序修改，已保留你的最新版本："
        return (
            f"有 {total} 个文件在安全快照之后被修改过，"
            "直接撤销会丢失这些修改，请选择处理方式："
        )

    def _expand_text(self) -> str:
        if self._expanded:
            return "收起列表"
        return f"展开全部（{len(self.files)}）"

    def _stats_text(self) -> str:
        selected = sum(1 for value in self._checked.values() if value)
        return f"已选 {selected} 项：将用备份覆盖（丢失本地修改）"

    def _rebuild_rows(self) -> None:
        for row in self._rows:
            try:
                row["frame"].destroy()
            except Exception:  # noqa: BLE001
                pass
        self._rows = []

        for item in self.files:
            path = self._path_of(item)
            if not path:
                continue
            frame = ctk.CTkFrame(self.list_frame, fg_color=("gray92", "gray17"))
            checkbox = None
            if not self.read_only:
                checkbox = ctk.CTkCheckBox(
                    frame, text="", width=24,
                    command=lambda p=path: self._on_row_toggle(p),
                    font=get_font(size=12),
                )
                checkbox.pack(side="left", padx=(10, 6), pady=8)
                if self._checked.get(path, True):
                    checkbox.select()

            info = ctk.CTkFrame(frame, fg_color="transparent")
            info.pack(side="left", fill="x", expand=True, padx=(0, 10), pady=6)

            relative = str(item.get("relative_path") or path)
            path_label = ctk.CTkLabel(
                info, text=relative, font=get_font(size=12, weight="bold"),
                anchor="w", justify="left",
            )
            path_label.pack(fill="x")

            detail = (
                f"修改时间 {_format_ts(item.get('baseline_mtime'))} → "
                f"{_format_ts(item.get('current_mtime'))}    "
                f"大小 {_format_size(item.get('baseline_size'))} → "
                f"{_format_size(item.get('current_size'))}"
            )
            detail_label = ctk.CTkLabel(
                info, text=detail, font=get_font(size=11),
                text_color=("gray35", "gray65"), anchor="w", justify="left",
            )
            detail_label.pack(fill="x")

            for widget in (frame, info, path_label, detail_label):
                widget.bind("<Double-Button-1>", lambda _e, p=path: self._open_path(p))
                widget.bind("<Button-3>", lambda e, p=path: self._show_context_menu(e, p))

            self._rows.append({
                "path": path,
                "frame": frame,
                "checkbox": checkbox,
                "search_text": f"{relative} {path}".lower(),
            })

        self._relayout()
        if not self.read_only:
            self.stats_label.configure(text=self._stats_text())

    def _schedule_relayout(self) -> None:
        """搜索防抖：停止输入 180ms 后才真正重排一次。"""
        if self._closed:
            return
        if self._relayout_job is not None:
            try:
                self.after_cancel(self._relayout_job)
            except Exception:  # noqa: BLE001
                pass
        self._relayout_job = self.after(180, self._run_scheduled_relayout)

    def _run_scheduled_relayout(self) -> None:
        self._relayout_job = None
        self._relayout()

    def _cancel_relayout(self) -> None:
        if self._relayout_job is None:
            return
        try:
            self.after_cancel(self._relayout_job)
        except Exception:  # noqa: BLE001
            pass
        self._relayout_job = None

    def _relayout(self) -> None:
        query = ""
        try:
            query = self.search_var.get().strip().lower()
        except Exception:  # noqa: BLE001
            query = ""
        visible = [
            row for row in self._rows
            if not query or query in row["search_text"]
        ]
        if not self._expanded:
            visible = visible[:_MAX_COLLAPSED_ROWS]
        for row in self._rows:
            try:
                row["frame"].pack_forget()
            except Exception:  # noqa: BLE001
                pass
        for row in visible:
            row["frame"].pack(fill="x", padx=6, pady=3)
        try:
            self.expand_btn.configure(text=self._expand_text())
        except Exception:  # noqa: BLE001
            pass

    def _toggle_expand(self) -> None:
        self._expanded = not self._expanded
        self._relayout()

    # ------------------------------------------------------------------
    # 勾选（Python 侧状态，与控件解耦）
    # ------------------------------------------------------------------
    def _visible_rows(self) -> List[Dict[str, Any]]:
        try:
            query = self.search_var.get().strip().lower()
        except Exception:  # noqa: BLE001
            query = ""
        return [row for row in self._rows if not query or query in row["search_text"]]

    def _on_row_toggle(self, path: str) -> None:
        row = next((r for r in self._rows if r["path"] == path), None)
        if row is None or row["checkbox"] is None:
            return
        self._checked[path] = bool(row["checkbox"].get())
        self.stats_label.configure(text=self._stats_text())

    def _on_select_all(self) -> None:
        checked = bool(self.select_all_var.get())
        for row in self._visible_rows():
            path = row["path"]
            self._checked[path] = checked
            if row["checkbox"] is not None:
                if checked:
                    row["checkbox"].select()
                else:
                    row["checkbox"].deselect()
        self.stats_label.configure(text=self._stats_text())

    # ------------------------------------------------------------------
    # 结果
    # ------------------------------------------------------------------
    def _selection_for(self, mode: str) -> Dict[str, str]:
        selection: Dict[str, str] = {}
        for item in self.files:
            path = self._path_of(item)
            if not path:
                continue
            if mode == "force":
                selection[path] = "force_rollback"
            elif mode == "skip":
                selection[path] = "skip"
            else:  # selected
                selection[path] = (
                    "force_rollback" if self._checked.get(path, True) else "skip"
                )
        return selection

    def _all_force(self) -> None:
        self._finish({"action": "all_force", "selection": self._selection_for("force")})

    def _all_skip(self) -> None:
        self._finish({"action": "all_skip", "selection": self._selection_for("skip")})

    def _submit_selected(self) -> None:
        self._finish({"action": "selected", "selection": self._selection_for("selected")})

    def _on_cancel(self) -> None:
        self._finish({"action": "cancel", "selection": {}})

    def _finish(self, result: Dict[str, Any]) -> None:
        if self._closed:
            return
        self._closed = True
        self._cancel_relayout()
        self.result = result
        try:
            self.grab_release()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.destroy()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------
    # 只读模式
    # ------------------------------------------------------------------
    def refresh(self, dirty_files: Optional[List[Dict[str, Any]]]) -> None:
        """只读模式下刷新为最新冲突列表。"""
        self.files = [
            dict(item) for item in (dirty_files or []) if isinstance(item, dict)
        ]
        self._checked = {self._path_of(item): True for item in self.files}
        self.summary_label.configure(text=self._summary_text())
        self._rebuild_rows()

    def _on_readonly_close(self) -> None:
        global _readonly_instance
        if _readonly_instance is self:
            _readonly_instance = None
        self._closed = True
        self._cancel_relayout()
        try:
            self.destroy()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------
    # 双击打开 / 右键定位
    # ------------------------------------------------------------------
    def _open_path(self, path: str) -> None:
        try:
            if os.name == "nt":
                os.startfile(path)  # noqa: S606
            elif sys.platform == "darwin":
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception:  # noqa: BLE001
            pass

    def _show_context_menu(self, event, path: str) -> None:
        try:
            import tkinter as tk
            popup = tk.Menu(self, tearoff=0)
            popup.add_command(
                label="在文件管理器中定位",
                command=lambda: self._reveal_in_explorer(path),
            )
            popup.tk_popup(event.x_root, event.y_root)
        except Exception:  # noqa: BLE001
            pass

    def _reveal_in_explorer(self, path: str) -> None:
        try:
            if os.name == "nt":
                subprocess.Popen(["explorer", "/select,", path])
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-R", path])
            else:
                subprocess.Popen(["xdg-open", os.path.dirname(path) or "."])
        except Exception:  # noqa: BLE001
            pass
