"""NiceGUI user interface shared by desktop window mode and browser mode."""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from pathlib import Path

from nicegui import app, events, ui

from ..batch.engine import BatchEngine, format_unsupported_detail
from ..batch.models import (
    BatchSettings,
    ConflictPolicy,
    Job,
    JobStatus,
    OutputMode,
    QueueStats,
    ThemeMode,
    default_data_dir,
    resolve_font_dir,
)
from ..batch.naming import render_output_filename
from ..fonts import font_source_issue
from ..version import app_version
from .delivery import DesktopResultDelivery, WebResultDelivery
from .intake import DesktopFileIntake, IntakeResult, WebFileIntake

_VERSION = app_version()
_APP_TITLE = f"知网文档转换 v{_VERSION}" if _VERSION != "unknown" else "知网文档转换（未知版本）"

_CUSTOM_CSS = """
<style>
  :root {
    --caj-font: "Segoe UI Variable Text", "Microsoft YaHei UI", "PingFang SC",
      system-ui, sans-serif;
  }
  body {
    font-family: var(--caj-font);
    font-variant-numeric: tabular-nums;
  }
  .nicegui-content {
    padding: 0;
  }
  .caj-task-list .q-scrollarea__content {
    width: 100%;
    padding: 0;
  }
  .caj-tabular {
    font-variant-numeric: tabular-nums;
  }
  .caj-row-selected {
    background-color: rgba(29, 78, 216, 0.09) !important;
    border-left: 3px solid #1d4ed8 !important;
  }
  .body--dark .caj-row-selected {
    background-color: rgba(96, 165, 250, 0.16) !important;
    border-left: 3px solid #60a5fa !important;
  }
  .caj-upload-compact .q-uploader__header {
    padding: 8px 12px;
  }
</style>
"""


def _format_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    if size < 1024 * 1024 * 1024:
        return f"{size / (1024 * 1024):.2f} MB"
    return f"{size / (1024 * 1024 * 1024):.2f} GB"


