from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from PySide6.QtCore import (
    QAbstractTableModel,
    QItemSelection,
    QItemSelectionModel,
    QModelIndex,
    Qt,
    Signal,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from app.ui.styles import PRIMARY_COLOR, PRIMARY_HOVER
from app.watch_folder_classifier import extract_related_search_queries
from app.watch_folder_state import (
    STATUS_DRAFT_READY,
    STATUS_ERROR,
    STATUS_IGNORED,
    STATUS_IMPORTED,
    STATUS_NEEDS_REVIEW,
    STATUS_OUTGOING,
    STATUS_QUEUED,
)


def _format_size(size_bytes: int) -> str:
    size = max(0, int(size_bytes or 0))
    if size < 1024:
        return f"{size} Б"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} КБ"
    return f"{size / (1024 * 1024):.1f} МБ"


def _format_mtime(mtime_ns: int) -> str:
    try:
        ts = int(mtime_ns or 0) / 1_000_000_000
        if ts <= 0:
            return "—"
        return datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M")
    except Exception:
        return "—"


def _secondary_btn_style() -> str:
    return (
        "QPushButton { background:#FFFFFF; color:#344054; border:1px solid #D0D5DD; "
        "border-radius:8px; padding:6px 12px; font-weight:600; } "
        "QPushButton:hover { background:#F8FAFC; border-color:#98A2B3; } "
        "QPushButton:disabled { color:#98A2B3; background:#F9FAFB; }"
    )


def _primary_btn_style() -> str:
    return (
        f"QPushButton {{ background:{PRIMARY_COLOR}; color:#FFFFFF; border:none; "
        "border-radius:8px; padding:7px 14px; font-weight:700; } "
        f"QPushButton:hover {{ background:{PRIMARY_HOVER}; }} "
        "QPushButton:disabled { background:#93C5FD; }"
    )


class WatchFolderBaselineDialog(QDialog):
    """Initial Watch Folder scan progress and baseline policy choice."""

    decision_chosen = Signal(str)
    cancel_requested = Signal()

    def __init__(self, folder_path: str, parent=None):
        super().__init__(parent)
        self.folder_path = str(folder_path or "")
        self.chosen_mode: str = ""
        self._force_closing = False
        self._finished_analysis = False

        self.setWindowTitle("Подключение папки наблюдения")
        self.setMinimumWidth(560)
        self.resize(600, 340)
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        title = QLabel("Первичное сканирование папки наблюдения")
        title.setStyleSheet("font-size:16px; font-weight:750; color:#101828;")
        root.addWidget(title)

        folder_label = QLabel(f"Папка: {self.folder_path}")
        folder_label.setWordWrap(True)
        folder_label.setStyleSheet("color:#475467; font-size:12px;")
        root.addWidget(folder_label)

        self.note_label = QLabel(
            "Папка открывается строго на чтение: файлы в ней не перемещаются, не переименовываются и не удаляются."
        )
        self.note_label.setWordWrap(True)
        self.note_label.setStyleSheet(
            "background:#F8FAFC; border:1px solid #EAECF0; border-radius:8px; "
            "padding:8px 10px; color:#344054; font-size:12px;"
        )
        root.addWidget(self.note_label)

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setRange(0, 0)
        root.addWidget(self.progress_bar)

        self.status_label = QLabel("Анализ файлов и проверка базы данных (без запуска OCR)…")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("color:#344054; font-size:12px;")
        root.addWidget(self.status_label)

        self.summary_frame = QFrame(self)
        self.summary_frame.setStyleSheet(
            "QFrame { background:#F8FAFC; border:1px solid #E4E7EC; border-radius:10px; }"
        )
        sum_layout = QVBoxLayout(self.summary_frame)
        sum_layout.setContentsMargins(12, 10, 12, 10)
        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        self.summary_label.setStyleSheet("border:none; color:#101828; font-size:13px;")
        sum_layout.addWidget(self.summary_label)
        self.summary_frame.hide()
        root.addWidget(self.summary_frame)

        root.addStretch()

        self.actions_col = QVBoxLayout()
        self.actions_col.setSpacing(8)

        self.baseline_only_btn = QPushButton(
            "Отслеживать только новые файлы с этого момента (рекомендуется)"
        )
        self.baseline_only_btn.setStyleSheet(_primary_btn_style())
        self.baseline_only_btn.clicked.connect(lambda: self._pick_mode("baseline_only"))
        self.baseline_only_btn.hide()

        self.queue_missing_btn = QPushButton(
            "Поставить недостающие файлы в фоновую очередь"
        )
        self.queue_missing_btn.setStyleSheet(_secondary_btn_style())
        self.queue_missing_btn.clicked.connect(lambda: self._pick_mode("queue_missing"))
        self.queue_missing_btn.hide()

        self.actions_col.addWidget(self.baseline_only_btn)
        self.actions_col.addWidget(self.queue_missing_btn)
        root.addLayout(self.actions_col)

        bottom = QHBoxLayout()
        bottom.addStretch()
        self.cancel_btn = QPushButton("Отмена")
        self.cancel_btn.setStyleSheet(_secondary_btn_style())
        self.cancel_btn.clicked.connect(self._on_cancel)
        bottom.addWidget(self.cancel_btn)
        root.addLayout(bottom)

    def set_progress(self, current: int, total: int, message: str) -> None:
        if total > 0:
            self.progress_bar.setRange(0, total)
            self.progress_bar.setValue(min(current, total))
        else:
            self.progress_bar.setRange(0, 0)
        if message:
            self.status_label.setText(message)

    def show_summary(self, summary: dict[str, Any]) -> None:
        self._finished_analysis = True
        self.progress_bar.hide()
        total = int(summary.get("total") if summary.get("total") is not None else (summary.get("total_pdfs") or 0))
        imported = int(summary.get("imported") if summary.get("imported") is not None else (summary.get("already_imported") or 0))
        incoming = int(summary.get("incoming") if summary.get("incoming") is not None else (summary.get("incoming_candidates") or 0))
        outgoing = int(summary.get("outgoing") or 0)
        review = int(summary.get("needs_review") or 0)
        ignored = int(summary.get("ignored") if summary.get("ignored") is not None else (summary.get("already_ignored") or 0))

        self.status_label.setText("Первичный анализ завершён. Выберите режим запуска:")
        self.summary_label.setText(
            "\n".join(
                [
                    f"Всего PDF в папке: {total}",
                    f"Уже есть в реестре (по SHA-256): {imported}",
                    f"Игнорируемые по правилам/хэшу: {ignored}",
                    f"Новых/недостающих входящих кандидатов: {incoming}",
                    f"Исходящих писем: {outgoing}",
                    f"Спорных файлов (требуют решения): {review}",
                ]
            )
        )
        self.summary_frame.show()
        self.baseline_only_btn.show()
        self.queue_missing_btn.setVisible(incoming > 0 or review > 0)
        self.cancel_btn.setText("Закрыть")

    def show_error(self, message: str) -> None:
        self._finished_analysis = True
        self.progress_bar.hide()
        self.status_label.setText(f"Ошибка анализа: {message}")
        self.status_label.setStyleSheet("color:#B42318; font-size:12px; font-weight:600;")
        self.cancel_btn.setText("Закрыть")

    def _pick_mode(self, mode: str) -> None:
        self.chosen_mode = mode
        self.decision_chosen.emit(mode)
        self.accept()

    def _on_cancel(self) -> None:
        if not self._finished_analysis:
            self.cancel_requested.emit()
        self.reject()

    def force_close(self) -> None:
        self._force_closing = True
        self.reject()

    def reject(self) -> None:
        if not self._finished_analysis and not self._force_closing:
            self.cancel_requested.emit()
        super().reject()


