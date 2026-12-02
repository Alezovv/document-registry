from pathlib import Path

from PySide6.QtCore import QDate, QPoint, QRect, QSignalBlocker, QSize, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QTextBlockFormat, QTextCursor
from PySide6.QtPdf import QPdfDocument
from PySide6.QtPdfWidgets import QPdfView
from PySide6.QtWidgets import (
    QCheckBox,
    QCompleter,
    QDialog,
    QFrame,
    QGridLayout,
    QLayout,
    QLayoutItem,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QProgressBar,
    QMessageBox,
    QMenu,
    QInputDialog,
    QListWidget,
    QListWidgetItem,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from app.ui.date_controls import NoWheelComboBox, SmartDateEdit
from app.parser_cache import ParserCache
from app.pdf_highlight_service import PdfHighlightPreview
from app.parser_review import FIELD_LABELS, REVIEWABLE_FIELDS, field_review_info, needs_review
from app.ui.dialogs.case_dialog import CaseDialog, CasePickerDialog
from app.ui.pdf_viewer_mixin import PdfViewerMixin
from app.ui.request_form_mixin import RequestFormMixin
from app.ui.styles import APP_STYLE, DIALOG_STYLE, STATUSES
from app.ui.svg_icons import svg_icon


class FlowLayout(QLayout):
    """Компактный layout с переносом кнопок на следующую строку."""

    def __init__(self, parent=None, spacing=6):
        super().__init__(parent)
        self._items = []
        self.setContentsMargins(0, 0, 0, 0)
        self.setSpacing(spacing)

    def addItem(self, item: QLayoutItem) -> None:
        self._items.append(item)
        self.invalidate()

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int):
        if 0 <= index < len(self._items):
            self.invalidate()
            return self._items.pop(index)
        return None

    def expandingDirections(self):
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QRect(0, 0, width, 0), True)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, False)

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    def minimumSize(self) -> QSize:
        size = QSize(0, 0)
        # Минимальная ширина определяется самой широкой кнопкой, а не суммой
        # всех вариантов — именно сумма раньше растягивала форму за пределы окна.
        for item in self._items:
            item_size = item.minimumSize()
            size.setWidth(max(size.width(), item_size.width()))
            size.setHeight(max(size.height(), item_size.height()))
        left, top, right, bottom = self.getContentsMargins()
        size += QSize(left + right, top + bottom)
        return size

    def _do_layout(self, rect: QRect, test_only: bool) -> int:
        left, top, right, bottom = self.getContentsMargins()
        x = rect.x() + left
        y = rect.y() + top
        line_height = 0
        effective_right = rect.x() + rect.width() - right
        spacing = max(0, self.spacing())

        for item in self._items:
            hint = item.sizeHint()
            if line_height > 0 and x + hint.width() > effective_right:
                x = rect.x() + left
                y += line_height + spacing
                line_height = 0

            available_width = max(1, effective_right - x)
            item_width = min(hint.width(), available_width)
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), QSize(item_width, hint.height())))
            x += hint.width() + spacing
            line_height = max(line_height, hint.height())

        return y + line_height + bottom - rect.y()


