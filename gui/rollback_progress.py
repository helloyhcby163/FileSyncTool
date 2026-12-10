# -*- coding: utf-8 -*-
"""回滚进度窗口（非模态）。

职责边界：
- 只负责渲染进度与终态，不推断“成功”，终态一律由 Worker 经主线程回传后调用 finish()；
- 取消只置位 job.cancel_flag，不销毁窗口、不 join 线程；
- 所有跨线程更新都经内部队列 + after() 轮询，worker 绝不直接操作控件。
"""
import logging
import queue
from tkinter import TclError
from typing import Any, Callable, Dict, Optional

import customtkinter as ctk

from backend.language_manager import get_font

_LOGGER = logging.getLogger(__name__)

# 三阶段文案
STAGE_TEXTS = {
    "snapshot": "正在备份当前文件…（不可取消）",
    "prescan": "正在检测文件改动…（可取消）",
    "restore": "正在恢复文件…（可取消）",
    "finalize": "正在校验与清理…（不可取消）",
}

# 可取消的子阶段
_CANCELLABLE_STAGES = {"prescan", "restore"}

_ORANGE = "#E6A23C"
_RED = "#E74C3C"


class RollbackProgressWindow(ctk.CTkToplevel):
    """非模态进度窗口。on_result(kind, stats) 只会被调用一次。"""

    POLL_INTERVAL_MS = 80

    def __init__(self, app, task_name: str, job,
                 on_result: Optional[Callable[[str, Dict[str, Any]], None]] = None):
        super().__init__(app)
        self.app = app
        self.job = job
        self.on_result = on_result
        self._queue: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        self._terminal = False
        self._result_sent = False
        self._cancel_requested = False
        self._poll_after_id = None
        self._alive = True
        self._indeterminate = False

        self.title("撤销同步")
        self.geometry("520x230")
        self.resizable(False, False)
        try:
            self.transient(app)
        except Exception:
            pass
        # 非模态：不做模态抓取，允许用户切回主界面

        self.grid_columnconfigure(0, weight=1)

        self.task_label = ctk.CTkLabel(
            self,
            text=f"正在撤销任务：{task_name}",
            font=get_font(size=14, weight="bold"),
            anchor="w",
        )
        self.task_label.grid(row=0, column=0, sticky="ew", padx=20, pady=(18, 6))

        self.stage_label = ctk.CTkLabel(
            self,
            text="正在准备…",
            font=get_font(size=12),
            anchor="w",
        )
        self.stage_label.grid(row=1, column=0, sticky="ew", padx=20, pady=(0, 8))

        self.progress = ctk.CTkProgressBar(self, width=460)
        self.progress.grid(row=2, column=0, sticky="ew", padx=20, pady=(0, 12))
        self.progress.set(0)

        self.conflict_label = ctk.CTkLabel(
            self,
            text="",
            font=get_font(size=12),
            text_color=_ORANGE,
            anchor="w",
            justify="left",
            wraplength=460,
        )
        self.conflict_label.grid(row=3, column=0, sticky="ew", padx=20)
        self.conflict_label.grid_remove()

        self.buttons = ctk.CTkFrame(self, fg_color="transparent")
        self.buttons.grid(row=4, column=0, sticky="e", padx=20, pady=(8, 16))

        self.conflict_btn = ctk.CTkButton(
            self.buttons, text="查看冲突文件", width=120,
            fg_color="transparent", border_width=1, border_color=_ORANGE,
            text_color=_ORANGE, hover_color=("gray85", "gray25"),
            command=self._show_conflicts,
        )

        self.cancel_btn = ctk.CTkButton(
            self.buttons, text="取消", width=110, command=self._on_cancel_clicked,
        )
        self.cancel_btn.pack(side="right")

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_after_id = self.after(self.POLL_INTERVAL_MS, self._poll)

    # ------------------------------------------------------------------
    # 对外接口（主线程调用）
    # ------------------------------------------------------------------
    def offer_event(self, message: Dict[str, Any]) -> None:
        """任何线程都可调用：仅入队，由 after() 轮询渲染。"""
        try:
            self._queue.put_nowait(dict(message or {}))
        except Exception:  # noqa: BLE001
            pass

    def finish(self, kind: str, stats: Optional[Dict[str, Any]] = None) -> None:
        """上报终态（success / cancelled / conflict / error）。

        只允许唯一调用方（任务五接线层）调用；重复调用会被忽略，
        不会二次触发 on_result，避免 UI 状态被覆盖。
        """
        if self._terminal:
            _LOGGER.debug("重复的终态上报已忽略：kind=%s", kind)
            return
        self._terminal = True
        stats = stats or {}
        self._stop_indeterminate()

        if kind == "success":
            self.progress.set(1.0)
            self.stage_label.configure(text_color=("black", "white"))
            restored = int(stats.get("restored", 0) or 0)
            skipped = int(stats.get("skipped", 0) or 0)
            self.stage_label.configure(text=f"已完成：恢复 {restored} 个，跳过 {skipped} 个")
        elif kind == "conflict":
            self.progress.set(1.0)
            restored = int(stats.get("restored", 0) or 0)
            skipped = int(stats.get("skipped", 0) or 0)
            self.stage_label.configure(
                text=f"已完成：恢复 {restored} 个，跳过 {skipped} 个",
                text_color=("black", "white"),
            )
        elif kind == "cancelled":
            self.progress.set(1.0)
            restored = int(stats.get("restored", 0) or 0)
            self.stage_label.configure(
                text=f"已取消：恢复 {restored} 个后停止", text_color=("black", "white"),
            )
        else:  # error
            self._stop_indeterminate()
            self.stage_label.configure(
                text=f"回滚失败：{stats.get('message') or '未知错误'}",
                text_color=_RED,
            )

        conflicts = stats.get("conflicts") or []
        if conflicts:
            self.conflict_label.configure(
                text=(
                    f"另有 {len(conflicts)} 个文件在你确认期间被其他程序修改，"
                    "已保留你的最新版本未覆盖"
                )
            )
            self.conflict_label.grid()
            self.conflict_btn.pack(side="left", padx=(0, 8))
        self._conflicts_cache = list(conflicts)

        self._set_cancel_button(True, "关闭")
        self._send_result(kind, stats)

    def close(self) -> None:
        self._stop_polling()

    def _stop_polling(self) -> None:
        """幂等清理：先置存活标志，再取消轮询，最后销毁窗口。"""
        self._alive = False
        job_id = self._poll_after_id
        self._poll_after_id = None
        if job_id is not None:
            try:
                self.after_cancel(job_id)
            except TclError:
                pass
        try:
            self.destroy()
        except TclError:
            pass

    # ------------------------------------------------------------------
    # 队列轮询（主线程）
    # ------------------------------------------------------------------
    def _poll(self) -> None:
        self._poll_after_id = None
        # 纯 Python 布尔判断，零 Tcl 交互
        if not self._alive:
            return
        # 兜底：外部强制销毁（主窗口连带销毁）时关闭处理器未运行，靠这里收口
        try:
            if not self.winfo_exists():
                self._alive = False
                return
        except TclError:
            self._alive = False
            return
        messages = []
        while True:
            try:
                messages.append(self._queue.get_nowait())
            except queue.Empty:
                break
        # 取完队列、准备写控件前再确认一次存活
        if not self._alive:
            return
        for message in messages:
            if not self._alive:
                return
            self._apply_message(message)
        if not self._alive:
            return
        if not self._terminal:
            self._poll_after_id = self.after(self.POLL_INTERVAL_MS, self._poll)

    def _apply_message(self, message: Dict[str, Any]) -> None:
        if self._terminal:
            return
        msg_type = str(message.get("type", ""))
        if msg_type == "indeterminate":
            self._set_indeterminate(STAGE_TEXTS.get(
                str(message.get("stage", "")), "正在处理…"
            ))
            return
        if msg_type == "stage":
            stage = str(message.get("stage", ""))
            done = int(message.get("done", 0) or 0)
            total = int(message.get("total", 0) or 0)
            self._set_stage(stage, done, total)
            return
        if msg_type == "dirty_ready":
            self._set_indeterminate("正在等待你确认要处理的文件…")
            return

    def _set_indeterminate(self, text: str) -> None:
        self.stage_label.configure(text=text, text_color=("black", "white"))
        if not self._indeterminate:
            try:
                self.progress.configure(mode="indeterminate")
                self.progress.start()
            except Exception:
                pass
            self._indeterminate = True
        self._set_cancel_enabled_for_stage(None)

    def _stop_indeterminate(self) -> None:
        if self._indeterminate:
            try:
                self.progress.stop()
                self.progress.configure(mode="determinate")
            except Exception:
                pass
            self._indeterminate = False

    def _set_stage(self, stage: str, done: int, total: int) -> None:
        self._stop_indeterminate()
        self.stage_label.configure(
            text=STAGE_TEXTS.get(stage, "正在处理…"), text_color=("black", "white")
        )
        if total > 0:
            self.progress.set(max(0.0, min(1.0, done / total)))
        else:
            self.progress.set(0)
        self._set_cancel_enabled_for_stage(stage)

    def _set_cancel_enabled_for_stage(self, stage: Optional[str]) -> None:
        if self._terminal or self._cancel_requested:
            return
        cancellable = stage in _CANCELLABLE_STAGES
        self._set_cancel_button(cancellable, "取消")

    # ------------------------------------------------------------------
    # 取消 / 关闭
    # ------------------------------------------------------------------
    def _set_cancel_button(self, enabled: bool, text: str) -> None:
        try:
            self.cancel_btn.configure(
                state="normal" if enabled else "disabled", text=text
            )
        except Exception:
            pass

    def _on_cancel_clicked(self) -> None:
        if self._terminal:
            self.close()
            return
        self._request_cancel()

    def _request_cancel(self) -> None:
        if self._terminal or self._cancel_requested:
            return
        self._cancel_requested = True
        flag = getattr(self.job, "cancel_flag", None)
        if flag is not None:
            try:
                flag.set()
            except Exception:
                pass
        self._set_cancel_button(False, "正在取消...")
        self.stage_label.configure(text="正在取消…", text_color=("black", "white"))

    def _on_close(self) -> None:
        if not self._terminal:
            # 未到终态：只置取消标志，等 Worker 回报后再允许关闭
            self._request_cancel()
            return
        self.close()

    # ------------------------------------------------------------------
    # 结果回传
    # ------------------------------------------------------------------
    def _send_result(self, kind: str, stats: Dict[str, Any]) -> None:
        if self._result_sent:
            return
        self._result_sent = True
        if self.on_result is not None:
            try:
                self.on_result(kind, stats)
            except Exception:  # noqa: BLE001
                pass

    def _show_conflicts(self) -> None:
        conflicts = getattr(self, "_conflicts_cache", []) or []
        if not conflicts:
            return
        records = [
            {
                "relative_path": item.get("relative_path") or item.get("path", ""),
                "absolute_path": item.get("path", ""),
                "baseline_mtime": item.get("prescan_mtime"),
                "current_mtime": item.get("current_mtime"),
                "baseline_size": item.get("baseline_size"),
                "current_size": item.get("current_size"),
            }
            for item in conflicts
            if isinstance(item, dict)
        ]
        try:
            from gui.dirty_files_dialog import DirtyFilesDialog
        except Exception:  # noqa: BLE001
            DirtyFilesDialog = None
        if DirtyFilesDialog is None:
            _LOGGER.warning("冲突详情对话框不可用，降级为简化只读视图")
            self._show_conflicts_fallback(records)
            return
        DirtyFilesDialog(self.app, records, read_only=True)

    def _show_conflicts_fallback(self, records) -> None:
        dialog = ctk.CTkToplevel(self.app)
        dialog.title("冲突文件（简化视图）")
        dialog.geometry("560x360")
        dialog.transient(self.app)
        box = ctk.CTkTextbox(dialog, font=get_font(size=12))
        box.pack(fill="both", expand=True, padx=16, pady=16)
        box.insert("1.0", "\n".join(str(item.get("absolute_path", "")) for item in records))
        box.configure(state="disabled")
