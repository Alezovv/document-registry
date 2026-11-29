from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout

from app.ui.styles import BORDER_COLOR, CARD_COLOR, COLORS, SUBTLE_BORDER_COLOR, SURFACE_MUTED


def create_card():
    card = QFrame()
    card.setObjectName("card")
    card.setStyleSheet(
        f"""
        QFrame#card {{
            background-color: {CARD_COLOR};
            border: 1px solid {BORDER_COLOR};
            border-radius: 14px;
        }}
        """
    )
    return card


def create_stat_card(title, value, color):
    card = QFrame()
    card.setObjectName("statCard")
    card.setProperty("active", False)
    card.setFixedHeight(72)
    card.setCursor(Qt.CursorShape.PointingHandCursor)
    card.setStyleSheet(f"""
        QFrame#statCard {{
            background-color: {CARD_COLOR};
            border: 1px solid {BORDER_COLOR};
            border-left: 3px solid {color};
            border-radius: 11px;
        }}
        QFrame#statCard:hover {{
            border: 1px solid {SUBTLE_BORDER_COLOR};
            border-left: 3px solid {color};
            background-color: {SURFACE_MUTED};
        }}
        QFrame#statCard[active="true"] {{
            background-color: #F8FBFF;
            border: 1px solid {color};
            border-left: 4px solid {color};
        }}
    """)

    layout = QVBoxLayout(card)
    layout.setContentsMargins(14, 10, 14, 9)
    layout.setSpacing(4)

    top_layout = QHBoxLayout()
    top_layout.setSpacing(8)
    title_label = QLabel(title.upper())
    title_label.setStyleSheet(f"""
        color: {COLORS["text_secondary"]};
        font-size: 10px;
        font-weight: 700;
        letter-spacing: 0.45px;
        border: none;
    """)

    dot = QLabel("●")
    dot.setStyleSheet(f"color: {color}; font-size: 8px; border:none;")

    top_layout.addWidget(title_label)
    top_layout.addStretch()
    top_layout.addWidget(dot)
    layout.addLayout(top_layout)

    value_label = QLabel(str(value))
    value_label.setStyleSheet(f"""
        color: {COLORS["text"]};
        font-size: 21px;
        font-weight: 750;
        letter-spacing: -0.4px;
        border: none;
    """)
    layout.addWidget(value_label)

    return card, value_label

