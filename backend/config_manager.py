"""
文件同步工具 v7.8.0 - 配置管理器
负责配置文件的加载、保存和版本升级

v7.5 新增：
- 日期过滤（按文件修改日期筛选）
- 扩展名过滤（与日期过滤 AND 关系）
- 任务导入导出（JSON 配置文件跨电脑迁移）
- 配置存储路径自定义（默认 %APPDATA%/FileSyncTool/）
"""

import contextlib
import os
import copy
import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Any, Optional, Set, Tuple

from .platform_utils import get_default_config_dir, get_app_root_dir
from .file_utils import delete_dir_contents, rollback_copied_files


# v7.7.1 安全变更：同步后动作仅允许内置安全动作，禁止任意命令
POST_SYNC_ACTIONS = ("none", "notify", "shutdown")
_WARNED_LEGACY_TASKS: Set[str] = set()

# 文件锁超时（秒）：配置写入 5 秒，迁移 10 秒；超时抛 LockTimeoutError
CONFIG_LOCK_TIMEOUT = 5.0
MIGRATION_LOCK_TIMEOUT = 10.0


def normalize_post_sync_action(value: Any) -> str:
    """把任务中的 post_sync_action 归一化为合法值，非法/缺失一律回退 none。"""
    value = str(value or "").strip().lower()
    return value if value in POST_SYNC_ACTIONS else "none"


def sanitize_task_dict(task: Any) -> Any:
    """
    兼容并清洗单个任务字典（v7.7.1）。

    - 旧版 post_sync_command 字段：直接丢弃并记录一次警告，绝不执行；
    - 缺失/非法的 post_sync_action：归一化为 none；
    - 其他字段原样保留，缺失或多余字段都不会抛异常。
    """
    if not isinstance(task, dict):
        return task

    if "post_sync_command" in task:
        task.pop("post_sync_command", None)
        task_key = str(task.get("id") or task.get("name") or "")
        if task_key not in _WARNED_LEGACY_TASKS:
            _WARNED_LEGACY_TASKS.add(task_key)
            print(
                f"⚠️ 任务「{task.get('name', '未命名任务')}」的旧字段 "
                "post_sync_command 已移除：v7.7.1 起不再执行用户自定义命令"
            )

    task["post_sync_action"] = normalize_post_sync_action(task.get("post_sync_action"))
    # v7.8.0: 隐藏文件同步开关，旧任务缺失时静默补 False
    task["sync_hidden_files"] = bool(task.get("sync_hidden_files", False))
    return task


def sanitize_config_tasks(config: Any) -> Any:
    """清洗配置中的任务列表（加载层兼容入口）。"""
    if not isinstance(config, dict):
        return config
    tasks = config.get("tasks")
    if isinstance(tasks, list):
        config["tasks"] = [sanitize_task_dict(t) for t in tasks]

    # 打断任务中嵌套的 task_config 同样清理旧命令字段
    interrupted = config.get("interrupted_tasks")
    if isinstance(interrupted, list):
        for item in interrupted:
            if isinstance(item, dict) and isinstance(item.get("task_config"), dict):
                sanitize_task_dict(item["task_config"])
    return config


class ConfigCorruptError(RuntimeError):
    """配置文件损坏且无法从备份恢复时抛出，避免静默重置为空配置。"""


class ConfigFileMissingError(RuntimeError):
    """settings.json / tasks.json 缺失（且一次性迁移阶段已结束）时抛出。

    迁移只在 ConfigManager.__init__ 执行一次；此后的加载绝不重复触发迁移，
    避免 tasks.json 被误删时反复扫描、卡顿或把旧快照又迁回来。
    """


class LockTimeoutError(RuntimeError):
    """获取文件锁超时：其他进程正在写入配置或执行迁移。"""


