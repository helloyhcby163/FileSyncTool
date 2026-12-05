"""v7.8.0 同步事务备份与一键回滚

每次同步作为一个事务：覆盖/删除文件前先把旧内容复制到
`<config_dir>/sync_backups/<transaction_id>/`，新建文件登记到清单。
事务清单存于 `<config_dir>/sync_transactions/<transaction_id>.json`。

设计约束：
- 任何异常都不得影响同步主流程（所有磁盘操作失败均静默/仅告警）；
- 清单缺失损坏时回滚返回结构化失败，不抛异常；
- 每个任务最多保留最近 5 次事务，超出部分由 `commit()` 自动清理；
- 回滚只读取清单，绝不基于目录扫描猜测路径。
"""

import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

TRANSACTIONS_DIRNAME = "sync_transactions"
BACKUPS_DIRNAME = "sync_backups"
MAX_SNAPSHOTS_PER_TASK = 5

# 回滚前快照（rollback snapshot）相关
ROLLBACK_MANIFEST_NAME = "manifest.json"
RECENT_TASKS_FILENAME = "recent_tasks.json"
MAX_RECENT_TASKS = 50
MAX_RECORDS_PER_TASK = 5
# TOCTOU 二次校验的 mtime 容差（FAT32 等文件系统时间精度较低）
_MTIME_TOLERANCE = 1e-6

# 回滚文件锁：目标文件锁 5 秒，全局回滚锁 10 秒
ROLLBACK_FILE_LOCK_TIMEOUT = 5.0
ROLLBACK_GLOBAL_LOCK_TIMEOUT = 10.0
ROLLBACK_DIRTY_POLICIES = ("strict", "force", "skip_dirty")

# 流式复制缓冲区（1MB），避免大文件全量读入内存
ROLLBACK_COPY_BUFFER_SIZE = 1024 * 1024

_LOGGER = logging.getLogger(__name__)

# 事务 ID 必须是 32 位十六进制，杜绝路径穿越
_TRANSACTION_ID_PATTERN = re.compile(r"[0-9a-f]{32}")


class TransactionBackup:
    """同步事务备份管理器（供同步引擎逐文件登记）"""

    def __init__(self, config_dir, task_name: str = ""):
        self.config_dir = Path(config_dir).resolve()
        self.task_name = str(task_name or "")
        self.transactions_dir = self.config_dir / TRANSACTIONS_DIRNAME
        self.backups_dir = self.config_dir / BACKUPS_DIRNAME

        self.transaction_id = ""
        self.enabled = True
        self._entries: List[Dict[str, str]] = []
        self._counter = 0
        self._lock = threading.Lock()
        self._backup_warned = False
        # 清单是否已成功落盘（提交后不得再被 abort 删除）
        self._committed = False

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self) -> str:
        """开启事务：建立备份目录，返回事务 ID（重复调用会重置）"""
        with self._lock:
            self.transaction_id = uuid.uuid4().hex
            self._entries = []
            self._counter = 0
            self.enabled = True
            self._committed = False
            try:
                self.transactions_dir.mkdir(parents=True, exist_ok=True)
                self.backups_dir.mkdir(parents=True, exist_ok=True)
                (self.backups_dir / self.transaction_id).mkdir(
                    parents=True, exist_ok=True
                )
            except OSError:
                self.enabled = False
            return self.transaction_id

    @property
    def active(self) -> bool:
        """是否处于可登记状态"""
        return bool(self.transaction_id) and self.enabled

    def _tx_backup_dir(self) -> Path:
        return self.backups_dir / self.transaction_id

    # ------------------------------------------------------------------
    # 逐文件登记
    # ------------------------------------------------------------------
    def backup_file(self, path, action: str) -> bool:
        """把即将被覆盖/删除的文件复制进事务备份目录。

        Args:
            path: 原文件路径
            action: "overwrite" 或 "delete"

        Returns:
            是否成功备份（失败仅告警，不阻断同步）
        """
        if not self.active:
            return False
        try:
            original = Path(path).resolve()
        except OSError:
            original = Path(path)
        if not original.is_file():
            return False

        with self._lock:
            self._counter += 1
            backup_path = self._tx_backup_dir() / f"{self._counter:04d}_{original.name}"
            try:
                backup_path.parent.mkdir(parents=True, exist_ok=True)
                # 流式复制并记录内容哈希，作为日后回滚的校验基线
                file_hash = _stream_copy_and_hash(original, backup_path)
                try:
                    shutil.copystat(str(original), str(backup_path))
                except OSError:
                    pass
            except OSError as exc:
                if not self._backup_warned:
                    self._backup_warned = True
                    print(f"⚠️ 事务备份失败（回滚能力受限）：{exc}")
                return False
            self._entries.append({
                "action": action,
                "original_path": str(original),
                "backup_path": str(backup_path),
                "sha256": file_hash,
            })
            return True

    def record_created(self, path) -> None:
        """登记本次同步新建的文件（回滚时删除）"""
        if not self.active:
            return
        try:
            original = Path(path).resolve()
        except OSError:
            original = Path(path)
        with self._lock:
            self._entries.append({
                "action": "create",
                "original_path": str(original),
                "backup_path": "",
            })

    def commit(self) -> bool:
        """写入事务清单并清理该任务超出 5 次的历史事务。

        注意：提交成功后 **保留 transaction_id**，因为 GUI/CLI 是在同步
        返回之后才读取 `engine.transaction_id` 写入 recent_tasks.json；
        若在这里清空，记录里就会拿到空串（曾导致“快照缺失”的回滚失败）。

        Returns:
            清单是否写入成功
        """
        if not self.transaction_id:
            return False
        with self._lock:
            entries = list(self._entries)
            transaction_id = self.transaction_id
            self._entries = []
            # 提交后不再接收新的逐文件登记
            self.enabled = False

        payload = {
            "transaction_id": transaction_id,
            "task_name": self.task_name,
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "status": "complete",
            "entries": entries,
        }
        ok = self._write_manifest(payload)
        if ok:
            # 清单已落盘，后续无论发生什么都不得 abort 掉这份快照
            self._committed = True
            try:
                self.prune(self.task_name)
            except Exception:  # noqa: BLE001
                # 清理旧快照失败不影响本次快照可用
                pass
        return ok

    def abort(self) -> None:
        """放弃事务：删除本次已产生的备份与清单（已提交的快照除外）"""
        if not self.transaction_id:
            return
        with self._lock:
            if self._committed:
                # 已提交的快照是回滚依赖的数据，绝不能被 abort 删除
                return
            transaction_id = self.transaction_id
            self.transaction_id = ""
            self._entries = []

        try:
            tx_dir = self.backups_dir / transaction_id
            if tx_dir.exists():
                shutil.rmtree(tx_dir, ignore_errors=True)
            manifest = self.transactions_dir / f"{transaction_id}.json"
            if manifest.exists():
                manifest.unlink()
        except OSError:
            pass

    # ------------------------------------------------------------------
    # 清单读写与清理
    # ------------------------------------------------------------------
    def _write_manifest(self, payload: Dict[str, Any]) -> bool:
        transaction_id = str(payload.get("transaction_id", ""))
        if not _TRANSACTION_ID_PATTERN.fullmatch(transaction_id):
            return False
        manifest = self.transactions_dir / f"{transaction_id}.json"
        tmp = manifest.with_name(manifest.name + ".tmp")
        try:
            manifest.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp, manifest)
            return True
        except (OSError, TypeError, ValueError):
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            return False

    def prune(self, task_name: Optional[str] = None,
              keep: int = MAX_SNAPSHOTS_PER_TASK) -> int:
        """删除同一任务第 keep 次之后的事务清单与备份目录。

        Returns:
            清理掉的事务数量（失败静默）
        """
        target_task = self.task_name if task_name is None else str(task_name or "")
        keep = max(1, int(keep))
        try:
            if not self.transactions_dir.is_dir():
                return 0
            candidates = []
            for manifest in self.transactions_dir.glob("*.json"):
                if not _TRANSACTION_ID_PATTERN.fullmatch(manifest.stem):
                    continue
                data = _read_manifest_file(manifest)
                if not data:
                    continue
                if str(data.get("task_name", "")) != target_task:
                    continue
                candidates.append((str(data.get("created_at", "")), manifest.stem))
            candidates.sort(reverse=True)
            removed = 0
            for _, transaction_id in candidates[keep:]:
                self._remove_transaction(transaction_id)
                removed += 1
            return removed
        except OSError:
            return 0

    def _remove_transaction(self, transaction_id: str) -> None:
        if not _TRANSACTION_ID_PATTERN.fullmatch(transaction_id):
            return
        try:
            manifest = self.transactions_dir / f"{transaction_id}.json"
            if manifest.exists():
                manifest.unlink()
            tx_dir = self.backups_dir / transaction_id
            if tx_dir.exists():
                shutil.rmtree(tx_dir, ignore_errors=True)
        except OSError:
            pass


