# -*- coding: utf-8 -*-
"""回滚流水线 worker：四阶段编排 + 线程安全消息队列。

本模块不含任何 Tk 依赖：
- worker 只往 queue.Queue 投递消息，绝不触碰界面控件；
- 主线程用 after() 周期取队列并更新 UI；
- 阶段②结束即退出线程（方案 A），由 UI 弹窗选择策略后启动阶段③④的新线程；
- 主窗口关闭时由 UI 设置 cancel_flag，worker 在下一次检查点退出；线程均为 daemon。
"""
import threading
from typing import Any, Dict, List, Optional

from backend.transaction_backup import (
    RollbackCancelled,
    cleanup_orphan_backups,
    load_transaction,
    prescan_dirty,
    rollback_transaction,
    snapshot_before_rollback,
)

# 消息类型
MSG_STAGE = "stage"                # stage / done / total
MSG_INDETERMINATE = "indeterminate"  # stage（不定长）
MSG_DIRTY_READY = "dirty_ready"    # files / snapshot_id
MSG_COMPLETE = "complete"          # stats
MSG_CANCELLED = "cancelled"        # stats
MSG_FAILED = "failed"              # message

# 阶段名
STAGE_SNAPSHOT = "snapshot"
STAGE_PRESCAN = "prescan"
STAGE_RESTORE = "restore"
STAGE_FINALIZE = "finalize"


class RollbackWorker:
    """一次回滚的编排器：prepare（阶段①②）与 execute（阶段③④）分开执行。"""

    def __init__(self, config_dir, transaction_id: str, event_queue,
                 cancel_flag=None):
        self.config_dir = config_dir
        self.transaction_id = str(transaction_id or "")
        self.event_queue = event_queue
        self.cancel_flag = cancel_flag
        self.snapshot_id: Optional[str] = None
        self.dirty_files: List[Dict[str, Any]] = []

    # ------------------------------------------------------------------
    # 消息
    # ------------------------------------------------------------------
    def _emit(self, **message) -> None:
        try:
            self.event_queue.put_nowait(message)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------
    # 阶段①②：快照 + 预扫描（结束后线程退出，等 UI 回填策略）
    # ------------------------------------------------------------------
    def start_prepare(self) -> threading.Thread:
        thread = threading.Thread(
            target=self._run_prepare, daemon=True, name="rollback-prepare"
        )
        thread.start()
        return thread

    def _run_prepare(self) -> None:
        try:
            # 阶段①：建立回滚前快照（不定长，不可取消）
            self._emit(type=MSG_INDETERMINATE, stage=STAGE_SNAPSHOT)
            snapshot = snapshot_before_rollback(self.config_dir, self.transaction_id)
            if not snapshot.get("success"):
                self._emit(
                    type=MSG_FAILED,
                    message=snapshot.get("message")
                    or "创建安全快照失败，已中止回滚，您的文件没有被修改。",
                )
                return
            self.snapshot_id = str(snapshot.get("transaction_id", "") or "")

            # 阶段②：只读预扫描（定长，可取消）
            manifest = load_transaction(self.config_dir, self.transaction_id) or {}
            entries = manifest.get("entries", [])
            total = len(entries) if isinstance(entries, list) else 0
            self._emit(type=MSG_STAGE, stage=STAGE_PRESCAN, done=0, total=total)

            self.dirty_files = prescan_dirty(
                self.config_dir,
                self.transaction_id,
                self.snapshot_id,
                progress_cb=lambda done, tot: self._emit(
                    type=MSG_STAGE, stage=STAGE_PRESCAN, done=done, total=tot
                ),
                cancel_flag=self.cancel_flag,
            )

            # 同步点：把清单交给 UI；为空时 UI 直接启动阶段③
            self._emit(
                type=MSG_DIRTY_READY,
                files=self.dirty_files,
                snapshot_id=self.snapshot_id,
            )
        except RollbackCancelled:
            self._emit(type=MSG_CANCELLED, stats=self._empty_stats())
        except Exception as exc:  # noqa: BLE001
            self._emit(type=MSG_FAILED, message=str(exc))

    # ------------------------------------------------------------------
    # 阶段③④：执行回滚 + 收尾（由 UI 在拿到策略字典后启动新线程）
    # ------------------------------------------------------------------
    def start_execute(self, file_policies: Dict[str, str]) -> threading.Thread:
        thread = threading.Thread(
            target=self._run_execute,
            args=(dict(file_policies or {}),),
            daemon=True,
            name="rollback-execute",
        )
        thread.start()
        return thread

    def _run_execute(self, file_policies: Dict[str, str]) -> None:
        try:
            # 阶段③进度分母 = 预扫描脏文件数 + force 项数（独立定标）
            total = len(self.dirty_files) + sum(
                1 for value in file_policies.values() if str(value) == "force"
            )
            self._emit(type=MSG_STAGE, stage=STAGE_RESTORE, done=0, total=total)

            stats = rollback_transaction(
                self.config_dir,
                self.transaction_id,
                file_policies=file_policies,
                baseline_transaction_id=self.snapshot_id,
                prescan_result=self.dirty_files,
                progress_cb=lambda stage, done, tot: self._emit(
                    type=MSG_STAGE, stage=stage, done=done, total=tot
                ),
                cancel_flag=self.cancel_flag,
            )

            # 阶段④：收尾（不定长，不可取消）
            self._emit(type=MSG_INDETERMINATE, stage=STAGE_FINALIZE)
            try:
                cleanup_orphan_backups(self.config_dir)
            except Exception:  # noqa: BLE001
                pass

            if stats.get("cancelled"):
                self._emit(type=MSG_CANCELLED, stats=stats)
            else:
                self._emit(type=MSG_COMPLETE, stats=stats)
        except Exception as exc:  # noqa: BLE001
            self._emit(type=MSG_FAILED, message=str(exc))

    # ------------------------------------------------------------------
    @staticmethod
    def _empty_stats() -> Dict[str, Any]:
        return {
            "success": False,
            "restored": 0,
            "removed": 0,
            "failed": 0,
            "skipped": 0,
            "cancelled": True,
            "conflicts": [],
            "dirty_files": [],
        }
