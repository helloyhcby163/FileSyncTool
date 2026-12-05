"""
文件同步工具 v7.8.0 - 首页
显示主要功能入口和最近打断的任务
"""

import customtkinter as ctk
import webbrowser
from backend.language_manager import get_font
from typing import Optional, List, Dict, Any, TYPE_CHECKING

if TYPE_CHECKING:
    from .app import FileSyncApp


# v7.7: 帮助与支持链接
GITHUB_REPO_URL = "https://github.com/helloyhcby163/FileSyncTool"
GITEE_REPO_URL = "https://gitee.com/hello-yhc/FileSyncTool"
GITHUB_ISSUES_URL = "https://github.com/helloyhcby163/FileSyncTool/issues/new"
GITEE_ISSUES_URL = "https://gitee.com/hello-yhc/FileSyncTool/issues"
RELEASES_GITHUB_URL = GITHUB_REPO_URL + "/releases"
RELEASES_GITEE_URL = GITEE_REPO_URL + "/releases"
TUTORIAL_URL = "https://www.bilibili.com/video/BV18T411z7R4/"
SUPPORT_URL = "https://afdian.com/a/helloyhc"


class HomePage(ctk.CTkFrame):
    """首页类：显示主要功能入口和最近打断的任务"""
    
    def __init__(self, master, app: "FileSyncApp"):
        """
        初始化首页
        
        Args:
            master: 父容器
            app: 主窗口实例
        """
        super().__init__(master)
        
        self.app = app
        
        # 选中的打断任务
        self.selected_interrupted_task: Optional[Dict] = None
        
        # v7.7: “你知道吗”轮播 —— 5 张可点击卡片
        self.tip_index = 0
        self._tip_after_id = None
        self._tip_builders = [
            self._build_tip_star,
            self._build_tip_coffee,
            self._build_tip_feedback,
            self._build_tip_download,
            self._build_tip_opensource,
        ]
        
        # 设置布局
        self._setup_layout()
        
        # 加载数据
        self._load_data()
    
    def _setup_layout(self):
        """设置布局"""
        # 配置网格权重
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=0, minsize=250)  # 左列固定宽度（可滚动）
        self.grid_columnconfigure(1, weight=1)  # 右列自适应
        
        # 创建左列（按钮区域）
        self._create_left_panel()
        
        # 创建右列
        self._create_right_panel()
    
    def _create_left_panel(self):
        """创建左列按钮区域（仅保留导航与场景预设，可滚动防拥挤）"""
        # 左列容器
        self.left_panel = ctk.CTkScrollableFrame(self, width=250)
        self.left_panel.grid(row=0, column=0, sticky="nsew", padx=10, pady=10)
        self.left_panel.grid_columnconfigure(0, weight=1)

        # 标题
        self.title_label = ctk.CTkLabel(
            self.left_panel,
            text=self.app.get_text("home_page"),
            font=get_font(size=20, weight="bold")
        )
        self.title_label.grid(row=0, column=0, padx=20, pady=(20, 30), sticky="w")
        
        # 文件同步按钮
        self.btn_file_sync = ctk.CTkButton(
            self.left_panel,
            text=self.app.get_text("btn_file_sync"),
            height=45,
            font=get_font(size=14),
            command=self._on_file_sync_click
        )
        self.btn_file_sync.grid(row=1, column=0, padx=20, pady=5, sticky="ew")
        
        # 正在进行的任务按钮
        self.btn_running_tasks = ctk.CTkButton(
            self.left_panel,
            text=self.app.get_text("btn_running_tasks"),
            height=45,
            font=get_font(size=14),
            command=self._on_running_tasks_click
        )
        self.btn_running_tasks.grid(row=2, column=0, padx=20, pady=5, sticky="ew")
        
        # 任务配置按钮
        self.btn_task_config = ctk.CTkButton(
            self.left_panel,
            text=self.app.get_text("btn_task_config"),
            height=45,
            font=get_font(size=14),
            command=self._on_task_config_click
        )
        self.btn_task_config.grid(row=3, column=0, padx=20, pady=5, sticky="ew")
        
        # 最近删除按钮
        self.btn_recycle = ctk.CTkButton(
            self.left_panel,
            text=self.app.get_text("btn_recycle"),
            height=45,
            font=get_font(size=14),
            command=self._on_recycle_click
        )
        self.btn_recycle.grid(row=4, column=0, padx=20, pady=5, sticky="ew")

        # v7.6: 工具包按钮（后台监听、系统菜单、导入导出、系统信息、反馈）
        self.btn_toolkit = ctk.CTkButton(
            self.left_panel,
            text=self.app.get_text("btn_toolkit", "工具包"),
            height=45,
            font=get_font(size=14),
            command=self._on_toolkit_click
        )
        self.btn_toolkit.grid(row=5, column=0, padx=20, pady=5, sticky="ew")
        
        # v7.5.1: 语言选择下拉框（动态扫描 translations 目录，替代循环切换按钮）
        self._language_options = self.app.language_manager.get_language_options()
        self.language_var = ctk.StringVar(
            value=self._get_language_display(self.app.language_manager.get_language())
        )
        self.language_combobox = ctk.CTkComboBox(
            self.left_panel,
            values=[display for _, display, _ in self._language_options],
            variable=self.language_var,
            command=self._on_language_select,
            height=45,
            font=get_font(size=14),
            dropdown_font=get_font(size=14),
            state="readonly"
        )
        self.language_combobox.grid(row=6, column=0, padx=20, pady=5, sticky="ew")
        
        # 设置按钮
        self.btn_settings = ctk.CTkButton(
            self.left_panel,
            text=self.app.get_text("btn_settings", "设置"),
            height=45,
            font=get_font(size=14),
            command=self._on_settings_click
        )
        self.btn_settings.grid(row=7, column=0, padx=20, pady=5, sticky="ew")

        # v7.7: ✨ 场景预设与 AI 配置
        self.presets_frame = ctk.CTkFrame(self.left_panel, fg_color="transparent")
        self.presets_frame.grid(row=8, column=0, padx=8, pady=(10, 0), sticky="ew")
        self.presets_frame.grid_columnconfigure(0, weight=1)

        self.presets_title = ctk.CTkLabel(
            self.presets_frame,
            text=self.app.get_text("home_presets_title", "✨ 任务场景预设与 AI 配置"),
            font=get_font(size=13, weight="bold"),
            anchor="w"
        )
        self.presets_title.grid(row=0, column=0, pady=(0, 6), sticky="w")

        # 按钮 A：使用预设（跳转新建任务页并预置一套均衡参数）
        self.btn_preset_guide = ctk.CTkButton(
            self.presets_frame,
            text=self.app.get_text(
                "home_preset_guide_btn", "不想慢慢调设置？使用预设"
            ),
            height=40,
            font=get_font(size=11),
            command=self._on_preset_guide_click,
        )
        self.btn_preset_guide.grid(row=1, column=0, pady=(0, 6), sticky="ew")

        # 按钮 B：AI 配置
        self.btn_ai_guide = ctk.CTkButton(
            self.presets_frame,
            text=self.app.get_text(
                "home_ai_guide_btn", "不想研究任务怎么配置？让 AI 帮你配置"
            ),
            height=40,
            font=get_font(size=11),
            fg_color="#6A1B9A",
            hover_color="#4A148C",
            command=self._on_ai_config_click,
        )
        self.btn_ai_guide.grid(row=2, column=0, pady=(0, 10), sticky="ew")

        # 两个具体场景预设（按钮 + 介绍文本，分层排版避免拥挤）
        self.btn_preset_usb = ctk.CTkButton(
            self.presets_frame,
            text=self.app.get_text("preset_usb_backup", "U盘极速备份"),
            height=34,
            font=get_font(size=12),
            fg_color="transparent",
            text_color=("black", "white"),
            hover_color=("gray85", "gray25"),
            border_width=1,
            border_color=("#3B8ED0", "#1F6AA5"),
            command=self._on_preset_usb_backup,
        )
        self.btn_preset_usb.grid(row=3, column=0, pady=(0, 2), sticky="ew")

        self.preset_usb_desc = ctk.CTkLabel(
            self.presets_frame,
            text=self.app.get_text(
                "preset_usb_backup_desc",
                "将电脑文件单向快速备份到 U 盘。自带安全校验，"
                "不覆盖目标端已有文件，保护 U 盘寿命。",
            ),
            font=get_font(size=11),
            text_color="gray",
            justify="left",
            anchor="w",
            wraplength=215,
        )
        self.preset_usb_desc.grid(row=4, column=0, pady=(0, 8), sticky="w")

        self.btn_preset_dual = ctk.CTkButton(
            self.presets_frame,
            text=self.app.get_text("preset_dual_sync", "双向工作同步"),
            height=34,
            font=get_font(size=12),
            fg_color="transparent",
            text_color=("black", "white"),
            hover_color=("gray85", "gray25"),
            border_width=1,
            border_color=("#3B8ED0", "#1F6AA5"),
            command=self._on_preset_dual_sync,
        )
        self.btn_preset_dual.grid(row=5, column=0, pady=(0, 2), sticky="ew")

        self.preset_dual_desc = ctk.CTkLabel(
            self.presets_frame,
            text=self.app.get_text(
                "preset_dual_sync_desc",
                "让电脑和 U 盘里的文件保持双向一致。"
                "如果两边都有修改，优先保留时间最新的版本。",
            ),
            font=get_font(size=11),
            text_color="gray",
            justify="left",
            anchor="w",
            wraplength=215,
        )
        self.preset_dual_desc.grid(row=6, column=0, pady=(0, 4), sticky="w")

        # 分隔线
        self.separator = ctk.CTkFrame(
            self.left_panel,
            height=2,
            fg_color="#4a4a4a"
        )
        self.separator.grid(row=9, column=0, padx=20, pady=12, sticky="ew")

        # 退出按钮
        self.btn_exit = ctk.CTkButton(
            self.left_panel,
            text=self.app.get_text("btn_exit", "退出"),
            height=45,
            font=get_font(size=14),
            fg_color="#d32f2f",
            hover_color="#b71c1c",
            command=self._on_exit_click
        )
        self.btn_exit.grid(row=10, column=0, padx=20, pady=5, sticky="ew")
    
    def _create_right_panel(self):
        """创建右列"""
        # 右列容器
        self.right_panel = ctk.CTkFrame(self)
        self.right_panel.grid(row=0, column=1, sticky="nsew", padx=10, pady=10)
        self.right_panel.grid_rowconfigure(0, weight=3)  # 上方（被打断的任务）
        self.right_panel.grid_rowconfigure(1, weight=2)  # 中部（最近完成的任务，约 40%）
        self.right_panel.grid_rowconfigure(2, weight=1)  # 下方（提示信息）
        self.right_panel.grid_columnconfigure(0, weight=1)
        
        # 上方：最近打断的任务列表
        self._create_interrupted_tasks_panel()

        # 中部：v7.8.0 最近完成的任务列表
        self._create_recent_tasks_panel()
        
        # 下方：提示信息区域
        self._create_tips_panel()
    
    def _create_interrupted_tasks_panel(self):
        """创建最近打断的任务列表面板"""
        # 上方容器
        self.interrupted_panel = ctk.CTkFrame(self.right_panel)
        self.interrupted_panel.grid(row=0, column=0, sticky="nsew", padx=10, pady=10)
        self.interrupted_panel.grid_rowconfigure(1, weight=1)
        self.interrupted_panel.grid_columnconfigure(0, weight=1)
        
        # 标题和搜索框容器
        self.header_frame = ctk.CTkFrame(self.interrupted_panel, fg_color="transparent")
        self.header_frame.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 5))
        self.header_frame.grid_columnconfigure(1, weight=1)
        
        # 标题
        self.interrupted_title = ctk.CTkLabel(
            self.header_frame,
            text=self.app.get_text("interrupted_tasks"),
            font=get_font(size=16, weight="bold")
        )
        self.interrupted_title.grid(row=0, column=0, padx=(0, 10), sticky="w")
        
        # 搜索框
        self.search_var = ctk.StringVar()
        self.search_entry = ctk.CTkEntry(
            self.header_frame,
            placeholder_text=self.app.get_text("search"),
            textvariable=self.search_var,
            width=200
        )
        self.search_entry.grid(row=0, column=1, sticky="e")
        self.search_entry.bind("<KeyRelease>", self._on_search_change)
        
        # 提示文本
        self.interrupted_hint = ctk.CTkLabel(
            self.interrupted_panel,
            text=self.app.get_text("interrupted_tasks_hint"),
            font=get_font(size=12),
            text_color="gray"
        )
        self.interrupted_hint.grid(row=0, column=0, padx=10, pady=(5, 5), sticky="w")
        
        # 任务列表（使用 ScrollableFrame）
        self.tasks_frame = ctk.CTkScrollableFrame(self.interrupted_panel)
        self.tasks_frame.grid(row=1, column=0, sticky="nsew", padx=10, pady=5)
        
        # 底部按钮区域
        self.button_frame = ctk.CTkFrame(self.interrupted_panel, fg_color="transparent")
        self.button_frame.grid(row=2, column=0, sticky="ew", padx=10, pady=10)
        self.button_frame.grid_columnconfigure((0, 1, 2), weight=1)
        
        # 继续同步按钮
        self.btn_continue = ctk.CTkButton(
            self.button_frame,
            text=self.app.get_text("continue_sync"),
            height=35,
            command=self._on_continue_click
        )
        self.btn_continue.grid(row=0, column=0, padx=5, sticky="ew")
        
        # 删除按钮
        self.btn_delete = ctk.CTkButton(
            self.button_frame,
            text=self.app.get_text("delete"),
            height=35,
            fg_color="red",
            hover_color="darkred",
            command=self._on_delete_click
        )
        self.btn_delete.grid(row=0, column=1, padx=5, sticky="ew")
        
        # 查看按钮
        self.btn_view = ctk.CTkButton(
            self.button_frame,
            text=self.app.get_text("view"),
            height=35,
            command=self._on_view_click
        )
        self.btn_view.grid(row=0, column=2, padx=5, sticky="ew")
    
    # ===================== v7.8.0: 最近完成的任务 =====================

    def _create_recent_tasks_panel(self):
        """创建「最近完成的任务」面板（高度约父容器 40%）"""
        self.recent_panel = ctk.CTkFrame(self.right_panel)
        self.recent_panel.grid(row=1, column=0, sticky="nsew", padx=10, pady=10)
        self.recent_panel.grid_rowconfigure(2, weight=1)
        self.recent_panel.grid_columnconfigure(0, weight=1)

        header = ctk.CTkFrame(self.recent_panel, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 5))
        header.grid_columnconfigure(1, weight=1)

        self.recent_title = ctk.CTkLabel(
            header,
            text=self.app.get_text("home_recent_tasks_title", "最近完成的任务"),
            font=get_font(size=16, weight="bold"),
        )
        self.recent_title.grid(row=0, column=0, padx=(0, 10), sticky="w")

        self.recent_search_var = ctk.StringVar()
        self.recent_search_entry = ctk.CTkEntry(
            header,
            placeholder_text=self.app.get_text("home_recent_search_placeholder", "搜索任务名…"),
            textvariable=self.recent_search_var,
            width=180,
        )
        self.recent_search_entry.grid(row=0, column=1, sticky="e", padx=(0, 8))
        self.recent_search_entry.bind("<KeyRelease>", self._on_recent_search_change)

        self.recent_clear_btn = ctk.CTkButton(
            header,
            text=self.app.get_text("home_recent_clear_btn", "清空列表"),
            width=90,
            height=28,
            font=get_font(size=12),
            command=self._on_clear_recent_click,
        )
        self.recent_clear_btn.grid(row=0, column=2, sticky="e")

        # v7.8.0: 回滚 Loading 状态（只允许主线程更新）
        self.recent_status_label = ctk.CTkLabel(
            self.recent_panel,
            text="",
            font=get_font(size=12),
            text_color="#3B8ED0",
            anchor="w",
        )
        self.recent_status_label.grid(row=1, column=0, sticky="ew", padx=20, pady=(0, 4))
        self.recent_status_label.grid_remove()

        self.recent_frame = ctk.CTkScrollableFrame(self.recent_panel)
        self.recent_frame.grid(row=2, column=0, sticky="nsew", padx=10, pady=(0, 10))

        self._recent_records: List[Dict[str, Any]] = []
        # 已展开历史记录的任务名（刷新列表后保持展开状态）
        self._recent_expanded: set = set()
        # 当前列表中的操作按钮（回滚期间统一禁用）
        self._recent_action_buttons: List[Any] = []

    def _load_recent_tasks(self):
        """加载最近完成任务记录"""
        try:
            records = self.app.recent_tasks_manager.get_records()
        except Exception:
            records = []
        self._recent_records = list(records or [])
        self._render_recent_records()

    def _render_recent_records(self):
        """按搜索词过滤并渲染记录"""
        for widget in self.recent_frame.winfo_children():
            widget.destroy()
        self._recent_action_buttons = []

        keyword = (self.recent_search_var.get() or "").strip().lower()
        records = self._recent_records
        if keyword:
            records = [
                r for r in records
                if keyword in str(r.get("task_name", "")).lower()
            ]

        if not records:
            empty = ctk.CTkLabel(
                self.recent_frame,
                text=self.app.get_text("home_recent_empty", "暂无最近完成的任务"),
                font=get_font(size=12),
                text_color="gray",
            )
            empty.pack(pady=20)
            return

        # v7.8.0: 按任务分组展示，同一任务的多条历史可展开
        groups: Dict[str, List[Dict[str, Any]]] = {}
        task_order: List[str] = []
        for record in records:
            name = str(record.get("task_name", "未命名任务"))
            if name not in groups:
                groups[name] = []
                task_order.append(name)
            groups[name].append(record)

        for name in task_order:
            self._create_recent_group(name, groups[name])

    def _create_recent_group(self, task_name: str,
                             records: List[Dict[str, Any]]):
        """创建任务分组卡片（含最新一条 + 可展开的历史版本）"""
        group = ctk.CTkFrame(self.recent_frame)
        group.pack(fill="x", pady=3, padx=3)
        group.grid_columnconfigure(0, weight=1)

        latest = records[0]
        name_label = ctk.CTkLabel(
            group,
            text=task_name,
            font=get_font(size=13, weight="bold"),
            anchor="w",
        )
        name_label.grid(row=0, column=0, padx=10, pady=(6, 0), sticky="w")

        info_text = self.app.language_manager.format_text(
            "home_recent_item_info",
            time=self._format_recent_time(str(latest.get("time", ""))),
            count=int(latest.get("file_count", 0) or 0),
        )
        info_label = ctk.CTkLabel(
            group,
            text=info_text,
            font=get_font(size=11),
            text_color="gray",
            anchor="w",
        )
        info_label.grid(row=1, column=0, padx=10, pady=(0, 6), sticky="w")

        buttons = ctk.CTkFrame(group, fg_color="transparent")
        buttons.grid(row=0, column=1, rowspan=2, padx=10, pady=6, sticky="e")

        if len(records) > 1:
            history_btn = ctk.CTkButton(
                buttons,
                text=self.app.language_manager.format_text(
                    "home_recent_history_btn", count=len(records)
                ),
                width=80,
                height=26,
                font=get_font(size=11),
                fg_color="transparent",
                text_color=("black", "white"),
                hover_color=("gray85", "gray25"),
                border_width=1,
                border_color=("gray60", "gray40"),
                command=lambda n=task_name, r=list(records): self._toggle_recent_history(n, r),
            )
            history_btn.pack(side="left", padx=(0, 6))
            self._recent_action_buttons.append(history_btn)

        undo_btn = ctk.CTkButton(
            buttons,
            text=self.app.get_text("home_recent_undo_btn", "撤销同步"),
            width=90,
            height=26,
            font=get_font(size=11),
            fg_color="transparent",
            text_color=("black", "white"),
            hover_color=("gray85", "gray25"),
            border_width=1,
            border_color=("#3B8ED0", "#1F6AA5"),
            command=lambda n=task_name, r=list(records): self._on_undo_sync_click(n, r),
        )
        undo_btn.pack(side="left")
        self._recent_action_buttons.append(undo_btn)

        if len(records) > 1 and task_name in self._recent_expanded:
            history_frame = ctk.CTkFrame(group, fg_color=("#F2F2F2", "#2B2B2B"))
            history_frame.grid(row=2, column=0, columnspan=2, sticky="ew",
                               padx=10, pady=(0, 8))
            history_frame.grid_columnconfigure(0, weight=1)
            for index, record in enumerate(records[1:], start=1):
                row = ctk.CTkFrame(history_frame, fg_color="transparent")
                row.grid(row=index - 1, column=0, sticky="ew", pady=2)
                row.grid_columnconfigure(0, weight=1)
                label = ctk.CTkLabel(
                    row,
                    text=self.app.language_manager.format_text(
                        "home_recent_version_item",
                        time=self._format_recent_time(str(record.get("time", ""))),
                        count=int(record.get("file_count", 0) or 0),
                    ),
                    font=get_font(size=11),
                    anchor="w",
                )
                label.grid(row=0, column=0, padx=8, sticky="w")
                row_undo_btn = ctk.CTkButton(
                    row,
                    text=self.app.get_text("home_recent_undo_btn", "撤销同步"),
                    width=70,
                    height=24,
                    font=get_font(size=11),
                    fg_color="transparent",
                    text_color=("black", "white"),
                    hover_color=("gray85", "gray25"),
                    border_width=1,
                    border_color="#3B8ED0",
                    command=lambda n=task_name, all_r=list(records):
                        self._on_undo_sync_click(n, all_r),
                )
                row_undo_btn.grid(row=0, column=1, padx=8, sticky="e")
                self._recent_action_buttons.append(row_undo_btn)

    def _toggle_recent_history(self, task_name: str,
                               records: List[Dict[str, Any]]):
        """展开 / 收起某任务的历史同步记录"""
        if task_name in self._recent_expanded:
            self._recent_expanded.discard(task_name)
        else:
            self._recent_expanded.add(task_name)
        self._render_recent_records()

    @staticmethod
    def _format_recent_time(raw: str) -> str:
        """把 ISO8601 时间转为本地可读格式，解析失败时原样返回"""
        try:
            from datetime import datetime
            return datetime.fromisoformat(raw).strftime("%Y-%m-%d %H:%M")
        except (ValueError, TypeError):
            return raw

    def _on_recent_search_change(self, event=None):
        """搜索框输入：实时过滤"""
        self._render_recent_records()

    def _on_clear_recent_click(self):
        """清空最近完成任务列表"""
        from tkinter import messagebox
        if not messagebox.askyesno(
            self.app.get_text("home_recent_clear_btn", "清空列表"),
            self.app.get_text("home_recent_clear_confirm", "确定清空最近完成任务列表？"),
            parent=self.app,
        ):
            return
        try:
            self.app.recent_tasks_manager.clear()
        except Exception:
            pass
        self._load_recent_tasks()

    def _on_undo_sync_click(self, task_name: str, records: List[Dict[str, Any]]):
        """撤销同步：先选择回滚版本，再二次确认，最后后台执行"""
        if not records:
            return
        selected = self._choose_rollback_version(records)
        if not selected:
            return

        from tkinter import messagebox
        time_text = self._format_recent_time(str(selected.get("time", "")))
        if not messagebox.askyesno(
            self.app.get_text("home_recent_undo_btn", "撤销同步"),
            self.app.language_manager.format_text(
                "home_recent_undo_confirm",
                task=task_name,
                time=time_text,
            ),
            parent=self.app,
        ):
            return
        self._start_rollback(selected)

    def _choose_rollback_version(
        self, records: List[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        """版本选择对话框：下拉列表默认选中最新一条"""
        dialog = ctk.CTkToplevel(self.app)
        dialog.title(self.app.get_text("home_recent_version_title", "选择回滚版本"))
        dialog.geometry("460x240")
        dialog.resizable(False, False)
        dialog.transient(self.app)

        labels = []
        for index, record in enumerate(records):
            labels.append(
                f"{index + 1}. " + self.app.language_manager.format_text(
                    "home_recent_version_item",
                    time=self._format_recent_time(str(record.get("time", ""))),
                    count=int(record.get("file_count", 0) or 0),
                )
            )

        hint = ctk.CTkLabel(
            dialog,
            text=self.app.get_text(
                "home_recent_version_hint",
                "选择要回滚到的同步版本（默认最新）：",
            ),
            font=get_font(size=12),
            anchor="w",
            justify="left",
        )
        hint.pack(fill="x", padx=20, pady=(20, 10))

        selected_var = ctk.StringVar(value=labels[0])
        option = ctk.CTkOptionMenu(
            dialog,
            values=labels,
            variable=selected_var,
            font=get_font(size=12),
            width=380,
        )
        option.pack(padx=20, pady=(0, 16))

        result: Dict[str, Any] = {"record": None}

        def confirm():
            try:
                index = labels.index(selected_var.get())
            except ValueError:
                index = 0
            result["record"] = records[index]
            dialog.destroy()

        buttons = ctk.CTkFrame(dialog, fg_color="transparent")
        buttons.pack(pady=(0, 16))
        ctk.CTkButton(
            buttons,
            text=self.app.get_text("home_recent_rollback_btn", "确认回滚"),
            width=120,
            command=confirm,
        ).pack(side="left", padx=8)
        ctk.CTkButton(
            buttons,
            text=self.app.get_text("home_recent_cancel_btn", "取消"),
            width=100,
            fg_color="transparent",
            text_color=("black", "white"),
            hover_color=("gray85", "gray25"),
            border_width=1,
            border_color=("gray60", "gray40"),
            command=dialog.destroy,
        ).pack(side="left", padx=8)

        dialog.grab_set()
        self.app.wait_window(dialog)
        return result["record"]

    def _set_rollback_loading(self, active: bool, text: str = ""):
        """主线程：切换回滚 Loading 状态并禁用/恢复操作按钮"""
        try:
            if active:
                self.recent_status_label.configure(text=text)
                self.recent_status_label.grid()
            else:
                self.recent_status_label.grid_remove()
                self.recent_status_label.configure(text="")
        except Exception:
            pass
        state = "disabled" if active else "normal"
        try:
            self.recent_clear_btn.configure(state=state)
        except Exception:
            pass
        for button in list(self._recent_action_buttons):
            try:
                button.configure(state=state)
            except Exception:
                pass

    def _start_rollback(self, record: Dict[str, Any]):
        """后台执行「安全快照 + 回滚」全链路，主线程只负责展示状态与结果"""
        import threading

        transaction_id = str(record.get("transaction_id", "") or "")
        config_dir = self.app.config_manager.get_config_dir()

        if not transaction_id:
            from tkinter import messagebox
            messagebox.showinfo(
                self.app.get_text("home_recent_rollback_title", "回滚结果"),
                "这条记录没有可用的安全快照，无法回滚。",
                parent=self.app,
            )
            return

        self._pending_rollback = {
            "transaction_id": transaction_id,
            "config_dir": config_dir,
            "snapshot": None,
        }
        self._set_rollback_loading(True, "正在创建安全快照…")

        def worker():
            # 第一步：创建回滚前安全快照（长时间 I/O，必须在后台线程）
            try:
                from backend.transaction_backup import snapshot_before_rollback
                snapshot = snapshot_before_rollback(config_dir, transaction_id)
            except Exception as exc:  # noqa: BLE001
                snapshot = {"success": False, "message": str(exc)}

            if not snapshot.get("success"):
                self.app.post_ui(lambda s=snapshot: self._on_rollback_blocked(s))
                return

            self._pending_rollback["snapshot"] = snapshot
            self.app.post_ui(lambda: self._set_rollback_loading(True, "正在回滚…"))

            # 第二步：快照成功后，带基线执行回滚（默认 strict 策略）
            try:
                from backend.transaction_backup import rollback_transaction
                result = rollback_transaction(
                    config_dir,
                    transaction_id,
                    dirty_policy="strict",
                    baseline_transaction_id=snapshot.get("transaction_id"),
                )
            except Exception as exc:  # noqa: BLE001
                result = {
                    "success": False,
                    "restored": 0,
                    "removed": 0,
                    "failed": 1,
                    "skipped": 0,
                    "dirty": [],
                    "policy": "strict",
                    "message": str(exc),
                }
            self.app.post_ui(lambda r=result: self._on_rollback_finished(r))

        threading.Thread(target=worker, daemon=True).start()

    def _on_rollback_blocked(self, snapshot: Dict[str, Any]):
        """安全快照失败：中止回滚，恢复按钮并提示原因"""
        from tkinter import messagebox

        self._set_rollback_loading(False)
        messagebox.showerror(
            "无法回滚",
            snapshot.get("message")
            or "创建安全快照失败，已中止回滚，您的文件没有被修改。",
            parent=self.app,
        )
        self._load_recent_tasks()

    def _on_rollback_finished(self, result: Dict[str, Any]):
        """回滚结束（主线程）：脏文件三档策略分支与结果提示"""
        from tkinter import messagebox

        dirty = [str(path) for path in (result.get("dirty") or [])]
        policy = str(result.get("policy", "strict"))

        # strict 因检测到脏文件而中止：让用户选择 force / skip_dirty / 取消
        if not result.get("success") and dirty and policy == "strict":
            self._set_rollback_loading(False)
            choice = self._ask_dirty_policy(dirty)
            if choice:
                self._retry_rollback_with_policy(choice)
                return
            messagebox.showinfo(
                self.app.get_text("home_recent_rollback_title", "回滚结果"),
                "已取消回滚，您的文件没有被修改。",
                parent=self.app,
            )
            self._load_recent_tasks()
            return

        self._set_rollback_loading(False)
        restored = int(result.get("restored", 0) or 0)
        removed = int(result.get("removed", 0) or 0)
        skipped = int(result.get("skipped", 0) or 0)

        text = str(result.get("message") or "")
        if not text:
            if result.get("success"):
                text = f"已回滚：恢复 {restored} 个文件，删除 {removed} 个新建文件"
                if skipped:
                    text += f"，跳过 {skipped} 个被手动修改的文件"
            else:
                text = "回滚未完成，请稍后重试。"
        messagebox.showinfo(
            self.app.get_text("home_recent_rollback_title", "回滚结果"),
            text,
            parent=self.app,
        )
        self._load_recent_tasks()

    def _ask_dirty_policy(self, dirty: List[str]) -> Optional[str]:
        """脏文件处理方式选择：强制覆盖 / 跳过这些文件 / 取消"""
        dialog = ctk.CTkToplevel(self.app)
        dialog.title("文件已被修改")
        dialog.geometry("560x380")
        dialog.transient(self.app)
        result: Dict[str, Any] = {"policy": None}

        ctk.CTkLabel(
            dialog,
            text="以下文件在安全快照之后被修改过：",
            font=get_font(size=13, weight="bold"),
            anchor="w",
        ).pack(fill="x", padx=20, pady=(16, 6))

        box = ctk.CTkTextbox(dialog, height=150, font=get_font(size=12))
        box.pack(fill="both", expand=True, padx=20, pady=(0, 10))
        box.insert("1.0", "\n".join(dirty))
        box.configure(state="disabled")

        ctk.CTkLabel(
            dialog,
            text="直接回滚会丢失这些修改，请选择处理方式：",
            font=get_font(size=12),
            anchor="w",
        ).pack(fill="x", padx=20, pady=(0, 10))

        def choose(value):
            result["policy"] = value
            dialog.destroy()

        buttons = ctk.CTkFrame(dialog, fg_color="transparent")
        buttons.pack(pady=(0, 16))
        ctk.CTkButton(
            buttons, text="强制覆盖（丢失修改）", width=150,
            command=lambda: choose("force"),
        ).pack(side="left", padx=6)
        ctk.CTkButton(
            buttons, text="跳过这些文件", width=120,
            command=lambda: choose("skip_dirty"),
        ).pack(side="left", padx=6)
        ctk.CTkButton(
            buttons, text="取消", width=90,
            fg_color="transparent",
            text_color=("black", "white"),
            hover_color=("gray85", "gray25"),
            border_width=1,
            border_color=("gray60", "gray40"),
            command=lambda: choose(None),
        ).pack(side="left", padx=6)

        try:
            dialog.grab_set()
        except Exception:
            pass
        self.app.wait_window(dialog)
        return result["policy"]

    def _retry_rollback_with_policy(self, policy: str):
        """按用户选择的策略，在后台线程重新执行回滚"""
        import threading

        ctx = getattr(self, "_pending_rollback", None) or {}
        transaction_id = str(ctx.get("transaction_id", ""))
        config_dir = ctx.get("config_dir")
        snapshot = ctx.get("snapshot") or {}
        if not transaction_id or not config_dir:
            return

        self._set_rollback_loading(
            True,
            "正在强制覆盖回滚…" if policy == "force" else "正在跳过已修改文件回滚…",
        )

        def worker():
            try:
                from backend.transaction_backup import rollback_transaction
                result = rollback_transaction(
                    config_dir,
                    transaction_id,
                    dirty_policy=policy,
                    baseline_transaction_id=snapshot.get("transaction_id"),
                )
            except Exception as exc:  # noqa: BLE001
                result = {
                    "success": False,
                    "restored": 0,
                    "removed": 0,
                    "failed": 1,
                    "skipped": 0,
                    "dirty": [],
                    "policy": policy,
                    "message": str(exc),
                }
            self.app.post_ui(lambda r=result: self._on_rollback_finished(r))

        threading.Thread(target=worker, daemon=True).start()

    def _create_tips_panel(self):
        """创建「你知道吗」轮播面板：5 张卡片依次显示，每张都可点击跳转"""
        # 下方容器
        self.tips_panel = ctk.CTkFrame(self.right_panel)
        self.tips_panel.grid(row=2, column=0, sticky="nsew", padx=10, pady=10)
        self.tips_panel.grid_rowconfigure(1, weight=1)
        self.tips_panel.grid_columnconfigure(0, weight=1)

        self.tip_title_label = ctk.CTkLabel(
            self.tips_panel,
            text=self.app.get_text("tip_title", "你知道吗"),
            font=get_font(size=13, weight="bold"),
            anchor="w"
        )
        self.tip_title_label.grid(row=0, column=0, padx=20, pady=(12, 4), sticky="w")

        # 卡片容器：每次轮播销毁旧内容并重建当前卡片
        self.tip_card_frame = ctk.CTkFrame(self.tips_panel, fg_color="transparent")
        self.tip_card_frame.grid(row=1, column=0, padx=20, pady=(4, 14), sticky="nsew")
        self.tip_card_frame.grid_columnconfigure(0, weight=1)

        # 启动轮播
        self._auto_switch_tip()

    def _auto_switch_tip(self):
        """每 5 秒轮播一张卡片"""
        self._show_tip_card(self.tip_index)
        self.tip_index = (self.tip_index + 1) % len(self._tip_builders)
        try:
            self._tip_after_id = self.after(5000, self._auto_switch_tip)
        except Exception:
            self._tip_after_id = None

    def _show_tip_card(self, index: int):
        """清空容器并渲染指定索引的卡片"""
        for child in self.tip_card_frame.winfo_children():
            try:
                child.destroy()
            except Exception:
                pass
        try:
            self._tip_builders[index % len(self._tip_builders)]()
        except Exception as exc:
            print(f"渲染轮播卡片失败: {exc}")

    # ===================== 5 张轮播卡片 =====================

    def _build_tip_star(self):
        """卡片 1：Star 支持作者（GitHub / Gitee 可点击）"""
        row = ctk.CTkFrame(self.tip_card_frame, fg_color="transparent")
        row.grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            row,
            text=self.app.get_text(
                "tip_star_text", "如果觉得好用，请 Star 支持作者："
            ),
            font=get_font(size=13),
        ).pack(side="left")
        self._create_link_label(row, "GitHub", GITHUB_REPO_URL)
        ctk.CTkLabel(
            row,
            text=self.app.get_text("tip_or", "或"),
            font=get_font(size=13),
        ).pack(side="left", padx=2)
        self._create_link_label(row, "Gitee", GITEE_REPO_URL)

    def _build_tip_coffee(self):
        """卡片 2：请我喝一杯咖啡（整按钮跳转爱发电）"""
        ctk.CTkButton(
            self.tip_card_frame,
            text=self.app.get_text("tip_coffee", "☕ 请我喝一杯咖啡"),
            height=42,
            font=get_font(size=14),
            fg_color="#8D6E63",
            hover_color="#6D4C41",
            command=self._on_support_click,
        ).grid(row=0, column=0, sticky="ew")

    def _build_tip_feedback(self):
        """卡片 3：反馈与教程（三个可点击入口）"""
        ctk.CTkLabel(
            self.tip_card_frame,
            text=self.app.get_text(
                "tip_feedback_text",
                "如果您对工具有新的意见或想法，欢迎提交反馈。"
                "如果不知道怎么操作，可以看教程。",
            ),
            font=get_font(size=13),
            justify="left",
            anchor="w",
            wraplength=760,
        ).grid(row=0, column=0, sticky="w")

        btn_row = ctk.CTkFrame(self.tip_card_frame, fg_color="transparent")
        btn_row.grid(row=1, column=0, pady=(10, 0), sticky="ew")
        btn_row.grid_columnconfigure((0, 1, 2), weight=1)

        entries = [
            ("github_issues", "GitHub Issues", GITHUB_ISSUES_URL),
            ("gitee_issues", "Gitee Issues", GITEE_ISSUES_URL),
            ("bilibili_tutorial", "B站教程", TUTORIAL_URL),
        ]
        for col, (key, default, url) in enumerate(entries):
            ctk.CTkButton(
                btn_row,
                text=self.app.get_text(key, default),
                height=36,
                font=get_font(size=13),
                command=lambda u=url: self._open_url(u),
            ).grid(row=0, column=col, padx=4, sticky="ew")

    def _build_tip_download(self):
        """卡片 4：官方下载渠道（Releases 可点击）"""
        row = ctk.CTkFrame(self.tip_card_frame, fg_color="transparent")
        row.grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            row,
            text=self.app.get_text("download_hint", "请从官方仓库下载本工具："),
            font=get_font(size=13),
        ).pack(side="left")
        self._create_link_label(row, "GitHub Releases", RELEASES_GITHUB_URL)
        ctk.CTkLabel(
            row,
            text=self.app.get_text("tip_or", "或"),
            font=get_font(size=13),
        ).pack(side="left", padx=2)
        self._create_link_label(row, "Gitee Releases", RELEASES_GITEE_URL)

    def _build_tip_opensource(self):
        """卡片 5：开源地址（GitHub / Gitee 可点击）"""
        row = ctk.CTkFrame(self.tip_card_frame, fg_color="transparent")
        row.grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            row,
            text=self.app.get_text("opensource_hint", "开源地址："),
            font=get_font(size=13),
        ).pack(side="left")
        self._create_link_label(row, "GitHub", GITHUB_REPO_URL)
        ctk.CTkLabel(
            row,
            text=self.app.get_text("tip_or", "或"),
            font=get_font(size=13),
        ).pack(side="left", padx=2)
        self._create_link_label(row, "Gitee", GITEE_REPO_URL)

    def on_page_destroy(self):
        """页面销毁时取消轮播定时器"""
        if self._tip_after_id is not None:
            try:
                self.after_cancel(self._tip_after_id)
            except Exception:
                pass
            self._tip_after_id = None
    
    def _load_data(self):
        """加载数据"""
        # 加载打断的任务列表
        self._load_interrupted_tasks()
        # v7.8.0: 加载最近完成的任务
        self._load_recent_tasks()
    
    def _load_interrupted_tasks(self):
        """加载打断的任务列表"""
        # 清空现有列表
        for widget in self.tasks_frame.winfo_children():
            widget.destroy()
        
        # 获取打断的任务
        interrupted_tasks = self.app.config_manager.get_interrupted_tasks()
        
        if not interrupted_tasks:
            # 显示空状态
            empty_label = ctk.CTkLabel(
                self.tasks_frame,
                text=self.app.get_text("no_interrupted_tasks", "暂无打断的任务"),
                font=get_font(size=12),
                text_color="gray"
            )
            empty_label.pack(pady=20)
            return
        
        # 创建任务项
        for task in interrupted_tasks:
            self._create_task_item(task)
    
    def _create_task_item(self, task: Dict[str, Any]):
        """
        创建任务项
        
        Args:
            task: 任务信息
        """
        # 任务项容器
        item_frame = ctk.CTkFrame(self.tasks_frame)
        item_frame.pack(fill="x", pady=5, padx=5)
        
        # 单选按钮（用于选择）
        task_id = task.get("id", "")
        
        # 任务名称
        task_name = task.get("name", "未命名任务")
        name_label = ctk.CTkLabel(
            item_frame,
            text=task_name,
            font=get_font(size=13, weight="bold"),
            anchor="w"
        )
        name_label.pack(side="left", padx=10, pady=10)
        
        # 任务信息
        source = task.get("source", "")
        target = task.get("target", "")
        info_text = f"{source} → {target}"
        info_label = ctk.CTkLabel(
            item_frame,
            text=info_text,
            font=get_font(size=11),
            text_color="gray",
            anchor="e"
        )
        info_label.pack(side="right", padx=10, pady=10)
        
        # 绑定点击事件
        def on_click(event, t=task):
            self._select_task(t)
        
        item_frame.bind("<Button-1>", on_click)
        name_label.bind("<Button-1>", on_click)
        info_label.bind("<Button-1>", on_click)
        
        # 存储任务信息
        item_frame.task_info = task
    
    def _select_task(self, task: Dict[str, Any]):
        """
        选择任务
        
        Args:
            task: 任务信息
        """
        # 更新选中状态
        self.selected_interrupted_task = task
        
        # 更新视觉反馈
        for widget in self.tasks_frame.winfo_children():
            if hasattr(widget, 'task_info'):
                if widget.task_info.get("id") == task.get("id"):
                    widget.configure(border_width=2, border_color="blue")
                else:
                    widget.configure(border_width=0)
    
    def _get_language_display(self, language_code: str) -> str:
        """根据语言代码获取下拉框中的显示名"""
        for code, display, _broken in self._language_options:
            if code == language_code:
                return display
        return self.app.language_manager.get_language_name(language_code)

    def _on_language_select(self, value: str):
        """语言下拉框选择事件：损坏文件标注“损坏”且不允许选择"""
        selected_code = None
        selected_broken = False
        for code, display, broken in self._language_options:
            if display == value:
                selected_code = code
                selected_broken = broken
                break

        current_language = self.app.language_manager.get_language()

        if selected_code is None:
            self.language_var.set(self._get_language_display(current_language))
            return

        if selected_broken:
            # 损坏的语言文件不允许选择：提示并复位为当前语言
            import tkinter as tk
            from tkinter import messagebox

            filename = f"{selected_code}.json"
            warning_template = self.app.get_text(
                "language_broken_warning",
                "语言文件 {filename} 已损坏，无法选择，请检查该文件。"
            )
            warning_text = warning_template.replace("{filename}", filename)

            root = tk.Tk()
            root.withdraw()
            messagebox.showwarning(
                self.app.get_text("language_settings", "语言设置"),
                warning_text
            )
            root.destroy()

            self.language_var.set(self._get_language_display(current_language))
            return

        if selected_code == current_language:
            return

        # 切换语言（主窗口会销毁并重建全部页面，字体随语言 meta 一并刷新）
        self.app.change_language(selected_code)
    
    def _on_file_sync_click(self):
        """文件同步按钮点击事件"""
        self.app.show_page("sync")
    
    def _on_running_tasks_click(self):
        """正在进行的任务按钮点击事件"""
        self.app.show_page("running_tasks")
    
    def _on_task_config_click(self):
        """任务配置按钮点击事件"""
        self.app.show_page("task_manage")
    
    def _on_recycle_click(self):
        """最近删除按钮点击事件"""
        self.app.show_page("recycle")

    def _on_toolkit_click(self):
        """v7.6: 工具包按钮点击事件"""
        self.app.show_page("toolkit")
    
    def _on_settings_click(self):
        """设置按钮点击事件"""
        self.app.show_page("settings")

    # ===================== v7.7: 场景预设与 AI 配置 =====================

    def _create_link_label(self, parent, text: str, url: str, font_size: int = 13):
        """创建可点击的文字链接（卡片内横向排列）"""
        label = ctk.CTkLabel(
            parent,
            text=text,
            font=get_font(size=font_size),
            text_color=("#3B8ED0", "#6FB3E0"),
            cursor="hand2",
        )
        label.pack(side="left", padx=2)
        label.bind("<Button-1>", lambda _event, u=url: self._open_url(u))
        return label

    def _open_url(self, url: str):
        """在系统浏览器中打开链接"""
        try:
            webbrowser.open(url)
        except Exception as exc:
            print(f"打开链接失败: {exc}")

    def _open_preset_task(self, prefill: Dict[str, Any]):
        """安全跳转创建任务页：仅通过 kwargs 传参，并做类型与空值校验"""
        if not isinstance(prefill, dict) or not prefill:
            return
        try:
            self.app.show_page("create_task", prefill_config=dict(prefill))
        except Exception as exc:
            print(f"打开创建任务页失败: {exc}")

    def _on_preset_guide_click(self):
        """按钮 A：跳转到设置页的参数预设/同步行为区域"""
        try:
            self.app.show_page("settings")
            page = self.app.pages.get("settings")
            if page is not None:
                # 预设与同步参数位于「基础设置」分区，切过去并回到顶部
                page._show_section("basic")
        except Exception as exc:
            print(f"打开设置页失败: {exc}")

    def _on_preset_usb_backup(self):
        """U 盘极速备份：单向、快速模式、多线程"""
        self._open_preset_task({
            "sync_direction": "source_to_target",
            "mode": "fast",
            "default_strategy": "newest_wins",
            "use_multithreading_scan": True,
            "use_multithreading_copy": True,
        })

    def _on_preset_dual_sync(self):
        """双向工作同步：双向、安全模式、较新优先"""
        self._open_preset_task({
            "sync_direction": "both",
            "mode": "safe",
            "default_strategy": "newest_wins",
            "use_multithreading_scan": True,
            "use_multithreading_copy": True,
        })

    def _on_ai_config_click(self):
        """打开 AI 配置生成弹窗"""
        try:
            from .toolkit_page import AIConfigDialog
            AIConfigDialog(self.app, self.winfo_toplevel())
        except Exception as exc:
            print(f"打开 AI 配置失败: {exc}")

    def _on_support_click(self):
        """打开「支持开发者」赞助弹窗"""
        try:
            from .toolkit_page import SupportDialog
            SupportDialog(self.app, self.winfo_toplevel())
        except Exception as exc:
            print(f"打开赞助弹窗失败: {exc}")
    
    def _on_search_change(self, event):
        """搜索框内容变化事件"""
        keyword = self.search_var.get().strip().lower()
        
        # 过滤任务列表
        for widget in self.tasks_frame.winfo_children():
            if hasattr(widget, 'task_info'):
                task = widget.task_info
                task_name = task.get("name", "").lower()
                source = task.get("source", "").lower()
                target = task.get("target", "").lower()
                
                if keyword in task_name or keyword in source or keyword in target:
                    widget.pack(fill="x", pady=5, padx=5)
                else:
                    widget.pack_forget()
    
    def _on_continue_click(self):
        """继续同步按钮点击事件"""
        if self.selected_interrupted_task is None:
            self._show_message(self.app.get_text("select_hint"))
            return
        
        # 获取选中的打断任务
        selected = self.selected_interrupted_task
        
        # 获取任务配置
        task_config = selected.get("task_config", {})
        task_name = selected.get("name", "未命名任务")
        
        # 构建任务信息（兼容旧任务格式）
        use_multithreading = task_config.get("use_multithreading", False)
        task_info = {
            "name": task_name,
            "source": task_config.get("source", ""),
            "target": task_config.get("target", ""),
            "mode": task_config.get("run_mode", "safe"),
            "thread_mode": use_multithreading,
            "use_multithreading_scan": task_config.get("use_multithreading_scan", use_multithreading),
            "use_multithreading_copy": task_config.get("use_multithreading_copy", False),
            "strategy": task_config.get("default_strategy", "conservative"),
            "folder_strategies": task_config.get("folder_strategies", {}),
            "resume_from": selected.get("last_processed", ""),
            "completed_files": selected.get("completed_files", 0),
            "total_files": selected.get("total_files", 0)
        }
        
        # 跳转到同步页面开始同步
        self.app.start_sync_from_interrupted(task_info, selected.get("id"))
    
    def _on_delete_click(self):
        """删除按钮点击事件"""
        if self.selected_interrupted_task is None:
            self._show_message(self.app.get_text("select_hint"))
            return
        
        # TODO: 显示确认对话框并删除
        task_id = self.selected_interrupted_task.get("id", "")
        self.app.config_manager.remove_interrupted_task(task_id)
        self.selected_interrupted_task = None
        self._load_interrupted_tasks()
    
    def _on_view_click(self):
        """查看按钮点击事件"""
        if self.selected_interrupted_task is None:
            self._show_message(self.app.get_text("select_hint"))
            return
        
        # 获取选中的打断任务
        selected = self.selected_interrupted_task
        
        # 构建任务配置用于预览
        task_config = selected.get("task_config", {})
        task_config["name"] = selected.get("name", "未命名任务")
        task_config["source"] = selected.get("source", "")
        task_config["target"] = selected.get("target", "")
        
        # 跳转到同步确认页面查看详情
        self.app.show_page("sync_confirm", task_config=task_config)
    
    def _show_message(self, message: str):
        """
        显示消息
        
        Args:
            message: 消息内容
        """
        # 创建消息对话框
        dialog = ctk.CTkInputDialog(
            text=message,
            title=self.app.get_text("info")
        )
    
    def refresh(self):
        """完全刷新页面内容"""
        # 清除搜索状态
        self.search_var.set("")
        
        # 清除旧的任务显示并重新加载
        self._load_interrupted_tasks()
        # v7.8.0: 刷新最近完成任务
        if hasattr(self, "recent_frame"):
            self.recent_search_var.set("")
            self._load_recent_tasks()
        
        # 重置选中状态
        self.selected_interrupted_task = None
        
        # 更新所有文本
        self._update_texts()
    
    def refresh_interrupted_tasks(self):
        """刷新打断的任务列表"""
        self._load_interrupted_tasks()
    
    def _update_texts(self):
        """更新所有文本"""
        # 更新标题
        self.title_label.configure(text=self.app.get_text("home_page"))
        
        # 更新按钮文本
        self.btn_file_sync.configure(text=self.app.get_text("btn_file_sync"))
        self.btn_running_tasks.configure(text=self.app.get_text("btn_running_tasks"))
        self.btn_task_config.configure(text=self.app.get_text("btn_task_config"))
        self.btn_recycle.configure(text=self.app.get_text("btn_recycle"))
        self.btn_toolkit.configure(text=self.app.get_text("btn_toolkit", "工具包"))
        # 刷新语言下拉框（重新扫描语言文件与当前选中项）
        self._language_options = self.app.language_manager.get_language_options()
        self.language_combobox.configure(
            values=[display for _, display, _ in self._language_options]
        )
        self.language_var.set(
            self._get_language_display(self.app.language_manager.get_language())
        )
        self.btn_settings.configure(text=self.app.get_text("btn_settings", "设置"))

        # v7.7: 场景预设与 AI 配置
        self.presets_title.configure(
            text=self.app.get_text("home_presets_title", "✨ 任务场景预设与 AI 配置")
        )
        self.btn_preset_guide.configure(
            text=self.app.get_text(
                "home_preset_guide_btn", "不想慢慢调设置？使用预设"
            )
        )
        self.btn_ai_guide.configure(
            text=self.app.get_text(
                "home_ai_guide_btn", "不想研究任务怎么配置？让 AI 帮你配置"
            )
        )
        self.btn_preset_usb.configure(
            text=self.app.get_text("preset_usb_backup", "U盘极速备份")
        )
        self.preset_usb_desc.configure(
            text=self.app.get_text(
                "preset_usb_backup_desc",
                "将电脑文件单向快速备份到 U 盘。自带安全校验，"
                "不覆盖目标端已有文件，保护 U 盘寿命。",
            )
        )
        self.btn_preset_dual.configure(
            text=self.app.get_text("preset_dual_sync", "双向工作同步")
        )
        self.preset_dual_desc.configure(
            text=self.app.get_text(
                "preset_dual_sync_desc",
                "让电脑和 U 盘里的文件保持双向一致。"
                "如果两边都有修改，优先保留时间最新的版本。",
            )
        )
        self.tip_title_label.configure(
            text=self.app.get_text("tip_title", "你知道吗")
        )
        self._show_tip_card(self.tip_index)
        
        # 更新打断任务区域
        self.interrupted_title.configure(text=self.app.get_text("interrupted_tasks"))
        self.interrupted_hint.configure(text=self.app.get_text("interrupted_tasks_hint"))
        self.search_entry.configure(placeholder_text=self.app.get_text("search"))

        # v7.8.0: 最近完成任务区域
        self.recent_title.configure(
            text=self.app.get_text("home_recent_tasks_title", "最近完成的任务")
        )
        self.recent_search_entry.configure(
            placeholder_text=self.app.get_text(
                "home_recent_search_placeholder", "搜索任务名…"
            )
        )
        self.recent_clear_btn.configure(
            text=self.app.get_text("home_recent_clear_btn", "清空列表")
        )
        self._render_recent_records()
        
        # 更新底部按钮
        self.btn_continue.configure(text=self.app.get_text("continue_sync"))
        self.btn_delete.configure(text=self.app.get_text("delete"))
        self.btn_view.configure(text=self.app.get_text("view"))
        
        # 更新退出按钮
        self.btn_exit.configure(text=self.app.get_text("btn_exit", "退出"))
    
    def _on_exit_click(self):
        """退出按钮点击事件"""
        self.app.safe_exit()