def _read_manifest_file(path: Path) -> Optional[Dict[str, Any]]:
    """读取事务清单；缺失/损坏/结构异常一律返回 None"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    if not isinstance(data.get("entries", []), list):
        return None
    return data


def load_transaction(config_dir, transaction_id: str) -> Optional[Dict[str, Any]]:
    """读取指定事务清单（供 UI 判断历史版本是否仍可回滚）"""
    transaction_id = str(transaction_id or "")
    if not _TRANSACTION_ID_PATTERN.fullmatch(transaction_id):
        return None
    tx_dir = Path(config_dir).resolve() / TRANSACTIONS_DIRNAME
    return _read_manifest_file(tx_dir / f"{transaction_id}.json")


def _is_junction(path: Path) -> bool:
    """Windows 目录 junction 检测（非 Windows / 旧版本恒为 False）。"""
    checker = getattr(os.path, "isjunction", None)
    if checker is None:
        return False
    try:
        return bool(checker(str(path)))
    except (OSError, ValueError):
        return False


def plan_rollback_preflight(config_dir, transaction_id: str) -> Dict[str, Any]:
    """回滚前的只读预检：收集待备份文件、拦截异常路径、校验磁盘空间。

    本函数只做 stat / 访问性检查 / disk_usage，**绝不写入、覆盖或删除任何文件**。

    说明：回滚会用备份覆盖“当前文件”，或删除同步时新建的文件；为了让回滚本身
    可逆，执行前需要先备份这些“当前文件”。plan 中的 action 描述的是当前文件
    即将遭遇的动作：
        overwrite —— 当前文件将被备份内容覆盖；
        delete    —— 当前文件是同步新建的，回滚时会被删除。

    Returns:
        {
            "success": bool,            # 预检本身是否可执行（txid/清单合法）
            "transaction_id": str,
            "plan": [{"original_path", "size", "mtime", "action"}],
            "total_size": int,          # 待备份总字节数
            "required_size": int,       # 含 10% 余量的所需空间
            "free_space": int,          # 备份目标盘剩余空间
            "has_enough_space": bool,
            "errors": [{"original_path", "reason"}],
            "message": str,
        }
    """
    transaction_id = str(transaction_id or "")
    plan: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    result: Dict[str, Any] = {
        "success": False,
        "transaction_id": transaction_id,
        "plan": plan,
        "total_size": 0,
        "required_size": 0,
        "free_space": 0,
        "has_enough_space": False,
        "errors": errors,
        "message": "",
    }

    if not _TRANSACTION_ID_PATTERN.fullmatch(transaction_id):
        result["message"] = "事务 ID 非法，无法预检"
        return result

    manifest = load_transaction(config_dir, transaction_id)
    if not manifest:
        result["message"] = "快照缺失，无法预检（可能已被新的同步记录顶掉）"
        return result
    if str(manifest.get("status", "")) != "complete":
        result["message"] = "该事务未正常完成，不支持回滚"
        return result

    root = Path(config_dir).resolve()
    seen = set()
    entries = manifest.get("entries", [])
    if not isinstance(entries, list):
        entries = []

    # 与 rollback_transaction 一致：逆序处理，路径去重，避免同一文件被备份两次
    for index, entry in enumerate(reversed(entries)):
        if not isinstance(entry, dict):
            errors.append({
                "original_path": "",
                "reason": f"第 {index + 1} 条清单项格式错误",
            })
            continue

        action = str(entry.get("action", ""))
        raw = str(entry.get("original_path", "") or "")
        if not raw:
            errors.append({"original_path": "", "reason": "清单项缺少 original_path"})
            continue

        raw_path = Path(raw)
        # 符号链接 / junction 必须在 resolve 之前拦截：resolve 会跟随链接
        try:
            is_link = raw_path.is_symlink() or _is_junction(raw_path)
        except (OSError, ValueError) as exc:
            errors.append({
                "original_path": raw,
                "reason": f"路径不可访问：{exc}",
            })
            continue
        if is_link:
            errors.append({
                "original_path": raw,
                "reason": "原路径是符号链接或 junction，拒绝操作",
            })
            continue

        try:
            path = raw_path.resolve()
        except (OSError, ValueError) as exc:
            errors.append({
                "original_path": raw,
                "reason": f"路径解析失败：{exc}",
            })
            continue

        key = str(path)
        if key in seen:
            continue
        seen.add(key)

        if action == "create":
            target_action = "delete"
        elif action in ("overwrite", "delete"):
            target_action = "overwrite"
        else:
            errors.append({
                "original_path": key,
                "reason": f"未知动作：{action or '(空)'}",
            })
            continue

        # 当前路径不存在：回滚无需备份（覆盖时直接创建 / 删除时无操作）
        try:
            if not path.exists():
                continue
        except OSError as exc:
            errors.append({"original_path": key, "reason": f"路径不可访问：{exc}"})
            continue

        try:
            if path.is_dir():
                errors.append({
                    "original_path": key,
                    "reason": "原路径已变成目录，拒绝操作",
                })
                continue
            if not path.is_file():
                errors.append({
                    "original_path": key,
                    "reason": "原路径不是普通文件，拒绝操作",
                })
                continue
        except OSError as exc:
            errors.append({"original_path": key, "reason": f"无法判断路径类型：{exc}"})
            continue

        if not os.access(key, os.R_OK):
            errors.append({
                "original_path": key,
                "reason": "权限不足，无法读取当前文件",
            })
            continue

        try:
            stat = path.stat()
        except OSError as exc:
            errors.append({
                "original_path": key,
                "reason": f"无法读取文件属性：{exc}",
            })
            continue

        plan.append({
            "original_path": key,
            "size": int(stat.st_size),
            "mtime": float(stat.st_mtime),
            "action": target_action,
        })

    total_size = sum(int(item.get("size", 0)) for item in plan)
    # 留 10% 余量
    required_size = int(total_size * 1.1)

    try:
        free_space = int(shutil.disk_usage(str(root)).free)
    except OSError as exc:
        free_space = 0
        errors.append({
            "original_path": str(root),
            "reason": f"无法获取磁盘剩余空间：{exc}",
        })

    result["success"] = True
    result["total_size"] = total_size
    result["required_size"] = required_size
    result["free_space"] = free_space
    result["has_enough_space"] = required_size <= free_space
    return result


# ----------------------------------------------------------------------
# 回滚前快照：WAL + 全局熔断
# ----------------------------------------------------------------------

def _now_iso() -> str:
    """本地时区 ISO8601（与 recent_tasks 保持一致）"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _describe_backup_error(exc: BaseException) -> str:
    """跨平台归类 I/O 错误（不依赖 Windows 专属 API）。"""
    winerror = getattr(exc, "winerror", None)
    err_no = getattr(exc, "errno", None)
    # Windows: 32=共享冲突, 33=锁冲突；POSIX: 16=EBUSY
    if winerror in (32, 33) or err_no == 16:
        return "文件被其他程序占用"
    if isinstance(exc, PermissionError) or err_no in (1, 13):
        return "权限不足"
    if err_no == 28:
        return "磁盘空间不足"
    if err_no == 2:
        return "文件不存在"
    if err_no == 5:
        return "磁盘 I/O 错误"
    text = str(exc)
    return text if text else exc.__class__.__name__


