"""QSS theme for the PySide6 GUI (ADR-0002).

Maps the web prototype's Material 3 dark tokens to Qt stylesheet variables:

  background #10131a   surface #1d2027   surface-high #272a31
  primary #adc6ff      secondary #ebb2ff  tertiary #ffb786
  outline-variant #424754   on-surface #e1e2ec   on-surface-variant #c2c6d6

Density follows the prototype's 4px unit (panel-gap 2px, container-padding 8px).
"""

QSS = """
QMainWindow, QDialog {
    background-color: #10131a;
}

QWidget {
    color: #e1e2ec;
    font-family: "Inter", "SF Pro Text", "Helvetica Neue", sans-serif;
    font-size: 13px;
}

QMenuBar {
    background-color: #10131a;
    border-bottom: 1px solid #424754;
    padding: 2px 8px;
}
QMenuBar::item {
    background: transparent;
    padding: 4px 10px;
    border-radius: 4px;
}
QMenuBar::item:selected {
    background-color: #272a31;
}
QMenu {
    background-color: #1d2027;
    border: 1px solid #424754;
    border-radius: 8px;
    padding: 6px;
}
QMenu::item {
    padding: 6px 24px;
    border-radius: 4px;
}
QMenu::item:selected {
    background-color: #272a31;
}

QLabel {
    color: #e1e2ec;
}
QLabel#trackHeader {
    color: #c2c6d6;
    font-size: 11px;
    font-weight: 600;
}

QPushButton {
    background-color: #272a31;
    border: 1px solid #424754;
    border-radius: 4px;
    padding: 6px 12px;
}
QPushButton:hover {
    background-color: #32353c;
}
QPushButton:pressed {
    background-color: #10131a;
}
QPushButton#primary {
    background-color: #adc6ff;
    color: #002e6a;
    border: none;
    font-weight: 600;
}

QToolButton {
    background: transparent;
    border: none;
    border-radius: 4px;
    padding: 4px;
}
QToolButton:hover {
    background-color: #272a31;
}

QFrame#panel {
    background-color: #1d2027;
    border: 1px solid #424754;
    border-radius: 4px;
}
QFrame#panelHeader {
    background-color: #272a31;
    border-bottom: 1px solid #424754;
    border-top-left-radius: 4px;
    border-top-right-radius: 4px;
}
QFrame#previewFrame {
    background-color: #000000;
    border: 1px solid #424754;
    border-radius: 4px;
}

QScrollBar:vertical {
    background: transparent;
    width: 6px;
    margin: 0;
}
QScrollBar::handle:vertical {
    background: #424754;
    border-radius: 3px;
    min-height: 24px;
}
QScrollBar::handle:vertical:hover {
    background: #8c909f;
}
QScrollBar:horizontal {
    background: transparent;
    height: 6px;
    margin: 0;
}
QScrollBar::handle:horizontal {
    background: #424754;
    border-radius: 3px;
    min-width: 24px;
}
QScrollBar::add-line, QScrollBar::sub-line {
    height: 0;
    width: 0;
}
QScrollBar::add-page, QScrollBar::sub-page {
    background: transparent;
}

QSlider::groove:horizontal {
    background: #424754;
    height: 4px;
    border-radius: 2px;
}
QSlider::handle:horizontal {
    background: #adc6ff;
    width: 12px;
    height: 12px;
    margin: -4px 0;
    border-radius: 6px;
}

QSplitter::handle {
    background-color: #424754;
    height: 1px;
}

QStatusBar {
    background-color: #0b0e15;
    color: #c2c6d6;
    border-top: 1px solid #424754;
    font-size: 11px;
}
"""
