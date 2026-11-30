"""Dunkles, reduziertes Design."""

BG = "#0f1115"
PANEL = "#151920"
ELEVATED = "#1c212a"
HOVER = "#232934"
BORDER = "#262c36"
TEXT = "#e6e8eb"
MUTED = "#8b93a1"
ACCENT = "#8b5cf6"
ACCENT_HOVER = "#9d74f7"
SUCCESS = "#3ecf8e"
WARNING = "#f5a524"
DANGER = "#f0506e"

STYLESHEET = f"""
* {{ font-family: "Segoe UI", "Inter", sans-serif; font-size: 10pt; color: {TEXT}; outline: none; }}
QMainWindow, QDialog {{ background: {BG}; }}
QWidget#Sidebar, QWidget#Panel {{ background: {PANEL}; border: 1px solid {BORDER}; border-radius: 10px; }}
QWidget#PlayerBar {{ background: {PANEL}; border-top: 1px solid {BORDER}; }}
QLabel {{ background: transparent; border: none; }}
QLabel#AppTitle {{ font-size: 13pt; font-weight: 700; letter-spacing: 1px; }}
QLabel#SectionTitle {{ font-size: 11pt; font-weight: 600; }}
QLabel#Muted, QLabel#Hint {{ color: {MUTED}; }}
QLabel#Hint {{ font-size: 9pt; }}
QLabel#TrackTitle {{ font-size: 11pt; font-weight: 600; }}
QLabel#Error {{ color: {DANGER}; }}
QLabel#Success {{ color: {SUCCESS}; }}
QLabel#Thumb {{ background: {ELEVATED}; border-radius: 6px; }}

QPushButton {{ background: {ELEVATED}; border: 1px solid {BORDER}; border-radius: 6px; padding: 6px 12px; }}
QPushButton:hover {{ background: {HOVER}; }}
QPushButton:pressed {{ background: {BORDER}; }}
QPushButton:disabled {{ color: #565d6b; background: {PANEL}; }}
QPushButton#Primary {{ background: {ACCENT}; border: none; font-weight: 600; }}
QPushButton#Primary:hover {{ background: {ACCENT_HOVER}; }}
QPushButton#Primary:disabled {{ background: #3a3150; color: #8f88a3; }}
QPushButton#Danger {{ color: {DANGER}; }}

QToolButton {{ background: transparent; border: none; border-radius: 6px; padding: 4px; }}
QToolButton:hover {{ background: {HOVER}; }}
QToolButton:checked {{ background: transparent; }}
QToolButton#PlayButton {{ background: {TEXT}; border-radius: 20px; }}
QToolButton#PlayButton:hover {{ background: #ffffff; }}
QToolButton#PlayButton:disabled {{ background: #3b414c; }}

QLineEdit, QComboBox, QSpinBox {{ background: {ELEVATED}; border: 1px solid {BORDER}; border-radius: 6px;
    padding: 6px 8px; selection-background-color: {ACCENT}; }}
QLineEdit:focus, QComboBox:focus {{ border-color: {ACCENT}; }}
QComboBox::drop-down {{ border: none; width: 20px; }}
QComboBox QAbstractItemView {{ background: {ELEVATED}; border: 1px solid {BORDER}; selection-background-color: {HOVER}; }}

QTableView, QListWidget {{ background: transparent; border: none; gridline-color: transparent;
    selection-background-color: {HOVER}; selection-color: {TEXT}; alternate-background-color: #12161c; }}
QTableView::item, QListWidget::item {{ padding: 6px 4px; border: none; }}
QTableView::item:hover, QListWidget::item:hover {{ background: #1a1f27; }}
QTableView::item:selected, QListWidget::item:selected {{ background: {HOVER}; }}
QHeaderView::section {{ background: transparent; color: {MUTED}; border: none; border-bottom: 1px solid {BORDER};
    padding: 6px 4px; font-size: 9pt; }}

QSlider::groove:horizontal {{ height: 4px; background: {BORDER}; border-radius: 2px; }}
QSlider::sub-page:horizontal {{ background: {TEXT}; border-radius: 2px; }}
QSlider::handle:horizontal {{ background: {TEXT}; width: 12px; height: 12px; margin: -4px 0; border-radius: 6px; }}
QSlider:hover::sub-page:horizontal {{ background: {ACCENT}; }}
QSlider::sub-page:horizontal:disabled {{ background: #3b414c; }}
QSlider::handle:horizontal:disabled {{ background: #3b414c; }}

QScrollBar:vertical {{ background: transparent; width: 10px; margin: 0; }}
QScrollBar::handle:vertical {{ background: {BORDER}; border-radius: 5px; min-height: 30px; }}
QScrollBar::handle:vertical:hover {{ background: #343b47; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
QScrollBar:horizontal {{ height: 0; }}

QTabWidget::pane {{ border: 1px solid {BORDER}; border-radius: 8px; top: -1px; background: {PANEL}; }}
QTabBar::tab {{ background: transparent; padding: 8px 16px; color: {MUTED}; border-bottom: 2px solid transparent; }}
QTabBar::tab:selected {{ color: {TEXT}; border-bottom: 2px solid {ACCENT}; }}
QProgressBar {{ background: {ELEVATED}; border: none; border-radius: 3px; height: 6px; text-align: center; }}
QProgressBar::chunk {{ background: {ACCENT}; border-radius: 3px; }}
QStatusBar {{ background: {BG}; color: {MUTED}; }}
QStatusBar::item {{ border: none; }}
QMenu {{ background: {ELEVATED}; border: 1px solid {BORDER}; padding: 4px; }}
QMenu::item {{ padding: 6px 20px; border-radius: 4px; }}
QMenu::item:selected {{ background: {HOVER}; }}
QCheckBox::indicator {{ width: 16px; height: 16px; border-radius: 4px; border: 1px solid #3b414c; background: {ELEVATED}; }}
QCheckBox::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; }}
QToolTip {{ background: {ELEVATED}; color: {TEXT}; border: 1px solid {BORDER}; padding: 4px; }}
QSplitter::handle {{ background: transparent; }}
"""
