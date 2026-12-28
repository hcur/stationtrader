"""Shared AMOLED/oxocarbon-inspired theme for the Qt application."""


PALETTE = {
    "base": "#000000",
    "surface": "#0f0f11",
    "surface_alt": "#161616",
    "surface_hover": "#1d2024",
    "border": "#24272b",
    "divider": "#1a1c1f",
    "text": "#f2f4f8",
    "muted": "#9aa1a8",
    "accent": "#82aaff",
    "cyan": "#78dce8",
    "green": "#42be65",
    "amber": "#c4a000",
    "orange": "#c47436",
    "red": "#c94f5c",
}


def apply_oxocarbon_theme(app) -> dict[str, str]:
    """Apply the AMOLED/oxocarbon palette to a PyQt application."""
    app.setStyle("Fusion")
    app.setStyleSheet(f"""
        QWidget {{
            background: {PALETTE["base"]};
            color: {PALETTE["text"]};
            font-family: "Lato", "Cantarell", "Noto Sans", "Segoe UI";
            font-size: 13px;
            font-weight: 400;
        }}
        QTabWidget::pane {{
            border: 1px solid {PALETTE["border"]};
            background: {PALETTE["base"]};
        }}
        QTabBar::tab {{
            background: {PALETTE["surface"]};
            color: {PALETTE["muted"]};
            padding: 9px 18px;
            border: 1px solid {PALETTE["border"]};
        }}
        QTabBar::tab:selected {{
            background: {PALETTE["surface_alt"]};
            color: {PALETTE["text"]};
        }}
        QPushButton {{
            background: {PALETTE["surface_alt"]};
            border: 1px solid {PALETTE["border"]};
            border-radius: 6px;
            padding: 7px 12px;
        }}
        QPushButton:hover {{ background: {PALETTE["surface_hover"]}; }}
        QPushButton#accent {{ background: {PALETTE["accent"]}; color: {PALETTE["base"]}; }}
        QLineEdit {{
            background: {PALETTE["surface"]};
            border: 1px solid {PALETTE["border"]};
            border-radius: 5px;
            padding: 6px;
        }}
        QTableWidget {{
            background: {PALETTE["surface"]};
            alternate-background-color: {PALETTE["surface_alt"]};
            gridline-color: {PALETTE["divider"]};
            selection-background-color: {PALETTE["border"]};
            border: 1px solid {PALETTE["divider"]};
        }}
        QHeaderView::section {{
            background: {PALETTE["surface_alt"]};
            color: {PALETTE["cyan"]};
            border: none;
            border-right: 1px solid {PALETTE["divider"]};
            padding: 7px;
        }}
        QScrollBar:vertical {{
            background: {PALETTE["base"]};
            width: 10px;
        }}
        QScrollBar::handle:vertical {{
            background: {PALETTE["border"]};
            border-radius: 5px;
        }}
    """)
    return PALETTE