def _format_timestamp(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%H:%M:%S")


def _status_badge_classes(status: JobStatus) -> str:
    palette: dict[JobStatus, str] = {
        JobStatus.PENDING: "bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-300",
        JobStatus.INSPECTING: "bg-blue-100 text-blue-800 dark:bg-blue-900/50 dark:text-blue-200",
        JobStatus.QUEUED: "bg-indigo-50 text-indigo-700 dark:bg-indigo-950/60 dark:text-indigo-300",
        JobStatus.RUNNING: "bg-blue-600 text-white dark:bg-blue-500 dark:text-white",
        JobStatus.COMPLETED: (
            "bg-emerald-100 text-emerald-800 dark:bg-emerald-900/50 dark:text-emerald-200"
        ),
        JobStatus.SKIPPED: "bg-teal-100 text-teal-800 dark:bg-teal-900/50 dark:text-teal-200",
        JobStatus.UNSUPPORTED: (
            "bg-amber-100 text-amber-800 dark:bg-amber-900/50 dark:text-amber-200"
        ),
        JobStatus.FAILED: "bg-rose-100 text-rose-800 dark:bg-rose-900/50 dark:text-rose-200",
        JobStatus.CANCELLED: "bg-zinc-200 text-zinc-700 dark:bg-zinc-800 dark:text-zinc-300",
    }
    return palette[status]


def _matches_filter(job: Job, bucket: str, query: str) -> bool:
    if bucket == "active" and not job.status.is_active:
        return False
    if bucket == "waiting" and not job.status.is_waiting:
        return False
    if bucket == "completed" and job.status not in (JobStatus.COMPLETED, JobStatus.SKIPPED):
        return False
    if bucket == "unsupported" and job.status is not JobStatus.UNSUPPORTED:
        return False
    if bucket == "failed" and job.status not in (JobStatus.FAILED, JobStatus.CANCELLED):
        return False
    if query:
        needle = query.lower()
        haystack = f"{job.source_name} {job.display_format} {job.status.label_zh()}".lower()
        if needle not in haystack:
            return False
    return True


@dataclass
class _ClientViewState:
    selected_job_id: str | None = None
    filter_bucket: str = "all"
    search_query: str = ""
    dirty: bool = False

    def visible_jobs(self, jobs: list[Job]) -> list[Job]:
        """Keep detail actions attached to a row that is still visible."""
        visible = [j for j in jobs if _matches_filter(j, self.filter_bucket, self.search_query)]
        if not any(j.id == self.selected_job_id for j in visible):
            self.selected_job_id = visible[0].id if visible else None
        return visible

    def mark_dirty(self) -> None:
        self.dirty = True

    def consume_dirty(self) -> bool:
        if not self.dirty:
            return False
        self.dirty = False
        return True


def _password_token(password: str) -> str:
    return hashlib.sha256(f"caj2pdf-auth:{password}".encode()).hexdigest()


def _is_authenticated(engine: BatchEngine, *, browser_mode: bool) -> bool:
    if not browser_mode:
        return True
    required = engine.get_settings().access_password
    if not required:
        return True
    stored = str(app.storage.user.get("auth_token", ""))
    expected = _password_token(required)
    return hmac.compare_digest(stored, expected)


def _apply_theme(dark_mode: ui.dark_mode, theme: ThemeMode) -> None:
    if theme is ThemeMode.DARK:
        dark_mode.enable()
    elif theme is ThemeMode.LIGHT:
        dark_mode.disable()
    else:
        dark_mode.auto()


def _notify_intake(result: IntakeResult) -> None:
    if result.added:
        ui.notify(f"已添加 {len(result.added)} 个文档到队列", type="positive")
    for message in result.rejected[:3]:
        ui.notify(message, type="warning")
    if len(result.rejected) > 3:
        ui.notify(f"另有 {len(result.rejected) - 3} 项未能添加", type="warning")


def _is_request_authenticated(
    engine: BatchEngine,
    request: object,
    *,
    browser_mode: bool,
) -> bool:
    """Verify LAN access password for direct FastAPI download routes."""
    if not browser_mode:
        return True
    required = engine.get_settings().access_password
    if not required:
        return True
    session = getattr(request, "session", None)
    if not isinstance(session, dict):
        return False
    session_id = session.get("id")
    if not isinstance(session_id, str):
        return False
    users = getattr(app.storage, "_users", None)
    if not isinstance(users, dict):
        return False
    user_store = users.get(session_id)
    if user_store is None:
        return False
    stored = str(user_store.get("auth_token", ""))
    return hmac.compare_digest(stored, _password_token(required))


def register_ui(
    engine: BatchEngine,
    *,
    browser_mode: bool,
    owns_engine: bool = False,
) -> None:
    """Register `/login` and `/` pages on NiceGUI for desktop or browser mode."""
    if owns_engine:
        app.on_shutdown(engine.close)

    desktop_intake = DesktopFileIntake(engine)
    web_intake = WebFileIntake(engine)
    desktop_delivery = DesktopResultDelivery()
    web_delivery = WebResultDelivery()
    if browser_mode:
        web_delivery.register_routes(
            engine,
            is_authorized=lambda req: _is_request_authenticated(
                engine, req, browser_mode=browser_mode
            ),
        )

    @ui.page("/login")
    def login_page() -> None:
        ui.add_head_html(_CUSTOM_CSS)
        dark = ui.dark_mode()
        _apply_theme(dark, engine.get_settings().theme)
        if _is_authenticated(engine, browser_mode=browser_mode):
            ui.navigate.to("/")
            return

        with ui.column().classes(
            "w-full min-h-screen items-center justify-center bg-slate-50 dark:bg-slate-950 p-4"
        ):
            with ui.card().classes(
                "w-full max-w-sm p-6 rounded-xl shadow-sm border "
                "border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900"
            ):
                ui.label(_APP_TITLE).classes(
                    "text-xl font-semibold text-slate-900 dark:text-white"
                )
                ui.label("当前服务已启用局域网访问口令，请输入口令继续。").classes(
                    "text-sm text-slate-500 dark:text-slate-400 mb-2"
                )
                pwd_input = ui.input(
                    "访问口令", password=True, password_toggle_button=True
                ).classes(
                    "w-full"
                )

                def submit_login() -> None:
                    expected = engine.get_settings().access_password
                    candidate = str(pwd_input.value or "")
                    if hmac.compare_digest(candidate, expected):
                        app.storage.user["auth_token"] = _password_token(expected)
                        ui.navigate.to("/")
                    else:
                        ui.notify("访问口令不正确", type="negative")

                pwd_input.on("keydown.enter", lambda _: submit_login())
                ui.button("进入工作台", on_click=submit_login).props(
                    "unelevated color=primary"
                ).classes(
                    "w-full mt-3"
                )

    @ui.page("/")
    def index_page() -> None:
        ui.add_head_html(_CUSTOM_CSS)
        settings = engine.get_settings()
        dark = ui.dark_mode()
        _apply_theme(dark, settings.theme)

        if not _is_authenticated(engine, browser_mode=browser_mode):
            ui.navigate.to("/login")
            return

        state = _ClientViewState()

        # Hidden browser uploaders when running in web mode
        file_uploader: ui.upload | None = None
        folder_uploader: ui.upload | None = None

        async def handle_web_upload(event: events.UploadEventArguments) -> None:
            result = await web_intake.save_upload(event.file)
            if result.added and state.selected_job_id is None:
                state.selected_job_id = result.added[0].id
            _notify_intake(result)
            refresh_all()

        if browser_mode:
            max_bytes = settings.max_upload_mb * 1024 * 1024
            file_uploader = (
                ui.upload(
                    multiple=True,
                    auto_upload=True,
                    max_file_size=max_bytes,
                    on_upload=handle_web_upload,
                    on_rejected=lambda _: ui.notify(
                        f"文件超过上传上限（{engine.get_settings().max_upload_mb} MB）",
                        type="warning",
                    ),
                )
                .props('accept=".caj,.hn,.kdh,.c8,.nh,.teb,.pdf,.caa"')
                .classes("hidden")
            )
            folder_uploader = (
                ui.upload(
                    multiple=True,
                    auto_upload=True,
                    max_file_size=max_bytes,
                    on_upload=handle_web_upload,
                )
                .props("webkitdirectory directory")
                .classes("hidden")
            )

        # Fallback dialog in desktop mode for entering a local file/folder path directly
        with ui.dialog() as path_dialog, ui.card().classes("w-[520px] max-w-full p-5"):
            ui.label("按本地路径添加文件或文件夹").classes("text-base font-semibold")
            ui.label("可输入单个文档路径，或包含多份 CAJ/HN/KDH/C8/PDF 文档的文件夹路径：").classes(
                "text-xs text-slate-500"
            )
            manual_path_input = ui.input(
                placeholder=r"例如：D:\tem\2\caj2pdf-samples"
            ).classes("w-full")

            def confirm_manual_path() -> None:
                raw = str(manual_path_input.value or "").strip()
                if not raw:
                    ui.notify("请输入有效路径", type="warning")
                    return
                res = desktop_intake.add_paths([raw])
                if res.added and state.selected_job_id is None:
                    state.selected_job_id = res.added[0].id
                _notify_intake(res)
                manual_path_input.value = ""
                path_dialog.close()
                refresh_all()

            manual_path_input.on("keydown.enter", lambda _: confirm_manual_path())
            with ui.row().classes("w-full justify-end gap-2 mt-3"):
                ui.button("取消", on_click=path_dialog.close).props("flat")
                ui.button("添加到队列", on_click=confirm_manual_path).props(
                    "unelevated color=primary"
                )

        async def on_add_files() -> None:
            if browser_mode and file_uploader is not None:
                file_uploader.run_method("pickFiles")
                return
            picked = await desktop_intake.pick_files_dialog()
            if picked is None:
                path_dialog.open()
                return
            if picked.added and state.selected_job_id is None:
                state.selected_job_id = picked.added[0].id
            _notify_intake(picked)
            refresh_all()

        async def on_add_folder() -> None:
            if browser_mode and folder_uploader is not None:
                folder_uploader.run_method("pickFiles")
                return
            picked = await desktop_intake.pick_folder_dialog()
            if picked is None:
                path_dialog.open()
                return
            if picked.added and state.selected_job_id is None:
                state.selected_job_id = picked.added[0].id
            _notify_intake(picked)
            refresh_all()

        def open_settings_dialog() -> None:
            current = engine.get_settings()
            with ui.dialog() as dlg, ui.card().classes(
                "w-[600px] max-w-full p-6 rounded-xl"
            ):
                ui.label("转换与队列设置").classes("text-lg font-semibold mb-1")
                with ui.column().classes("w-full gap-3"):
                    if not browser_mode:
                        out_mode_select = ui.select(
                            options={
                                OutputMode.SOURCE_DIR.value: "与源文件相同目录",
                                OutputMode.CUSTOM_DIR.value: "指定统一输出目录",
                            },
                            value=current.output_mode.value,
                            label="输出位置",
                        ).classes("w-full")
                        out_dir_input = ui.input(
                            "自定义输出目录",
                            value=current.output_dir,
                            placeholder=r"例如：D:\PDF_Output",
                        ).classes("w-full")
                    else:
                        out_mode_select = None
                        out_dir_input = None
                        ui.label(
                            "网页模式下转换结果保存在服务端工作目录，完成后可直接点击下载。"
                        ).classes("text-xs text-slate-500")

                    naming_input = ui.input(
                        "输出命名规则（支持 {stem}、{format}、{date}）",
                        value=current.naming_pattern,
                    ).classes("w-full")
                    preview_label = ui.label("").classes("text-xs text-slate-500 -mt-2")

                    def update_naming_preview() -> None:
                        settings = BatchSettings(naming_pattern=str(naming_input.value or ""))
                        sample_name = render_output_filename(
                            "示例学位论文.caj",
                            settings.normalized().naming_pattern,
                            detected_format="HN",
                        )
                        preview_label.set_text(f"示例预览：示例学位论文.caj -> {sample_name}")

                    naming_input.on_value_change(lambda _: update_naming_preview())
                    update_naming_preview()

                    conflict_select = ui.select(
                        options={
                            ConflictPolicy.SKIP.value: "跳过已有结果（不覆盖）",
                            ConflictPolicy.RENAME.value: "自动重命名（论文 (1).pdf）",
                            ConflictPolicy.OVERWRITE.value: "覆盖同名文件",
                        },
                        value=current.conflict_policy.value,
                        label="重名文件处理策略",
                    ).classes("w-full")

                    with ui.row().classes("w-full items-center justify-between gap-4"):
                        bookmarks_switch = ui.switch(
                            "保留文档目录书签", value=current.keep_bookmarks
                        )
                        concurrency_number = ui.number(
                            "并发任务数",
                            value=current.concurrency,
                            min=1,
                            max=16,
                            step=1,
                            precision=0,
                        ).classes("w-36")

                    allow_damaged_switch = ui.switch(
                        "损坏 CAJ 页用空白页替代（相当于 --allow-damaged）",
                        value=current.allow_damaged,
                    )

                    with ui.row().classes("w-full items-end gap-2"):
                        font_input = ui.input(
                            "文字页字体目录或字体包",
                            value=current.font_dir,
                        ).classes("flex-1")

                        def auto_fill_fonts() -> None:
                            detected = resolve_font_dir()
                            if detected:
                                font_input.value = detected
                                ui.notify(f"已识别本机字体目录：{detected}", type="positive")
                            else:
                                ui.notify(
                                    "未检测到字体。原生文字页请指定 CAJViewer 的 "
                                    "Resource\\cajfonts，或含 cjk.* 和 latin.* 的目录。"
                                    "图像页无需配置字体。",
                                    type="info",
                                )

                        def check_font_path() -> None:
                            value = str(font_input.value or "").strip() or resolve_font_dir()
                            if not value:
                                ui.notify("未检测到文字页字体，请指定字体目录。", type="warning")
                                return
                            issue = font_source_issue(Path(value))
                            if issue:
                                ui.notify(issue, type="warning")
                            else:
                                ui.notify("已找到所需文件，转换时将校验字体内容。", type="info")

                        ui.button("自动检测", on_click=auto_fill_fonts).props("outline dense")
                        ui.button("检查路径", on_click=check_font_path).props("outline dense")

                    ui.label(
                        "仅原生文字页需要字体。留空时依次检测 CAJ2PDF_FONT_DIRS 和 CAJViewer。"
                    ).classes("text-xs text-slate-500 dark:text-slate-400")

                    theme_select = ui.select(
                        options={
                            ThemeMode.LIGHT.value: "浅色模式",
                            ThemeMode.DARK.value: "深色模式",
                            ThemeMode.AUTO.value: "跟随系统",
                        },
                        value=current.theme.value,
                        label="界面主题",
                    ).classes("w-full")

                    ui.separator().classes("my-1")
                    ui.label("局域网与浏览器访问控制").classes(
                        "text-sm font-medium text-slate-700 dark:text-slate-300"
                    )
                    pwd_field = ui.input(
                        "局域网访问口令（留空表示不设口令）",
                        value=current.access_password,
                        password=True,
                        password_toggle_button=True,
                    ).classes("w-full")
                    with ui.row().classes("w-full gap-4"):
                        upload_limit_num = ui.number(
                            "单文件上传上限 (MB)",
                            value=current.max_upload_mb,
                            min=1,
                            max=4096,
                            step=10,
                            precision=0,
                        ).classes("flex-1")
                        retention_num = ui.number(
                            "上传与结果保留天数",
                            value=current.retention_days,
                            min=1,
                            max=365,
                            step=1,
                            precision=0,
                        ).classes("flex-1")

                def save_and_close() -> None:
                    updated = BatchSettings(
                        output_mode=(
                            OutputMode(str(out_mode_select.value))
                            if out_mode_select is not None
                            else current.output_mode
                        ),
                        output_dir=(
                            str(out_dir_input.value or "")
                            if out_dir_input is not None
                            else current.output_dir
                        ),
                        naming_pattern=str(naming_input.value or "{stem}.pdf"),
                        conflict_policy=ConflictPolicy(str(conflict_select.value)),
                        keep_bookmarks=bool(bookmarks_switch.value),
                        allow_damaged=bool(allow_damaged_switch.value),
                        font_dir=str(font_input.value or ""),
                        concurrency=int(concurrency_number.value or 2),
                        theme=ThemeMode(str(theme_select.value)),
                        access_password=str(pwd_field.value or ""),
                        max_upload_mb=int(upload_limit_num.value or 200),
                        retention_days=int(retention_num.value or 7),
                    )
                    saved = engine.update_settings(updated)
                    _apply_theme(dark, saved.theme)
                    if browser_mode and saved.access_password:
                        app.storage.user["auth_token"] = _password_token(saved.access_password)
                    ui.notify("设置已保存", type="positive")
                    dlg.close()
                    refresh_all()

                with ui.row().classes("w-full justify-end gap-2 mt-4"):
                    ui.button("取消", on_click=dlg.close).props("flat")
                    ui.button("保存设置", on_click=save_and_close).props(
                        "unelevated color=primary"
                    )
            dlg.open()

        def handle_start() -> None:
            engine.start()
            refresh_all()

        def handle_pause() -> None:
            engine.pause()
            refresh_all()

        def handle_cancel_all() -> None:
            engine.cancel_all()
            ui.notify("已请求取消队列中的未完成任务", type="info")
            refresh_all()

        def handle_retry_failed() -> None:
            count = engine.retry_failed()
            if count:
                ui.notify(f"已重新加入队列：{count} 个任务", type="positive")
            refresh_all()

        def handle_clear_finished() -> None:
            engine.clear_finished()
            refresh_all()

        def handle_cancel_one(jid: str) -> None:
            engine.cancel_job(jid)
            refresh_all()

        def handle_retry_one(jid: str) -> None:
            engine.retry_job(jid)
            refresh_all()

        def handle_remove_one(jid: str) -> None:
            engine.remove_job(jid)
            refresh_all()

        # --- Refreshable sections ---

        @ui.refreshable
        def render_header_controls() -> None:
            stats = engine.stats()
            running = engine.is_running
            paused = engine.is_paused
            with ui.row().classes("items-center gap-2 flex-wrap"):
                if paused:
                    ui.badge("已暂停", color="amber").classes("px-2 py-1")
                elif running or stats.active > 0:
                    ui.badge("处理中", color="primary").classes("px-2 py-1")
                else:
                    ui.badge("就绪", color="grey").props("outline").classes("px-2 py-1")

                ui.button("添加文件", icon="note_add", on_click=on_add_files).props(
                    "unelevated color=primary"
                )
                ui.button("添加文件夹", icon="create_new_folder", on_click=on_add_folder).props(
                    "outline color=primary"
                )
                if not browser_mode:
                    ui.button("路径导入", icon="link", on_click=path_dialog.open).props(
                        "flat dense"
                    ).tooltip("直接粘贴本地文件或文件夹路径")

                ui.separator().props("vertical").classes("mx-1 h-6")

                start_label = "继续" if paused else "开始"
                ui.button(
                    start_label,
                    icon="play_arrow",
                    on_click=handle_start,
                ).props("unelevated color=positive" if paused else "outline")

                pause_btn = ui.button(
                    "暂停",
                    icon="pause",
                    on_click=handle_pause,
                ).props("outline")
                if paused or (not running and stats.active == 0 and stats.waiting == 0):
                    pause_btn.disable()

                if stats.active > 0 or stats.waiting > 0:
                    ui.button(
                        "全部取消",
                        icon="stop_circle",
                        on_click=handle_cancel_all,
                    ).props("flat color=negative dense")

                ui.button("设置", icon="tune", on_click=open_settings_dialog).props("flat")

        @ui.refreshable
        def render_sidebar() -> None:
            stats = engine.stats()
            cfg = engine.get_settings()
            buckets = [
                ("all", "队列总计", stats.total, "inbox"),
                ("active", "检查 / 转换中", stats.active, "sync"),
                ("waiting", "等待", stats.waiting, "schedule"),
                ("completed", "完成 / 跳过", stats.completed + stats.skipped, "check_circle"),
                ("unsupported", "暂不支持", stats.unsupported, "info"),
                ("failed", "失败 / 已取消", stats.failed + stats.cancelled, "error_outline"),
            ]

            def select_bucket(key: str) -> None:
                state.filter_bucket = key
                refresh_all()

            with ui.column().classes("w-full gap-1.5"):
                ui.label("队列概览").classes(
                    "text-xs font-semibold uppercase tracking-wider "
                    "text-slate-400 dark:text-slate-500 px-2 mb-1"
                )
                for key, title, count, icon_name in buckets:
                    selected = state.filter_bucket == key
                    card_cls = (
                        "w-full px-3 py-2 rounded-lg cursor-pointer transition-colors "
                        "flex items-center justify-between "
                        + (
                            "bg-blue-50 text-blue-800 dark:bg-blue-950/70 "
                            "dark:text-blue-200 font-medium"
                            if selected
                            else "hover:bg-slate-100 dark:hover:bg-slate-800/70 "
                            "text-slate-700 dark:text-slate-300"
                        )
                    )
                    with ui.row().classes(card_cls).on(
                        "click", lambda _, k=key: select_bucket(k)
                    ):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon(icon_name, size="18px").classes("opacity-80")
                            ui.label(title).classes("text-sm")
                        ui.label(str(count)).classes(
                            "text-sm font-semibold caj-tabular px-2 py-0.5 rounded-full "
                            "bg-slate-200/70 dark:bg-slate-800"
                        )

                ui.separator().classes("my-2")
                if browser_mode and stats.completed > 0:
                    ui.button(
                        f"打包下载全部 PDF ({stats.completed})",
                        icon="folder_zip",
                        on_click=lambda: _trigger_delivery(
                            web_delivery.download_all(
                                engine.list_jobs(), outputs_root=engine.outputs_dir
                            )
                        ),
                    ).props("unelevated color=primary dense").classes("w-full")

                if stats.failed + stats.cancelled > 0:
                    ui.button(
                        f"重试失败/取消 ({stats.failed + stats.cancelled})",
                        icon="refresh",
                        on_click=handle_retry_failed,
                    ).props("outline dense").classes("w-full")

                if stats.finished > stats.failed:
                    ui.button(
                        "清理已结束记录",
                        icon="cleaning_services",
                        on_click=handle_clear_finished,
                    ).props("flat dense").classes("w-full text-slate-600 dark:text-slate-400")

                with ui.card().classes(
                    "w-full mt-3 p-3 rounded-lg shadow-none border "
                    "border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-900/50"
                ):
                    ui.label("运行配置").classes("text-xs font-semibold text-slate-500 mb-1")
                    mode_text = "浏览器模式" if browser_mode else "桌面窗口模式"
                    ui.label(f"运行方式：{mode_text}").classes(
                        "text-xs text-slate-600 dark:text-slate-400"
                    )
                    ui.label(f"并发数量：{cfg.concurrency}").classes(
                        "text-xs text-slate-600 dark:text-slate-400"
                    )
                    font_state = "已指定路径" if cfg.font_dir else "按需自动检测"
                    ui.label(f"字体目录：{font_state}").classes(
                        "text-xs text-slate-600 dark:text-slate-400"
                    )
                    if cfg.allow_damaged:
                        ui.label("损坏 CAJ 页：空白页替代").classes(
                            "text-xs text-amber-600 dark:text-amber-400"
                        )

        @ui.refreshable
        def render_task_table() -> None:
            all_jobs = engine.list_jobs()
            filtered = state.visible_jobs(all_jobs)

            if not all_jobs:
                with ui.column().classes(
                    "w-full flex-1 items-center justify-center py-16 px-6 text-center gap-3"
                ):
                    ui.icon("library_books", size="48px").classes(
                        "text-slate-300 dark:text-slate-700"
                    )
                    ui.label("队列为空").classes(
                        "text-base font-medium text-slate-700 dark:text-slate-300"
                    )
                    if browser_mode:
                        ui.label(
                            "点击上方「添加文件 / 添加文件夹」或直接将知网文档拖入下方区域上传检查"
                        ).classes("text-sm text-slate-500 max-w-md")
                        max_b = engine.get_settings().max_upload_mb * 1024 * 1024
                        ui.upload(
                            label="拖拽 CAJ / HN / KDH / C8 / PDF 文件到此处上传",
                            multiple=True,
                            auto_upload=True,
                            max_file_size=max_b,
                            on_upload=handle_web_upload,
                        ).classes("w-full max-w-md caj-upload-compact mt-2")
                    else:
                        ui.label(
                            "点击上方「添加文件」或「添加文件夹」，入队后将自动识别格式、变体、页数与书签"
                        ).classes("text-sm text-slate-500 max-w-md")
                return

            if not filtered:
                with ui.column().classes("w-full py-12 items-center text-slate-400"):
                    ui.label("当前筛选条件下没有匹配的任务").classes("text-sm")
                return

            # Table header
            with ui.row().classes(
                "w-full px-4 py-2 text-xs font-semibold text-slate-500 dark:text-slate-400 "
                "border-b border-slate-200 dark:border-slate-800 items-center no-wrap"
            ):
                ui.label("文件名").classes("flex-1 min-w-0")
                ui.label("格式").classes("w-28 text-left")
                ui.label("页数").classes("w-16 text-right")
                ui.label("书签").classes("w-16 text-right")
                ui.label("状态").classes("w-32 text-right")

            def select_row(job_id: str) -> None:
                state.selected_job_id = job_id
                render_task_table.refresh()
                render_detail_panel.refresh()

            with ui.scroll_area().classes("w-full flex-1 caj-task-list"):
                with ui.column().classes(
                    "w-full gap-0 divide-y divide-slate-100 dark:divide-slate-800/80"
                ):
                    for job in filtered:
                        is_sel = job.id == state.selected_job_id
                        row_cls = (
                            "w-full px-4 py-2.5 items-center no-wrap cursor-pointer "
                            "transition-colors hover:bg-slate-50 dark:hover:bg-slate-800/50 "
                            + ("caj-row-selected" if is_sel else "")
                        )
                        with ui.row().classes(row_cls).on(
                            "click", lambda _, jid=job.id: select_row(jid)
                        ):
                            with ui.column().classes("flex-1 min-w-0 gap-0.5 pr-2"):
                                ui.label(job.source_name).classes(
                                    "text-sm font-medium text-slate-800 "
                                    "dark:text-slate-100 truncate w-full"
                                )
                                if job.error_message:
                                    ui.label(job.error_message).classes(
                                        "text-xs text-rose-600 dark:text-rose-400 truncate w-full"
                                    )
                                elif job.warning_count > 0:
                                    ui.label(f"{job.warning_count} 项结构警告").classes(
                                        "text-xs text-amber-600 dark:text-amber-400"
                                    )
                            ui.label(job.display_format).classes(
                                "w-28 text-xs font-medium text-slate-600 dark:text-slate-300"
                            )
                            ui.label(job.display_pages).classes(
                                "w-16 text-xs text-right caj-tabular "
                                "text-slate-600 dark:text-slate-300"
                            )
                            ui.label(job.display_bookmarks).classes(
                                "w-16 text-xs text-right caj-tabular "
                                "text-slate-500 dark:text-slate-400"
                            )
                            with ui.row().classes("w-32 justify-end items-center gap-1.5 no-wrap"):
                                badge_text = job.status.label_zh()
                                if job.status is JobStatus.RUNNING and job.progress > 0:
                                    badge_text = f"转换中 {int(job.progress * 100)}%"
                                ui.label(badge_text).classes(
                                    "text-xs font-medium px-2 py-0.5 rounded-md caj-tabular "
                                    + _status_badge_classes(job.status)
                                )
                                if browser_mode and job.status is JobStatus.COMPLETED:
                                    ui.button(
                                        icon="download",
                                        on_click=lambda j=job: _trigger_delivery(
                                            web_delivery.download_output(
                                                j, allowed_root=engine.outputs_dir
                                            )
                                        ),
                                    ).props("flat round dense size=sm color=primary").on(
                                        "click.stop", lambda _: None
                                    ).tooltip("下载 PDF")

        @ui.refreshable
        def render_detail_panel() -> None:
            job = (
                engine.get_job(state.selected_job_id)
                if state.selected_job_id is not None
                else None
            )
            if job is None:
                with ui.column().classes(
                    "w-full h-full items-center justify-center p-6 text-center"
                ):
                    ui.icon("touch_app", size="36px").classes("text-slate-300 dark:text-slate-700")
                    ui.label("在左侧列表中选择一份文档查看详情与日志").classes(
                        "text-xs text-slate-400 mt-2"
                    )
                return

            logs = engine.list_logs(job.id)
            with ui.column().classes("w-full h-full p-4 gap-3 overflow-y-auto"):
                with ui.row().classes("w-full items-start justify-between gap-2 no-wrap"):
                    ui.label(job.source_name).classes(
                        "text-sm font-semibold text-slate-900 dark:text-white break-all flex-1"
                    )
                    ui.label(job.status.label_zh()).classes(
                        "text-xs font-medium px-2 py-0.5 rounded-md shrink-0 "
                        + _status_badge_classes(job.status)
                    )

                if job.status is JobStatus.RUNNING:
                    ui.linear_progress(value=job.progress, show_value=False).classes("w-full")

                # Key-value metadata grid
                with ui.column().classes(
                    "w-full p-3 rounded-lg bg-slate-50 dark:bg-slate-900/80 "
                    "border border-slate-200/80 dark:border-slate-800 gap-1.5 text-xs"
                ):
                    _detail_kv("格式", job.format or "待识别")
                    if job.variant:
                        _detail_kv("容器变体", job.variant)
                    _detail_kv("页数", job.display_pages)
                    _detail_kv("书签数", job.display_bookmarks)
                    _detail_kv("文件大小", _format_bytes(job.source_size))
                    _detail_kv("警告数", str(job.warning_count))
                    if job.doi:
                        _detail_kv("DOI", job.doi)
                    if job.url:
                        _detail_kv("文献链接", job.url)
                    if job.note_count is not None:
                        _detail_kv("附加笔记", str(job.note_count))
                    if not browser_mode:
                        _detail_kv("源路径", job.source_path)
                    if job.output_path:
                        _detail_kv("输出路径", job.output_path)

                if job.status is JobStatus.UNSUPPORTED:
                    with ui.row().classes(
                        "w-full p-2.5 rounded-lg bg-amber-50 dark:bg-amber-950/40 "
                        "border border-amber-200 dark:border-amber-900/60 text-xs "
                        "text-amber-800 dark:text-amber-200 gap-2 items-start no-wrap"
                    ):
                        ui.icon("info", size="16px").classes("mt-0.5 shrink-0")
                        ui.label(
                            format_unsupported_detail(job.format, job.unsupported_reason)
                        )

                if job.error_message:
                    with ui.row().classes(
                        "w-full p-2.5 rounded-lg bg-rose-50 dark:bg-rose-950/40 "
                        "border border-rose-200 dark:border-rose-900/60 text-xs "
                        "text-rose-800 dark:text-rose-200 gap-2 items-start no-wrap"
                    ):
                        ui.icon("error_outline", size="16px").classes("mt-0.5 shrink-0")
                        ui.label(job.error_message).classes("break-all")

                if job.warnings:
                    with ui.expansion(
                        f"查看警告详情 ({job.warning_count})", icon="warning_amber"
                    ).classes("w-full text-xs bg-amber-50/50 dark:bg-slate-900 rounded-lg"):
                        with ui.column().classes("w-full gap-1 p-2"):
                            for warn_line in job.warnings:
                                ui.label(warn_line).classes(
                                    "text-xs text-slate-600 dark:text-slate-300 break-all"
                                )

                # Action buttons
                with ui.row().classes("w-full gap-2 flex-wrap"):
                    if browser_mode:
                        dl_btn = ui.button(
                            "下载 PDF",
                            icon="download",
                            on_click=lambda j=job: _trigger_delivery(
                                web_delivery.download_output(j, allowed_root=engine.outputs_dir)
                            ),
                        ).props("unelevated color=primary dense")
                        if job.status is not JobStatus.COMPLETED:
                            dl_btn.disable()
                    else:
                        open_btn = ui.button(
                            "打开",
                            icon="open_in_new",
                            on_click=lambda j=job: _trigger_delivery(
                                desktop_delivery.open_output(j)
                            ),
                        ).props("unelevated color=primary dense")
                        if job.status is not JobStatus.COMPLETED:
                            open_btn.disable()
                        ui.button(
                            "所在文件夹",
                            icon="folder_open",
                            on_click=lambda j=job: _trigger_delivery(
                                desktop_delivery.reveal_in_folder(j)
                            ),
                        ).props("outline dense")

                    if job.status.is_active or job.status.is_waiting:
                        ui.button(
                            "取消",
                            icon="cancel",
                            on_click=lambda jid=job.id: handle_cancel_one(jid),
                        ).props("outline color=negative dense")

                    if job.status in (
                        JobStatus.FAILED,
                        JobStatus.CANCELLED,
                        JobStatus.SKIPPED,
                        JobStatus.UNSUPPORTED,
                    ):
                        ui.button(
                            "重试",
                            icon="refresh",
                            on_click=lambda jid=job.id: handle_retry_one(jid),
                        ).props("outline dense")

                    if not job.status.is_active:
                        ui.button(
                            "移除",
                            icon="delete_outline",
                            on_click=lambda jid=job.id: handle_remove_one(jid),
                        ).props("flat color=grey dense")

                ui.separator()
                ui.label("任务日志").classes(
                    "text-xs font-semibold text-slate-500 dark:text-slate-400"
                )
                with ui.column().classes("w-full gap-1.5"):
                    if not logs:
                        ui.label("暂无日志").classes("text-xs text-slate-400")
                    for entry in logs:
                        lvl_cls = (
                            "text-rose-600 dark:text-rose-400"
                            if entry.level == "ERROR"
                            else (
                                "text-amber-600 dark:text-amber-400"
                                if entry.level == "WARN"
                                else "text-slate-600 dark:text-slate-300"
                            )
                        )
                        with ui.row().classes("w-full gap-1.5 text-xs no-wrap items-baseline"):
                            ui.label(_format_timestamp(entry.created_at)).classes(
                                "text-[11px] text-slate-400 shrink-0 caj-tabular"
                            )
                            ui.label(entry.message).classes(f"break-all {lvl_cls}")

        @ui.refreshable
        def render_footer() -> None:
            stats: QueueStats = engine.stats()
            with ui.row().classes("w-full items-center gap-4 no-wrap"):
                ui.label(f"总进度 {stats.finished} / {stats.total}").classes(
                    "text-xs font-semibold text-slate-700 dark:text-slate-200 shrink-0 caj-tabular"
                )
                ui.linear_progress(
                    value=stats.overall_fraction,
                    show_value=False,
                ).props("rounded size=8px").classes("flex-1")
                ui.label(
                    f"完成 {stats.completed} · 跳过 {stats.skipped} · "
                    f"暂不支持 {stats.unsupported} · 失败 {stats.failed}"
                ).classes("text-xs text-slate-500 dark:text-slate-400 shrink-0 caj-tabular")

        def refresh_all() -> None:
            render_header_controls.refresh()
            render_sidebar.refresh()
            render_task_table.refresh()
            render_detail_panel.refresh()
            render_footer.refresh()

        # --- Page skeleton (matches HANDOVER.md section 9 three-column layout) ---
        with ui.column().classes(
            "w-full h-screen overflow-hidden gap-0 bg-slate-50 dark:bg-slate-950"
        ):
            # Top bar
            with ui.row().classes(
                "w-full px-5 py-3 bg-white dark:bg-slate-900 border-b "
                "border-slate-200 dark:border-slate-800 items-center justify-between gap-4"
            ):
                with ui.row().classes("items-center gap-2.5"):
                    ui.icon("picture_as_pdf", size="26px").classes(
                        "text-blue-600 dark:text-blue-400"
                    )
                    ui.label(_APP_TITLE).classes(
                        "text-lg font-semibold tracking-tight text-slate-900 dark:text-white"
                    )
                render_header_controls()

            # Three-column body
            with ui.row().classes("w-full flex-1 min-h-0 gap-0 no-wrap"):
                # Left sidebar
                with ui.column().classes(
                    "w-56 shrink-0 h-full p-3 bg-white dark:bg-slate-900/60 "
                    "border-r border-slate-200 dark:border-slate-800 overflow-y-auto"
                ):
                    render_sidebar()

                # Center file table
                with ui.column().classes(
                    "flex-1 min-w-0 h-full bg-white dark:bg-slate-950 gap-0 flex flex-col"
                ):
                    with ui.row().classes(
                        "w-full px-4 py-2 border-b border-slate-200 dark:border-slate-800 "
                        "items-center gap-2 bg-slate-50/60 dark:bg-slate-900/40"
                    ):
                        search_box = ui.input(
                            placeholder="筛选文件名、格式或状态..."
                        ).props("dense borderless clearable").classes("flex-1 text-sm")
                        with search_box.add_slot("prepend"):
                            ui.icon("search", size="18px").classes("text-slate-400")

                        def on_search_change() -> None:
                            state.search_query = str(search_box.value or "").strip()
                            render_task_table.refresh()
                            render_detail_panel.refresh()

                        search_box.on_value_change(lambda _: on_search_change())
                    render_task_table()

                # Right detail panel
                with ui.column().classes(
                    "w-80 shrink-0 h-full bg-white dark:bg-slate-900/60 "
                    "border-l border-slate-200 dark:border-slate-800"
                ):
                    render_detail_panel()

            # Bottom progress footer
            with ui.row().classes(
                "w-full px-5 py-2.5 bg-white dark:bg-slate-900 border-t "
                "border-slate-200 dark:border-slate-800"
            ):
                render_footer()

        # Subscribe this client to thread-safe coalesced refreshes
        unsubscribe = engine.subscribe(state.mark_dirty)
        ui.context.client.on_disconnect(unsubscribe)
        ui.timer(0.25, lambda: refresh_all() if state.consume_dirty() else None)


def _detail_kv(label: str, value: str) -> None:
    with ui.row().classes("w-full justify-between gap-2 no-wrap items-baseline"):
        ui.label(label).classes("text-slate-400 shrink-0")
        ui.label(value).classes(
            "text-slate-700 dark:text-slate-200 text-right break-all font-medium caj-tabular"
        )


def _trigger_delivery(outcome: tuple[bool, str]) -> None:
    ok, msg = outcome
    ui.notify(msg, type="positive" if ok else "warning")


def _load_or_create_storage_secret(data_dir: Path) -> str:
    secret_file = data_dir / ".session_secret"
    try:
        if secret_file.is_file():
            existing = secret_file.read_text(encoding="utf-8").strip()
            if len(existing) >= 32:
                return existing
        token = secrets.token_hex(32)
        data_dir.mkdir(parents=True, exist_ok=True)
        secret_file.write_text(token, encoding="utf-8")
        return token
    except OSError:
        return secrets.token_hex(32)


def run_desktop_app(
    *,
    data_dir: str | Path | None = None,
) -> None:
    """Launch the desktop window (`pywebview` + NiceGUI) backed by SQLite."""
    resolved_dir = Path(data_dir).expanduser().resolve() if data_dir else default_data_dir()
    engine = BatchEngine(resolved_dir)
    register_ui(engine, browser_mode=False, owns_engine=True)
    try:
        ui.run(
            title=_APP_TITLE,
            native=True,
            window_size=(1240, 800),
            reload=False,
            show_welcome_message=False,
            storage_secret=_load_or_create_storage_secret(resolved_dir),
        )
    finally:
        engine.close()


def run_web_app(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    data_dir: str | Path | None = None,
    access_password: str | None = None,
) -> None:
    """Launch the browser server backed by SQLite."""
    resolved_dir = Path(data_dir).expanduser().resolve() if data_dir else default_data_dir()
    engine = BatchEngine(resolved_dir)
    if access_password is not None:
        cfg = engine.get_settings()
        cfg.access_password = access_password
        engine.update_settings(cfg)
    register_ui(engine, browser_mode=True, owns_engine=True)
    try:
        ui.run(
            host=host,
            port=port,
            title=_APP_TITLE,
            native=False,
            show=open_browser,
            reload=False,
            show_welcome_message=False,
            storage_secret=_load_or_create_storage_secret(resolved_dir),
        )
    finally:
        engine.close()
