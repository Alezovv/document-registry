from __future__ import annotations

import logging
from typing import Any

from PySide6.QtCore import QDateTime, QRect, QSignalBlocker, QSize, Qt, QTimer, QTimeZone
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen, QTextBlockFormat, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStyledItemDelegate,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from app.ui.styles import COLORS, PAGE_SUBTITLE_STYLE, PAGE_TITLE_STYLE, TYPOGRAPHY
from app.ui.svg_icons import svg_icon

logger = logging.getLogger(__name__)

_AUTOSAVE_DEBOUNCE_MS = 700
_SEARCH_DEBOUNCE_MS = 150
_ROLE_NOTE_ID = Qt.ItemDataRole.UserRole
_ROLE_TITLE = Qt.ItemDataRole.UserRole + 1
_ROLE_PREVIEW = Qt.ItemDataRole.UserRole + 2
_ROLE_DATE = Qt.ItemDataRole.UserRole + 3
_ROLE_PINNED = Qt.ItemDataRole.UserRole + 4
_ROLE_UNTITLED = Qt.ItemDataRole.UserRole + 5


def _format_note_timestamp(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    dt = QDateTime.fromString(text, "yyyy-MM-dd HH:mm:ss")
    if dt.isValid():
        dt.setTimeZone(QTimeZone.utc())
        return dt.toLocalTime().toString("dd.MM.yyyy HH:mm")
    return text


def _note_preview_line(content: str) -> str:
    single_line = " ".join(str(content or "").split())
    return single_line or "Нет текста"


class _NoteListItemDelegate(QStyledItemDelegate):
    """Lightweight single-pass delegate rendering note title, pin badge, 1-line preview, and date."""

    def sizeHint(self, option, index) -> QSize:
        return QSize(max(180, option.rect.width()), 66)

    def paint(self, painter: QPainter, option, index) -> None:
        painter.save()
        rect = option.rect.adjusted(4, 3, -4, -3)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

        if selected:
            bg = QColor(COLORS["primary_soft_bg"])
            border = QColor(COLORS["primary_soft_border"])
        elif hovered:
            bg = QColor(COLORS["surface_muted"])
            border = QColor(COLORS["border"])
        else:
            bg = QColor(COLORS["card"])
            border = QColor("transparent")

        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setBrush(bg)
        painter.setPen(QPen(border, 1))
        painter.drawRoundedRect(rect, 8, 8)

        title = str(index.data(_ROLE_TITLE) or "Без названия")
        preview = str(index.data(_ROLE_PREVIEW) or "Нет текста")
        date_text = str(index.data(_ROLE_DATE) or "")
        pinned = bool(index.data(_ROLE_PINNED))
        untitled = bool(index.data(_ROLE_UNTITLED))

        inner = rect.adjusted(10, 7, -10, -7)
        title_font = QFont(option.font)
        title_font.setPixelSize(TYPOGRAPHY["body_px"])
        title_font.setWeight(QFont.Weight.DemiBold)

        meta_font = QFont(option.font)
        meta_font.setPixelSize(TYPOGRAPHY["meta_px"])

        preview_font = QFont(option.font)
        preview_font.setPixelSize(TYPOGRAPHY["secondary_px"])

        date_metrics = QFontMetrics(meta_font)
        date_w = date_metrics.horizontalAdvance(date_text) + (6 if date_text else 0)

        top_left_x = inner.left()
        if pinned:
            pin_pm = svg_icon("pin", COLORS["warning"], 13).pixmap(13, 13)
            painter.drawPixmap(top_left_x, inner.top() + 3, pin_pm)
            top_left_x += 17

        title_rect = QRect(
            top_left_x,
            inner.top(),
            max(40, inner.right() - top_left_x - date_w),
            20,
        )
        painter.setFont(title_font)
        if untitled:
            painter.setPen(QColor(COLORS["text_muted"]))
        elif selected:
            painter.setPen(QColor(COLORS["primary_hover"]))
        else:
            painter.setPen(QColor(COLORS["text"]))
        elided_title = QFontMetrics(title_font).elidedText(
            title, Qt.TextElideMode.ElideRight, title_rect.width()
        )
        painter.drawText(title_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided_title)

        if date_text:
            date_rect = QRect(inner.right() - date_w, inner.top(), date_w, 20)
            painter.setFont(meta_font)
            painter.setPen(QColor(COLORS["text_muted"]))
            painter.drawText(date_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, date_text)

        preview_rect = QRect(inner.left(), inner.top() + 24, inner.width(), 20)
        painter.setFont(preview_font)
        painter.setPen(QColor(COLORS["text_secondary"]))
        elided_preview = QFontMetrics(preview_font).elidedText(
            preview, Qt.TextElideMode.ElideRight, preview_rect.width()
        )
        painter.drawText(preview_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided_preview)

        painter.restore()


class NotesPage(QWidget):
    """Lightweight persistent notes workspace backed by the SQLite notes table."""

    def __init__(self, database, parent=None):
        super().__init__(parent)
        self.database = database
        self._notes_by_id: dict[int, dict[str, Any]] = {}
        self._current_note_id: int | None = None
        self._dirty_note_id: int | None = None
        self._loading_note: bool = False
        self._applying_line_height: bool = False

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(_SEARCH_DEBOUNCE_MS)
        self._search_timer.timeout.connect(self._on_search_timeout)

        self._autosave_timer = QTimer(self)
        self._autosave_timer.setSingleShot(True)
        self._autosave_timer.setInterval(_AUTOSAVE_DEBOUNCE_MS)
        self._autosave_timer.timeout.connect(self.flush_pending_save)

        self._build_ui()
        self.refresh(preserve_selection=False)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(14)

        header = QHBoxLayout()
        header.setSpacing(12)
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title = QLabel("Заметки")
        title.setStyleSheet(PAGE_TITLE_STYLE)
        subtitle = QLabel("Рабочие заметки, черновики и памятки")
        subtitle.setStyleSheet(PAGE_SUBTITLE_STYLE)
        title_box.addWidget(title)
        title_box.addWidget(subtitle)
        header.addLayout(title_box, 1)
        root.addLayout(header)

        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.splitter.setObjectName("notesSplitter")
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(8)
        self.splitter.setStyleSheet(
            "QSplitter#notesSplitter::handle { background: transparent; }"
        )

        # Left pane: list + create + search
        left_card = QFrame(self.splitter)
        left_card.setObjectName("card")
        left_card.setMinimumWidth(250)
        left_card.setStyleSheet(
            f"QFrame#card {{ background-color: {COLORS['card']}; border: 1px solid {COLORS['border']}; border-radius: 14px; }}"
        )
        left_layout = QVBoxLayout(left_card)
        left_layout.setContentsMargins(14, 14, 14, 14)
        left_layout.setSpacing(10)

        self.new_note_button = QPushButton("+ Новая заметка", left_card)
        self.new_note_button.setObjectName("newNoteButton")
        self.new_note_button.setMinimumHeight(38)
        self.new_note_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.new_note_button.setStyleSheet(
            f"""
            QPushButton#newNoteButton {{
                background-color: {COLORS['primary']};
                color: #FFFFFF;
                border: 1px solid {COLORS['primary']};
                border-radius: 9px;
                padding: 8px 14px;
                font-size: 13px;
                font-weight: 700;
            }}
            QPushButton#newNoteButton:hover {{
                background-color: {COLORS['primary_hover']};
                border-color: {COLORS['primary_hover']};
            }}
            """
        )
        self.new_note_button.clicked.connect(self.create_new_note)
        left_layout.addWidget(self.new_note_button)

        self.search_input = QLineEdit(left_card)
        self.search_input.setObjectName("notesSearchInput")
        self.search_input.setPlaceholderText("Поиск по заметкам...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setFixedHeight(34)
        self.search_input.textChanged.connect(self._search_timer.start)
        left_layout.addWidget(self.search_input)

        self.notes_list = QListWidget(left_card)
        self.notes_list.setObjectName("notesList")
        self.notes_list.setItemDelegate(_NoteListItemDelegate(self.notes_list))
        self.notes_list.setFrameShape(QFrame.Shape.NoFrame)
        self.notes_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.notes_list.setStyleSheet(
            f"QListWidget#notesList {{ background: {COLORS['card']}; border: none; outline: none; }}"
        )
        self.notes_list.currentItemChanged.connect(self._on_current_item_changed)
        left_layout.addWidget(self.notes_list, 1)

        self.list_empty_label = QLabel(
            "Пока нет заметок.\nНажмите «+ Новая заметка», чтобы создать первую.",
            left_card,
        )
        self.list_empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.list_empty_label.setWordWrap(True)
        self.list_empty_label.setStyleSheet(
            f"color: {COLORS['text_secondary']}; font-size: 12px; font-weight: 500; padding: 24px 12px; border: none;"
        )
        self.list_empty_label.hide()
        left_layout.addWidget(self.list_empty_label, 1)

        # Right pane: editor or empty state
        right_card = QFrame(self.splitter)
        right_card.setObjectName("card")
        right_card.setMinimumWidth(360)
        right_card.setStyleSheet(
            f"QFrame#card {{ background-color: {COLORS['card']}; border: 1px solid {COLORS['border']}; border-radius: 14px; }}"
        )
        right_layout = QVBoxLayout(right_card)
        right_layout.setContentsMargins(20, 16, 20, 14)
        right_layout.setSpacing(10)

        self.editor_container = QWidget(right_card)
        editor_layout = QVBoxLayout(self.editor_container)
        editor_layout.setContentsMargins(0, 0, 0, 0)
        editor_layout.setSpacing(10)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)

        self.title_input = QLineEdit(self.editor_container)
        self.title_input.setObjectName("noteTitleInput")
        self.title_input.setPlaceholderText("Заголовок заметки...")
        self.title_input.setFixedHeight(38)
        self.title_input.setStyleSheet(
            f"""
            QLineEdit#noteTitleInput {{
                background: {COLORS['card']};
                color: {COLORS['text']};
                border: 1px solid {COLORS['border']};
                border-radius: 8px;
                padding: 4px 12px;
                font-size: 16px;
                font-weight: 700;
            }}
            QLineEdit#noteTitleInput:focus {{
                border-color: {COLORS['primary']};
            }}
            """
        )
        self.title_input.textChanged.connect(self._on_editor_text_changed)
        toolbar.addWidget(self.title_input, 1)

        action_btn_qss = (
            f"QPushButton {{ background: {COLORS['surface_muted']}; color: {COLORS['text_strong']}; "
            f"border: 1px solid {COLORS['border']}; border-radius: 8px; padding: 0 12px; "
            "font-size: 12px; font-weight: 600; } "
            f"QPushButton:hover {{ background: {COLORS['surface_subtle']}; border-color: {COLORS['border_strong']}; }}"
        )

        self.pin_button = QPushButton("Закрепить", self.editor_container)
        self.pin_button.setObjectName("notePinButton")
        self.pin_button.setCheckable(True)
        self.pin_button.setFixedHeight(36)
        self.pin_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pin_button.setIcon(svg_icon("pin", COLORS["text_strong"], 14))
        self.pin_button.setIconSize(QSize(14, 14))
        self.pin_button.setStyleSheet(
            action_btn_qss
            + f" QPushButton:checked {{ background: {COLORS['warning_bg']}; color: {COLORS['warning_text']}; border-color: {COLORS['warning_border']}; }}"
        )
        self.pin_button.clicked.connect(self._toggle_pin_current)
        toolbar.addWidget(self.pin_button)

        self.copy_button = QPushButton("Копировать", self.editor_container)
        self.copy_button.setObjectName("noteCopyButton")
        self.copy_button.setFixedHeight(36)
        self.copy_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_button.setStyleSheet(action_btn_qss)
        self.copy_button.clicked.connect(self._copy_current_note)
        toolbar.addWidget(self.copy_button)

        self.delete_button = QPushButton("Удалить", self.editor_container)
        self.delete_button.setObjectName("noteDeleteButton")
        self.delete_button.setFixedHeight(36)
        self.delete_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.delete_button.setStyleSheet(
            f"QPushButton {{ background: {COLORS['card']}; color: {COLORS['danger_text']}; "
            f"border: 1px solid {COLORS['danger_border']}; border-radius: 8px; padding: 0 12px; "
            "font-size: 12px; font-weight: 600; } "
            f"QPushButton:hover {{ background: {COLORS['danger_bg']}; }}"
        )
        self.delete_button.clicked.connect(self._delete_current_note)
        toolbar.addWidget(self.delete_button)

        editor_layout.addLayout(toolbar)

        self.content_edit = QPlainTextEdit(self.editor_container)
        self.content_edit.setObjectName("noteContentEdit")
        self.content_edit.setPlaceholderText("Текст заметки...")
        self.content_edit.setStyleSheet(
            f"""
            QPlainTextEdit#noteContentEdit {{
                background: {COLORS['surface_muted']};
                color: {COLORS['text']};
                border: 1px solid {COLORS['border']};
                border-radius: 10px;
                padding: 12px 14px;
                font-size: 13px;
            }}
            QPlainTextEdit#noteContentEdit:focus {{
                background: {COLORS['card']};
                border-color: {COLORS['primary']};
            }}
            """
        )
        self.content_edit.textChanged.connect(self._on_content_text_changed)
        editor_layout.addWidget(self.content_edit, 1)

        status_row = QHBoxLayout()
        status_row.setContentsMargins(2, 0, 2, 0)
        self.save_status_label = QLabel("", self.editor_container)
        self.save_status_label.setObjectName("noteSaveStatus")
        self.save_status_label.setStyleSheet(
            f"color: {COLORS['text_secondary']}; font-size: 11px; font-weight: 600;"
        )
        self.updated_at_label = QLabel("", self.editor_container)
        self.updated_at_label.setObjectName("noteUpdatedAt")
        self.updated_at_label.setStyleSheet(
            f"color: {COLORS['text_muted']}; font-size: 11px; font-weight: 500;"
        )
        status_row.addWidget(self.save_status_label)
        status_row.addStretch()
        status_row.addWidget(self.updated_at_label)
        editor_layout.addLayout(status_row)

        right_layout.addWidget(self.editor_container, 1)

        self.editor_empty_widget = QWidget(right_card)
        empty_layout = QVBoxLayout(self.editor_empty_widget)
        empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.setSpacing(10)
        empty_title = QLabel("Выберите заметку или создайте новую", self.editor_empty_widget)
        empty_title.setStyleSheet(
            f"color: {COLORS['text_secondary']}; font-size: 14px; font-weight: 600;"
        )
        empty_btn = QPushButton("+ Новая заметка", self.editor_empty_widget)
        empty_btn.setFixedHeight(36)
        empty_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        empty_btn.setStyleSheet(
            f"QPushButton {{ background: {COLORS['primary']}; color: #FFFFFF; border: none; "
            "border-radius: 8px; padding: 0 16px; font-size: 13px; font-weight: 700; } "
            f"QPushButton:hover {{ background: {COLORS['primary_hover']}; }}"
        )
        empty_btn.clicked.connect(self.create_new_note)
        empty_layout.addWidget(empty_title, 0, Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(empty_btn, 0, Qt.AlignmentFlag.AlignCenter)
        right_layout.addWidget(self.editor_empty_widget, 1)

        self.splitter.addWidget(left_card)
        self.splitter.addWidget(right_card)
        self.splitter.setSizes([285, 620])
        root.addWidget(self.splitter, 1)

    def _apply_editor_line_height(self, *, apply_all: bool = False) -> None:
        if self._applying_line_height:
            return
        self._applying_line_height = True
        target_height = 118
        target_type = QTextBlockFormat.LineHeightTypes.ProportionalHeight.value
        blocker = QSignalBlocker(self.content_edit)
        try:
            doc = self.content_edit.document()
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
                cursor = self.content_edit.textCursor()
                fmt = cursor.blockFormat()
                if fmt.lineHeight() != target_height or fmt.lineHeightType() != target_type:
                    edit_cursor = QTextCursor(cursor.block())
                    new_fmt = QTextBlockFormat(fmt)
                    new_fmt.setLineHeight(target_height, target_type)
                    edit_cursor.mergeBlockFormat(new_fmt)
        finally:
            del blocker
            self._applying_line_height = False

    def _on_search_timeout(self) -> None:
        if self._dirty_note_id is not None and not self.flush_pending_save():
            QMessageBox.warning(
                self,
                "Ошибка сохранения",
                "Не удалось сохранить текущую заметку перед обновлением списка.",
            )
            return
        self.refresh(preserve_selection=True)

    def _on_content_text_changed(self) -> None:
        self._apply_editor_line_height(apply_all=False)
        self._on_editor_text_changed()

    def _on_editor_text_changed(self) -> None:
        if self._loading_note or self._current_note_id is None:
            return
        self._dirty_note_id = self._current_note_id
        self.save_status_label.setText("Сохранение…")
        self._autosave_timer.start()

    def _set_editor_state(self, note: dict[str, Any] | None) -> None:
        self._loading_note = True
        try:
            if note is None:
                self._current_note_id = None
                self.editor_container.hide()
                self.editor_empty_widget.show()
                return
            self._current_note_id = int(note["id"])
            self.editor_empty_widget.hide()
            self.editor_container.show()
            with QSignalBlocker(self.title_input), QSignalBlocker(self.content_edit), QSignalBlocker(self.pin_button):
                self.title_input.setText(str(note.get("title") or ""))
                self.content_edit.setPlainText(str(note.get("content") or ""))
                self._apply_editor_line_height(apply_all=True)
                pinned = bool(note.get("is_pinned"))
                self.pin_button.setChecked(pinned)
                self.pin_button.setText("Открепить" if pinned else "Закрепить")
            formatted = _format_note_timestamp(str(note.get("updated_at") or ""))
            self.updated_at_label.setText(f"Обновлено: {formatted}" if formatted else "")
            if self._dirty_note_id == self._current_note_id:
                self.save_status_label.setText("Сохранение…")
            else:
                self.save_status_label.setText("Сохранено")
        finally:
            self._loading_note = False

    def _populate_list_widget(self, notes: list[dict[str, Any]], selected_id: int | None) -> None:
        self._notes_by_id = {int(n["id"]): n for n in notes}
        has_notes = bool(notes)
        self.notes_list.setVisible(has_notes)
        self.list_empty_label.setVisible(not has_notes)
        if not has_notes:
            if self.search_input.text().strip():
                self.list_empty_label.setText("Ничего не найдено по запросу")
            else:
                self.list_empty_label.setText(
                    "Пока нет заметок.\nНажмите «+ Новая заметка», чтобы создать первую."
                )

        blocker = QSignalBlocker(self.notes_list)
        try:
            self.notes_list.clear()
            target_row = -1
            for idx, note in enumerate(notes):
                nid = int(note["id"])
                raw_title = str(note.get("title") or "").strip()
                item = QListWidgetItem(raw_title or "Без названия")
                item.setData(_ROLE_NOTE_ID, nid)
                item.setData(_ROLE_TITLE, raw_title or "Без названия")
                item.setData(_ROLE_PREVIEW, _note_preview_line(note.get("content") or ""))
                item.setData(_ROLE_DATE, _format_note_timestamp(note.get("updated_at") or ""))
                item.setData(_ROLE_PINNED, bool(note.get("is_pinned")))
                item.setData(_ROLE_UNTITLED, not bool(raw_title))
                self.notes_list.addItem(item)
                if selected_id is not None and nid == selected_id:
                    target_row = idx
            if target_row >= 0:
                self.notes_list.setCurrentRow(target_row)
            elif notes:
                self.notes_list.setCurrentRow(0)
        finally:
            del blocker

        current_item = self.notes_list.currentItem()
        if current_item is not None:
            nid = int(current_item.data(_ROLE_NOTE_ID))
            self._set_editor_state(self._notes_by_id.get(nid))
        else:
            self._set_editor_state(None)

    def refresh(self, *, preserve_selection: bool = True) -> None:
        if self._dirty_note_id is not None and self._dirty_note_id == self._current_note_id:
            if not self.ensure_saved():
                self.save_status_label.setText("Ошибка сохранения")
                return
        selected_id = self._current_note_id if preserve_selection else None
        query = self.search_input.text()
        try:
            notes = self.database.list_notes(search=query)
        except Exception:
            logger.exception("Не удалось загрузить список заметок")
            self.save_status_label.setText("Ошибка загрузки")
            return
        self._populate_list_widget(notes, selected_id)

    def reload_after_db_change(self) -> None:
        """Drop stale in-memory editor state and reload from restored/merged DB."""
        self._autosave_timer.stop()
        self._search_timer.stop()
        self._dirty_note_id = None
        self._current_note_id = None
        self.refresh(preserve_selection=False)

    def ensure_saved(self) -> bool:
        """Flush any pending note edit and return False only if persistence failed."""
        if self._dirty_note_id is None:
            self._autosave_timer.stop()
            return True
        return self.flush_pending_save()

    def flush_pending_save(self) -> bool:
        self._autosave_timer.stop()
        note_id = self._dirty_note_id
        if note_id is None:
            return False
        self._dirty_note_id = None
        try:
            updated = self.database.update_note(
                note_id,
                title=self.title_input.text(),
                content=self.content_edit.toPlainText(),
            )
        except Exception:
            logger.exception("Не удалось сохранить заметку id=%s", note_id)
            self._dirty_note_id = note_id
            self.save_status_label.setText("Ошибка сохранения")
            return False

        if updated is None:
            logger.warning("Не удалось сохранить заметку id=%s: запись не найдена", note_id)
            self._dirty_note_id = note_id
            self.save_status_label.setText("Ошибка сохранения: заметка не найдена")
            return False

        self._notes_by_id[note_id] = updated
        if self._current_note_id == note_id:
            formatted = _format_note_timestamp(str(updated.get("updated_at") or ""))
            self.updated_at_label.setText(f"Обновлено: {formatted}" if formatted else "")
            self.save_status_label.setText("Сохранено")
        self._update_list_item(updated)
        return True

    def _update_list_item(self, note: dict[str, Any]) -> None:
        nid = int(note["id"])
        raw_title = str(note.get("title") or "").strip()
        for row in range(self.notes_list.count()):
            item = self.notes_list.item(row)
            if int(item.data(_ROLE_NOTE_ID)) == nid:
                item.setText(raw_title or "Без названия")
                item.setData(_ROLE_TITLE, raw_title or "Без названия")
                item.setData(_ROLE_PREVIEW, _note_preview_line(note.get("content") or ""))
                item.setData(_ROLE_DATE, _format_note_timestamp(note.get("updated_at") or ""))
                item.setData(_ROLE_PINNED, bool(note.get("is_pinned")))
                item.setData(_ROLE_UNTITLED, not bool(raw_title))
                break

    def _on_current_item_changed(self, current: QListWidgetItem | None, previous: QListWidgetItem | None) -> None:
        if self._loading_note:
            return
        if self._dirty_note_id is not None:
            if not self.flush_pending_save():
                with QSignalBlocker(self.notes_list):
                    if previous is not None:
                        self.notes_list.setCurrentItem(previous)
                QMessageBox.warning(
                    self,
                    "Ошибка сохранения",
                    "Не удалось сохранить текущую заметку. Переключение отменено.",
                )
                return
            # Keep list order updated after flushing edited note, preserving clicked target
            target_id = int(current.data(_ROLE_NOTE_ID)) if current is not None else None
            if target_id is not None:
                notes = self.database.list_notes(search=self.search_input.text())
                self._populate_list_widget(notes, target_id)
                return
        if current is None:
            self._set_editor_state(None)
            return
        nid = int(current.data(_ROLE_NOTE_ID))
        note = self._notes_by_id.get(nid) or self.database.get_note(nid)
        self._set_editor_state(note)

    def create_new_note(self) -> None:
        if self._dirty_note_id is not None and not self.flush_pending_save():
            QMessageBox.warning(
                self,
                "Ошибка сохранения",
                "Не удалось сохранить текущую заметку перед созданием новой.",
            )
            return
        self._search_timer.stop()
        if self.search_input.text().strip():
            with QSignalBlocker(self.search_input):
                self.search_input.clear()
        try:
            note = self.database.create_note(title="", content="")
            notes = self.database.list_notes(search=self.search_input.text())
        except Exception as error:
            logger.exception("Не удалось создать заметку")
            QMessageBox.warning(
                self,
                "Ошибка базы данных",
                f"Не удалось создать новую заметку:\n{error}",
            )
            return
        self._populate_list_widget(notes, int(note["id"]))
        self.title_input.setFocus()

    def _toggle_pin_current(self) -> None:
        if self._current_note_id is None:
            return
        note_id = self._current_note_id
        if self._dirty_note_id is not None and not self.flush_pending_save():
            with QSignalBlocker(self.pin_button):
                self.pin_button.setChecked(not self.pin_button.isChecked())
            QMessageBox.warning(
                self,
                "Ошибка сохранения",
                "Не удалось сохранить текущую заметку.",
            )
            return
        desired = bool(self.pin_button.isChecked())
        try:
            updated = self.database.set_note_pinned(note_id, desired)
            notes = self.database.list_notes(search=self.search_input.text()) if updated is not None else None
        except Exception as error:
            logger.exception("Не удалось изменить закрепление заметки id=%s", note_id)
            with QSignalBlocker(self.pin_button):
                self.pin_button.setChecked(not desired)
            QMessageBox.warning(
                self,
                "Ошибка базы данных",
                f"Не удалось изменить статус закрепления заметки:\n{error}",
            )
            return
        if updated is None:
            logger.warning("Не удалось изменить закрепление заметки id=%s: заметка не найдена", note_id)
            with QSignalBlocker(self.pin_button):
                self.pin_button.setChecked(not desired)
            QMessageBox.warning(
                self,
                "Заметка не найдена",
                "Заметка не найдена или была удалена",
            )
            self.refresh(preserve_selection=False)
            return
        if notes is not None:
            self._populate_list_widget(notes, note_id)

    def _copy_current_note(self) -> None:
        if self._current_note_id is None:
            return
        title = self.title_input.text().strip()
        body = self.content_edit.toPlainText().strip()
        if title and body:
            payload = f"{title}\n\n{body}"
        else:
            payload = title or body
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(payload)
        self.save_status_label.setText("Скопировано")

    def _delete_current_note(self) -> None:
        if self._current_note_id is None:
            return
        note_id = self._current_note_id
        title = self.title_input.text().strip() or "Без названия"
        answer = QMessageBox.question(
            self,
            "Удалить заметку?",
            f"Удалить заметку «{title}»?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        prev_dirty = self._dirty_note_id
        self._autosave_timer.stop()
        try:
            self.database.delete_note(note_id)
        except Exception as error:
            logger.exception("Не удалось удалить заметку id=%s", note_id)
            self._dirty_note_id = prev_dirty
            QMessageBox.warning(
                self,
                "Ошибка базы данных",
                f"Не удалось удалить заметку:\n{error}",
            )
            return
        self._dirty_note_id = None
        self._current_note_id = None
        self.refresh(preserve_selection=False)