class RequestDialog(RequestFormMixin, PdfViewerMixin, QDialog):
    DELETE_RESULT = 2
    SWITCH_REQUEST_RESULT = 3
    WATCH_IGNORE_RESULT = 4
    WATCH_SKIP_RESULT = 5

    def __init__(
        self,
        parent=None,
        request=None,
        documents_dir=None,
        parsed=False,
        suggestions=None,
        parser_diagnostics=None,
        duplicate_info=None,
        request_service=None,
        batch_index: int | None = None,
        batch_total: int | None = None,
        has_more_in_queue: bool = False,
        watch_queue_mode: bool = False,
        watch_file_name: str = "",
        watch_pos: int | None = None,
        watch_total: int | None = None,
        watch_source_path: str | Path | None = None,
    ):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowMaximizeButtonHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        self._is_dirty = False
        self.main_window = parent
        self.request = request
        self.documents_dir = Path(documents_dir) if documents_dir else None
        self.selected_pdf = None
        self._force_closing = False
        self.detach_pdf_requested = False
        self.parsed = parsed
        self.suggestions = suggestions or {}
        self.parser_diagnostics = parser_diagnostics or {}
        self.duplicate_info = duplicate_info or {}
        self.request_service = request_service
        self.batch_index = int(batch_index) if batch_index is not None else None
        self.batch_total = int(batch_total) if batch_total is not None else None
        self.has_more_in_queue = bool(has_more_in_queue)
        self.watch_queue_mode = bool(watch_queue_mode)
        self.watch_file_name = str(watch_file_name or "").strip()
        self.watch_pos = int(watch_pos) if watch_pos is not None else None
        self.watch_total = int(watch_total) if watch_total is not None else None
        self.watch_source_path = Path(watch_source_path) if watch_source_path else None
        req_id = getattr(request, "id", None)
        raw_pending_ids = getattr(request, "_pending_case_ids", None) if (request is not None and req_id is None) else None
        pending_case_ids: set[int] = set()
        for cid in raw_pending_ids or ():
            try:
                pending_case_ids.add(int(cid))
            except (TypeError, ValueError):
                continue

        self.stop_queue_requested: bool = False
        self._pending_case_ids: set[int] = pending_case_ids
        self._pending_new_case_title = (
            str(getattr(request, "_pending_new_case_title", "") or "")
            if (request is not None and req_id is None)
            else ""
        )
        self._pending_new_case_note = (
            str(getattr(request, "_pending_new_case_note", "") or "")
            if (request is not None and req_id is None)
            else ""
        )
        self.switch_target_request_id: int | None = None
        self.switch_save_current = False
        from app.app_paths import get_app_paths
        self.parser_cache = ParserCache(get_app_paths().data / "parser_cache")
        self.pdf_highlight_preview = PdfHighlightPreview()
        self._pending_highlight_page = None
        self._highlight_field = None
        self._review_buttons: dict[str, QPushButton] = {}
        self._field_warning_badges: dict[object, QLabel] = {}
        self._applying_subject_line_height = False

        self.pdf_document = QPdfDocument(self)
        self.current_pdf_path = None

        base_title = (
            "Новый запрос"
            if request is None or req_id is None
            else f"Редактирование запроса #{req_id}"
        )
        if self.watch_queue_mode and self.watch_total and self.watch_total >= 1:
            wpos = max(1, min(self.watch_total, int(self.watch_pos or 1)))
            self.setWindowTitle(f"Новый запрос — Из папки ({wpos} из {self.watch_total})")
        elif self.watch_queue_mode:
            self.setWindowTitle("Новый запрос — Из папки")
        elif self.batch_total is not None and self.batch_total > 1:
            pos = max(1, min(self.batch_total, int(self.batch_index or 1)))
            self.setWindowTitle(f"{base_title} — Документ {pos} из {self.batch_total}")
        else:
            self.setWindowTitle(base_title)

        # Стартовый размер формы. Элементы вариантов переносятся внутри полей,
        # поэтому содержимое не должно расширять окно за пределы экрана.
        self.resize(720, 760)
        self.setMinimumSize(500, 600)

        self.setup_ui()
        self.finished.connect(lambda _result: self._cleanup_parser_preview())
        if request is not None:
            self.load_request()
            self.highlight_empty_fields()
        else:
            self._loaded = True

        self._refresh_related_cases()
        self._apply_parser_review_styles()

    def _review_widget(self, field: str):
        return {
            "received_date": getattr(self, "received_date", None),
            "from_department": getattr(self, "from_department", None),
            "from_position": getattr(self, "from_position", None),
            "from_person": getattr(self, "from_person", None),
            "to_person": getattr(self, "to_person", None),
            "request_subject": getattr(self, "request_subject", None),
        }.get(field)

    @staticmethod
    def _confidence_text(value: float) -> str:
        return f"{max(0, min(100, round(float(value or 0.0) * 100)))}%"

    def _set_review_field_value(self, field: str, value: str) -> None:
        widget = self._review_widget(field)
        if widget is None:
            return
        value = str(value or "")
        if field == "received_date":
            parsed = QDate.fromString(value, "dd.MM.yyyy")
            if parsed.isValid():
                widget.setDate(parsed)
        elif isinstance(widget, QTextEdit):
            widget.setPlainText(value)
            if widget is getattr(self, "request_subject", None):
                self._apply_subject_line_height(apply_all=True)
        elif isinstance(widget, QLineEdit):
            widget.setText(value)
        self._is_dirty = True

    def stop_queue(self) -> None:
        """Stop remaining queue items and close the current unsaved card immediately."""
        self.stop_queue_requested = True
        self._force_closing = True
        self._is_dirty = False
        super().reject()

    def _create_field_warning_badge(self, field_widget, parent: QWidget) -> QLabel:
        badge = QLabel("проверить", parent)
        badge.setStyleSheet(
            "QLabel { background-color: #FEF3C7; color: #B45309; "
            "border: 1px solid #FDE68A; border-radius: 5px; "
            "padding: 1px 6px; font-size: 10px; font-weight: 600; }"
        )
        badge.hide()
        self._field_warning_badges[field_widget] = badge
        return badge

    def _apply_subject_line_height(self, *, apply_all: bool = False) -> None:
        subject = getattr(self, "request_subject", None)
        if subject is None or self._applying_subject_line_height:
            return
        self._applying_subject_line_height = True
        target_height = 118
        target_type = QTextBlockFormat.LineHeightTypes.ProportionalHeight.value
        blocker = QSignalBlocker(subject)
        try:
            doc = subject.document()
            if apply_all:
                block = doc.begin()
                while block.isValid():
                    fmt = block.blockFormat()
                    if (
                        fmt.lineHeight() != target_height
                        or fmt.lineHeightType() != target_type
                    ):
                        cursor = QTextCursor(block)
                        new_fmt = QTextBlockFormat(fmt)
                        new_fmt.setLineHeight(target_height, target_type)
                        cursor.mergeBlockFormat(new_fmt)
                    block = block.next()
            else:
                cursor = subject.textCursor()
                fmt = cursor.blockFormat()
                if fmt.lineHeight() != target_height or fmt.lineHeightType() != target_type:
                    edit_cursor = QTextCursor(cursor.block())
                    new_fmt = QTextBlockFormat(fmt)
                    new_fmt.setLineHeight(target_height, target_type)
                    edit_cursor.mergeBlockFormat(new_fmt)
        finally:
            del blocker
            self._applying_subject_line_height = False

    def _show_field_review_menu(self, field: str, button: QPushButton) -> None:
        info = field_review_info(self.parser_diagnostics, field)
        menu = QMenu(button)
        current = str(info.get("value", "") or "").strip()
        if current:
            header = menu.addAction(f"Текущее: {current}")
            header.setEnabled(False)
        alternatives = info.get("alternatives") or []
        if alternatives:
            menu.addSeparator()
            for item in alternatives[:3]:
                if not isinstance(item, dict):
                    continue
                value = str(item.get("value", "") or "").strip()
                if not value:
                    continue
                conf = self._confidence_text(float(item.get("confidence", 0.0) or 0.0))
                source = str(item.get("source", "") or "")
                action = menu.addAction(f"Использовать: {value}  · {conf}")
                action.setToolTip(f"Источник: {source or '—'}")
                action.triggered.connect(lambda _checked=False, f=field, v=value: self._set_review_field_value(f, v))
        regions = info.get("source_blocks") or (self.parser_diagnostics.get("field_regions") or {}).get(field, [])
        if regions:
            menu.addSeparator()
            source_action = menu.addAction("Показать источник в PDF")
            source_action.triggered.connect(lambda _checked=False, f=field: self.focus_parser_source(f))
        menu.exec(button.mapToGlobal(button.rect().bottomLeft()))

    def _build_parser_review_bar(self, layout, parent) -> None:
        diagnostics = self.parser_diagnostics if isinstance(self.parser_diagnostics, dict) else {}
        results = diagnostics.get("field_results") or {}
        if not isinstance(results, dict) or not results:
            return
        bar = QFrame(parent)
        bar.setObjectName("parserReviewBar")
        bar.setStyleSheet(
            "QFrame#parserReviewBar { background:#F8FAFC; border:1px solid #E2E8F0; "
            "border-radius:9px; }"
        )
        outer = QVBoxLayout(bar)
        outer.setContentsMargins(8, 6, 8, 6)
        outer.setSpacing(5)
        caption = QLabel("Распознавание:", bar)
        caption.setStyleSheet("color:#64748B; font-size:11px; font-weight:700;")
        outer.addWidget(caption)

        badges = QGridLayout()
        badges.setContentsMargins(0, 0, 0, 0)
        badges.setHorizontalSpacing(5)
        badges.setVerticalSpacing(5)
        badge_index = 0
        for field in REVIEWABLE_FIELDS:
            info = field_review_info(diagnostics, field)
            value = str(info.get("value", "") or "").strip()
            confidence = float(info.get("confidence", 0.0) or 0.0)
            decision = str(info.get("decision", "") or "")
            missing = not value and confidence <= 0
            warning = (not missing) and decision in {"review", "suggestion", "low_confidence"}
            if missing:
                state_label = "Не найдено"
                btn_style = (
                    "QPushButton { background:#F8FAFC; color:#64748B; border:1px solid #E2E8F0; "
                    "border-radius:7px; padding:0 8px; font-size:10px; font-weight:700; } "
                    "QPushButton:hover { background:#F1F5F9; }"
                )
            elif warning:
                state_label = "Проверить"
                btn_style = (
                    "QPushButton { background:#FFFAEB; color:#B54708; border:1px solid #FEDF89; "
                    "border-radius:7px; padding:0 8px; font-size:10px; font-weight:700; } "
                    "QPushButton:hover { background:#FEF0C7; }"
                )
            else:
                state_label = "Распознано"
                btn_style = (
                    "QPushButton { background:#F0FDF4; color:#166534; border:1px solid #BBF7D0; "
                    "border-radius:7px; padding:0 8px; font-size:10px; font-weight:700; } "
                    "QPushButton:hover { background:#DCFCE7; }"
                )
            button = QPushButton(
                f"{FIELD_LABELS.get(field, field)} · {state_label}",
                bar,
            )
            button.setFixedHeight(29)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            button.setMinimumWidth(button.fontMetrics().horizontalAdvance(button.text()) + 24)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setStyleSheet(btn_style)
            source = str(info.get("source", "") or (diagnostics.get("field_sources") or {}).get(field, ""))
            button.setToolTip(
                f"Уверенность: {self._confidence_text(confidence)}\n"
                f"Решение: {decision or '—'}\nИсточник: {source or '—'}\n"
                "Нажмите для вариантов и перехода к месту в PDF."
            )
            button.clicked.connect(lambda _checked=False, f=field, b=button: self._show_field_review_menu(f, b))
            self._review_buttons[field] = button
            grid_row, grid_col = divmod(badge_index, 3)
            badges.addWidget(button, grid_row, grid_col)
            badge_index += 1

        for column in range(3):
            badges.setColumnStretch(column, 1)
        outer.addLayout(badges)
        layout.addWidget(bar)

    def _build_related_cases_card(self, form_layout: QVBoxLayout) -> None:
        card = QFrame(self.form_container)
        card.setObjectName("card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)
        title = QLabel("Связанные дела", card)
        title.setObjectName("sectionTitle")
        layout.addWidget(title)
        self.related_cases_summary = QLabel("", card)
        self.related_cases_summary.setWordWrap(True)
        self.related_cases_summary.setStyleSheet("color:#475467; font-size:12px;")
        layout.addWidget(self.related_cases_summary)
        self.related_cases_content = QVBoxLayout()
        self.related_cases_content.setSpacing(8)
        layout.addLayout(self.related_cases_content)

        actions = QHBoxLayout()
        self.related_add_button = QPushButton("Привязать к делу…", card)
        self.related_add_button.clicked.connect(self._choose_case_to_link)
        self.related_create_button = QPushButton("+ Создать дело", card)
        self.related_create_button.clicked.connect(self._create_case_from_request)

        related_btn_style = (
            "QPushButton { "
            "background-color: #FFFFFF; color: #344054; border: 1px solid #D0D5DD; "
            "border-radius: 8px; padding: 6px 14px; font-size: 13px; font-weight: 600; min-height: 20px; "
            "} "
            "QPushButton:hover { background-color: #F8FAFC; border-color: #98A2B3; color: #1D2939; } "
            "QPushButton:pressed { background-color: #F2F4F7; } "
            "QPushButton:disabled { background-color: #F8FAFC; color: #94A3B8; border-color: #EAECF0; }"
        )
        self.related_add_button.setStyleSheet(related_btn_style)
        self.related_create_button.setStyleSheet(related_btn_style)

        actions.addWidget(self.related_add_button)
        actions.addWidget(self.related_create_button)
        actions.addStretch(1)
        layout.addLayout(actions)
        if self.request_service is None:
            self.related_add_button.setEnabled(False)
            self.related_create_button.setEnabled(False)
        form_layout.addWidget(card)

    def get_request(self):
        request = super().get_request()
        request._pending_case_ids = sorted(self._pending_case_ids)
        request._pending_new_case_title = self._pending_new_case_title
        request._pending_new_case_note = self._pending_new_case_note
        return request

    def _clear_layout(self, layout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            child_layout = item.layout()
            if widget is not None:
                widget.deleteLater()
            elif child_layout is not None:
                self._clear_layout(child_layout)

    def _refresh_related_cases(self) -> None:
        if not hasattr(self, "related_cases_content"):
            return
        self._clear_layout(self.related_cases_content)
        if self.request_service is None:
            self.related_cases_summary.setText("Связанные дела недоступны в этом окне.")
            return

        is_saved = bool(self.request is not None and getattr(self.request, "id", None) is not None)
        linked_cases = self.request_service.get_cases_for_request(int(self.request.id)) if is_saved else []
        if not is_saved:
            cases_by_id = {int(item["id"]): item for item in self.request_service.list_cases(limit=1000)}
            pending_labels = [
                str(cases_by_id.get(case_id, {}).get("title", f"Дело #{case_id}"))
                for case_id in sorted(self._pending_case_ids)
            ]
            if self._pending_new_case_title:
                pending_labels.append(self._pending_new_case_title)
            if pending_labels:
                self.related_cases_summary.setText("Будет добавлен в дела: " + "; ".join(pending_labels))
            else:
                self.related_cases_summary.setText(
                    "После сохранения запрос можно связать с существующим делом или создать новое."
                )
        elif not linked_cases:
            self.related_cases_summary.setText("Запрос не привязан к делу.")
        else:
            self.related_cases_summary.setText(f"Запрос входит в {len(linked_cases)} связ. дел.")

        for case in linked_cases:
            case_id = int(case["id"])
            frame = QFrame(self.form_container)
            frame.setStyleSheet("QFrame { background:#F8FAFC; border:1px solid #E4E7EC; border-radius:8px; }")
            frame_layout = QVBoxLayout(frame)
            frame_layout.setContentsMargins(10, 8, 10, 8)
            frame_layout.setSpacing(6)
            heading = QLabel(f"{case.get('title', '')} · документов: {int(case.get('request_count', 0) or 0)}", frame)
            heading.setStyleSheet("font-weight:650; color:#344054; border:none; background:transparent;")
            frame_layout.addWidget(heading)
            members = QListWidget(frame)
            members.setMaximumHeight(118)
            members.setStyleSheet("QListWidget { border:none; background:transparent; } QListWidget::item { padding:4px; }")
            for member in case.get("requests_preview", []):
                request_id = int(member.get("id", 0) or 0)
                status = str(member.get("status", "") or "Новый")
                sender = str(member.get("from_department", "") or member.get("from_person", "") or "Отправитель не указан")
                subject = str(member.get("request_subject", "") or "Без описания").replace("\n", " ")
                number = str(member.get("document_number", "") or "").strip()
                number_part = f" · № {number}" if number else ""
                current_part = " · текущий" if request_id == getattr(self.request, "id", None) else ""
                label = f"#{request_id}{number_part} · {member.get('received_date') or 'без даты'} · {sender} · {subject[:62]} · {status}{current_part}"
                item = QListWidgetItem(label, members)
                item.setData(Qt.ItemDataRole.UserRole, request_id)
            members.itemDoubleClicked.connect(self._open_related_request_from_item)
            frame_layout.addWidget(members)
            row = QHBoxLayout()
            open_case = QPushButton("Открыть дело", frame)
            open_case.setStyleSheet(
                "QPushButton { background-color: #FFFFFF; color: #344054; border: 1px solid #D0D5DD; "
                "border-radius: 6px; padding: 4px 12px; font-size: 12px; font-weight: 600; min-height: 18px; } "
                "QPushButton:hover { background-color: #F8FAFC; border-color: #98A2B3; }"
            )
            open_case.clicked.connect(lambda _checked=False, cid=case_id: self._open_case_dialog(cid))
            unlink = QPushButton("Убрать текущий запрос", frame)
            unlink.setStyleSheet(
                "QPushButton { background-color: #FFF7F6; color: #B42318; border: 1px solid #FECDCA; "
                "border-radius: 6px; padding: 4px 12px; font-size: 12px; font-weight: 600; min-height: 18px; } "
                "QPushButton:hover { background-color: #FEE4E2; border-color: #FDA29B; }"
            )
            unlink.clicked.connect(lambda _checked=False, cid=case_id: self._remove_current_request_from_case(cid))
            row.addWidget(open_case)
            row.addWidget(unlink)
            row.addStretch(1)
            frame_layout.addLayout(row)
            self.related_cases_content.addWidget(frame)

        # Show relationships chosen for a not-yet-saved request.
        if not is_saved and self._pending_case_ids:
            cases_by_id = {int(item["id"]): item for item in self.request_service.list_cases(limit=1000)}
            for case_id in sorted(self._pending_case_ids):
                if case_id not in cases_by_id:
                    continue
                pending_row = QWidget(self.form_container)
                pending_layout = QHBoxLayout(pending_row)
                pending_layout.setContentsMargins(6, 3, 6, 3)
                pending_label = QLabel(
                    f"Будет добавлен: {cases_by_id[case_id].get('title', '')}", pending_row
                )
                pending_label.setWordWrap(True)
                pending_label.setStyleSheet("color:#175CD3; background:transparent; border:none;")
                remove_pending = QPushButton("Убрать", pending_row)
                remove_pending.setFixedHeight(28)
                remove_pending.setStyleSheet(
                    "QPushButton { background-color: #FFFFFF; color: #B42318; border: 1px solid #FDA29B; "
                    "border-radius: 6px; padding: 2px 10px; font-size: 12px; font-weight: 600; } "
                    "QPushButton:hover { background-color: #FEE4E2; border-color: #D92D20; }"
                )
                remove_pending.clicked.connect(
                    lambda _checked=False, cid=case_id: self._remove_pending_case(cid)
                )
                pending_layout.addWidget(pending_label, 1)
                pending_layout.addWidget(remove_pending)
                pending_row.setStyleSheet("background:#EFF8FF; border:1px solid #B2DDFF; border-radius:6px;")
                self.related_cases_content.addWidget(pending_row)
        if not is_saved and self._pending_new_case_title:
            pending_row = QWidget(self.form_container)
            pending_layout = QHBoxLayout(pending_row)
            pending_layout.setContentsMargins(6, 3, 6, 3)
            pending_label = QLabel(f"Будет создано: {self._pending_new_case_title}", pending_row)
            pending_label.setWordWrap(True)
            pending_label.setStyleSheet("color:#175CD3; background:transparent; border:none;")
            remove_pending = QPushButton("Убрать", pending_row)
            remove_pending.setFixedHeight(28)
            remove_pending.setStyleSheet(
                "QPushButton { background-color: #FFFFFF; color: #B42318; border: 1px solid #FDA29B; "
                "border-radius: 6px; padding: 2px 10px; font-size: 12px; font-weight: 600; } "
                "QPushButton:hover { background-color: #FEE4E2; border-color: #D92D20; }"
            )
            remove_pending.clicked.connect(self._remove_pending_new_case)
            pending_layout.addWidget(pending_label, 1)
            pending_layout.addWidget(remove_pending)
            pending_row.setStyleSheet("background:#EFF8FF; border:1px solid #B2DDFF; border-radius:6px;")
            self.related_cases_content.addWidget(pending_row)
        if not linked_cases and not self._pending_case_ids and not self._pending_new_case_title:
            empty = QLabel("Связи не добавлены.", self.form_container)
            empty.setStyleSheet("color:#667085; font-size:11px; background:transparent; border:none;")
            self.related_cases_content.addWidget(empty)

    def _choose_case_to_link(self) -> None:
        if self.request_service is None:
            return
        picker = CasePickerDialog(self.request_service, self)
        try:
            result = picker.exec()
            selected_case_id = picker.selected_case_id
            selected_action = getattr(picker, "selected_action", "link")
        finally:
            picker.deleteLater()
        if result != QDialog.DialogCode.Accepted or selected_case_id is None:
            return
        case_id = int(selected_case_id)
        if selected_action == "open":
            self._open_case_dialog(case_id)
            return
        if self.request is None or self.request.id is None:
            self._pending_case_ids.add(case_id)
            self._is_dirty = True
            self._refresh_related_cases()
            return
        try:
            added = self.request_service.add_request_to_case(case_id, int(self.request.id))
            if not added:
                QMessageBox.information(self, "Связь уже существует", "Этот запрос уже входит в выбранное дело.")
            self._refresh_related_cases()
        except Exception as error:
            QMessageBox.critical(self, "Ошибка привязки", f"Не удалось добавить запрос в дело:\n\n{error}")

    def _remove_pending_case(self, case_id: int) -> None:
        if int(case_id) in self._pending_case_ids:
            self._pending_case_ids.remove(int(case_id))
            self._is_dirty = True
            self._refresh_related_cases()

    def _remove_pending_new_case(self) -> None:
        self._pending_new_case_title = ""
        self._pending_new_case_note = ""
        self._is_dirty = True
        self._refresh_related_cases()

    def _default_case_title(self) -> str:
        who = self.to_person.text().strip() if hasattr(self, "to_person") else ""
        source = self.from_department.text().strip() if hasattr(self, "from_department") else ""
        subject = self.request_subject.toPlainText().replace("\n", " ").strip() if hasattr(self, "request_subject") else ""
        detail = who or subject[:55] or (f"запрос #{self.request.id}" if self.request and self.request.id else "запрос")
        if source:
            detail += f" — {source}"
        return f"Дело: {detail}"[:180]

    def _create_case_from_request(self) -> None:
        if self.request_service is None:
            return
        title, accepted = QInputDialog.getText(self, "Создать дело", "Название дела:", text=self._default_case_title())
        if not accepted or not title.strip():
            return
        if self.request is None or self.request.id is None:
            self._pending_new_case_title = title.strip()
            self._pending_new_case_note = ""
            self._is_dirty = True
            self._refresh_related_cases()
            return
        try:
            self.request_service.create_case(title.strip(), initial_request_ids=(int(self.request.id),))
            self._refresh_related_cases()
        except Exception as error:
            QMessageBox.critical(self, "Ошибка создания дела", f"Не удалось создать дело:\n\n{error}")

    def _remove_current_request_from_case(self, case_id: int) -> None:
        if self.request is None or self.request.id is None or self.request_service is None:
            return
        answer = QMessageBox.question(
            self, "Убрать из дела", f"Убрать запрос #{self.request.id} из этого дела?\n\nЗапрос и PDF останутся в реестре.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            remaining = self.request_service.remove_request_from_case(case_id, int(self.request.id))
        except Exception as error:
            QMessageBox.critical(self, "Ошибка", f"Не удалось убрать связь:\n\n{error}")
            return
        if remaining == 0:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("Пустое дело")
            box.setText("В деле больше нет связанных запросов.")
            keep = box.addButton("Оставить пустое дело", QMessageBox.ButtonRole.AcceptRole)
            delete = box.addButton("Удалить дело", QMessageBox.ButtonRole.DestructiveRole)
            box.setDefaultButton(keep)
            box.exec()
            if box.clickedButton() == delete:
                try:
                    self.request_service.delete_case(case_id)
                except Exception as error:
                    QMessageBox.critical(self, "Ошибка удаления", f"Связь уже удалена, но дело удалить не удалось:\n\n{error}")
        self._refresh_related_cases()

    def _open_case_dialog(self, case_id: int) -> None:
        if self.request_service is None:
            return
        dialog = CaseDialog(self.request_service, case_id, self)
        result = dialog.exec()
        self._refresh_related_cases()
        if result == CaseDialog.OPEN_REQUEST_RESULT and dialog.target_request_id is not None:
            self._request_switch_to(int(dialog.target_request_id))

    def _open_related_request_from_item(self, item: QListWidgetItem) -> None:
        target_id = item.data(Qt.ItemDataRole.UserRole)
        if target_id is not None and int(target_id) != getattr(self.request, "id", None):
            self._request_switch_to(int(target_id))

    def _has_unsaved_new_content(self) -> bool:
        if self.request is not None and getattr(self.request, "id", None) is None:
            return True
        if self.request is None:
            return bool(
                (hasattr(self, "from_department") and self.from_department.text().strip())
                or (hasattr(self, "from_position") and self.from_position.text().strip())
                or (hasattr(self, "from_person") and self.from_person.text().strip())
                or (hasattr(self, "to_person") and self.to_person.text().strip())
                or (hasattr(self, "request_subject") and self.request_subject.toPlainText().strip())
                or (hasattr(self, "note") and self.note.toPlainText().strip())
                or getattr(self, "selected_pdf", None)
                or self._pending_case_ids
                or self._pending_new_case_title
            )
        return False

    def _request_switch_to(self, request_id: int) -> None:
        current_id = getattr(self.request, "id", None) if self.request is not None else None
        if current_id is not None and int(request_id) == int(current_id):
            return
        save_current = False
        needs_save_prompt = self._is_dirty or self._has_unsaved_new_content()
        if needs_save_prompt:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("Перейти к другому запросу")
            box.setText("В текущем запросе есть несохранённые изменения.")
            save = box.addButton("Сохранить и перейти", QMessageBox.ButtonRole.AcceptRole)
            discard = box.addButton("Перейти без сохранения", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton("Отмена", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(save)
            box.exec()
            clicked = box.clickedButton()
            if clicked == save:
                if not self.validate_current_data():
                    return
                save_current = True
            elif clicked == discard:
                save_current = False
            else:
                return
        self.switch_target_request_id = int(request_id)
        self.switch_save_current = save_current
        self.done(self.SWITCH_REQUEST_RESULT)

    def _resolve_pdf_path(self) -> Path | None:
        if getattr(self, "selected_pdf", None):
            candidate = Path(self.selected_pdf)
            if candidate.is_file():
                return candidate
        if self.request and self.request.source_document:
            candidate = Path(self.request.source_document)
            if candidate.is_file():
                return candidate
            if self.documents_dir:
                fallback = self.documents_dir / candidate.name
                if fallback.is_file():
                    return fallback
        return None

    def _is_existing_saved_request(self) -> bool:
        return bool(self.request is not None and getattr(self.request, "id", None) is not None)

    def focus_parser_source(self, field: str, *, silent: bool = False) -> None:
        pdf_path = self._resolve_pdf_path()
        if pdf_path is None:
            if not silent:
                QMessageBox.information(self, "Источник поля", "PDF-файл не найден.")
            return
        info = field_review_info(self.parser_diagnostics, field)
        regions = info.get("source_blocks") or (self.parser_diagnostics.get("field_regions") or {}).get(field, [])
        if not regions and self.parser_cache is not None:
            try:
                cached_regions = self.parser_cache.load_regions(pdf_path)
                regions = cached_regions.get(field, [])
            except Exception:
                regions = []
        if not regions:
            self._highlight_field = None
            if hasattr(self, "pdf_container") and self.pdf_container.isVisible():
                self.toggle_pdf_viewer(True, pdf_path)
            if not silent:
                QMessageBox.information(self, "Источник поля", "Для этого поля координаты источника не сохранены.")
            return
        self._highlight_field = field
        valid = [item for item in regions if isinstance(item, dict)]
        if valid:
            first_item = min(valid, key=lambda x: int(x.get("page_index", 0) or 0))
            self._pending_highlight_page = int(first_item.get("page_index", 0) or 0)
            rect_norm = first_item.get("rect_norm") or []
            if len(rect_norm) == 4:
                self._pending_highlight_norm_pos = (float(rect_norm[0]), float(rect_norm[1]))
        else:
            self._pending_highlight_page = 0
        self.toggle_pdf_viewer(True, pdf_path)

    def _build_field_alternatives_row(self, field_key: str | None, parent_layout: QVBoxLayout, parent_widget: QWidget) -> None:
        if not field_key or self._is_existing_saved_request():
            return
        info = field_review_info(self.parser_diagnostics, field_key)
        alternatives = [
            item for item in (info.get("alternatives") or [])
            if isinstance(item, dict) and str(item.get("value", "") or "").strip()
        ]
        if not alternatives:
            return

        hint_lbl = QLabel("Варианты:", parent_widget)
        hint_lbl.setStyleSheet("color:#64748B; font-size:10px; font-weight:600;")
        parent_layout.addWidget(hint_lbl)

        chips_widget = QWidget(parent_widget)
        chips_widget.setMinimumWidth(0)
        chips_policy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        chips_policy.setHeightForWidth(True)
        chips_widget.setSizePolicy(chips_policy)
        chips_layout = FlowLayout(chips_widget, spacing=6)
        for alt in alternatives[:3]:
            val = str(alt.get("value", "") or "").strip()

            chip = QPushButton(parent=chips_widget)
            chip.setProperty("_is_alternative_chip", True)
            chip._is_alternative_chip = True
            chip.setText(f"+ {chip.fontMetrics().elidedText(val, Qt.TextElideMode.ElideMiddle, 200)}")
            chip.setFixedHeight(26)
            chip.setMaximumWidth(240)
            chip.setMinimumWidth(0)
            chip.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.setToolTip(val)
            chip.setStyleSheet(
                "QPushButton { background:#EFF6FF; color:#1D4ED8; border:1px solid #BFDBFE; "
                "border-radius:6px; padding:1px 7px; font-size:10px; font-weight:600; min-height:21px; } "
                "QPushButton:hover { background:#DBEAFE; border-color:#93C5FD; }"
            )
            chip.clicked.connect(
                lambda _checked=False, f=field_key, v=val: self._apply_alternative_chip(f, v)
            )
            chips_layout.addWidget(chip)

        parent_layout.addWidget(chips_widget)

    def _apply_alternative_chip(self, field: str, value: str) -> None:
        self._set_review_field_value(field, value)
        widget = self._review_widget(field)
        if isinstance(widget, SmartDateEdit):
            if hasattr(widget, "set_warning_highlight"):
                widget.set_warning_highlight(False)
            elif hasattr(widget, "editor"):
                widget.editor.setStyleSheet("")
        elif widget is not None:
            widget.setStyleSheet("")
        self._clear_field_warning(widget)
        if hasattr(self, "pdf_container") and self.pdf_container.isVisible():
            self.focus_parser_source(field, silent=True)

    def clear_parser_highlight(self) -> None:
        """Clear active source highlight in the PDF preview and reload clean original PDF."""
        if getattr(self, "_highlight_field", None) is not None:
            self._highlight_field = None
            pdf_path = self._resolve_pdf_path()
            if pdf_path and hasattr(self, "pdf_container") and self.pdf_container.isVisible():
                self.toggle_pdf_viewer(True, pdf_path)

    def _is_pdf_control_widget(self, widget) -> bool:
        if widget is None:
            return False
        if getattr(widget, "_is_alternative_chip", False) or widget.property("_is_alternative_chip"):
            return True
        pdf_container = getattr(self, "pdf_container", None)
        pdf_view = getattr(self, "pdf_view", None)
        pdf_controls = (
            getattr(self, "btn_prev_page", None),
            getattr(self, "btn_next_page", None),
            getattr(self, "btn_zoom_in", None),
            getattr(self, "btn_zoom_out", None),
            getattr(self, "btn_fit_w", None),
            getattr(self, "btn_fit_page", None),
            getattr(self, "btn_ext", None),
            getattr(self, "btn_close_pdf", None),
            getattr(self, "zoom_label", None),
            getattr(self, "pdf_page_label", None),
            getattr(self, "pdf_preview_title", None),
            getattr(self, "btn_view", None),
            getattr(self, "btn_detach", None),
            pdf_container,
            pdf_view,
        )
        curr = widget
        while curr is not None:
            if curr in pdf_controls or (pdf_container is not None and curr is pdf_container):
                return True
            curr = getattr(curr, "parent", lambda: None)()
        return False

    def mousePressEvent(self, event):
        if getattr(self, "_highlight_field", None) is not None:
            self.clear_parser_highlight()
        super().mousePressEvent(event)

    def keyPressEvent(self, event):
        from PySide6.QtCore import Qt
        if event.key() == Qt.Key.Key_Escape and getattr(self, "_highlight_field", None) is not None:
            self.clear_parser_highlight()
            return
        super().keyPressEvent(event)

    def eventFilter(self, watched, event):
        from PySide6.QtCore import QEvent
        if getattr(self, "_loaded", False):
            if event.type() in (QEvent.Type.FocusIn, QEvent.Type.MouseButtonPress):
                field_map = getattr(self, "_widget_to_review_field", {})
                field_key = field_map.get(watched)
                if field_key:
                    if hasattr(self, "pdf_container") and self.pdf_container.isVisible():
                        if getattr(self, "_highlight_field", None) != field_key:
                            self.focus_parser_source(field_key, silent=True)
                elif event.type() == QEvent.Type.MouseButtonPress:
                    if getattr(self, "_highlight_field", None) is not None:
                        if not self._is_pdf_control_widget(watched):
                            self.clear_parser_highlight()
        return super().eventFilter(watched, event)

    def _apply_parser_review_styles(self) -> None:
        if self._is_existing_saved_request():
            return
        for field in REVIEWABLE_FIELDS:
            widget = self._review_widget(field)
            if widget is None:
                continue
            info = field_review_info(self.parser_diagnostics, field)
            confidence = float(info.get("confidence", 0.0) or 0.0)
            decision = str(info.get("decision", "") or "")
            if confidence <= 0 and not info.get("value"):
                continue
            widget.setToolTip(
                (widget.toolTip() + "\n" if widget.toolTip() else "")
                + f"Parser: {self._confidence_text(confidence)}, {decision or 'без решения'}"
            )
            if needs_review(self.parser_diagnostics, field):
                self._apply_field_warning(widget)

    def _cleanup_parser_preview(self):
        try:
            self.pdf_document.close()
        except Exception:
            pass
        try:
            self.pdf_highlight_preview.close()
        except Exception:
            pass

    def _show_original_info(self):
        if not self.duplicate_info:
            return
        orig_id = self.duplicate_info.get("original_id")
        if orig_id is not None:
            self._request_switch_to(int(orig_id))

    def _install_suggestions(self, field: QLineEdit, key: str) -> None:
        values = [str(value).strip() for value in self.suggestions.get(key, []) if str(value).strip()]
        if not values:
            return
        completer = QCompleter(values, field)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        field.setCompleter(completer)

    def _create_quick_date_field(
        self,
        label_text: str,
        edit: SmartDateEdit,
        parent,
        actions,
        *,
        base_getter,
        allow_clear: bool = False,
    ):
        box = QWidget(parent)
        box.setMinimumWidth(0)
        layout = QVBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        label_row = QHBoxLayout()
        label_row.setContentsMargins(0, 0, 0, 0)
        label_row.setSpacing(6)
        label = QLabel(label_text, box)
        label.setObjectName("fieldLabel")
        label_row.addWidget(label)
        label_row.addStretch(1)
        label_row.addWidget(self._create_field_warning_badge(edit, box))
        layout.addLayout(label_row)
        layout.addWidget(edit)

        quick = QHBoxLayout()
        quick.setSpacing(5)
        quick_buttons = []
        for text, days in actions:
            button = QPushButton(text, box)
            button.setFixedHeight(27)
            button.setStyleSheet(
                "QPushButton { background:#F8FAFC; color:#475569; border:1px solid #E2E8F0; "
                "border-radius:7px; padding:2px 9px; font-size:11px; font-weight:600; } "
                "QPushButton:hover { background:#EFF6FF; color:#1D4ED8; border-color:#BFDBFE; }"
            )
            button.clicked.connect(
                lambda _checked=False, offset=days, target=edit: target.set_days_from(base_getter(), offset)
            )
            button.setEnabled(edit.isEnabled())
            quick_buttons.append(button)
            quick.addWidget(button)
        if allow_clear:
            clear = QPushButton("Очистить", box)
            clear.setFixedHeight(27)
            clear.setStyleSheet(
                "QPushButton { background:transparent; color:#667085; border:none; padding:2px 6px; font-size:11px; } "
                "QPushButton:hover { color:#B42318; }"
            )
            clear.clicked.connect(edit.clear_date)
            clear.setEnabled(edit.isEnabled())
            quick_buttons.append(clear)
            quick.addWidget(clear)
        edit._quick_date_buttons = quick_buttons
        quick.addStretch()
        layout.addLayout(quick)
        if edit is getattr(self, "received_date", None):
            self._build_field_alternatives_row("received_date", layout, box)
        return box

    def setup_ui(self):
        self.setStyleSheet(APP_STYLE + DIALOG_STYLE)

        # Главный горизонтальный контейнер окна (форма слева, просмотрщик справа)
        if self.layout() is not None:
            root_h_layout = self.layout()
        else:
            root_h_layout = QHBoxLayout(self)
        root_h_layout.setContentsMargins(0, 0, 0, 0)
        root_h_layout.setSpacing(0)
        self.root_h_layout = root_h_layout

        self.content_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.content_splitter.setObjectName("requestContentSplitter")
        self.content_splitter.setChildrenCollapsible(False)
        self.content_splitter.setHandleWidth(4)
        self.content_splitter.setStyleSheet(
            "QSplitter#requestContentSplitter::handle { background-color: #E2E8F0; }"
        )
        root_h_layout.addWidget(self.content_splitter, 1)

        # ============================================================
        # ЛЕВАЯ КОЛОНКА: Форма редактирования
        # ============================================================
        self.left_widget = QWidget(self)
        self.left_widget.setObjectName('leftWidget')
        self.left_widget.setStyleSheet('QWidget#leftWidget { background-color: transparent; }')
        self.left_widget.setMinimumWidth(450)
        main_layout = QVBoxLayout(self.left_widget)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        is_batch_mode = self.batch_total is not None and self.batch_total > 1
        self.queue_progress_bar = QProgressBar(self.left_widget)
        self.queue_progress_bar.setObjectName("queueProgressBar")
        self.queue_progress_bar.setTextVisible(False)
        self.queue_progress_bar.setFixedHeight(4)
        self.queue_progress_bar.setStyleSheet(
            "QProgressBar#queueProgressBar { background-color: #E2E8F0; border: none; "
            "border-radius: 0px; min-height: 4px; max-height: 4px; } "
            "QProgressBar#queueProgressBar::chunk { background-color: #2563EB; border-radius: 0px; }"
        )
        if is_batch_mode:
            pos = max(1, min(self.batch_total, int(self.batch_index or 1)))
            self.queue_progress_bar.setRange(0, self.batch_total)
            self.queue_progress_bar.setValue(pos)
            self.queue_progress_bar.show()
        else:
            self.queue_progress_bar.hide()
        main_layout.addWidget(self.queue_progress_bar)

        # 1. Шапка окна (фиксированная высота)
        header_widget = QWidget(self.left_widget)
        header_widget.setObjectName("dialogHeader")
        header_widget.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed
        )
        header_layout = QVBoxLayout(header_widget)
        header_layout.setContentsMargins(30, 20, 30, 16)
        header_layout.setSpacing(4)

        self.watch_banner = None
        self.watch_banner_label = None
        self.btn_watch_open_pdf = None
        if self.watch_queue_mode:
            wpos = max(1, int(self.watch_pos or 1))
            wtot = max(wpos, int(self.watch_total or 1))
            raw_name = self.watch_file_name or (
                self.watch_source_path.name if self.watch_source_path else "документ.pdf"
            )
            short_name = raw_name if len(raw_name) <= 44 else (raw_name[:41] + "…")
            watch_bar = QFrame(header_widget)
            watch_bar.setObjectName("watchBanner")
            watch_bar.setStyleSheet(
                "QFrame#watchBanner { background:#EFF6FF; border:1px solid #BFDBFE; "
                "border-radius:8px; }"
            )
            wb_layout = QHBoxLayout(watch_bar)
            wb_layout.setContentsMargins(10, 6, 10, 6)
            wb_layout.setSpacing(8)
            wb_lbl = QLabel(f"Из папки: {wpos} из {wtot} — {short_name}", watch_bar)
            wb_lbl.setStyleSheet("color:#1E40AF; font-size:12px; font-weight:700; border:none; background:transparent;")
            wb_lbl.setToolTip(str(self.watch_source_path or raw_name))
            wb_btn = QPushButton("Открыть PDF", watch_bar)
            wb_btn.setFixedHeight(26)
            wb_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            wb_btn.setStyleSheet(
                "QPushButton { background:#FFFFFF; color:#1D4ED8; border:1px solid #93C5FD; "
                "border-radius:6px; padding:0 10px; font-size:11px; font-weight:700; } "
                "QPushButton:hover { background:#DBEAFE; }"
            )
            wb_btn.clicked.connect(self._open_watch_source_pdf)
            wb_layout.addWidget(wb_lbl, 1)
            wb_layout.addWidget(wb_btn)
            header_layout.addWidget(watch_bar)
            self.watch_banner = watch_bar
            self.watch_banner_label = wb_lbl
            self.btn_watch_open_pdf = wb_btn

        # Строка заголовка с бейджем ID
        title_row = QHBoxLayout()
        title_row.setSpacing(10)
        title_row.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )

        title = QLabel(
            "Редактирование запроса" if self._is_existing_saved_request() else "Новый запрос",
            header_widget,
        )
        title.setObjectName("dialogTitle")
        title_row.addWidget(title)

        self.queue_badge = QLabel(header_widget)
        self.queue_badge.setObjectName("queueBadge")
        self.queue_badge.setFixedHeight(24)
        self.queue_badge.setStyleSheet("""
            QLabel#queueBadge {
                background-color: #EFF6FF;
                color: #1D4ED8;
                border: 1px solid #BFDBFE;
                font-size: 11px;
                font-weight: 700;
                padding: 0px 10px;
                border-radius: 6px;
            }
        """)
        if is_batch_mode:
            pos = max(1, min(self.batch_total, int(self.batch_index or 1)))
            self.queue_badge.setText(f"Документ {pos} из {self.batch_total}")
            self.queue_badge.show()
            title_row.addWidget(self.queue_badge)
        else:
            self.queue_badge.hide()

        if self.request and getattr(self.request, "id", None):
            id_badge = QLabel(f"#{self.request.id}", header_widget)
            id_badge.setFixedHeight(24)
            id_badge.setStyleSheet("""
                QLabel {
                    background-color: #EFF6FF;
                    color: #1D4ED8;
                    border: 1px solid #BFDBFE;
                    font-size: 12px;
                    font-weight: 700;
                    padding: 0px 10px;
                    border-radius: 6px;
                }
            """)
            id_badge.setToolTip("Уникальный номер записи в базе")
            title_row.addWidget(id_badge)

        if self.duplicate_info and self.duplicate_info.get("is_duplicate"):
            dup_badge = QLabel("⚠️ Дубликат", header_widget)
            dup_badge.setFixedHeight(24)
            dup_badge.setStyleSheet("""
                QLabel {
                    background-color: #FEF3F2;
                    color: #B42318;
                    border: 1px solid #FECDCA;
                    font-size: 11px;
                    font-weight: 700;
                    padding: 0px 8px;
                    border-radius: 6px;
                }
            """)
            orig_id = self.duplicate_info.get("original_id")
            dup_badge.setToolTip(f"Прикреплённый документ совпадает с запросом #{orig_id}")
            title_row.addWidget(dup_badge)

        header_layout.addLayout(title_row)

        subtitle = QLabel(
            "Проверьте и при необходимости измените данные входящего запроса",
            header_widget,
        )
        subtitle.setObjectName("dialogSubtitle")
        header_layout.addWidget(subtitle)

        if self.duplicate_info and self.duplicate_info.get("is_duplicate"):
            orig_id = self.duplicate_info.get("original_id")
            banner = QFrame(header_widget)
            banner.setObjectName("duplicateBanner")
            banner.setStyleSheet("""
                QFrame#duplicateBanner {
                    background-color: #FFF7ED;
                    border: 1px solid #FED7AA;
                    border-radius: 9px;
                }
            """)
            banner_layout = QHBoxLayout(banner)
            banner_layout.setContentsMargins(12, 8, 12, 8)
            banner_layout.setSpacing(10)

            icon_lbl = QLabel("📑", banner)
            icon_lbl.setStyleSheet("font-size: 16px; border: none; background: transparent;")
            banner_layout.addWidget(icon_lbl)

            info_layout = QVBoxLayout()
            info_layout.setSpacing(2)
            top_lbl = QLabel(f"Прикреплённый документ — дубликат (Оригинал: Запрос #{orig_id})", banner)
            top_lbl.setStyleSheet("color: #9A3412; font-weight: 700; font-size: 12px; border: none; background: transparent;")
            info_layout.addWidget(top_lbl)

            desc_parts = []
            if self.duplicate_info.get("original_date"):
                desc_parts.append(f"Дата: {self.duplicate_info['original_date']}")
            if self.duplicate_info.get("original_department"):
                desc_parts.append(f"Отдел: {self.duplicate_info['original_department']}")
            if self.duplicate_info.get("original_person"):
                desc_parts.append(f"ФИО: {self.duplicate_info['original_person']}")
            if self.duplicate_info.get("original_subject"):
                desc_parts.append(f"Суть: «{self.duplicate_info['original_subject']}»")
            sub_lbl = QLabel(" · ".join(desc_parts) if desc_parts else "Файл идентичен первичному документу", banner)
            sub_lbl.setStyleSheet("color: #C2410C; font-size: 11px; border: none; background: transparent;")
            sub_lbl.setWordWrap(True)
            info_layout.addWidget(sub_lbl)
            banner_layout.addLayout(info_layout, 1)

            btn_view = QPushButton(f"Посмотреть оригинал #{orig_id}", banner)
            btn_view.setFixedHeight(28)
            btn_view.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_view.setStyleSheet("""
                QPushButton {
                    background-color: #FFFFFF;
                    color: #C2410C;
                    border: 1px solid #FDBA74;
                    border-radius: 6px;
                    font-size: 11px;
                    font-weight: 600;
                    padding: 0 10px;
                }
                QPushButton:hover {
                    background-color: #FFEDD5;
                    border-color: #FB923C;
                }
            """)
            btn_view.clicked.connect(self._show_original_info)
            banner_layout.addWidget(btn_view)

            header_layout.addWidget(banner)

        main_layout.addWidget(header_widget)

        # 2. Форма с карточками (ScrollArea)
        self.form_container = QWidget()
        self.form_container.setObjectName('formContainer')
        self.form_container.setStyleSheet('QWidget#formContainer { background-color: transparent; }')
        form_layout = QVBoxLayout(self.form_container)
        form_layout.setContentsMargins(30, 16, 30, 22)
        form_layout.setSpacing(14)

        def create_field(label_text, widget, parent=None, field_key: str | None = None):
            box = QWidget(parent)
            box.setMinimumWidth(0)
            layout = QVBoxLayout(box)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(6)
            layout.setAlignment(Qt.AlignmentFlag.AlignTop)
            label_row = QHBoxLayout()
            label_row.setContentsMargins(0, 0, 0, 0)
            label_row.setSpacing(6)
            lbl = QLabel(label_text, box)
            lbl.setObjectName("fieldLabel")
            label_row.addWidget(lbl)
            label_row.addStretch(1)
            label_row.addWidget(self._create_field_warning_badge(widget, box))
            layout.addLayout(label_row)
            layout.addWidget(widget)
            if field_key:
                self._build_field_alternatives_row(field_key, layout, box)
            layout.addStretch(1)
            return box

        # Поля ввода. SmartDateEdit защищает от случайного изменения даты колесом
        # и поддерживает Ctrl+T / Delete + контекстные быстрые даты.
        self.received_date = SmartDateEdit(initial_date=QDate.currentDate())
        self.due_date = SmartDateEdit(optional=True, empty_text="Не указан")
        self.completed_date = SmartDateEdit(optional=True, empty_text="Не исполнен")
        self.completed_date.setEnabled(False)

        self.from_department = QLineEdit()
        self.from_department.setPlaceholderText("Например: Отдел кадров")
        self.from_position = QLineEdit()
        self.from_position.setPlaceholderText("Например: начальник отдела")
        self.from_person = QLineEdit()
        self.from_person.setPlaceholderText("Фамилия Имя Отчество")
        self.to_person = QLineEdit()
        self.to_person.setPlaceholderText("Фамилия Имя Отчество")

        self._install_suggestions(self.from_department, "from_department")
        self._install_suggestions(self.from_position, "from_position")
        self._install_suggestions(self.from_person, "from_person")
        self._install_suggestions(self.to_person, "to_person")

        self.request_subject = QTextEdit()
        self.request_subject.setPlaceholderText(
            "Краткое содержание запроса...")
        self.status = NoWheelComboBox()
        self.status.addItems(STATUSES)
        self.note = QTextEdit()
        self.note.setPlaceholderText("Примечание к запросу...")

        def mark_dirty(widget):
            self._clear_field_warning(widget)
            if getattr(self, "_loaded", False):
                self._is_dirty = True

        self._mark_dirty = mark_dirty

        for w in (
            self.from_department,
            self.from_position,
            self.from_person,
            self.to_person,
            self.status,
            self.received_date,
            self.due_date,
            self.completed_date,
        ):
            w.setMinimumHeight(40)
            if hasattr(w, "textChanged"):
                w.textChanged.connect(lambda _, widget=w: mark_dirty(widget))
            elif hasattr(w, "currentTextChanged"):
                w.currentTextChanged.connect(
                    lambda _, widget=w: mark_dirty(widget)
                )
            elif hasattr(w, "dateChanged"):
                w.dateChanged.connect(lambda _, widget=w: mark_dirty(widget))
            if hasattr(w, "editor") and hasattr(w.editor, "textChanged"):
                w.editor.textChanged.connect(lambda _, widget=w: mark_dirty(widget))

        def sync_completed_date(status_text: str):
            completed = status_text == "Исполнен"
            self.completed_date.setEnabled(completed)
            for button in getattr(self.completed_date, "_quick_date_buttons", []):
                button.setEnabled(completed)
            if completed and self.completed_date.date() == self.completed_date.minimumDate():
                self.completed_date.setDate(QDate.currentDate())
            elif not completed:
                self.completed_date.setDate(self.completed_date.minimumDate())

        self.status.currentTextChanged.connect(sync_completed_date)

        # The subject may contain a meaningful multi-sentence paragraph. Show
        # more of it during review while keeping the note field compact.
        self.request_subject.setMinimumHeight(120)
        self.request_subject.setMaximumHeight(190)
        self.note.setMinimumHeight(80)
        self.note.setMaximumHeight(110)
        self._apply_subject_line_height(apply_all=True)

        def on_subject_text_changed():
            self._apply_subject_line_height(apply_all=False)
            mark_dirty(self.request_subject)

        self.request_subject.textChanged.connect(on_subject_text_changed)
        self.note.textChanged.connect(lambda: mark_dirty(self.note))

        # --- Карточка 1: Регистрация ---
        card1 = QFrame(self.form_container)
        card1.setObjectName("card")
        card1_layout = QVBoxLayout(card1)
        card1_layout.setContentsMargins(20, 18, 20, 18)
        card1_layout.setSpacing(14)
        c1_title = QLabel("Регистрация", card1)
        c1_title.setObjectName("sectionTitle")
        card1_layout.addWidget(c1_title)

        row1 = QHBoxLayout()
        row1.setSpacing(14)
        row1.setAlignment(Qt.AlignmentFlag.AlignTop)
        received_field = self._create_quick_date_field(
            "Дата поступления",
            self.received_date,
            card1,
            (("Сегодня", 0),),
            base_getter=QDate.currentDate,
        )
        status_field = create_field("Статус", self.status, card1)
        row1.addWidget(received_field, 1, Qt.AlignmentFlag.AlignTop)
        row1.addWidget(status_field, 1, Qt.AlignmentFlag.AlignTop)
        card1_layout.addLayout(row1)

        row1_dates = QHBoxLayout()
        row1_dates.setSpacing(14)
        row1_dates.addWidget(
            self._create_quick_date_field(
                "Срок исполнения",
                self.due_date,
                card1,
                (("+7", 7), ("+14", 14), ("+30", 30)),
                base_getter=lambda: self.received_date.date(),
                allow_clear=True,
            ),
            1,
        )
        row1_dates.addWidget(
            self._create_quick_date_field(
                "Дата исполнения",
                self.completed_date,
                card1,
                (("Сегодня", 0),),
                base_getter=QDate.currentDate,
                allow_clear=True,
            ),
            1,
        )
        card1_layout.addLayout(row1_dates)
        form_layout.addWidget(card1)

        # --- Карточка 2: Стороны запроса ---
        card2 = QFrame(self.form_container)
        card2.setObjectName("card")
        card2_layout = QVBoxLayout(card2)
        card2_layout.setContentsMargins(20, 18, 20, 18)
        card2_layout.setSpacing(14)
        c2_title = QLabel("Стороны запроса", card2)
        c2_title.setObjectName("sectionTitle")
        card2_layout.addWidget(c2_title)

        row2_1 = QHBoxLayout()
        row2_1.setSpacing(14)
        row2_1.addWidget(
            create_field("Отдел", self.from_department, card2, "from_department"), 2
        )
        row2_1.addWidget(
            create_field("Должность", self.from_position, card2, "from_position"), 1
        )

        row2_2 = QHBoxLayout()
        row2_2.setSpacing(14)
        row2_2.addWidget(
            create_field("От кого", self.from_person, card2, "from_person"), 1
        )
        row2_2.addWidget(create_field("На кого", self.to_person, card2, "to_person"), 1)

        card2_layout.addLayout(row2_1)
        card2_layout.addLayout(row2_2)
        form_layout.addWidget(card2)

        # --- Карточка 3: Содержание ---
        card3 = QFrame(self.form_container)
        card3.setObjectName("card")
        card3_layout = QVBoxLayout(card3)
        card3_layout.setContentsMargins(20, 18, 20, 18)
        card3_layout.setSpacing(14)
        c3_title = QLabel("Содержание", card3)
        c3_title.setObjectName("sectionTitle")
        card3_layout.addWidget(c3_title)

        card3_layout.addWidget(
            create_field("Суть запроса", self.request_subject, card3, "request_subject")
        )
        card3_layout.addWidget(create_field("Примечание", self.note, card3))

        # Акцентная плашка "Важный запрос"
        pin_banner = QFrame(card3)
        pin_banner.setStyleSheet("""
            QFrame {
                background-color: #FFFBEB;
                border: 1px solid #FDE68A;
                border-radius: 8px;
            }
        """)
        pin_layout = QHBoxLayout(pin_banner)
        pin_layout.setContentsMargins(12, 8, 12, 8)
        pin_layout.setSpacing(10)

        pin_icon = QLabel("📌", pin_banner)
        pin_icon.setStyleSheet(
            "font-size: 14px; border: none; background: transparent;"
        )

        self.pin_checkbox = QCheckBox(
            "Закрепить запрос как приоритетный / важный", pin_banner
        )
        self.pin_checkbox.setChecked(
            bool(self.request and self.request.is_pinned)
        )
        self.pin_checkbox.toggled.connect(
            lambda: self._mark_dirty(self.pin_checkbox)
        )
        self.pin_checkbox.setStyleSheet("""
            QCheckBox {
                font-size: 12px;
                font-weight: 600;
                color: #92400E;
                border: none;
                background: transparent;
            }
            QCheckBox::indicator {
                width: 18px;
                height: 18px;
                border-radius: 4px;
                border: 1px solid #CA8A04;
                background: white;
            }
            QCheckBox::indicator:checked {
                background-color: #EAB308;
                border-color: #CA8A04;
            }
        """)

        pin_layout.addWidget(pin_icon)
        pin_layout.addWidget(self.pin_checkbox, 1)
        card3_layout.addWidget(pin_banner)

        form_layout.addWidget(card3)

        # --- Карточка 4: Прикрепленный файл ---
        card4 = QFrame(self.form_container)
        card4.setObjectName("card")
        card4_layout = QVBoxLayout(card4)
        card4_layout.setContentsMargins(20, 18, 20, 18)
        card4_layout.setSpacing(14)
        c4_title = QLabel("Прикрепленный файл", card4)
        c4_title.setObjectName("sectionTitle")
        card4_layout.addWidget(c4_title)

        doc_row = QHBoxLayout()
        doc_row.setSpacing(10)

        self.document_label = QLabel("PDF не прикреплён", card4)
        self.document_label.setObjectName("fieldLabel")
        self.document_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )

        btn_attach = QPushButton("Прикрепить PDF", card4)
        btn_attach.setObjectName("btnAttach")
        btn_attach.setFixedHeight(36)
        btn_attach.clicked.connect(self.attach_pdf)

        self.btn_detach = QPushButton("Открепить", card4)
        self.btn_detach.setObjectName("btnDetach")
        self.btn_detach.setFixedHeight(36)
        self.btn_detach.clicked.connect(self.detach_pdf)

        self.btn_view = QPushButton("Открыть", card4)
        self.btn_view.setObjectName("btnView")
        self.btn_view.setFixedHeight(36)
        self.btn_view.clicked.connect(self.open_pdf)

        doc_row.addWidget(self.document_label, 1)
        doc_row.addWidget(self.btn_view)
        doc_row.addWidget(btn_attach)
        doc_row.addWidget(self.btn_detach)

        card4_layout.addLayout(doc_row)
        form_layout.addWidget(card4)

        # --- Карточка 5: Связанные дела ---
        self._build_related_cases_card(form_layout)

        # Скролл-зона карточек
        scroll = QScrollArea(self.left_widget)
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.form_container)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        main_layout.addWidget(scroll, 1)

        # 3. Подвал окна (кнопки действий)
        footer_widget = QWidget(self.left_widget)
        footer_widget.setObjectName("dialogFooter")
        footer_widget.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed
        )
        footer_layout = QHBoxLayout(footer_widget)
        footer_layout.setContentsMargins(30, 13, 30, 13)
        footer_layout.setSpacing(12)

        is_saved_db_record = self._is_existing_saved_request()
        is_queue_mode = bool(
            self.has_more_in_queue
            or (self.batch_total is not None and self.batch_total > 1)
        )

        self.btn_delete = None
        self.btn_stop_queue = None
        self.btn_watch_ignore = None
        self.btn_watch_skip = None

        if self.watch_queue_mode:
            btn_ignore = QPushButton("Не обрабатывать", footer_widget)
            btn_ignore.setObjectName("btnWatchIgnore")
            btn_ignore.setFixedHeight(40)
            btn_ignore.setStyleSheet(
                "QPushButton#btnWatchIgnore { background-color: #FEF2F2; color: #B42318; "
                "border: 1px solid #FECACA; border-radius: 9px; padding: 0 14px; font-weight: 650; } "
                "QPushButton#btnWatchIgnore:hover { background-color: #FEE2E2; border-color: #FCA5A5; }"
            )
            btn_ignore.clicked.connect(self.watch_ignore_document)
            self.btn_watch_ignore = btn_ignore
            footer_layout.addWidget(btn_ignore)

            if self.watch_total is not None and self.watch_total > 1:
                btn_skip = QPushButton("Пропустить пока", footer_widget)
                btn_skip.setObjectName("btnWatchSkip")
                btn_skip.setFixedHeight(40)
                btn_skip.clicked.connect(self.watch_skip_document)
                self.btn_watch_skip = btn_skip
                footer_layout.addWidget(btn_skip)

            footer_layout.addStretch()

            btn_cancel = QPushButton("Закрыть", footer_widget)
            btn_cancel.setObjectName("btnSecondary")
            btn_cancel.setFixedHeight(40)
            btn_cancel.clicked.connect(self.watch_close_pipeline)
            self.btn_cancel = btn_cancel

            save_text = (
                "Сохранить и далее"
                if (self.watch_total is not None and self.watch_total > 1 and self.has_more_in_queue)
                else "Сохранить"
            )
            btn_save = QPushButton(save_text, footer_widget)
            btn_save.setObjectName("btnPrimary")
            btn_save.setFixedHeight(40)
            btn_save.clicked.connect(self.validate_and_accept)
            self.btn_save = btn_save

            footer_layout.addWidget(btn_cancel)
            footer_layout.addWidget(btn_save)
        else:
            if is_saved_db_record:
                btn_del = QPushButton("Удалить запрос", footer_widget)
                btn_del.setObjectName("btnDanger")
                btn_del.setFixedHeight(40)
                btn_del.clicked.connect(self.delete_request)
                self.btn_delete = btn_del
                footer_layout.addWidget(btn_del)
            elif self.has_more_in_queue:
                btn_stop = QPushButton("Остановить очередь", footer_widget)
                btn_stop.setObjectName("btnStopQueue")
                btn_stop.setFixedHeight(40)
                btn_stop.setStyleSheet(
                    "QPushButton#btnStopQueue { background-color: #FFF7ED; color: #C2410C; "
                    "border: 1px solid #FDBA74; border-radius: 9px; padding: 0 14px; font-weight: 650; } "
                    "QPushButton#btnStopQueue:hover { background-color: #FFEDD5; border-color: #FB923C; }"
                )
                btn_stop.clicked.connect(self.stop_queue)
                self.btn_stop_queue = btn_stop
                footer_layout.addWidget(btn_stop)

            footer_layout.addStretch()

            cancel_label = "Отмена" if is_saved_db_record else (
                "Пропустить" if is_queue_mode else "Отменить"
            )
            btn_cancel = QPushButton(cancel_label, footer_widget)
            btn_cancel.setObjectName("btnSecondary")
            btn_cancel.setFixedHeight(40)
            btn_cancel.clicked.connect(self.reject)
            self.btn_cancel = btn_cancel

            btn_save = QPushButton("Сохранить", footer_widget)
            btn_save.setObjectName("btnPrimary")
            btn_save.setFixedHeight(40)
            btn_save.clicked.connect(self.validate_and_accept)
            self.btn_save = btn_save

            footer_layout.addWidget(btn_cancel)
            footer_layout.addWidget(btn_save)

        main_layout.addWidget(footer_widget)
        self.content_splitter.addWidget(self.left_widget)

        # ============================================================
        # ПРАВАЯ КОЛОНКА: Встроенный просмотрщик PDF
        # ============================================================
        self.pdf_container = QFrame(self)
        self.pdf_container.setMinimumWidth(350)
        self.pdf_container.setStyleSheet("""
            QFrame {
                background-color: #F4F7FB;
                border-left: 1px solid #E2E8F0;
            }
        """)

        pdf_box = QVBoxLayout(self.pdf_container)
        pdf_box.setContentsMargins(16, 16, 16, 16)
        pdf_box.setSpacing(10)

        pdf_top_bar = QHBoxLayout()
        pdf_top_bar.setSpacing(6)

        self.pdf_preview_title = QLabel("Документ", self.pdf_container)
        self.pdf_preview_title.setStyleSheet(
            "font-weight: 700; color: #0F172A; font-size: 13px;"
        )

        btn_style = """
            QPushButton {
                background: #FFFFFF;
                border: 1px solid #CBD5E1;
                border-radius: 6px;
                color: #334155;
                font-size: 13px;
                font-weight: 700;
                padding: 0px;
                text-align: center;
            }
            QPushButton:hover { background: #F1F5F9; border-color: #94A3B8; }
            QPushButton:pressed { background: #E2E8F0; }
        """

        # Пагинация
        self.btn_prev_page = QPushButton(self.pdf_container)
        self.btn_prev_page.setIcon(svg_icon("prev_page", "#334155", 15))
        self.btn_prev_page.setIconSize(QSize(15, 15))
        self.btn_prev_page.setFixedSize(28, 28)
        self.btn_prev_page.setStyleSheet(btn_style)
        self.btn_prev_page.setToolTip("Предыдущая страница")
        self.btn_prev_page.clicked.connect(self.prev_pdf_page)

        self.pdf_page_label = QLabel("1 / 1", self.pdf_container)
        self.pdf_page_label.setFixedWidth(56)
        self.pdf_page_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pdf_page_label.setStyleSheet(
            "color: #475569; font-size: 11px; font-weight: 600;"
        )

        self.btn_next_page = QPushButton(self.pdf_container)
        self.btn_next_page.setIcon(svg_icon("next_page", "#334155", 15))
        self.btn_next_page.setIconSize(QSize(15, 15))
        self.btn_next_page.setFixedSize(28, 28)
        self.btn_next_page.setStyleSheet(btn_style)
        self.btn_next_page.setToolTip("Следующая страница")
        self.btn_next_page.clicked.connect(self.next_pdf_page)

        sep = QFrame(self.pdf_container)
        sep.setFrameShape(QFrame.Shape.VLine)
        sep.setStyleSheet("color: #CBD5E1; margin: 4px 2px;")

        # Зум-контролы
        self.btn_zoom_out = QPushButton(self.pdf_container)
        self.btn_zoom_out.setIcon(svg_icon("zoom_out", "#334155", 15))
        self.btn_zoom_out.setIconSize(QSize(15, 15))
        self.btn_zoom_out.setFixedSize(30, 30)
        self.btn_zoom_out.setStyleSheet(btn_style)
        self.btn_zoom_out.setToolTip("Уменьшить")
        self.btn_zoom_out.clicked.connect(self.zoom_out_pdf)

        self.zoom_label = QLabel("Шир.", self.pdf_container)
        self.zoom_label.setFixedWidth(42)
        self.zoom_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.zoom_label.setStyleSheet(
            "color: #475569; font-size: 11px; font-weight: 600;"
        )

        self.btn_zoom_in = QPushButton(self.pdf_container)
        self.btn_zoom_in.setIcon(svg_icon("zoom_in", "#334155", 15))
        self.btn_zoom_in.setIconSize(QSize(15, 15))
        self.btn_zoom_in.setFixedSize(30, 30)
        self.btn_zoom_in.setStyleSheet(btn_style)
        self.btn_zoom_in.setToolTip("Увеличить")
        self.btn_zoom_in.clicked.connect(self.zoom_in_pdf)

        self.btn_fit_w = QPushButton(self.pdf_container)
        self.btn_fit_w.setIcon(svg_icon("fit_width", "#334155", 15))
        self.btn_fit_w.setIconSize(QSize(15, 15))
        self.btn_fit_w.setFixedSize(30, 30)
        self.btn_fit_w.setStyleSheet(btn_style)
        self.btn_fit_w.setToolTip("По ширине окна")
        self.btn_fit_w.clicked.connect(self.zoom_fit_width)

        self.btn_fit_page = QPushButton(self.pdf_container)
        self.btn_fit_page.setIcon(svg_icon("fit_page", "#334155", 15))
        self.btn_fit_page.setIconSize(QSize(15, 15))
        self.btn_fit_page.setFixedSize(30, 30)
        self.btn_fit_page.setStyleSheet(btn_style)
        self.btn_fit_page.setToolTip("Вся страница целиком")
        self.btn_fit_page.clicked.connect(self.zoom_fit_page)

        self.btn_ext = QPushButton(self.pdf_container)
        self.btn_ext.setIcon(svg_icon("external", "#334155", 15))
        self.btn_ext.setIconSize(QSize(15, 15))
        self.btn_ext.setFixedSize(30, 30)
        self.btn_ext.setStyleSheet(btn_style)
        self.btn_ext.setToolTip("Открыть во внешней программе")
        self.btn_ext.clicked.connect(self.open_external_pdf)

        self.btn_close_pdf = QPushButton(self.pdf_container)
        self.btn_close_pdf.setIcon(svg_icon("close", "#64748B", 15))
        self.btn_close_pdf.setIconSize(QSize(15, 15))
        self.btn_close_pdf.setFixedSize(30, 30)
        self.btn_close_pdf.setToolTip("Закрыть панель PDF")
        self.btn_close_pdf.setFixedSize(30, 30)
        self.btn_close_pdf.setStyleSheet("""
            QPushButton {
                background: transparent;
                border: none;
                border-radius: 6px;
                color: #64748B;
                font-weight: 700;
                font-size: 18px;
                padding: 0px;
                text-align: center;
            }
            QPushButton:hover { background: #E2E8F0; color: #0F172A; }
        """)
        self.btn_close_pdf.clicked.connect(lambda: self.toggle_pdf_viewer(False))

        # Сборка тулбара просмотрщика в правильном порядке
        pdf_top_bar.addWidget(self.pdf_preview_title)
        pdf_top_bar.addStretch()
        pdf_top_bar.addWidget(self.btn_prev_page)
        pdf_top_bar.addWidget(self.pdf_page_label)
        pdf_top_bar.addWidget(self.btn_next_page)
        pdf_top_bar.addWidget(sep)
        pdf_top_bar.addWidget(self.btn_zoom_out)
        pdf_top_bar.addWidget(self.zoom_label)
        pdf_top_bar.addWidget(self.btn_zoom_in)
        pdf_top_bar.addWidget(self.btn_fit_w)
        pdf_top_bar.addWidget(self.btn_fit_page)
        pdf_top_bar.addWidget(self.btn_ext)
        pdf_top_bar.addWidget(self.btn_close_pdf)
        pdf_box.addLayout(pdf_top_bar)

        # Виджет рендера страниц PDF
        self.pdf_view = QPdfView(self.pdf_container)
        self.pdf_view.setDocument(self.pdf_document)
        self.pdf_view.setPageMode(QPdfView.PageMode.MultiPage)
        self.pdf_view.setZoomMode(QPdfView.ZoomMode.FitToWidth)
        self.pdf_view.setStyleSheet(
            "QPdfView { background-color: #64748B; border-radius: 8px; border: none; }"
        )

        # Сигналы пагинации и обновления страниц
        self.pdf_view.pageNavigator().currentPageChanged.connect(
            self._on_pdf_page_changed
        )
        self.pdf_document.statusChanged.connect(self._on_pdf_status_changed)

        self.pdf_view.installEventFilter(self)
        self.pdf_view.viewport().installEventFilter(self)

        pdf_box.addWidget(self.pdf_view, 1)

        self.pdf_container.hide()
        self.content_splitter.addWidget(self.pdf_container)
        self.content_splitter.setStretchFactor(0, 1)
        self.content_splitter.setStretchFactor(1, 1)

        self._widget_to_review_field = {
            self.received_date: "received_date",
            self.from_department: "from_department",
            self.from_position: "from_position",
            self.from_person: "from_person",
            self.to_person: "to_person",
            self.request_subject: "request_subject",
        }
        for widget, f_key in list(self._widget_to_review_field.items()):
            widget.installEventFilter(self)
            for child in widget.findChildren(QWidget):
                self._widget_to_review_field[child] = f_key
                child.installEventFilter(self)
            line_edit = getattr(widget, "lineEdit", None)
            if callable(line_edit):
                le = line_edit()
                if le is not None:
                    self._widget_to_review_field[le] = f_key
                    le.installEventFilter(self)
            viewport = getattr(widget, "viewport", None)
            if callable(viewport):
                vp = viewport()
                if vp is not None:
                    self._widget_to_review_field[vp] = f_key
                    vp.installEventFilter(self)

        for child in self.findChildren(QWidget):
            child.installEventFilter(self)
        self.installEventFilter(self)

        self._update_pdf_actions_state()

        # Активируем отслеживание изменений для нового запроса
        if self.request is None:
            self._loaded = True

    def _open_watch_source_pdf(self) -> None:
        target = self.watch_source_path or (Path(self.current_pdf_path) if self.current_pdf_path else None)
        if target is None:
            return
        try:
            if (
                not target.exists()
                or target.is_symlink()
                or not target.is_file()
                or target.suffix.lower() != ".pdf"
            ):
                return
            if self.watch_source_path is not None:
                resolved_target = target.resolve(strict=False)
                resolved_parent = self.watch_source_path.parent.resolve(strict=False)
                if not resolved_target.is_relative_to(resolved_parent):
                    return
        except OSError:
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def watch_ignore_document(self) -> None:
        self._force_closing = True
        self._is_dirty = False
        self.done(self.WATCH_IGNORE_RESULT)

    def watch_skip_document(self) -> None:
        self._force_closing = True
        self._is_dirty = False
        self.done(self.WATCH_SKIP_RESULT)

    def watch_close_pipeline(self) -> None:
        self._force_closing = True
        self._is_dirty = False
        self.reject()

    def force_close(self) -> None:
        """Force immediate dialog closure during application shutdown."""
        self._force_closing = True
        self.reject()