def _fsync_dir(path: Path) -> None:
    """刷新目录项（仅 POSIX；Windows 不支持目录 fsync）。"""
    if os.name == "nt":
        return
    fd = None
    try:
        fd = os.open(str(path), os.O_RDONLY)
        os.fsync(fd)
    except OSError:
        pass
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _wal_write_manifest(path: Path, payload: Dict[str, Any]) -> None:
    """预写清单原子落盘：临时文件 + flush + fsync + os.replace，失败必须抛出。

    这是 WAL 的核心：任何一次状态变更都必须立即持久化，绝不在内存里攒到最后。
    """
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _trim_recent_records(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """与 recent_tasks 一致：每任务最多 5 条、全局最多 50 条（保留较新的记录）。"""
    kept_reversed: List[Dict[str, Any]] = []
    counts: Dict[str, int] = {}
    for record in reversed(records):
        task_name = str(record.get("task_name", ""))
        if counts.get(task_name, 0) >= MAX_RECORDS_PER_TASK:
            continue
        if len(kept_reversed) >= MAX_RECENT_TASKS:
            continue
        counts[task_name] = counts.get(task_name, 0) + 1
        kept_reversed.append(record)
    kept_reversed.reverse()
    return kept_reversed


def _record_recent_task(config_dir, task_name: str, file_count: int,
                        transaction_id: str, manager=None) -> bool:
    """写入最近完成任务记录；仅在快照事务 complete 之后调用。"""
    if manager is not None:
        try:
            manager.add_record(str(task_name or ""), int(file_count),
                               transaction_id=str(transaction_id or ""))
            return True
        except Exception:  # noqa: BLE001
            return False

    path = Path(config_dir).resolve() / RECENT_TASKS_FILENAME
    tmp = path.with_name(path.name + ".tmp")
    try:
        records: List[Dict[str, Any]] = []
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    records = [item for item in data if isinstance(item, dict)]
            except (OSError, ValueError, TypeError):
                records = []
        records.append({
            "task_name": str(task_name or ""),
            "time": _now_iso(),
            "file_count": int(file_count),
            "transaction_id": str(transaction_id or ""),
        })
        records = _trim_recent_records(records)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return True
    except (OSError, ValueError, TypeError):
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        return False


def cleanup_orphan_backups(config_dir, min_age_seconds: int = 600) -> int:
    """回收孤儿回滚快照目录（建议在程序启动时调用）。

    规则：
    - 含 manifest.json 且 status == complete → 保留；
    - 含 manifest.json 但状态非 complete → 删除；
    - 无 manifest.json 且无对应 sync_transactions/<txid>.json → 删除；
    - 目录 mtime 在 min_age_seconds 内的先跳过，避免误删正在进行的同步/回滚。

    Returns:
        被清理的目录数量（失败静默）
    """
    root = Path(config_dir).resolve()
    backups_root = root / BACKUPS_DIRNAME
    transactions_dir = root / TRANSACTIONS_DIRNAME
    if not backups_root.is_dir():
        return 0

    removed = 0
    now = time.time()
    try:
        children = list(backups_root.iterdir())
    except OSError:
        return 0

    for child in children:
        try:
            if child.is_symlink() or not child.is_dir():
                continue
            if now - child.stat().st_mtime < max(0, int(min_age_seconds)):
                continue
            manifest = child / ROLLBACK_MANIFEST_NAME
            if manifest.is_file():
                data = _read_manifest_file(manifest)
                if data and str(data.get("status", "")) == "complete":
                    continue
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
                continue
            # 同步事务的备份目录没有内部 manifest，以 sync_transactions 清单为准
            if _TRANSACTION_ID_PATTERN.fullmatch(child.name):
                if (transactions_dir / f"{child.name}.json").is_file():
                    continue
            shutil.rmtree(child, ignore_errors=True)
            removed += 1
        except OSError:
            continue
    return removed


def _stream_copy_and_hash(src: Path, dst: Path,
                          buffer_size: int = ROLLBACK_COPY_BUFFER_SIZE) -> str:
    """分块复制 src → dst，同时计算写入内容的 SHA-256（不二次读取）。

    内容边读边写边哈希，内存占用恒定为 buffer_size；写入后 fsync 保证落盘。
    """
    hasher = hashlib.sha256()
    with open(src, "rb") as fsrc, open(dst, "wb") as fdst:
        while True:
            chunk = fsrc.read(buffer_size)
            if not chunk:
                break
            fdst.write(chunk)
            hasher.update(chunk)
        fdst.flush()
        os.fsync(fdst.fileno())
    return hasher.hexdigest()


def snapshot_before_rollback(config_dir, transaction_id: str, *,
                             task_name: Optional[str] = None,
                             recent_tasks_manager=None) -> Dict[str, Any]:
    """回滚前为“当前文件”建立可逆快照（WAL + 全局熔断，All-or-Nothing）。

    流程：只读预检 → 建事务目录 → 写 pending 清单 → 逐文件备份并即时更新清单
    → 全部成功才 commit（并写 recent_tasks）；任一失败则整单作废（incomplete），
    绝不触碰目标文件，已备份文件保留供排查。

    Returns:
        {
            "success": bool,
            "transaction_id": str,              # 新快照事务 ID（失败时为空或已作废）
            "source_transaction_id": str,       # 被回滚的原始事务 ID
            "backed_up": int,                   # 成功备份数 N
            "failed": int,                      # 失败数 M
            "total": int,                       # 待备份总数
            "errors": list,                     # 预检阶段的不可操作项
            "manifest_path": str,
            "recent_tasks_written": bool,
            "message": str,
        }
    """
    result: Dict[str, Any] = {
        "success": False,
        "transaction_id": "",
        "source_transaction_id": str(transaction_id or ""),
        "backed_up": 0,
        "failed": 0,
        "total": 0,
        "errors": [],
        "manifest_path": "",
        "recent_tasks_written": False,
        "message": "",
    }

    # 1) 前置校验与空间拦截：失败时绝不创建任何事务目录
    preflight = plan_rollback_preflight(config_dir, transaction_id)
    result["errors"] = list(preflight.get("errors", []))
    plan = preflight.get("plan", [])
    result["total"] = len(plan)

    if not preflight.get("success"):
        result["message"] = preflight.get("message") or "预检失败，已中止"
        return result
    if not preflight.get("has_enough_space"):
        result["message"] = (
            f"磁盘空间不足：需要 {int(preflight.get('required_size', 0))} 字节"
            f"（含 10% 余量），剩余 {int(preflight.get('free_space', 0))} 字节，已中止"
        )
        return result

    # 顺手回收历史孤儿（10 分钟内的目录跳过，防止误删进行中的事务）
    try:
        cleanup_orphan_backups(config_dir)
    except Exception:  # noqa: BLE001
        pass

    rollback_txid = uuid.uuid4().hex
    result["transaction_id"] = rollback_txid
    rollback_dir = Path(config_dir).resolve() / BACKUPS_DIRNAME / rollback_txid
    manifest_path = rollback_dir / ROLLBACK_MANIFEST_NAME
    result["manifest_path"] = str(manifest_path)

    # 2) 建事务目录 + 预写清单（全部 pending 立即落盘）
    try:
        rollback_dir.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        result["transaction_id"] = ""
        result["message"] = f"无法创建事务目录：{_describe_backup_error(exc)}"
        return result

    source_manifest = load_transaction(config_dir, transaction_id) or {}
    resolved_task = str(task_name or source_manifest.get("task_name", "") or "")
    payload: Dict[str, Any] = {
        "rollback_transaction_id": rollback_txid,
        "source_transaction_id": result["source_transaction_id"],
        "task_name": resolved_task,
        "created_at": _now_iso(),
        "status": "pending",
        "entries": [
            {
                "original_path": str(item.get("original_path", "")),
                "size": int(item.get("size", 0)),
                "mtime": float(item.get("mtime", 0.0)),
                "action": str(item.get("action", "")),
                "status": "pending",
                "backup_path": "",
                "sha256": "",
                "error": "",
            }
            for item in plan
        ],
    }
    try:
        _wal_write_manifest(manifest_path, payload)
    except OSError as exc:
        shutil.rmtree(rollback_dir, ignore_errors=True)
        result["transaction_id"] = ""
        result["message"] = f"写入预写清单失败：{_describe_backup_error(exc)}"
        return result

    # 3) 逐文件备份：每成功一个立刻落盘 backed_up 状态（严禁最后一次性写）
    try:
        for index, entry in enumerate(payload["entries"]):
            original = Path(entry["original_path"])
            backup_path = rollback_dir / f"{index + 1:04d}_{original.name or 'file'}"
            try:
                # 流式复制并计算快照内容哈希，作为回滚时的校验基线
                entry_hash = _stream_copy_and_hash(original, backup_path)

                # TOCTOU 二次校验：复制完成后，原文件必须仍与预检一致
                stat = original.stat()
                if (int(stat.st_size) != entry["size"]
                        or abs(float(stat.st_mtime) - entry["mtime"]) > _MTIME_TOLERANCE):
                    raise OSError(
                        f"备份期间原文件被修改（大小 {entry['size']} -> "
                        f"{int(stat.st_size)}）"
                    )
                # 备份自身也必须大小匹配
                if (not backup_path.is_file()
                        or int(backup_path.stat().st_size) != entry["size"]):
                    raise OSError("备份文件大小校验失败")
            except (OSError, ValueError) as exc:
                try:
                    if backup_path.exists():
                        backup_path.unlink()
                except OSError:
                    pass
                entry["status"] = "failed"
                entry["sha256"] = ""
                entry["error"] = _describe_backup_error(exc)
            else:
                entry["status"] = "backed_up"
                entry["backup_path"] = str(backup_path)
                entry["sha256"] = entry_hash
                entry["error"] = ""
            _wal_write_manifest(manifest_path, payload)
    except OSError as exc:
        # 清单无法持久化 → 事务不可恢复，直接作废
        payload["status"] = "incomplete"
        payload["finished_at"] = _now_iso()
        try:
            _wal_write_manifest(manifest_path, payload)
        except OSError:
            pass
        backed_up = sum(1 for e in payload["entries"] if e["status"] == "backed_up")
        result["backed_up"] = backed_up
        result["failed"] = len(payload["entries"]) - backed_up
        result["message"] = (
            f"预写清单写入失败，事务已作废：{_describe_backup_error(exc)}"
        )
        return result

    backed_up = sum(1 for e in payload["entries"] if e["status"] == "backed_up")
    failed = len(payload["entries"]) - backed_up

    # 4) 全局熔断：任一文件失败 → 整单作废，目标文件绝不改动
    if failed > 0:
        payload["status"] = "incomplete"
        payload["finished_at"] = _now_iso()
        try:
            _wal_write_manifest(manifest_path, payload)
        except OSError:
            pass
        result["backed_up"] = backed_up
        result["failed"] = failed
        result["message"] = (
            f"回滚前快照失败：成功 {backed_up} / 失败 {failed}，事务已作废，"
            f"目标文件未改动，已备份文件保留供排查"
        )
        return result

    # 5) 提交前自检：每条记录对应的备份文件必须真实存在且大小匹配
    self_check_failed = False
    for entry in payload["entries"]:
        try:
            backup = Path(entry["backup_path"])
            if (not backup.is_file()
                    or int(backup.stat().st_size) != int(entry["size"])):
                entry["status"] = "failed"
                entry["error"] = "提交自检失败：备份文件缺失或大小不符"
                self_check_failed = True
        except OSError as exc:
            entry["status"] = "failed"
            entry["error"] = f"提交自检失败：{exc}"
            self_check_failed = True

    if self_check_failed:
        backed_up = sum(1 for e in payload["entries"] if e["status"] == "backed_up")
        failed = len(payload["entries"]) - backed_up
        payload["status"] = "incomplete"
        payload["finished_at"] = _now_iso()
        try:
            _wal_write_manifest(manifest_path, payload)
        except OSError:
            pass
        result["backed_up"] = backed_up
        result["failed"] = failed
        result["message"] = (
            f"提交前自检失败：成功 {backed_up} / 失败 {failed}，事务已作废"
        )
        return result

    # 6) 事务提交：先落盘 complete，再写 recent_tasks（防假回滚点）
    payload["status"] = "complete"
    payload["finished_at"] = _now_iso()
    try:
        _wal_write_manifest(manifest_path, payload)
    except OSError as exc:
        payload["status"] = "incomplete"
        try:
            _wal_write_manifest(manifest_path, payload)
        except OSError:
            pass
        result["backed_up"] = backed_up
        result["message"] = f"事务清单最终提交失败：{_describe_backup_error(exc)}"
        return result

    file_count = len(source_manifest.get("entries", []) or []) or len(payload["entries"])
    written = _record_recent_task(
        config_dir, resolved_task, file_count, rollback_txid, recent_tasks_manager
    )
    result["success"] = True
    result["backed_up"] = backed_up
    result["recent_tasks_written"] = written
    result["message"] = f"回滚前快照完成：成功 {backed_up} / 失败 0"
    return result


class RollbackLockTimeout(RuntimeError):
    """等待回滚文件锁超时（另一个回滚/写入正在进行）。"""


def _lock_path_for(key: str) -> Path:
    """跨平台锁文件路径：<tempdir>/fssync_locks/fssync_<sha1>.lock"""
    base = Path(tempfile.gettempdir()) / "fssync_locks"
    base.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha1(key.encode("utf-8", "surrogatepass")).hexdigest()
    return base / f"fssync_{digest}.lock"


@contextlib.contextmanager
def _file_lock(key: str, timeout: float = ROLLBACK_FILE_LOCK_TIMEOUT):
    """portalocker OS 级互斥锁（Windows LockFileEx / POSIX fcntl，崩溃自动释放）。

    缺失 portalocker 时降级为无锁，保证回滚不会因缺依赖而完全不可用。
    """
    lock_path = _lock_path_for(key)
    try:
        import portalocker
    except ImportError:
        yield
        return
    try:
        with portalocker.Lock(str(lock_path), timeout=timeout):
            yield
    except portalocker.exceptions.LockException as exc:
        raise RollbackLockTimeout(f"等待文件锁超时：{key}") from exc


def load_rollback_snapshot(config_dir, rollback_transaction_id: str) -> Optional[Dict[str, Any]]:
    """读取回滚前快照的 manifest.json（含每条基线的 mtime / size）。"""
    rollback_transaction_id = str(rollback_transaction_id or "")
    if not _TRANSACTION_ID_PATTERN.fullmatch(rollback_transaction_id):
        return None
    path = (
        Path(config_dir).resolve()
        / BACKUPS_DIRNAME
        / rollback_transaction_id
        / ROLLBACK_MANIFEST_NAME
    )
    return _read_manifest_file(path)


def _current_stat_key(path: Path) -> Optional[tuple]:
    """返回 (mtime, size)；文件不存在返回 None，不可访问抛 OSError。"""
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return (float(stat.st_mtime), int(stat.st_size))


def _is_dirty(path: Path, baseline: Dict[str, tuple]) -> bool:
    """与快照基线比对判断是否为脏文件（调用方必须持有该文件的锁）。"""
    try:
        current = _current_stat_key(path)
    except OSError:
        # 无法 stat：保守地视为脏，避免误覆盖
        return True
    if current is None:
        return False
    recorded = baseline.get(str(path))
    if recorded is None:
        # 快照时不存在 / 未纳入快照，却在回滚时出现 → 视为被修改
        return True
    return (
        current[1] != recorded[1]
        or abs(current[0] - recorded[0]) > _MTIME_TOLERANCE
    )


def _entry_target(entry: Dict[str, Any]) -> Optional[Path]:
    """解析清单条目对应要操作的当前文件路径；非法动作/路径返回 None。"""
    if str(entry.get("action", "")) not in ("create", "overwrite", "delete"):
        return None
    raw = str(entry.get("original_path", "") or "")
    if not raw:
        return None
    try:
        return Path(raw).resolve()
    except (OSError, ValueError):
        return None


class RollbackCancelled(Exception):
    """用户主动取消（不是失败，不得当作 I/O 错误提示）。"""


def _is_cancelled(cancel_flag) -> bool:
    """读取协作式取消标志（threading.Event 或返回 bool 的可调用对象）。"""
    if cancel_flag is None:
        return False
    try:
        if hasattr(cancel_flag, "is_set"):
            return bool(cancel_flag.is_set())
        return bool(cancel_flag())
    except Exception:  # noqa: BLE001
        return False


def _check_cancel(cancel_flag) -> None:
    if _is_cancelled(cancel_flag):
        raise RollbackCancelled("用户已取消")


class _ProgressThrottle:
    """进度回调节流：每 N 个文件或距上次超过 M 秒才回调一次。"""

    def __init__(self, callback, step: int = 25, interval: float = 0.1):
        self._cb = callback
        self._step = max(1, int(step))
        self._interval = max(0.0, float(interval))
        self._last_done = -10 ** 9
        self._last_time = 0.0

    def report(self, done: int, total: int, force: bool = False, stage=None) -> None:
        if self._cb is None:
            return
        now = time.monotonic()
        if (not force
                and (done - self._last_done) < self._step
                and (now - self._last_time) < self._interval):
            return
        self._last_done = done
        self._last_time = now
        try:
            if stage is None:
                self._cb(int(done), int(total))
            else:
                self._cb(stage, int(done), int(total))
        except Exception:  # noqa: BLE001
            pass


def _common_root(paths: List[Path]) -> Path:
    """取一组文件路径的最深公共目录（仅用于界面展示相对路径）。"""
    if not paths:
        return Path("")
    try:
        common = Path(os.path.commonpath([str(path) for path in paths]))
    except (ValueError, OSError):
        return Path("")
    return common if common.is_dir() else common.parent


def _relative_display(path: Path, root: Path) -> str:
    try:
        rel = os.path.relpath(str(path), str(root))
        return str(path) if rel.startswith("..") else rel
    except (ValueError, OSError):
        return str(path)


def prescan_dirty(config_dir, transaction_id: str, baseline_transaction_id: str, *,
                  progress_cb=None,
                  cancel_flag=None) -> List[Dict[str, Any]]:
    """只读预扫描：对比快照基线与当前文件元数据，返回脏文件明细列表。

    - 文件集合只来自事务清单已固化的路径，不实时枚举目录；
    - 只做 stat 比对，绝不读取文件内容；
    - 进度分母在进入时一次性锁定为事务文件总数；缺失文件不计入已完成数；
    - 每次迭代检查取消标志，命中抛 RollbackCancelled。
    """
    manifest = load_transaction(config_dir, transaction_id)
    if not manifest or str(manifest.get("status", "")) != "complete":
        return []
    raw_entries = manifest.get("entries", [])
    if not isinstance(raw_entries, list):
        return []
    entries = [item for item in raw_entries if isinstance(item, dict)]
    total = len(entries)  # 阶段②入口一次性锁定

    baseline: Dict[str, tuple] = {}
    snapshot = (
        load_rollback_snapshot(config_dir, baseline_transaction_id)
        if baseline_transaction_id else None
    )
    if snapshot is None:
        return []
    for item in snapshot.get("entries", []):
        if not isinstance(item, dict):
            continue
        if str(item.get("status", "")) != "backed_up":
            continue
        baseline[str(item.get("original_path", ""))] = (
            float(item.get("mtime", 0.0)),
            int(item.get("size", 0)),
        )

    targets: List[Path] = []
    for entry in entries:
        target = _entry_target(entry)
        if target is not None:
            targets.append(target)
    root = _common_root(targets)

    dirty: List[Dict[str, Any]] = []
    seen: set = set()
    done = 0
    throttle = _ProgressThrottle(progress_cb)

    for entry in entries:
        _check_cancel(cancel_flag)
        target = _entry_target(entry)
        if target is None:
            continue
        key = str(target)
        if key in seen:
            continue
        seen.add(key)
        try:
            stat = target.stat()
        except FileNotFoundError:
            # 缺失文件：计入“已不存在，已跳过”，不推进已完成计数
            continue
        except OSError:
            continue

        done += 1
        recorded = baseline.get(key)
        current_mtime = float(stat.st_mtime)
        current_size = int(stat.st_size)
        if recorded is None:
            is_dirty = True
        else:
            is_dirty = (
                current_size != recorded[1]
                or abs(current_mtime - recorded[0]) > _MTIME_TOLERANCE
            )
        if is_dirty:
            dirty.append({
                "relative_path": _relative_display(target, root),
                "absolute_path": key,
                "baseline_mtime": recorded[0] if recorded else None,
                "current_mtime": current_mtime,
                "baseline_size": recorded[1] if recorded else None,
                "current_size": current_size,
            })
        throttle.report(done, total)

    throttle.report(done, total, force=True)
    return dirty


def _policy_for(path: Optional[Path], policies: Dict[str, str], default: str) -> str:
    if path is None:
        return default
    value = str(policies.get(str(path), default))
    return value if value in ("force", "skip", "normal") else default


def _conflict_record(path: Path, prescan_map: Dict[str, Dict[str, Any]],
                     reason: str = "dirty") -> Dict[str, Any]:
    """锁内二次判定出的冲突明细（含预扫描 mtime 与当前 mtime）。"""
    item = prescan_map.get(str(path), {})
    try:
        current_mtime: Optional[float] = float(path.stat().st_mtime)
    except OSError:
        current_mtime = None
    return {
        "path": str(path),
        "relative_path": item.get("relative_path", ""),
        "prescan_mtime": item.get("current_mtime"),
        "current_mtime": current_mtime,
        "reason": reason,
    }


def rollback_transaction(config_dir, transaction_id: str, *,
                         file_policies: Optional[Dict[str, str]] = None,
                         dirty_policy: Optional[str] = None,
                         baseline_transaction_id: Optional[str] = None,
                         prescan_result: Optional[List[Dict[str, Any]]] = None,
                         progress_cb=None,
                         cancel_flag=None) -> Dict[str, Any]:
    """按事务清单逆序回滚一次同步（逐文件策略 + 锁内原子覆盖）。

    Args:
        file_policies: {绝对路径: "force"|"skip"|"normal"}；缺失按 normal 处理
        dirty_policy: 已弃用的全局策略（兼容旧调用），与 file_policies 二选一
        baseline_transaction_id: 回滚前快照的事务 ID；提供后才启用脏检测
        prescan_result: 预扫描结果，仅作为锁内二次判定的对比基准
        progress_cb: 进度回调 (阶段名, 已完成数, 总数)
        cancel_flag: 协作式取消标志（threading.Event 或返回 bool 的可调用对象）

    Returns:
        {"success", "restored", "removed", "failed", "skipped", "cancelled",
         "conflicts": [...], "dirty_files": [...], ...}
    """
    legacy_mode = file_policies is None
    default_policy = "normal"
    if legacy_mode and dirty_policy is not None:
        _LOGGER.warning("使用全局 dirty_policy 已弃用，请迁移到 file_policies")
        if dirty_policy == "force":
            default_policy = "force"
        elif dirty_policy == "skip_dirty":
            default_policy = "skip"
    if file_policies is None:
        file_policies = {}
    legacy_strict = legacy_mode and dirty_policy == "strict"

    result: Dict[str, Any] = {
        "success": False,
        "restored": 0,
        "removed": 0,
        "failed": 0,
        "skipped": 0,
        "cancelled": False,
        "conflicts": [],
        "dirty_files": [],
        "dirty": [],
        "conflict_files": [],
        "policy": dirty_policy or "per_file",
        "message": "",
    }
    transaction_id = str(transaction_id or "")
    if not _TRANSACTION_ID_PATTERN.fullmatch(transaction_id):
        result["message"] = "事务 ID 非法，无法回滚"
        return result

    manifest = load_transaction(config_dir, transaction_id)
    if not manifest:
        result["message"] = "快照缺失，无法回滚（可能已被新的同步记录顶掉）"
        return result
    if str(manifest.get("status", "")) != "complete":
        result["message"] = "该事务未正常完成，不支持回滚"
        return result

    entries = manifest.get("entries", [])
    if not isinstance(entries, list):
        entries = []

    # 建立脏检测基线（仅当提供了回滚前快照）
    baseline: Dict[str, tuple] = {}
    baseline_enabled = False
    if baseline_transaction_id:
        snapshot = load_rollback_snapshot(config_dir, baseline_transaction_id)
        if snapshot:
            baseline_enabled = True
            for item in snapshot.get("entries", []):
                if not isinstance(item, dict):
                    continue
                if str(item.get("status", "")) != "backed_up":
                    continue
                baseline[str(item.get("original_path", ""))] = (
                    float(item.get("mtime", 0.0)),
                    int(item.get("size", 0)),
                )

    # 阶段②的预扫描结果：仅作对比基准；为 None 时内部补齐（直接调用场景）
    if prescan_result is None:
        prescan_result = (
            prescan_dirty(config_dir, transaction_id, baseline_transaction_id)
            if baseline_transaction_id else []
        )
    prescan_list = list(prescan_result)
    result["dirty_files"] = prescan_list
    prescan_map = {
        str(item.get("absolute_path", "")): item
        for item in prescan_list
        if isinstance(item, dict)
    }

    # 恢复源的基线哈希（旧版本事务可能没有 sha256，缺失时跳过校验）
    expected_hashes: Dict[str, str] = {}
    for item in entries:
        if not isinstance(item, dict):
            continue
        recorded = str(item.get("sha256", "") or "")
        if not recorded:
            continue
        target = _entry_target(item)
        if target is not None:
            expected_hashes[str(target)] = recorded

    try:
        with _file_lock(
            "rollback:" + str(Path(config_dir).resolve()),
            timeout=ROLLBACK_GLOBAL_LOCK_TIMEOUT,
        ):
            # 兼容旧调用：strict 仍是“发现脏文件即整体中止、不写任何文件”
            if legacy_strict and baseline_enabled:
                legacy_dirty: List[str] = []
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    target = _entry_target(entry)
                    if target is None:
                        continue
                    key = str(target)
                    if key not in legacy_dirty and _is_dirty(target, baseline):
                        legacy_dirty.append(key)
                if legacy_dirty:
                    result["dirty"] = legacy_dirty
                    result["message"] = (
                        "以下文件在安全快照之后被修改过，直接回滚会丢失这些修改：\n"
                        + "\n".join(legacy_dirty)
                    )
                    return result

            # 阶段③进度分母 = 预扫描脏文件数 + force 项数（与阶段②独立定标）
            force_count = 0
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                if _policy_for(_entry_target(entry), file_policies, default_policy) == "force":
                    force_count += 1
            stage_total = len(prescan_list) + force_count
            throttle = _ProgressThrottle(progress_cb)
            done_stage = 0

            def _tick() -> None:
                nonlocal done_stage
                if stage_total <= 0:
                    return
                done_stage = min(done_stage + 1, stage_total)
                throttle.report(done_stage, stage_total, stage="restore")

            restored = 0
            removed = 0
            failed = 0
            skipped = 0
            conflicts: List[Dict[str, Any]] = []
            cancelled = False

            for entry in reversed(entries):
                # 取消只在文件边界生效，绝不中断单个文件的写入过程
                if _is_cancelled(cancel_flag):
                    cancelled = True
                    break
                if not isinstance(entry, dict):
                    failed += 1
                    continue
                action = str(entry.get("action", ""))
                raw_original = str(entry.get("original_path", "") or "")
                if not raw_original:
                    failed += 1
                    continue
                try:
                    original = Path(raw_original).resolve()
                except (OSError, ValueError):
                    failed += 1
                    continue
                policy = _policy_for(original, file_policies, default_policy)

                if action == "create":
                    # 回滚会删除该新建文件；同样在锁内完成脏检测与删除
                    try:
                        with _file_lock("file:" + str(original)):
                            if not original.is_file():
                                _tick()
                                continue
                            if policy == "skip":
                                skipped += 1
                                _tick()
                                continue
                            dirty_now = baseline_enabled and _is_dirty(original, baseline)
                            if dirty_now and policy != "force":
                                conflicts.append(_conflict_record(original, prescan_map))
                                _tick()
                                continue
                            original.unlink()
                            removed += 1
                            _tick()
                    except RollbackLockTimeout:
                        failed += 1
                    except OSError:
                        failed += 1
                    continue

                raw_backup = str(entry.get("backup_path", "") or "")
                if not raw_backup:
                    failed += 1
                    continue
                try:
                    backup = Path(raw_backup).resolve()
                except (OSError, ValueError):
                    failed += 1
                    continue

                try:
                    if not backup.is_file():
                        failed += 1
                        continue
                    # 锁内原子完成：脏检测 → 逐文件策略 → 流式写临时文件 → 校验 → 原子替换
                    with _file_lock("file:" + str(original)):
                        if policy == "skip":
                            skipped += 1
                            _tick()
                            continue
                        dirty_now = baseline_enabled and _is_dirty(original, baseline)
                        if dirty_now and policy != "force":
                            conflicts.append(_conflict_record(original, prescan_map))
                            _tick()
                            continue
                        original.parent.mkdir(parents=True, exist_ok=True)
                        temp_path = original.parent / f".tmp_rollback_{uuid.uuid4().hex}"
                        try:
                            # 边写边算：绝不事后重新读取目标文件计算哈希
                            actual_hash = _stream_copy_and_hash(backup, temp_path)
                            expected_hash = expected_hashes.get(str(original), "")
                            if expected_hash and actual_hash != expected_hash:
                                # 校验失败：不替换原文件，删除临时文件，原文件天然保留
                                conflicts.append(_conflict_record(
                                    original, prescan_map, reason="hash_mismatch"
                                ))
                                _LOGGER.warning(
                                    "回滚哈希校验失败，已保留原文件：%s", str(original)
                                )
                                _tick()
                                continue
                            # Windows 下目标文件可能被编辑器/预览程序占用，短暂退避重试
                            replaced = False
                            for attempt in range(3):
                                try:
                                    os.replace(str(temp_path), str(original))
                                    replaced = True
                                    break
                                except PermissionError:
                                    time.sleep(0.1 * (attempt + 1))
                            if not replaced:
                                # 3 次均被占用：保留原文件，交给 finally 清理临时文件
                                conflicts.append(_conflict_record(
                                    original, prescan_map, reason="locked"
                                ))
                                _LOGGER.warning(
                                    "回滚替换失败（文件被占用），已保留原文件：%s",
                                    str(original),
                                )
                                _tick()
                                continue
                            _fsync_dir(original.parent)
                            restored += 1
                            try:
                                st = backup.stat()
                                os.utime(str(original), (st.st_atime, st.st_mtime))
                            except OSError:
                                pass
                            _tick()
                        finally:
                            try:
                                if temp_path.exists():
                                    temp_path.unlink()
                            except OSError:
                                pass
                except RollbackLockTimeout:
                    failed += 1
                except OSError:
                    failed += 1

            throttle.report(stage_total, stage_total, force=True, stage="restore")
            result["restored"] = restored
            result["removed"] = removed
            result["failed"] = failed
            result["skipped"] = skipped
            result["cancelled"] = cancelled
            result["conflicts"] = conflicts
            result["conflict_files"] = [item.get("path", "") for item in conflicts]
            result["dirty"] = [
                item.get("path", "") for item in conflicts
                if item.get("reason") == "dirty"
            ]

            if cancelled:
                # 取消不是失败：已完成文件保持已回滚状态
                result["success"] = failed == 0
                result["message"] = (
                    f"已取消：恢复 {restored} 个后停止，可再次撤销继续"
                )
                return result

            result["success"] = failed == 0 and not conflicts
            if result["success"]:
                text = f"已回滚：恢复 {restored} 个文件，删除 {removed} 个新建文件"
                if skipped:
                    text += f"，跳过 {skipped} 个被手动修改的文件"
                if legacy_mode and default_policy == "force" and prescan_list:
                    text += (
                        "\n\n以下文件已被强制覆盖，手动修改已丢失：\n"
                        + "\n".join(
                            str(item.get("absolute_path", ""))
                            for item in prescan_list if isinstance(item, dict)
                        )
                    )
                elif legacy_mode and default_policy == "skip" and skipped:
                    text += (
                        "\n\n以下文件因被手动修改而跳过回滚：\n"
                        + "\n".join(
                            str(item.get("absolute_path", ""))
                            for item in prescan_list if isinstance(item, dict)
                        )
                    )
                result["message"] = text
            else:
                dirty_conflicts = [
                    item.get("path", "") for item in conflicts
                    if item.get("reason") == "dirty"
                ]
                if dirty_conflicts:
                    result["message"] = (
                        f"回滚已停止：{len(dirty_conflicts)} 个文件在确认期间被修改，"
                        "已保留你的最新版本：\n" + "\n".join(dirty_conflicts)
                    )
                elif conflicts:
                    result["message"] = (
                        f"回滚未完成：{len(conflicts)} 个文件校验或替换失败，"
                        "原文件已保留：\n"
                        + "\n".join(str(item.get("path", "")) for item in conflicts)
                    )
                else:
                    result["message"] = (
                        f"回滚部分完成：恢复 {restored} 个，删除 {removed} 个，"
                        f"跳过 {skipped} 个，{failed} 个失败（备份可能已被清理）"
                    )
            return result
    except RollbackLockTimeout as exc:
        result["message"] = f"另一个回滚操作正在进行，请稍后重试（{exc}）"
        return result