class ConfigManager:
    """配置管理器：处理配置文件的读写和版本升级"""
    
    # 配置 schema 版本（与 APP_VERSION 无关，见 AGENTS.md）
    CURRENT_VERSION = "7.7"
    # v2 拆分存储版本：settings.json + tasks.json
    CONFIG_VERSION = 2
    SETTINGS_FILE_NAME = "settings.json"
    TASKS_FILE_NAME = "tasks.json"
    # 两类锁文件互不嵌套：config.lock 只保护配置文件写入，migration.lock 只保护迁移
    LOCK_FILE_NAME = "config.lock"
    MIGRATION_LOCK_NAME = "migration.lock"
    # 旧单文件（v1，保留不动作为降级兼容快照）
    CONFIG_FILE_NAME = "sync_config_v7_5.json"
    # 旧单文件的手工改名别名（部分用户/文档会写成 config.json）
    LEGACY_ALIAS_FILE_NAME = "config.json"
    OLD_CONFIG_FILE_NAME = "sync_config_v7_3.json"
    BACKUP_SUFFIX = ".bak"
    # 配置路径指针文件（存储在默认目录，指向自定义配置目录）
    CONFIG_PATH_POINTER = "config_path.json"
    
    # 默认配置
    DEFAULT_CONFIG = {
        "version": "7.7",
        "tasks": [],
        "settings": {
            "language": "zh",
            "scan_workers": 4,
            "sync_workers": 2,
            "recycle_limit_mb": 5120,
            "recycle_limit_gb": 5.0,
            "sync_delete_default": False,
            "theme": "dark",
            "auto_check_updates": True,
            "life_protection_enabled": True,
            "usb_level": "auto",
            "protection_strength": "balanced",
            "chunk_size_mb": 8,
            "auto_shutdown_enabled": False,
            "auto_shutdown_delay": 60,
            "prevent_sleep_during_sync": True,
            "user_translations_dir": "",
            # v7.8.0: 新建任务默认是否同步隐藏文件（以 . 开头的项），默认关闭
            "default_sync_hidden_files": False,
            # v7.7: 插入 U 盘时自动同步总开关 / 上次更新检查时间（UTC ISO）
            "usb_auto_sync_enabled": True,
            "last_update_check": "",
        },
        "recent_paths": [],
        "interrupted_tasks": [],
        "deleted_files": [],
        "sync_history": []
    }
    
    def __init__(self, config_dir: Optional[str] = None):
        """
        初始化配置管理器
        
        Args:
            config_dir: 配置文件目录，默认使用跨平台用户配置目录
                        (Windows: %APPDATA%/FileSyncTool,
                         macOS: ~/Library/Application Support/FileSyncTool,
                         Linux: ~/.config/filesynctool)
                        若默认目录下存在 config_path.json 指针文件，
                        则从该文件读取自定义配置目录。
        """
        # 先确定默认配置目录
        default_dir = Path(get_default_config_dir())
        default_dir.mkdir(parents=True, exist_ok=True)
        
        # 检查是否存在自定义配置路径指针文件
        custom_dir = self._read_config_path_pointer(default_dir)
        if custom_dir:
            config_dir = str(custom_dir)
        elif config_dir is None:
            config_dir = str(default_dir)
        
        self.config_dir = Path(config_dir)
        # v2：config_file 仍指向旧单文件，仅用于迁移读取与降级兼容，不再写入
        self.config_file = self.config_dir / self.CONFIG_FILE_NAME
        self.settings_file = self.config_dir / self.SETTINGS_FILE_NAME
        self.tasks_file = self.config_dir / self.TASKS_FILE_NAME
        # 迁移只在构造阶段执行一次（后续 load_config 不再触发）
        self._migration_done = False
        # 旧单文件是否被旧版本改过（降级期间），供 GUI 提示是否重新迁移
        self.legacy_config_newer = False
        
        # 确保配置目录存在
        self.config_dir.mkdir(parents=True, exist_ok=True)
        
        # 从旧位置迁移配置文件（兼容 v7.2/v7.3 打包前的 data/ 目录）
        self._migrate_from_old_location()
        
        # v2：检测 / 一次性迁移到 settings.json + tasks.json
        self._ensure_split_config()
        self._migration_done = True
        
        # 加载配置（拆分文件）
        self.config = self.load_config()
    
    @staticmethod
    def _read_config_path_pointer(default_dir: Path) -> Optional[Path]:
        """
        读取配置路径指针文件，获取自定义配置目录。
        
        Args:
            default_dir: 默认配置目录
            
        Returns:
            自定义配置目录 Path，若不存在或无效则返回 None
        """
        pointer_file = default_dir / ConfigManager.CONFIG_PATH_POINTER
        if not pointer_file.exists():
            return None
        try:
            with open(pointer_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
            custom_path = data.get("config_dir")
            if custom_path and os.path.isdir(custom_path):
                return Path(custom_path)
        except Exception:
            pass
        return None
    
    @staticmethod
    def _write_config_path_pointer(default_dir: Path, custom_dir: str):
        """
        写入配置路径指针文件。
        
        Args:
            default_dir: 默认配置目录
            custom_dir: 自定义配置目录
        """
        try:
            default_dir.mkdir(parents=True, exist_ok=True)
            pointer_file = default_dir / ConfigManager.CONFIG_PATH_POINTER
            with open(pointer_file, 'w', encoding='utf-8') as f:
                json.dump({"config_dir": str(custom_dir)}, f, ensure_ascii=False, indent=2)
            return True
        except Exception:
            return False
    
    @staticmethod
    def _remove_config_path_pointer(default_dir: Path):
        """移除配置路径指针文件，恢复使用默认目录。"""
        try:
            pointer_file = default_dir / ConfigManager.CONFIG_PATH_POINTER
            if pointer_file.exists():
                pointer_file.unlink()
            return True
        except Exception:
            return False
    
    def _migrate_from_old_location(self):
        """
        从旧的 data/ 目录迁移配置文件到新的用户配置目录
        
        如果新位置尚无配置文件，但旧的 data/ 目录中存在配置，
        则复制过来以保留用户数据。
        """
        if self.config_file.exists():
            return  # 新位置已有配置，无需迁移
        
        # 旧的 data/ 目录（程序根目录下）
        old_data_dir = get_app_root_dir() / "data"
        
        # 优先查找当前版本配置文件
        old_config = old_data_dir / self.CONFIG_FILE_NAME
        if old_config.exists():
            try:
                shutil.copy2(str(old_config), str(self.config_file))
                print(f"已迁移配置文件: {old_config} -> {self.config_file}")
                return
            except Exception as e:
                print(f"迁移配置文件失败: {e}")
        
        # 查找旧版本配置文件（sync_config_v7_2.json 等）
        if old_data_dir.exists():
            for old_file in old_data_dir.glob("sync_config_v7*.json"):
                if not old_file.name.endswith(".bak"):
                    try:
                        shutil.copy2(str(old_file), str(self.config_file))
                        print(f"已迁移旧版配置文件: {old_file} -> {self.config_file}")
                        return
                    except Exception as e:
                        print(f"迁移旧版配置文件失败: {e}")

    # ===================== v2：拆分存储与一次性迁移 =====================

    def _legacy_config_path(self) -> Optional[Path]:
        """返回仍存在的旧单文件：优先 sync_config_v7_5.json，其次 config.json，
        最后回退到目录中最新的 sync_config_v7*.json（兼容只残留 v7_3 等旧文件）。"""
        for name in (self.CONFIG_FILE_NAME, self.LEGACY_ALIAS_FILE_NAME):
            path = self.config_dir / name
            if path.is_file():
                return path
        candidates = [
            path
            for path in self.config_dir.glob("sync_config_v7*.json")
            if path.is_file() and not path.name.endswith(".bak")
        ]
        if not candidates:
            return None
        try:
            return max(candidates, key=lambda p: p.stat().st_mtime)
        except OSError:
            return candidates[0]

    @contextlib.contextmanager
    def _file_lock(self, name: str, timeout: float, label: str):
        """portalocker OS 级文件锁；超时/失败统一转成 LockTimeoutError。

        进程被强杀时由操作系统自动释放（Windows LockFileEx / POSIX fcntl），
        不会留下死锁。
        """
        import portalocker

        try:
            with portalocker.Lock(str(self.config_dir / name), timeout=timeout):
                yield
        except portalocker.exceptions.LockException as exc:
            raise LockTimeoutError(
                f"等待{label}超时（{timeout:g} 秒），可能有其他进程正在操作配置"
            ) from exc

    def config_lock(self):
        """配置写入锁（config.lock，5 秒超时）。"""
        return self._file_lock(self.LOCK_FILE_NAME, CONFIG_LOCK_TIMEOUT, "配置写入锁")

    def migration_lock(self):
        """配置迁移锁（migration.lock，10 秒超时，与 config.lock 分离）。"""
        return self._file_lock(
            self.MIGRATION_LOCK_NAME, MIGRATION_LOCK_TIMEOUT, "配置迁移锁"
        )

    def _ensure_split_config(self) -> None:
        """构造阶段的一次性检测：已拆分则直接加载，否则从旧单文件迁移。"""
        settings_exists = self.settings_file.exists()
        tasks_exists = self.tasks_file.exists()
        if settings_exists and tasks_exists:
            # 降级期间旧版本可能改过旧单文件 → 记录以便 GUI 提示是否重新迁移
            self.legacy_config_newer = self._is_legacy_newer()
            return

        if settings_exists and not tasks_exists:
            # settings.json 是迁移最后写入的文件：它存在而 tasks 缺失，说明迁移
            # 早就完成、tasks.json 是被误删的 → 交给 load_config 抛错，绝不重复迁移
            return

        # 两者都不存在 → 首次运行；仅 tasks.json 存在 → 上次迁移写到一半中断，可安全重试
        legacy = self._legacy_config_path()
        if legacy is None:
            if settings_exists or tasks_exists:
                return
            self._initialize_split_config()
            return
        self._migrate_v1_to_v2(legacy)

    def _is_legacy_newer(self) -> bool:
        """旧单文件修改时间是否晚于拆分文件（降级期间被旧版本改过）。"""
        legacy = self._legacy_config_path()
        if legacy is None:
            return False
        try:
            legacy_mtime = legacy.stat().st_mtime
            split_mtime = min(
                self.settings_file.stat().st_mtime,
                self.tasks_file.stat().st_mtime,
            )
            return legacy_mtime > split_mtime + 1
        except OSError:
            return False

    def _initialize_split_config(self) -> None:
        """首次运行：直接生成默认的 settings.json + tasks.json。"""
        config = copy.deepcopy(self.DEFAULT_CONFIG)
        try:
            from .platform_utils import detect_system_language

            config["settings"]["language"] = detect_system_language()
        except Exception:  # noqa: BLE001
            pass
        # 首次写入同样走配置写锁（此时未持有迁移锁，不存在嵌套）
        with self.config_lock():
            self._save_config_unlocked(config)

    def _normalize_tasks_for_storage(self, tasks) -> List[Dict]:
        """迁移时清洗任务：旧命令字段丢弃 + 可选字段补齐默认值。"""
        try:
            from .task_manager import normalize_task_fields
        except Exception:  # noqa: BLE001
            normalize_task_fields = None
        result: List[Dict] = []
        for task in tasks if isinstance(tasks, list) else []:
            if not isinstance(task, dict):
                continue
            cleaned = sanitize_task_dict(copy.deepcopy(task))
            if normalize_task_fields is not None:
                normalize_task_fields(cleaned)
            result.append(cleaned)
        return result

    def _migrate_v1_to_v2(self, legacy_path: Path, *, force: bool = False,
                          backup_existing: bool = False) -> None:
        """把旧单文件迁移为 settings.json + tasks.json。

        - 只用 migration_lock()，内部调 _save_config_unlocked()，绝不调
          save_config()/save_settings()，避免 config.lock ⊂ migration.lock 嵌套；
        - 旧单文件只读，不重命名、不删除（降级兼容快照）；
        - 写入失败 → 删除本次新生成的文件后抛异常，旧配置不受影响。
        """
        pre_settings = self.settings_file.exists()
        pre_tasks = self.tasks_file.exists()
        try:
            with self.migration_lock():
                if not force and self.settings_file.exists() and self.tasks_file.exists():
                    return  # 其他入口已完成迁移
                with open(legacy_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    raise ConfigCorruptError(f"旧配置文件格式错误：{legacy_path}")

                if backup_existing:
                    for path in (self.settings_file, self.tasks_file):
                        if path.exists():
                            try:
                                shutil.copy2(
                                    str(path),
                                    str(path.with_name(path.name + self.BACKUP_SUFFIX)),
                                )
                            except OSError:
                                pass

                settings = data.get("settings")
                if not isinstance(settings, dict):
                    settings = {}
                for key, value in self.DEFAULT_CONFIG["settings"].items():
                    settings.setdefault(key, copy.deepcopy(value))

                migrated = {
                    "settings": settings,
                    "tasks": self._normalize_tasks_for_storage(data.get("tasks")),
                    "recent_paths": self._as_list(data.get("recent_paths")),
                    "interrupted_tasks": self._as_list(data.get("interrupted_tasks")),
                    "deleted_files": self._as_list(data.get("deleted_files")),
                    "sync_history": self._as_list(data.get("sync_history")),
                }
                # 无锁内部实现：失败必须抛出，由下方回滚分支清理本次新文件
                self._save_config_unlocked(migrated, raise_on_error=True)
                print(f"✅ 配置已升级为拆分存储（旧文件保留：{legacy_path.name}）")
        except LockTimeoutError:
            # 锁超时不是数据问题，原样抛给上层（GUI 弹「请稍后重试」）
            raise
        except Exception as e:
            for path, existed in (
                (self.tasks_file, pre_tasks),
                (self.settings_file, pre_settings),
            ):
                if not existed:
                    try:
                        if path.exists():
                            path.unlink()
                    except OSError:
                        pass
            raise ConfigCorruptError(
                f"配置迁移失败，已回滚（旧配置 {legacy_path.name} 未改动）：{e}"
            ) from e

    def remigrate_from_legacy(self) -> Tuple[bool, str]:
        """用户确认「以旧版本为准重新迁移」：覆盖拆分文件（先备份现有文件）。"""
        legacy = self._legacy_config_path()
        if legacy is None:
            return (False, "未找到旧配置文件，无法重新迁移")
        try:
            self._migrate_v1_to_v2(legacy, force=True, backup_existing=True)
            self.config = self.load_config()
            self.legacy_config_newer = False
            return (True, "")
        except Exception as e:  # noqa: BLE001
            return (False, str(e))

    # ===================== v2：配置导出 / 导入 =====================

    def export_config_bundle(self, zip_path: str) -> Tuple[bool, str]:
        """把 settings.json + tasks.json 打包为 zip，供跨机迁移。"""
        import zipfile

        try:
            if not (self.settings_file.exists() and self.tasks_file.exists()):
                return (False, "配置文件不完整，无法导出")
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.write(self.settings_file, self.SETTINGS_FILE_NAME)
                zf.write(self.tasks_file, self.TASKS_FILE_NAME)
            return (True, "")
        except Exception as e:  # noqa: BLE001
            return (False, str(e))

    def import_config_bundle(self, zip_path: str) -> Tuple[bool, str]:
        """导入 zip：校验两份 JSON 后原子覆盖并刷新内存（不做路径穿越解压）。"""
        import zipfile

        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                names = set(zf.namelist())
                if self.SETTINGS_FILE_NAME not in names or self.TASKS_FILE_NAME not in names:
                    return (False, "压缩包缺少 settings.json 或 tasks.json")
                settings_payload = json.loads(
                    zf.read(self.SETTINGS_FILE_NAME).decode("utf-8")
                )
                tasks_payload = json.loads(
                    zf.read(self.TASKS_FILE_NAME).decode("utf-8")
                )
            if not isinstance(settings_payload, dict) or not isinstance(tasks_payload, dict):
                return (False, "配置文件格式错误")
            if not isinstance(tasks_payload.get("tasks", []), list):
                return (False, "tasks.json 格式错误")
            self._atomic_write_json(self.settings_file, settings_payload)
            self._atomic_write_json(self.tasks_file, tasks_payload)
            self.config = self.load_config()
            return (True, "")
        except Exception as e:  # noqa: BLE001
            return (False, str(e))

    def reload(self):
        """
        从磁盘重新读取 settings.json + tasks.json 并刷新内存对象。

        与 reload_config 不同：读取失败时直接抛异常，供 GUI 在写完配置文件后
        确认内存已同步（禁止只写文件不刷内存）。
        """
        self.config = self.load_config()
        return self.config

    def reload_config(self):
        """
        从磁盘重新加载配置（用于监听子进程感知 GUI/外部对任务的增删改）

        失败时保留旧内存配置，仅打印警告，不打断长期运行的监听进程。
        """
        try:
            self.config = self.load_config()
        except Exception as e:
            print(f"重新加载配置失败: {e}")

    def load_config(self) -> Dict[str, Any]:
        """
        读取 settings.json + tasks.json 并合并为对外统一的配置字典。

        任一拆分文件缺失 → 抛 ConfigFileMissingError（迁移只在 __init__ 执行一次，
        此处绝不重复迁移）。返回结构仍含 settings / tasks / interrupted_tasks 等
        既有键，上层代码无需感知文件拆分。
        """
        if not (self.settings_file.exists() and self.tasks_file.exists()):
            missing = [
                path.name
                for path in (self.settings_file, self.tasks_file)
                if not path.exists()
            ]
            raise ConfigFileMissingError(
                "配置文件缺失：" + "、".join(missing) + f"（目录：{self.config_dir}）"
            )

        settings_payload = self._read_json_file(self.settings_file)
        tasks_payload = self._read_json_file(self.tasks_file)
        if settings_payload is None or tasks_payload is None:
            raise ConfigCorruptError(
                f"配置文件损坏且无法从备份恢复：{self.settings_file} / {self.tasks_file}"
            )

        config = copy.deepcopy(self.DEFAULT_CONFIG)
        config["version"] = self.CURRENT_VERSION

        stored_settings = settings_payload.get("settings")
        if not isinstance(stored_settings, dict):
            stored_settings = {}
        # 新增 settings 键靠默认值逐键合并（不触发版本迁移分支）
        for key, value in self.DEFAULT_CONFIG["settings"].items():
            stored_settings.setdefault(key, copy.deepcopy(value))
        config["settings"] = stored_settings

        tasks = tasks_payload.get("tasks")
        if not isinstance(tasks, list):
            tasks = []
        config["tasks"] = [task for task in tasks if isinstance(task, dict)]

        # 非任务元数据随 settings.json 持久化，保证打断任务/历史/最近删除不丢失
        for key in ("recent_paths", "interrupted_tasks", "deleted_files", "sync_history"):
            value = settings_payload.get(key)
            config[key] = value if isinstance(value, list) else []

        return sanitize_config_tasks(config)

    @staticmethod
    def _as_list(value) -> List:
        """非列表一律按空列表处理（防止损坏数据写回）。"""
        return value if isinstance(value, list) else []

    def _read_json_file(self, path: Path) -> Optional[Dict[str, Any]]:
        """读取 JSON 对象；主文件损坏时尝试 .bak，成功则原子回写主文件。"""
        for candidate in (path, path.with_name(path.name + self.BACKUP_SUFFIX)):
            try:
                with open(candidate, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            if candidate != path:
                try:
                    self._atomic_write_json(path, data)
                except Exception as e:  # noqa: BLE001
                    print(f"从备份恢复配置失败: {e}")
            return data
        return None

    def _atomic_write_json(self, path: Path, data: Dict[str, Any]) -> None:
        """临时文件 + os.replace 原子写入；写前把可解析的旧文件备份为 .bak。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        backup = path.with_name(path.name + self.BACKUP_SUFFIX)
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            if path.exists():
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        if isinstance(json.load(f), dict):
                            shutil.copy2(str(path), str(backup))
                except (OSError, ValueError):
                    pass
            os.replace(tmp, path)
        except Exception:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise
    
    def _recover_config_from_backup(self) -> Optional[Dict[str, Any]]:
        """
        主配置文件损坏时，从同级 .bak 备份恢复。

        恢复步骤：隔离损坏文件（改名 `.corrupt_<时间戳>`）→ 用备份内容原子写回主配置。

        Returns:
            恢复出的配置字典；无可用备份或备份同样损坏时返回 None
        """
        backup_file = self.config_file.parent / (
            self.config_file.name + self.BACKUP_SUFFIX
        )
        if not backup_file.exists():
            print(f"未找到配置备份文件: {backup_file}")
            return None

        try:
            with open(backup_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception as e:
            print(f"配置备份文件同样无法读取: {e}")
            return None
        if not isinstance(data, dict):
            print("配置备份文件顶层结构不是 JSON 对象")
            return None

        # 隔离损坏文件，避免后续保存把坏数据覆盖回去
        try:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            corrupt_file = self.config_file.parent / (
                self.config_file.name + f".corrupt_{stamp}"
            )
            os.replace(self.config_file, corrupt_file)
            print(f"已隔离损坏的配置文件: {corrupt_file}")
        except Exception as e:
            print(f"隔离损坏配置文件失败: {e}")

        # 用备份内容原子恢复主配置
        tmp_file = self.config_file.parent / (self.config_file.name + ".tmp")
        try:
            with open(tmp_file, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            os.replace(tmp_file, self.config_file)
            print(f"⚠️ 配置已从备份恢复: {backup_file}")
        except Exception as e:
            print(f"从备份恢复配置失败: {e}")
            try:
                if tmp_file.exists():
                    tmp_file.unlink()
            except OSError:
                pass
        return data

    def _is_config_file_valid(self) -> bool:
        """当前配置文件是否存在且为合法 JSON 对象（用于保护 .bak 不被坏数据覆盖）。"""
        if not self.config_file.exists():
            return False
        try:
            with open(self.config_file, 'r', encoding='utf-8') as f:
                return isinstance(json.load(f), dict)
        except Exception:
            return False

    def _scan_old_config_files(self) -> List[Path]:
        """
        扫描配置目录，查找所有旧版本配置文件

        Returns:
            旧版本配置文件列表
        """
        old_files = []
        
        # 扫描当前配置目录
        if self.config_dir.exists():
            for file in self.config_dir.glob("sync_config*.json"):
                if file != self.config_file and not file.name.endswith(".bak"):
                    old_files.append(file)
        
        # 扫描旧的 data/ 目录（兼容 v7.2/v7.3 打包前的配置文件位置）
        old_data_dir = get_app_root_dir() / "data"
        if old_data_dir.exists():
            for file in old_data_dir.glob("sync_config*.json"):
                if file != self.config_file and not file.name.endswith(".bak"):
                    if file not in old_files:
                        old_files.append(file)
        
        return old_files
    
    def _select_latest_old_file(self, old_files: List[Path]) -> Optional[Path]:
        """
        从旧版本配置文件中选择最新的一个
        
        Args:
            old_files: 旧版本配置文件列表
            
        Returns:
            最新的旧版本配置文件，如果无法确定则返回 None
        """
        if not old_files:
            return None
        
        version_map = {}
        for file in old_files:
            version = self._extract_version_from_filename(file.name)
            if version:
                version_map[file] = version
        
        if not version_map:
            return None
        
        # 按版本号降序排序
        sorted_files = sorted(version_map.items(), key=lambda x: x[1], reverse=True)
        return sorted_files[0][0]
    
    def _extract_version_from_filename(self, filename: str) -> Optional[str]:
        """
        从文件名中提取版本号
        
        Args:
            filename: 文件名
            
        Returns:
            版本号字符串，如果无法提取则返回 None
        """
        # 匹配模式：sync_config_vX.json 或 sync_config_vX_Y.json
        import re
        
        # 尝试匹配 sync_config_vX_Y.json 格式
        match = re.match(r'sync_config_v(\d+)(?:_(\d+))?\.json', filename)
        if match:
            major = match.group(1)
            minor = match.group(2) or "0"
            return f"{major}.{minor}"
        
        # 尝试匹配 sync_config.json（没有版本号）
        if filename == "sync_config.json":
            return "1.0"
        
        return None
    
    def _ask_user_to_upgrade(self, old_file: Path) -> bool:
        """
        提示用户是否升级旧版本配置文件
        
        Args:
            old_file: 旧版本配置文件路径
            
        Returns:
            用户是否同意升级
        """
        try:
            # 尝试使用 GUI 对话框
            import tkinter as tk
            from tkinter import messagebox
            
            root = tk.Tk()
            root.withdraw()
            
            version = self._extract_version_from_filename(old_file.name) or "未知版本"
            
            message = (
                f"检测到旧版本配置文件：\n\n"
                f"文件名：{old_file.name}\n"
                f"版本：v{version}\n\n"
                f"是否升级到 v{self.CURRENT_VERSION}？\n\n"
                f"升级后旧配置文件将被备份，不会丢失数据。"
            )
            
            result = messagebox.askyesno(
                "配置文件升级",
                message,
                icon=messagebox.QUESTION
            )
            
            return result
        except Exception:
            # 如果 GUI 失败，使用命令行提示
            version = self._extract_version_from_filename(old_file.name) or "未知版本"
            
            print(f"\n{'='*50}")
            print(f"检测到旧版本配置文件：")
            print(f"  文件名：{old_file.name}")
            print(f"  版本：v{version}")
            print(f"{'='*50}")
            
            while True:
                answer = input(f"是否升级到 v{self.CURRENT_VERSION}？(y/n): ").strip().lower()
                if answer in ['y', 'yes']:
                    return True
                elif answer in ['n', 'no']:
                    return False
                else:
                    print("请输入 y 或 n")
    
    def _upgrade_from_old_version(self, old_file: Path) -> Dict[str, Any]:
        """
        从旧版本配置文件升级到当前版本
        
        Args:
            old_file: 旧版本配置文件路径
            
        Returns:
            升级后的配置字典
        """
        try:
            # 读取旧配置
            with open(old_file, 'r', encoding='utf-8') as f:
                old_config = json.load(f)
            
            # 获取旧版本号
            old_version = old_config.get("version", self._extract_version_from_filename(old_file.name) or "1.0")
            
            print(f"正在从 v{old_version} 升级到 v{self.CURRENT_VERSION}...")
            
            # 创建新版本配置
            new_config = copy.deepcopy(self.DEFAULT_CONFIG)
            
            # 通用升级逻辑：复制所有可识别的字段
            if "recent_paths" in old_config:
                new_config["recent_paths"] = old_config["recent_paths"]
            
            if "sync_history" in old_config:
                new_config["sync_history"] = old_config["sync_history"]
            
            if "deleted_files" in old_config:
                new_config["deleted_files"] = old_config["deleted_files"]
            
            if "interrupted_tasks" in old_config:
                new_config["interrupted_tasks"] = old_config["interrupted_tasks"]
            
            # 处理任务转换
            if "saved_tasks" in old_config:
                new_config["tasks"] = self._convert_v6_tasks_to_v7(old_config["saved_tasks"])
            elif "tasks" in old_config:
                new_config["tasks"] = self._convert_old_tasks(old_config["tasks"])
            
            # 处理设置
            if "settings" in old_config:
                old_settings = old_config["settings"]
                if "language" in old_settings:
                    new_config["settings"]["language"] = old_settings["language"]
                if "max_workers" in old_settings:
                    new_config["settings"]["max_workers"] = old_settings["max_workers"]
                if "recycle_limit_mb" in old_settings:
                    new_config["settings"]["recycle_limit_mb"] = old_settings["recycle_limit_mb"]
                if "theme" in old_settings:
                    new_config["settings"]["theme"] = old_settings["theme"]
                if "auto_check_updates" in old_settings:
                    new_config["settings"]["auto_check_updates"] = old_settings["auto_check_updates"]
            
            # 处理顶级设置（旧版本可能没有 settings 嵌套）
            if "max_workers" in old_config and "settings" not in old_config:
                new_config["settings"]["scan_workers"] = old_config["max_workers"]
                new_config["settings"]["sync_workers"] = max(2, old_config["max_workers"] // 2)
            
            # 保存新版本配置
            self.save_config(new_config)
            
            # 备份旧配置文件
            backup_file = old_file.parent / (old_file.name + self.BACKUP_SUFFIX)
            shutil.move(str(old_file), str(backup_file))
            
            print(f"✅ 配置文件已成功升级到 v{self.CURRENT_VERSION}")
            print(f"   原配置文件已备份为: {backup_file.name}")
            
            return new_config
            
        except Exception as e:
            print(f"配置升级失败: {e}")
            return copy.deepcopy(self.DEFAULT_CONFIG)
    
    def _convert_old_tasks(self, old_tasks: List[Dict]) -> List[Dict]:
        """
        将旧版本任务格式转换为当前格式
        
        Args:
            old_tasks: 旧版本任务列表
            
        Returns:
            转换后的任务列表
        """
        new_tasks = []
        
        for task in old_tasks:
            new_task = task.copy()
            
            # 处理字段重命名
            if "run_mode" in new_task and "mode" not in new_task:
                new_task["mode"] = new_task.pop("run_mode")
            
            # 处理多线程字段拆分（兼容旧格式）
            if "use_multithreading" in new_task:
                use_multi = new_task["use_multithreading"]
                if "use_multithreading_scan" not in new_task:
                    new_task["use_multithreading_scan"] = use_multi
                if "use_multithreading_copy" not in new_task:
                    new_task["use_multithreading_copy"] = False
            
            new_tasks.append(new_task)
        
        return new_tasks
    
    def _upgrade_from_v6(self, old_config_file: Path) -> Dict[str, Any]:
        """
        从 v6 配置文件升级到 v7
        
        Args:
            old_config_file: v6 配置文件路径
            
        Returns:
            升级后的 v7 配置字典
        """
        try:
            # 读取 v6 配置
            with open(old_config_file, 'r', encoding='utf-8') as f:
                v6_config = json.load(f)
            
            # 创建 v7 配置
            v7_config = copy.deepcopy(self.DEFAULT_CONFIG)
            
            # 转换 recent_paths
            if "recent_paths" in v6_config:
                v7_config["recent_paths"] = v6_config["recent_paths"]
            
            # 转换 saved_tasks → tasks
            if "saved_tasks" in v6_config:
                v7_config["tasks"] = self._convert_v6_tasks_to_v7(v6_config["saved_tasks"])
            
            # 转换 sync_history
            if "sync_history" in v6_config:
                v7_config["sync_history"] = v6_config["sync_history"]
            
            # 转换 settings
            if "max_workers" in v6_config:
                v7_config["settings"]["scan_workers"] = v6_config["max_workers"]
                v7_config["settings"]["sync_workers"] = max(2, v6_config["max_workers"] // 2)
            
            # 保存 v7 配置
            self.save_config(v7_config)
            
            # 重命名 v6 配置文件为备份
            backup_file = old_config_file.parent / (old_config_file.name + self.BACKUP_SUFFIX)
            shutil.move(str(old_config_file), str(backup_file))
            
            print(f"✅ 配置文件已成功升级到 v7.0")
            print(f"   原配置文件已备份为: {backup_file.name}")
            
            return v7_config
            
        except Exception as e:
            print(f"配置升级失败: {e}")
            return copy.deepcopy(self.DEFAULT_CONFIG)
    
    def _convert_v6_tasks_to_v7(self, v6_tasks: List[Dict]) -> List[Dict]:
        """
        将 v6 任务格式转换为 v7 格式
        
        Args:
            v6_tasks: v6 任务列表
            
        Returns:
            v7 任务列表
        """
        v7_tasks = []
        
        for v6_task in v6_tasks:
            # 创建 v7 任务
            v7_task = {
                "id": self._generate_uuid(),
                "name": v6_task.get("name", "未命名任务"),
                "source": v6_task.get("source", ""),
                "target": v6_task.get("target", ""),
                "mode": v6_task.get("mode", "fast"),
                "sync_direction": "both",  # v6 默认双向同步
                "folders": v6_task.get("selected_folders", []),
                "default_strategy": v6_task.get("default_strategy", "conservative"),
                "folder_strategies": v6_task.get("folder_strategies", {}),
                "root_included": v6_task.get("root_included", False),
                "root_strategy": v6_task.get("root_strategy", "conservative"),
                "created_at": v6_task.get("created", datetime.now().strftime("%Y-%m-%dT%H:%M:%S")),
                "last_used": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
                "status": "active"
            }
            
            v7_tasks.append(v7_task)
        
        return v7_tasks
    
    def _upgrade_config(self, old_config: Dict) -> Dict:
        """
        升级旧版本配置到当前版本
        
        Args:
            old_config: 旧版本配置
            
        Returns:
            升级后的配置
        """
        version = old_config.get("version", "unknown")
        
        if version.startswith("6"):
            return self._upgrade_from_v6_dict(old_config)
        elif version == "7.0":
            return self._upgrade_from_v7_0(old_config)
        elif version == "7.1":
            return self._upgrade_from_v7_1(old_config)
        elif version == "7.2":
            return self._upgrade_from_v7_2(old_config)
        elif version == "7.3":
            return self._upgrade_from_v7_3(old_config)
        elif version in ("7.4", "7.5", "7.6", "7.7"):
            # v7.4 起配置结构向后兼容，仅刷新版本号
            upgraded = old_config.copy()
            upgraded["version"] = self.CURRENT_VERSION
            return upgraded
        
        # 未知版本，使用默认配置
        return copy.deepcopy(self.DEFAULT_CONFIG)
    
    def _upgrade_from_v7_0(self, v7_0_config: Dict) -> Dict:
        """
        从 v7.0 配置升级到 v7.3
        
        Args:
            v7_0_config: v7.0 配置字典
            
        Returns:
            升级后的 v7.3 配置字典
        """
        v7_3_config = copy.deepcopy(self.DEFAULT_CONFIG)
        
        # 复制所有现有配置
        for key, value in v7_0_config.items():
            if key != "version":
                v7_3_config[key] = value
        
        # 确保 settings 包含新配置项
        if "settings" not in v7_3_config:
            v7_3_config["settings"] = {}
        
        settings = v7_3_config["settings"]
        default_settings = self.DEFAULT_CONFIG["settings"]
        
        # 添加新的配置项（如果不存在）
        settings.setdefault("life_protection_enabled", default_settings["life_protection_enabled"])
        settings.setdefault("usb_level", default_settings["usb_level"])
        settings.setdefault("protection_strength", default_settings["protection_strength"])
        
        # 将 max_workers 拆分为 scan_workers 和 sync_workers
        if "max_workers" in settings and "scan_workers" not in settings:
            settings["scan_workers"] = settings["max_workers"]
        if "max_workers" in settings and "sync_workers" not in settings:
            settings["sync_workers"] = max(2, settings["max_workers"] // 2)
        
        settings.setdefault("scan_workers", default_settings["scan_workers"])
        settings.setdefault("sync_workers", default_settings["sync_workers"])
        
        # 添加 v7.2 新配置项
        settings.setdefault("recycle_limit_gb", default_settings["recycle_limit_gb"])
        settings.setdefault("sync_delete_default", default_settings["sync_delete_default"])
        
        # 添加 v7.3 新配置项
        settings.setdefault("chunk_size_mb", default_settings["chunk_size_mb"])
        
        v7_3_config["settings"] = settings
        v7_3_config["version"] = self.CURRENT_VERSION
        
        return v7_3_config
    
    def _upgrade_from_v7_1(self, v7_1_config: Dict) -> Dict:
        """
        从 v7.1 配置升级到 v7.3
        
        Args:
            v7_1_config: v7.1 配置字典
            
        Returns:
            升级后的 v7.3 配置字典
        """
        v7_3_config = copy.deepcopy(self.DEFAULT_CONFIG)
        
        # 复制所有现有配置
        for key, value in v7_1_config.items():
            if key != "version":
                v7_3_config[key] = value
        
        # 确保 settings 包含新配置项
        if "settings" not in v7_3_config:
            v7_3_config["settings"] = {}
        
        settings = v7_3_config["settings"]
        default_settings = self.DEFAULT_CONFIG["settings"]
        
        # 添加 v7.2 新配置项（如果不存在）
        settings.setdefault("recycle_limit_gb", default_settings["recycle_limit_gb"])
        settings.setdefault("sync_delete_default", default_settings["sync_delete_default"])
        
        # 如果存在旧的 recycle_limit_mb，转换为 recycle_limit_gb
        if "recycle_limit_mb" in settings and "recycle_limit_gb" not in settings:
            settings["recycle_limit_gb"] = settings["recycle_limit_mb"] / 1024
        
        # 添加 v7.3 新配置项
        settings.setdefault("chunk_size_mb", default_settings["chunk_size_mb"])
        
        v7_3_config["settings"] = settings
        v7_3_config["version"] = self.CURRENT_VERSION
        
        return v7_3_config
    
    def _upgrade_from_v7_2(self, v7_2_config: Dict) -> Dict:
        """
        从 v7.2 配置升级到 v7.5
        
        v7.3 新增 chunk_size_mb 配置项（分块复制块大小，默认 8MB）
        
        Args:
            v7_2_config: v7.2 配置字典
            
        Returns:
            升级后的 v7.5 配置字典
        """
        v7_5_config = copy.deepcopy(self.DEFAULT_CONFIG)
        
        # 复制所有现有配置
        for key, value in v7_2_config.items():
            if key != "version":
                v7_5_config[key] = value
        
        # 确保 settings 包含新配置项
        if "settings" not in v7_5_config:
            v7_5_config["settings"] = {}
        
        settings = v7_5_config["settings"]
        default_settings = self.DEFAULT_CONFIG["settings"]
        
        # 添加 v7.3 新配置项
        settings.setdefault("chunk_size_mb", default_settings["chunk_size_mb"])
        
        v7_5_config["settings"] = settings
        v7_5_config["version"] = self.CURRENT_VERSION
        
        return v7_5_config
    
    def _upgrade_from_v7_3(self, v7_3_config: Dict) -> Dict:
        """
        从 v7.3 配置升级到 v7.5
        
        v7.5 新增日期过滤、扩展名过滤配置项（默认关闭，向后兼容）
        
        Args:
            v7_3_config: v7.3 配置字典
            
        Returns:
            升级后的 v7.5 配置字典
        """
        v7_5_config = copy.deepcopy(self.DEFAULT_CONFIG)
        
        # 复制所有现有配置
        for key, value in v7_3_config.items():
            if key != "version":
                v7_5_config[key] = value
        
        # 确保 settings 包含新配置项
        if "settings" not in v7_5_config:
            v7_5_config["settings"] = {}
        
        settings = v7_5_config["settings"]
        
        v7_5_config["settings"] = settings
        v7_5_config["version"] = self.CURRENT_VERSION
        
        # 保存升级后的配置
        self.save_config(v7_5_config)
        
        return v7_5_config
    
    def _upgrade_from_v6_dict(self, v6_config: Dict) -> Dict:
        """
        从 v6 配置字典升级（不涉及文件操作）
        
        Args:
            v6_config: v6 配置字典
            
        Returns:
            v7.1 配置字典
        """
        v7_config = copy.deepcopy(self.DEFAULT_CONFIG)
        
        # 转换各个字段
        if "recent_paths" in v6_config:
            v7_config["recent_paths"] = v6_config["recent_paths"]
        
        if "saved_tasks" in v6_config:
            v7_config["tasks"] = self._convert_v6_tasks_to_v7(v6_config["saved_tasks"])
        
        if "sync_history" in v6_config:
            v7_config["sync_history"] = v6_config["sync_history"]
        
        if "max_workers" in v6_config:
            v7_config["settings"]["max_workers"] = v6_config["max_workers"]
        
        v7_config["version"] = self.CURRENT_VERSION
        
        return v7_config
    
    def save_config(self, config: Optional[Dict] = None):
        """写入 settings.json + tasks.json（公开接口：先取 config.lock，5 秒超时）。"""
        with self.config_lock():
            self._save_config_unlocked(config)

    def _save_config_unlocked(self, config: Optional[Dict] = None,
                              *, raise_on_error: bool = False):
        """
        无锁实现：调用方必须已持有 config.lock（或 migration.lock）。

        - tasks 取传入 config["tasks"]，写前对每个任务做 normalize_task_fields；
        - settings 与 recent_paths / interrupted_tasks / deleted_files /
          sync_history 取传入 config，保证上层对 self.config 的修改能真正落盘；
        - 先写 tasks.json、后写 settings.json（后者作为拆分完整性标志）；
        - 绝不写旧单文件（保留为迁移前快照，供降级使用）。

        Args:
            config: 完整配置字典，默认为当前内存配置
            raise_on_error: 写入失败时是否抛出（迁移路径需要，普通保存在此吞掉）
        """
        if config is None:
            config = self.config
        if not isinstance(config, dict):
            config = {}

        tasks = config.get("tasks")
        if not isinstance(tasks, list):
            tasks = []
        # 延迟导入避免 config_manager <-> task_manager 循环依赖
        try:
            from .task_manager import normalize_task_fields
        except Exception:  # noqa: BLE001
            normalize_task_fields = None
        normalized_tasks = []
        for task in tasks:
            if not isinstance(task, dict):
                continue
            if normalize_task_fields is not None:
                normalize_task_fields(task)
            normalized_tasks.append(task)
        config["tasks"] = normalized_tasks

        settings = config.get("settings")
        if not isinstance(settings, dict):
            settings = copy.deepcopy(self.DEFAULT_CONFIG["settings"])

        settings_payload = {
            "_version": self.CONFIG_VERSION,
            # 旧版本据此判断「配置已升级」（旧版本代码需自行检测）
            "min_version": self.CONFIG_VERSION,
            "settings": settings,
            "recent_paths": self._as_list(config.get("recent_paths")),
            "interrupted_tasks": self._as_list(config.get("interrupted_tasks")),
            "deleted_files": self._as_list(config.get("deleted_files")),
            "sync_history": self._as_list(config.get("sync_history")),
        }
        tasks_payload = {
            "_version": self.CONFIG_VERSION,
            "tasks": normalized_tasks,
        }

        try:
            # 先 tasks 后 settings：settings.json 存在即代表本次写入完成
            self._atomic_write_json(self.tasks_file, tasks_payload)
            self._atomic_write_json(self.settings_file, settings_payload)
        except Exception as e:  # noqa: BLE001
            print(f"保存配置文件失败: {e}")
            if raise_on_error:
                raise

    def save_settings(self, settings: Dict):
        """公开接口：只更新设置（先取 config.lock，5 秒超时）。"""
        with self.config_lock():
            self._save_settings_unlocked(settings)

    def _save_settings_unlocked(self, settings: Dict):
        """无锁实现：调用方必须已持有 config.lock；任务列表保持不变。"""
        if not isinstance(settings, dict):
            settings = {}
        self.config["settings"] = settings
        self._save_config_unlocked(self.config)
    
    def _generate_uuid(self) -> str:
        """
        生成唯一 ID
        
        Returns:
            UUID 字符串
        """
        import uuid
        return str(uuid.uuid4())
    
    def get_tasks(self) -> List[Dict]:
        """获取所有任务"""
        return self.config.get("tasks", [])
    
    def get_task_by_id(self, task_id: str) -> Optional[Dict]:
        """根据 ID 获取任务"""
        for task in self.config.get("tasks", []):
            if task.get("id") == task_id:
                return task
        return None
    
    def get_task_by_name(self, task_name: str) -> Optional[Dict]:
        """根据名称获取任务"""
        for task in self.config.get("tasks", []):
            if task.get("name") == task_name:
                return task
        return None
    
    def get_settings(self) -> Dict:
        """获取设置"""
        settings = self.config.get("settings", {})
        if not isinstance(settings, dict):
            settings = {}
            self.config["settings"] = settings
        # v7.8.0: 旧配置缺少新增设置键时静默补齐默认值（不触发版本迁移）
        for key, value in self.DEFAULT_CONFIG["settings"].items():
            settings.setdefault(key, value)
        return settings
    
    def update_settings(self, settings: Dict):
        """更新设置（兼容旧接口，内部走 save_settings，只写 settings.json）"""
        self.save_settings(settings)
    
    def get_recent_paths(self) -> List[str]:
        """获取最近使用的路径"""
        return self.config.get("recent_paths", [])
    
    def add_recent_path(self, path: str):
        """添加最近使用的路径"""
        recent_paths = self.config.get("recent_paths", [])
        
        # 移除已存在的路径
        if path in recent_paths:
            recent_paths.remove(path)
        
        # 添加到开头
        recent_paths.insert(0, path)
        
        # 保留最近 10 个
        recent_paths = recent_paths[:10]
        
        self.config["recent_paths"] = recent_paths
        self.save_config()
    
    def get_interrupted_tasks(self) -> List[Dict]:
        """获取被打断的任务列表"""
        return self.config.get("interrupted_tasks", [])
    
    def add_interrupted_task(self, task_info: Dict):
        """添加打断任务"""
        interrupted_tasks = self.config.get("interrupted_tasks", [])
        interrupted_tasks.append(task_info)
        self.config["interrupted_tasks"] = interrupted_tasks
        self.save_config()
    
    def remove_interrupted_task(self, task_id: str):
        """移除打断任务"""
        interrupted_tasks = self.config.get("interrupted_tasks", [])
        interrupted_tasks = [t for t in interrupted_tasks if t.get("id") != task_id]
        self.config["interrupted_tasks"] = interrupted_tasks
        self.save_config()
    
    def get_deleted_files(self) -> List[Dict]:
        """获取已删除文件列表"""
        return self.config.get("deleted_files", [])
    
    def add_deleted_file(self, file_info: Dict):
        """添加已删除文件记录"""
        deleted_files = self.config.get("deleted_files", [])
        deleted_files.append(file_info)
        self.config["deleted_files"] = deleted_files
        self.save_config()
    
    def remove_deleted_file(self, file_id: str):
        """移除已删除文件记录"""
        deleted_files = self.config.get("deleted_files", [])
        deleted_files = [f for f in deleted_files if f.get("id") != file_id]
        self.config["deleted_files"] = deleted_files
        self.save_config()
    
    def clear_deleted_files(self):
        """清空已删除文件列表"""
        self.config["deleted_files"] = []
        self.save_config()
    
    def get_sync_history(self) -> List[Dict]:
        """获取同步历史"""
        return self.config.get("sync_history", [])
    
    def add_sync_history(self, history_entry: Dict):
        """添加同步历史记录"""
        sync_history = self.config.get("sync_history", [])
        sync_history.append(history_entry)
        
        # 保留最近 10 条
        sync_history = sync_history[-10:]
        
        self.config["sync_history"] = sync_history
        self.save_config()
    
    def get_language(self) -> str:
        """获取当前语言设置"""
        settings = self.get_settings()
        return settings.get("language", "zh")
    
    def set_language(self, language: str):
        """设置语言"""
        settings = self.get_settings()
        settings["language"] = language
        self.update_settings(settings)
    
    def reset_to_default(self):
        """
        仅把 settings 中的配置项恢复为默认值（只写 settings.json）。

        红线：绝不覆盖或清空用户的 tasks / interrupted_tasks /
        deleted_files / sync_history / recent_paths 等业务数据。
        写完必须 reload()，确保内存与磁盘一致（禁止只写文件不刷内存）。
        """
        self.config["version"] = self.CURRENT_VERSION
        self.config["settings"] = copy.deepcopy(
            self.DEFAULT_CONFIG.get("settings", {})
        )
        self.save_config()
        try:
            self.config = self.load_config()
        except Exception as e:  # noqa: BLE001
            print(f"恢复默认设置后重新加载失败: {e}")
    
    def get_theme(self) -> str:
        """获取主题设置"""
        settings = self.get_settings()
        return settings.get("theme", "system")
    
    def set_theme(self, theme: str):
        """设置主题"""
        settings = self.get_settings()
        settings["theme"] = theme
        self.update_settings(settings)
    
    # ===================== v7.5 新增：配置路径自定义 =====================
    
    def get_config_dir(self) -> str:
        """获取当前配置文件存储目录的绝对路径。"""
        return str(self.config_dir)
    
    def set_custom_config_dir(self, new_dir: str) -> Tuple[bool, str]:
        """
        将配置目录完整迁移到自定义目录，并写入指针文件以便下次启动识别。

        v7.6 增强：复制旧目录下全部文件（保留元数据，含 translations/、
        watchers.json、watch_logs/、.log 等）→ 验证所有 .json 可正常解析
        → 写入指针文件 → 切换内部路径变量。
        失败时回滚：删除本次已复制的文件（目录为本次新建则整目录删除），
        不留"一半迁移"状态。迁移用复制而非移动，旧目录默认保留作备份。

        Args:
            new_dir: 目标配置目录（绝对路径）

        Returns:
            (是否成功, 失败原因描述；成功时为空字符串)
        """
        try:
            new_dir_path = Path(new_dir).resolve()
        except Exception as e:
            return (False, f"无效的目标路径: {e}")

        old_dir = self.config_dir
        try:
            same = new_dir_path == old_dir.resolve()
        except Exception:
            same = str(new_dir_path) == str(old_dir)
        if same:
            return (True, "")

        created_new_dir = False
        try:
            if not new_dir_path.exists():
                new_dir_path.mkdir(parents=True, exist_ok=True)
                created_new_dir = True
            elif not new_dir_path.is_dir():
                return (False, "目标路径已存在同名文件，无法用作配置目录")
        except Exception as e:
            return (False, f"无法创建目标目录: {e}")

        # 复制前记录新路径下已存在的文件/目录（回滚时跳过）
        preexisting_files: Set[str] = set()
        preexisting_dirs: Set[str] = set()
        try:
            for p in new_dir_path.rglob("*"):
                if p.is_dir():
                    preexisting_dirs.add(str(p))
                else:
                    preexisting_files.add(str(p))
        except Exception:
            pass

        copied_files: List[str] = []
        try:
            # 逐文件复制旧目录全部内容（保留元数据）
            for src in old_dir.rglob("*"):
                if not src.is_file():
                    continue
                dst = new_dir_path / src.relative_to(old_dir)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(src), str(dst))
                copied_files.append(str(dst))
        except Exception as e:
            rollback_copied_files(
                new_dir_path, copied_files, preexisting_files, preexisting_dirs, created_new_dir
            )
            return (False, f"复制失败，已回滚: {e}")

        try:
            # 验证：新路径下所有 .json 均可正常解析（含主配置）
            for json_file in new_dir_path.rglob("*.json"):
                with open(json_file, 'r', encoding='utf-8') as f:
                    json.load(f)
        except Exception as e:
            rollback_copied_files(
                new_dir_path, copied_files, preexisting_files, preexisting_dirs, created_new_dir
            )
            return (False, f"验证失败，已回滚: {e}")

        # 写入指针文件（失败则回滚，内部路径尚未切换）
        default_dir = Path(get_default_config_dir())
        if not self._write_config_path_pointer(default_dir, str(new_dir_path)):
            rollback_copied_files(
                new_dir_path, copied_files, preexisting_files, preexisting_dirs, created_new_dir
            )
            return (False, "写入路径指针文件失败，已回滚")

        # 切换内部路径变量
        self.config_dir = new_dir_path
        self.config_file = new_dir_path / self.CONFIG_FILE_NAME
        # v2：拆分文件路径必须同步切换，否则后续读写仍指向旧目录
        self.settings_file = new_dir_path / self.SETTINGS_FILE_NAME
        self.tasks_file = new_dir_path / self.TASKS_FILE_NAME

        print(f"✅ 配置目录已迁移到: {self.config_dir}")
        return (True, "")

    def reset_config_dir_to_default(self) -> Tuple[bool, str]:
        """
        将配置目录完整迁移回默认目录，移除指针文件。

        v7.6 增强：与 set_custom_config_dir 相同的复制/验证/回滚流程。

        Returns:
            (是否成功, 失败原因描述；成功时为空字符串)
        """
        try:
            default_dir = Path(get_default_config_dir()).resolve()
        except Exception as e:
            return (False, f"无法定位默认配置目录: {e}")

        old_dir = self.config_dir
        try:
            same = default_dir == old_dir.resolve()
        except Exception:
            same = str(default_dir) == str(old_dir)

        created_new_dir = False
        if not same:
            try:
                if not default_dir.exists():
                    default_dir.mkdir(parents=True, exist_ok=True)
                    created_new_dir = True
            except Exception as e:
                return (False, f"无法创建默认配置目录: {e}")

            preexisting_files: Set[str] = set()
            preexisting_dirs: Set[str] = set()
            try:
                for p in default_dir.rglob("*"):
                    if p.is_dir():
                        preexisting_dirs.add(str(p))
                    else:
                        preexisting_files.add(str(p))
            except Exception:
                pass

            copied_files: List[str] = []
            try:
                for src in old_dir.rglob("*"):
                    if not src.is_file():
                        continue
                    dst = default_dir / src.relative_to(old_dir)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(str(src), str(dst))
                    copied_files.append(str(dst))
            except Exception as e:
                rollback_copied_files(
                    default_dir, copied_files, preexisting_files, preexisting_dirs, created_new_dir
                )
                return (False, f"复制失败，已回滚: {e}")

            try:
                for json_file in default_dir.rglob("*.json"):
                    with open(json_file, 'r', encoding='utf-8') as f:
                        json.load(f)
            except Exception as e:
                rollback_copied_files(
                    default_dir, copied_files, preexisting_files, preexisting_dirs, created_new_dir
                )
                return (False, f"验证失败，已回滚: {e}")

        # 移除指针文件（失败则回滚复制的内容）
        if not self._remove_config_path_pointer(default_dir):
            if not same:
                rollback_copied_files(
                    default_dir, copied_files, preexisting_files, preexisting_dirs, created_new_dir
                )
            return (False, "移除路径指针文件失败，已回滚")

        # 切换内部路径变量
        self.config_dir = default_dir
        self.config_file = default_dir / self.CONFIG_FILE_NAME
        # v2：拆分文件路径必须同步切换
        self.settings_file = default_dir / self.SETTINGS_FILE_NAME
        self.tasks_file = default_dir / self.TASKS_FILE_NAME

        print(f"✅ 配置目录已恢复为默认: {self.config_dir}")
        return (True, "")

    def cleanup_old_config_dir(self, old_dir: str) -> Tuple[bool, str]:
        """
        删除旧配置目录下的全部文件（迁移成功后由用户确认调用）。

        若旧目录是默认配置目录，保留 config_path.json 指针文件
        （否则下次启动将无法定位新目录）。

        Args:
            old_dir: 旧配置目录路径

        Returns:
            (是否完全成功, 失败摘要)
        """
        old_path = Path(old_dir)
        try:
            is_default_dir = old_path.resolve() == Path(get_default_config_dir()).resolve()
        except Exception:
            is_default_dir = False

        exclude_names = (self.CONFIG_PATH_POINTER,) if is_default_dir else ()
        return delete_dir_contents(old_path, exclude_names=exclude_names)