class WatchFolderRelatedRequestDialog(QDialog):
    """Find an open incoming request related to an outgoing PDF without modifying PDFs."""

    def __init__(
        self,
        *,
        filename: str,
        outgoing_meta: dict[str, Any] | None,
        search_callback: Callable[[list[str]], list[Any]],
        parent=None,
    ):
        super().__init__(parent)
        self.filename = str(filename or "")
        self.outgoing_meta = dict(outgoing_meta or {})
        self.search_callback = search_callback
        self.selected_request: Any | None = None
        self._results: list[Any] = []

        self.setWindowTitle("Поиск связанной заявки")
        self.setMinimumSize(760, 480)
        self.resize(820, 520)
        self._build_ui()
        self._run_search()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        header = QLabel(f"Исходящий файл: {self.filename}")
        header.setWordWrap(True)
        header.setStyleSheet("font-size:14px; font-weight:750; color:#101828;")
        root.addWidget(header)

        meta_parts: list[str] = []
        if self.outgoing_meta.get("number"):
            meta_parts.append(f"№ {self.outgoing_meta['number']}")
        if self.outgoing_meta.get("date"):
            meta_parts.append(f"от {self.outgoing_meta['date']}")
        if self.outgoing_meta.get("recipient"):
            meta_parts.append(f"получатель: {self.outgoing_meta['recipient']}")
        meta_text = " · ".join(meta_parts) if meta_parts else "Метаданные из имени файла не извлечены"
        meta_label = QLabel(
            f"{meta_text}. Открытие карточки не перезаписывает исходный входящий PDF."
        )
        meta_label.setWordWrap(True)
        meta_label.setStyleSheet("color:#475467; font-size:12px;")
        root.addWidget(meta_label)

        search_row = QHBoxLayout()
        search_row.setSpacing(8)
        self.query_edit = QLineEdit(self)
        self.query_edit.setPlaceholderText("Фамилия, организация (например КЗВО), номер, заметка...")
        initial_queries = extract_related_search_queries(self.filename)
        if not initial_queries and self.outgoing_meta.get("recipient"):
            initial_queries = [str(self.outgoing_meta["recipient"])]
        self.query_edit.setText(" ".join(initial_queries))
        self.query_edit.returnPressed.connect(self._run_search)
        search_btn = QPushButton("Найти")
        search_btn.setStyleSheet(_primary_btn_style())
        search_btn.clicked.connect(self._run_search)
        search_row.addWidget(self.query_edit, 1)
        search_row.addWidget(search_btn)
        root.addLayout(search_row)

        self.table = QTableWidget(0, 6, self)
        self.table.setHorizontalHeaderLabels(
            ["№", "Дата", "Срок", "Отправитель / ведомство", "Тема / заметка", "Статус"]
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.table.itemDoubleClicked.connect(lambda _item: self._open_selected())
        self.table.itemSelectionChanged.connect(self._sync_buttons)
        root.addWidget(self.table, 1)

        self.empty_label = QLabel("Открытые подходящие заявки не найдены. Измените поисковый запрос.")
        self.empty_label.setStyleSheet("color:#667085; font-size:12px;")
        self.empty_label.hide()
        root.addWidget(self.empty_label)

        footer = QHBoxLayout()
        footer.addStretch()
        self.open_btn = QPushButton("Открыть карточку заявки")
        self.open_btn.setStyleSheet(_primary_btn_style())
        self.open_btn.setEnabled(False)
        self.open_btn.clicked.connect(self._open_selected)
        close_btn = QPushButton("Закрыть")
        close_btn.setStyleSheet(_secondary_btn_style())
        close_btn.clicked.connect(self.reject)
        footer.addWidget(self.open_btn)
        footer.addWidget(close_btn)
        root.addLayout(footer)

    def _run_search(self) -> None:
        raw = self.query_edit.text().strip()
        queries = [tok for tok in raw.replace(",", " ").split() if len(tok) >= 2]
        if not queries and raw:
            queries = [raw]
        try:
            self._results = list(self.search_callback(queries) or [])
        except Exception:
            self._results = []

        self.table.setRowCount(len(self._results))
        for row, req in enumerate(self._results):
            req_id = str(getattr(req, "id", "") or "")
            req_date = str(getattr(req, "received_date", "") or "—")
            due_date = str(getattr(req, "due_date", "") or "—")
            sender = " · ".join(
                part
                for part in (
                    str(getattr(req, "from_person", "") or "").strip(),
                    str(getattr(req, "from_department", "") or "").strip(),
                )
                if part
            ) or "—"
            subject = " · ".join(
                part
                for part in (
                    str(getattr(req, "request_subject", "") or "").strip(),
                    str(getattr(req, "note", "") or "").strip(),
                )
                if part
            ) or "—"
            status = str(getattr(req, "status", "") or "—")
            for col, text in enumerate((req_id, req_date, due_date, sender, subject, status)):
                item = QTableWidgetItem(text)
                item.setData(Qt.ItemDataRole.UserRole, req)
                self.table.setItem(row, col, item)

        self.empty_label.setVisible(not self._results)
        if self._results:
            self.table.selectRow(0)
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.open_btn.setEnabled(self._current_selected_request() is not None)

    def _current_selected_request(self):
        selected_rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        if not selected_rows:
            return None
        row = selected_rows[0].row()
        if 0 <= row < len(self._results):
            return self._results[row]
        return None

    def _open_selected(self) -> None:
        req = self._current_selected_request()
        if req is None:
            return
        self.selected_request = req
        self.accept()


class _WatchFolderTableModel(QAbstractTableModel):
    """Lightweight virtualized table model backed by preformatted record rows."""

    def __init__(self, headers: list[str], parent=None):
        super().__init__(parent)
        self._headers = list(headers)
        self._rows: list[tuple[tuple[str, ...], str | dict[int, str], dict[str, Any]]] = []

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._headers)

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> Any:
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            if 0 <= section < len(self._headers):
                return self._headers[section]
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        row = index.row()
        col = index.column()
        if not (0 <= row < len(self._rows)) or not (0 <= col < len(self._headers)):
            return None
        cols, tooltip, rec = self._rows[row]
        if role == Qt.ItemDataRole.DisplayRole:
            return cols[col]
        if role == Qt.ItemDataRole.ToolTipRole:
            if isinstance(tooltip, dict):
                return tooltip.get(col, cols[col])
            return tooltip if col == 0 else cols[col]
        if role == Qt.ItemDataRole.UserRole:
            return rec
        return None

    def set_rows(self, rows: list[tuple[tuple[str, ...], str | dict[int, str], dict[str, Any]]]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()

    def record_at(self, row: int) -> dict[str, Any] | None:
        if 0 <= row < len(self._rows):
            return self._rows[row][2]
        return None


class _WatchFolderTableView(QTableView):
    """QTableView with fixed row geometry and rowCount() compatibility helper."""

    def rowCount(self) -> int:
        model = self.model()
        return model.rowCount() if model is not None else 0


def _build_watch_table(
    parent: QWidget,
    headers: list[str],
    *,
    widths: list[int],
    stretch_col: int,
    multi_select: bool,
    on_selection_changed: Callable[[], None],
) -> _WatchFolderTableView:
    table = _WatchFolderTableView(parent)
    model = _WatchFolderTableModel(headers, table)
    table.setModel(model)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(
        QAbstractItemView.SelectionMode.ExtendedSelection
        if multi_select
        else QAbstractItemView.SelectionMode.SingleSelection
    )
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSortingEnabled(False)
    table.setWordWrap(False)
    table.setTextElideMode(Qt.TextElideMode.ElideRight)
    table.setAlternatingRowColors(True)

    v_header = table.verticalHeader()
    v_header.setVisible(False)
    v_header.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
    v_header.setDefaultSectionSize(28)

    h_header = table.horizontalHeader()
    h_header.setStretchLastSection(False)
    for col, width in enumerate(widths):
        mode = (
            QHeaderView.ResizeMode.Stretch
            if col == stretch_col
            else QHeaderView.ResizeMode.Interactive
        )
        h_header.setSectionResizeMode(col, mode)
        table.setColumnWidth(col, width)

    if table.selectionModel() is not None:
        table.selectionModel().selectionChanged.connect(lambda *_a: on_selection_changed())
    return table


def _apply_watch_table_rows(
    table: _WatchFolderTableView,
    rows: list[tuple[tuple[str, ...], str, dict[str, Any]]],
    restore_rels: list[str],
) -> None:
    model = table.model()
    if not isinstance(model, _WatchFolderTableModel):
        return
    restore_set = set(restore_rels)
    table.setUpdatesEnabled(False)
    table.blockSignals(True)
    table.setSortingEnabled(False)
    try:
        model.set_rows(rows)
        sel_model = table.selectionModel()
        if sel_model is not None and restore_set and rows:
            selection = QItemSelection()
            last_col = max(0, model.columnCount() - 1)
            for row_idx, (_cols, _tip, rec) in enumerate(rows):
                if str(rec.get("rel_path") or "") in restore_set:
                    selection.select(
                        model.index(row_idx, 0),
                        model.index(row_idx, last_col),
                    )
            if not selection.isEmpty():
                sel_model.select(
                    selection,
                    QItemSelectionModel.SelectionFlag.ClearAndSelect
                    | QItemSelectionModel.SelectionFlag.Rows,
                )
    finally:
        table.blockSignals(False)
        table.setUpdatesEnabled(True)


def _selected_table_records(table: _WatchFolderTableView) -> list[dict[str, Any]]:
    sel_model = table.selectionModel()
    model = table.model()
    if sel_model is None or not isinstance(model, _WatchFolderTableModel):
        return []
    out: list[dict[str, Any]] = []
    for idx in sel_model.selectedRows():
        rec = model.record_at(idx.row())
        if rec is not None:
            out.append(rec)
    return out


def _selected_table_rels(table: _WatchFolderTableView) -> list[str]:
    return [
        str(rec.get("rel_path") or "")
        for rec in _selected_table_records(table)
        if str(rec.get("rel_path") or "")
    ]


class WatchFolderInboxDialog(QDialog):
    """Clean single-table queue window ('Очередь из папки') without tabs."""

    start_review_requested = Signal()
    archive_requested = Signal()
    open_draft_requested = Signal(str)
    preview_pdf_requested = Signal(str)
    retry_ocr_requested = Signal(list)
    queue_selected_requested = Signal(list)
    ignore_requested = Signal(list)
    refresh_requested = Signal()
    pause_toggled = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._force_closing = False
        self._paused = False
        self._active_ocr_rel = ""
        self._last_revision: int | None = None
        self.rebuild_count: int = 0
        self._records: list[dict[str, Any]] = []
        self._counts: dict[str, int] = {}

        self.setWindowTitle("Очередь из папки")
        self.setMinimumSize(760, 480)
        self.resize(900, 580)
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.summary_label = QLabel("Очередь пуста")
        self.summary_label.setWordWrap(True)
        self.summary_label.setStyleSheet("font-size:13px; font-weight:700; color:#101828;")
        top.addWidget(self.summary_label, 1)

        self.pause_button = QPushButton("Остановить OCR")
        self.pause_button.setStyleSheet(_secondary_btn_style())
        self.pause_button.clicked.connect(self.pause_toggled.emit)

        self.refresh_button = QPushButton("Обновить")
        self.refresh_button.setStyleSheet(_secondary_btn_style())
        self.refresh_button.clicked.connect(self.refresh_requested.emit)

        top.addWidget(self.pause_button)
        top.addWidget(self.refresh_button)
        root.addLayout(top)

        self.queue_table = _build_watch_table(
            self,
            ["Файл", "Статус", "Предпросмотр / От кого", "Изменён"],
            widths=[260, 130, 220, 135],
            stretch_col=0,
            multi_select=True,
            on_selection_changed=self._sync_action_buttons,
        )
        self.ready_table = self.queue_table
        self.queue_table.doubleClicked.connect(lambda _idx: self._on_double_click())
        root.addWidget(self.queue_table, 1)

        self.error_detail_label = QLabel("")
        self.error_detail_label.setWordWrap(True)
        self.error_detail_label.setStyleSheet(
            "background:#FEF2F2; border:1px solid #FECACA; border-radius:8px; "
            "padding:7px 10px; color:#B42318; font-size:12px;"
        )
        self.error_detail_label.hide()
        root.addWidget(self.error_detail_label)

        bottom = QHBoxLayout()
        bottom.setSpacing(8)

        self.archive_button = QPushButton("Исходящие и скрытые…")
        self.archive_button.setStyleSheet(
            "QPushButton { background:transparent; border:none; color:#475467; "
            "font-size:12px; font-weight:600; padding:4px 6px; text-decoration:underline; } "
            "QPushButton:hover { color:#1D4ED8; }"
        )
        self.archive_button.clicked.connect(self.archive_requested.emit)
        bottom.addWidget(self.archive_button)
        bottom.addStretch()

        self.retry_ocr_btn = QPushButton("Повторить OCR")
        self.retry_ocr_btn.setStyleSheet(_secondary_btn_style())
        self.retry_ocr_btn.setEnabled(False)
        self.retry_ocr_btn.clicked.connect(self._emit_retry_ocr_selected)

        self.queue_selected_btn = QPushButton("В очередь OCR")
        self.queue_selected_btn.setStyleSheet(_secondary_btn_style())
        self.queue_selected_btn.setEnabled(False)
        self.queue_selected_btn.hide()
        self.queue_selected_btn.clicked.connect(self._emit_queue_selected)

        self.preview_btn = QPushButton("Открыть PDF")
        self.preview_btn.setStyleSheet(_secondary_btn_style())
        self.preview_btn.clicked.connect(self._emit_preview_selected)

        self.ignore_btn = QPushButton("Не обрабатывать")
        self.ignore_btn.setStyleSheet(_secondary_btn_style())
        self.ignore_btn.clicked.connect(self._emit_ignore_selected)

        self.start_review_btn = QPushButton("Приступить к рассмотрению")
        self.start_review_btn.setStyleSheet(_primary_btn_style())
        self.start_review_btn.setEnabled(False)
        self.start_review_btn.clicked.connect(self.start_review_requested.emit)

        bottom.addWidget(self.retry_ocr_btn)
        bottom.addWidget(self.queue_selected_btn)
        bottom.addWidget(self.preview_btn)
        bottom.addWidget(self.ignore_btn)
        bottom.addWidget(self.start_review_btn)
        root.addLayout(bottom)

    def refresh_from_store(
        self,
        records: list[dict[str, Any]],
        counts: dict[str, int],
        *,
        paused: bool = False,
        state_revision: int | None = None,
        active_ocr_rel: str = "",
    ) -> None:
        paused_flag = bool(paused)
        ocr_rel = str(active_ocr_rel or "")
        if (
            state_revision is not None
            and state_revision == self._last_revision
            and paused_flag == self._paused
            and ocr_rel == self._active_ocr_rel
        ):
            return

        self._last_revision = state_revision
        self._paused = paused_flag
        self._active_ocr_rel = ocr_rel
        self._records = list(records or [])
        self._counts = dict(counts or {})

        queue_records = [
            rec
            for rec in self._records
            if rec.get("status") in {STATUS_DRAFT_READY, STATUS_QUEUED, STATUS_ERROR, STATUS_NEEDS_REVIEW}
        ]
        order = {STATUS_DRAFT_READY: 0, STATUS_ERROR: 1, STATUS_NEEDS_REVIEW: 2, STATUS_QUEUED: 3}
        queue_records.sort(
            key=lambda r: (
                order.get(r.get("status"), 9),
                0 if str(r.get("rel_path") or "") == ocr_rel else 1,
                -int(r.get("mtime_ns") or 0),
                str(r.get("name") or "").lower(),
            )
        )

        rows: list[tuple[tuple[str, ...], str | dict[int, str], dict[str, Any]]] = []
        for rec in queue_records:
            rel = str(rec.get("rel_path") or "")
            name = str(rec.get("name") or rel)
            status = str(rec.get("status") or "")
            summary = rec.get("draft_summary") or {}
            if status == STATUS_DRAFT_READY:
                status_text = "Готов"
                parts = [
                    str(summary.get(k) or "").strip()
                    for k in ("from_person", "from_department", "request_subject", "received_date")
                    if str(summary.get(k) or "").strip()
                ]
                detail = " · ".join(parts) or "Готов к рассмотрению"
            elif status == STATUS_ERROR:
                status_text = "Ошибка"
                raw_err = str(rec.get("error_message") or "Ошибка чтения PDF").strip()
                detail = raw_err.replace("\r\n", " ").replace("\n", " ")
                cell_tips = {0: rel or name, 2: raw_err}
            elif status == STATUS_NEEDS_REVIEW:
                status_text = "Требует решения"
                detail = "Ручной разбор — выберите «В очередь OCR» или «Не обрабатывать»"
                cell_tips = {0: rel or name, 2: detail}
            else:
                is_active = bool(ocr_rel and rel == ocr_rel and not paused_flag)
                status_text = "Распознаётся…" if is_active else "В очереди"
                detail = "Идёт распознавание…" if is_active else "Ожидает фоновой обработки"
                cell_tips = {0: rel or name, 2: detail}
            if status == STATUS_DRAFT_READY:
                cell_tips = {0: rel or name, 2: detail}
            updated = (
                str(rec.get("updated_at") or "")[:16].replace("T", " ")
                or _format_mtime(int(rec.get("mtime_ns") or 0))
            )
            rows.append(((name, status_text, detail, updated), cell_tips, rec))

        restore_rels = _selected_table_rels(self.queue_table)
        _apply_watch_table_rows(self.queue_table, rows, restore_rels)
        self.rebuild_count += 1

        draft_n = int(self._counts.get(STATUS_DRAFT_READY, 0))
        queued_n = int(self._counts.get(STATUS_QUEUED, 0))
        error_n = int(self._counts.get(STATUS_ERROR, 0))
        review_n = int(self._counts.get(STATUS_NEEDS_REVIEW, 0))

        if paused_flag:
            summary = "Обработка остановлена"
            if draft_n or queued_n:
                summary += f" · Готово к рассмотрению: {draft_n} · В очереди: {queued_n}"
            if review_n > 0:
                summary += f" · Требуют решения: {review_n}"
            if error_n > 0:
                summary += f" · Ошибок: {error_n}"
        elif draft_n == 0 and queued_n == 0 and error_n == 0 and review_n == 0:
            summary = "Очередь пуста"
        else:
            summary = f"Готово к рассмотрению: {draft_n} · В очереди: {queued_n}"
            if review_n > 0:
                summary += f" · Требуют решения: {review_n}"
            if error_n > 0:
                summary += f" · Ошибок: {error_n}"

        self.summary_label.setText(summary)
        self.queue_selected_btn.setVisible(review_n > 0)
        self.pause_button.setText("Возобновить OCR" if paused_flag else "Остановить OCR")
        self.start_review_btn.setText(
            f"Приступить к рассмотрению ({draft_n})" if draft_n > 0 else "Приступить к рассмотрению"
        )
        self.start_review_btn.setEnabled(draft_n > 0)
        self._sync_action_buttons()

    def _on_double_click(self) -> None:
        recs = _selected_table_records(self.queue_table)
        if not recs:
            return
        rec = recs[0]
        if rec.get("status") != STATUS_DRAFT_READY:
            return
        rel = str(rec.get("rel_path") or "")
        if rel:
            self.open_draft_requested.emit(rel)

    def _emit_preview_selected(self) -> None:
        rels = _selected_table_rels(self.queue_table)
        if rels:
            self.preview_pdf_requested.emit(rels[0])

    def _emit_ignore_selected(self) -> None:
        rels = _selected_table_rels(self.queue_table)
        if rels:
            self.ignore_requested.emit(rels)

    def _emit_retry_ocr_selected(self) -> None:
        rels = [
            str(rec.get("rel_path") or "")
            for rec in _selected_table_records(self.queue_table)
            if rec.get("status") == STATUS_ERROR and str(rec.get("rel_path") or "")
        ]
        if rels:
            self.retry_ocr_requested.emit(rels)

    def _emit_queue_selected(self) -> None:
        rels = [
            str(rec.get("rel_path") or "")
            for rec in _selected_table_records(self.queue_table)
            if rec.get("status") == STATUS_NEEDS_REVIEW and str(rec.get("rel_path") or "")
        ]
        if rels:
            self.queue_selected_requested.emit(rels)

    def _sync_action_buttons(self) -> None:
        recs = _selected_table_records(self.queue_table)
        error_recs = [r for r in recs if r.get("status") == STATUS_ERROR]
        review_recs = [r for r in recs if r.get("status") == STATUS_NEEDS_REVIEW]
        self.retry_ocr_btn.setEnabled(bool(error_recs))
        self.queue_selected_btn.setEnabled(bool(review_recs))
        if review_recs:
            self.queue_selected_btn.setVisible(True)
        self.preview_btn.setEnabled(len(recs) == 1)
        self.ignore_btn.setEnabled(bool(recs))
        if error_recs:
            first_err = str(error_recs[0].get("error_message") or "Ошибка чтения PDF").strip()
            prefix = f"Ошибка ({error_recs[0].get('name') or error_recs[0].get('rel_path')}): "
            self.error_detail_label.setText(prefix + first_err)
            self.error_detail_label.show()
        else:
            self.error_detail_label.clear()
            self.error_detail_label.hide()

    def force_close(self) -> None:
        self._force_closing = True
        self.close()


class WatchFolderArchiveDialog(QDialog):
    """Secondary management dialog with two tabs: Outgoing letters & Hidden (ignored) files."""

    preview_pdf_requested = Signal(str)
    ignore_requested = Signal(list)
    unignore_requested = Signal(list)
    manual_process_requested = Signal(str)
    find_related_requested = Signal(str)
    ignore_all_requested = Signal()
    refresh_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._force_closing = False
        self._last_revision: int | None = None
        self.rebuild_count: int = 0
        self._records: list[dict[str, Any]] = []
        self._counts: dict[str, int] = {}
        self._bucketed_records: list[list[dict[str, Any]]] = [[], []]
        self._tab_dirty: list[bool] = [False, False]

        self.setWindowTitle("Исходящие и скрытые файлы")
        self.setMinimumSize(780, 500)
        self.resize(940, 600)
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.summary_label = QLabel("Исходящих: 0 · Скрытых: 0")
        self.summary_label.setWordWrap(True)
        self.summary_label.setStyleSheet("font-size:13px; font-weight:700; color:#101828;")
        top.addWidget(self.summary_label, 1)

        self.skip_all_button = QPushButton("Пропустить все текущие файлы")
        self.skip_all_button.setStyleSheet(_secondary_btn_style())
        self.skip_all_button.clicked.connect(self.ignore_all_requested.emit)

        self.refresh_button = QPushButton("Обновить")
        self.refresh_button.setStyleSheet(_secondary_btn_style())
        self.refresh_button.clicked.connect(self.refresh_requested.emit)

        top.addWidget(self.skip_all_button)
        top.addWidget(self.refresh_button)
        root.addLayout(top)

        self.tabs = QTabWidget(self)
        root.addWidget(self.tabs, 1)

        # Tab 0: Outgoing (ГУЗ КБСМП)
        outgoing_widget = QWidget(self.tabs)
        outgoing_layout = QVBoxLayout(outgoing_widget)
        outgoing_layout.setContentsMargins(10, 10, 10, 10)
        outgoing_layout.setSpacing(8)
        self.outgoing_table = _build_watch_table(
            outgoing_widget,
            ["Файл", "Номер", "Дата", "Адресат", "Изменён"],
            widths=[210, 95, 105, 220, 135],
            stretch_col=3,
            multi_select=True,
            on_selection_changed=self._sync_action_buttons,
        )
        outgoing_layout.addWidget(self.outgoing_table, 1)

        outgoing_actions = QHBoxLayout()
        self.outgoing_find_btn = QPushButton("Найти связанную заявку")
        self.outgoing_find_btn.setStyleSheet(_primary_btn_style())
        self.outgoing_find_btn.clicked.connect(
            lambda: self._emit_single_rel(self.outgoing_table, self.find_related_requested)
        )
        self.outgoing_manual_btn = QPushButton("Обработать вручную")
        self.outgoing_manual_btn.setStyleSheet(_secondary_btn_style())
        self.outgoing_manual_btn.clicked.connect(
            lambda: self._emit_single_rel(self.outgoing_table, self.manual_process_requested)
        )
        self.outgoing_preview_btn = QPushButton("Открыть PDF")
        self.outgoing_preview_btn.setStyleSheet(_secondary_btn_style())
        self.outgoing_preview_btn.clicked.connect(
            lambda: self._emit_single_rel(self.outgoing_table, self.preview_pdf_requested)
        )
        self.outgoing_ignore_btn = QPushButton("В игнор")
        self.outgoing_ignore_btn.setStyleSheet(_secondary_btn_style())
        self.outgoing_ignore_btn.clicked.connect(
            lambda: self._emit_multi_rels(self.outgoing_table, self.ignore_requested)
        )
        outgoing_actions.addWidget(self.outgoing_find_btn)
        outgoing_actions.addWidget(self.outgoing_manual_btn)
        outgoing_actions.addWidget(self.outgoing_preview_btn)
        outgoing_actions.addWidget(self.outgoing_ignore_btn)
        outgoing_actions.addStretch()
        outgoing_layout.addLayout(outgoing_actions)
        self.tabs.addTab(outgoing_widget, "Исходящие (0)")

        # Tab 1: Ignored (Hidden)
        ignored_widget = QWidget(self.tabs)
        ignored_layout = QVBoxLayout(ignored_widget)
        ignored_layout.setContentsMargins(10, 10, 10, 10)
        ignored_layout.setSpacing(8)
        self.ignored_table = _build_watch_table(
            ignored_widget,
            ["Файл", "Размер", "Изменён", "Относительный путь"],
            widths=[240, 85, 135, 220],
            stretch_col=3,
            multi_select=True,
            on_selection_changed=self._sync_action_buttons,
        )
        ignored_layout.addWidget(self.ignored_table, 1)

        ignored_actions = QHBoxLayout()
        self.ignored_restore_btn = QPushButton("Вернуть в обработку")
        self.ignored_restore_btn.setStyleSheet(_primary_btn_style())
        self.ignored_restore_btn.clicked.connect(
            lambda: self._emit_multi_rels(self.ignored_table, self.unignore_requested)
        )
        self.ignored_preview_btn = QPushButton("Открыть PDF")
        self.ignored_preview_btn.setStyleSheet(_secondary_btn_style())
        self.ignored_preview_btn.clicked.connect(
            lambda: self._emit_single_rel(self.ignored_table, self.preview_pdf_requested)
        )
        ignored_actions.addWidget(self.ignored_restore_btn)
        ignored_actions.addWidget(self.ignored_preview_btn)
        ignored_actions.addStretch()
        ignored_layout.addLayout(ignored_actions)
        self.tabs.addTab(ignored_widget, "Скрытые (0)")
        self.tabs.currentChanged.connect(self._on_tab_changed)

        bottom = QHBoxLayout()
        bottom.addStretch()
        close_btn = QPushButton("Закрыть")
        close_btn.setStyleSheet(_secondary_btn_style())
        close_btn.clicked.connect(self.close)
        bottom.addWidget(close_btn)
        root.addLayout(bottom)

    def _on_tab_changed(self, idx: int) -> None:
        self._refresh_tab_if_dirty(idx)
        self._sync_action_buttons()

    def _refresh_tab_if_dirty(self, idx: int) -> None:
        if not (0 <= idx < 2) or not self._tab_dirty[idx]:
            return
        table = self.outgoing_table if idx == 0 else self.ignored_table
        restore_rels = _selected_table_rels(table)
        rows = self._format_rows(idx, self._bucketed_records[idx])
        _apply_watch_table_rows(table, rows, restore_rels)
        self._tab_dirty[idx] = False
        self.rebuild_count += 1

    def refresh_from_store(
        self,
        records: list[dict[str, Any]],
        counts: dict[str, int],
        *,
        state_revision: int | None = None,
    ) -> None:
        if state_revision is not None and state_revision == self._last_revision:
            return
        self._last_revision = state_revision
        self._records = list(records or [])
        self._counts = dict(counts or {})

        outgoing_records = [rec for rec in self._records if rec.get("status") == STATUS_OUTGOING]
        ignored_records = [rec for rec in self._records if rec.get("status") == STATUS_IGNORED]
        self._bucketed_records = [outgoing_records, ignored_records]
        self._tab_dirty = [True, True]

        outgoing_n = int(self._counts.get(STATUS_OUTGOING, 0))
        ignored_n = int(self._counts.get(STATUS_IGNORED, 0))
        draft_n = int(self._counts.get(STATUS_DRAFT_READY, 0))
        queued_n = int(self._counts.get(STATUS_QUEUED, 0))
        error_n = int(self._counts.get(STATUS_ERROR, 0))
        review_n = int(self._counts.get(STATUS_NEEDS_REVIEW, 0))

        self.tabs.setTabText(0, f"Исходящие ({outgoing_n})")
        self.tabs.setTabText(1, f"Скрытые ({ignored_n})")
        self.summary_label.setText(f"Исходящих: {outgoing_n} · Скрытых: {ignored_n}")
        self.skip_all_button.setEnabled((draft_n + queued_n + error_n + review_n) > 0)

        self._refresh_tab_if_dirty(self.tabs.currentIndex())
        self._sync_action_buttons()

    @staticmethod
    def _format_rows(
        idx: int, records: list[dict[str, Any]]
    ) -> list[tuple[tuple[str, ...], str, dict[str, Any]]]:
        rows: list[tuple[tuple[str, ...], str | dict[int, str], dict[str, Any]]] = []
        if idx == 0:
            for rec in records:
                rel = str(rec.get("rel_path") or "")
                name = str(rec.get("name") or rel)
                meta = rec.get("outgoing_meta") or {}
                rows.append(
                    (
                        (
                            name,
                            str(meta.get("number") or "—"),
                            str(meta.get("date") or "—"),
                            str(meta.get("recipient") or "—"),
                            _format_mtime(int(rec.get("mtime_ns") or 0)),
                        ),
                        rel or name,
                        rec,
                    )
                )
            return rows

        for rec in records:
            rel = str(rec.get("rel_path") or "")
            name = str(rec.get("name") or rel)
            rows.append(
                (
                    (
                        name,
                        _format_size(int(rec.get("size") or 0)),
                        _format_mtime(int(rec.get("mtime_ns") or 0)),
                        rel,
                    ),
                    rel or name,
                    rec,
                )
            )
        return rows

    def _emit_single_rel(self, table: _WatchFolderTableView, sig: Signal) -> None:
        rels = _selected_table_rels(table)
        if rels:
            sig.emit(rels[0])

    def _emit_multi_rels(self, table: _WatchFolderTableView, sig: Signal) -> None:
        rels = _selected_table_rels(table)
        if rels:
            sig.emit(rels)

    def _sync_action_buttons(self) -> None:
        outgoing_rels = _selected_table_rels(self.outgoing_table)
        self.outgoing_find_btn.setEnabled(len(outgoing_rels) == 1)
        self.outgoing_manual_btn.setEnabled(len(outgoing_rels) == 1)
        self.outgoing_preview_btn.setEnabled(len(outgoing_rels) == 1)
        self.outgoing_ignore_btn.setEnabled(bool(outgoing_rels))

        ignored_rels = _selected_table_rels(self.ignored_table)
        self.ignored_restore_btn.setEnabled(bool(ignored_rels))
        self.ignored_preview_btn.setEnabled(len(ignored_rels) == 1)

    def force_close(self) -> None:
        self._force_closing = True
        self.close()
