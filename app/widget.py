from __future__ import annotations

import json
import re
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import (
    QLockFile,
    QPoint,
    QRect,
    QRectF,
    QSettings,
    QSize,
    Qt,
    QThread,
    QTimer,
    Signal,
)
from PySide6.QtGui import QColor, QFont, QIcon, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSystemTrayIcon,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from app.config import APP_NAME, resource_path
from app.quotes import QuoteClient, market_status

UP = "#F0615C"
DOWN = "#2ECC71"
TEXT = "#E7EFFA"
MUTED = "#7E90A8"
DIM = "#53657C"
ACCENT = "#2DD4BF"
BG = QColor(9, 15, 26, 242)
BORDER = QColor(40, 58, 82, 230)

INDEX_PRESETS: list[tuple[str, str]] = [
    ("sh000001", "上证指数"),
    ("sz399001", "深证成指"),
    ("sz399006", "创业板指"),
    ("sh000688", "科创50"),
    ("bj899050", "北证50"),
    ("sh000300", "沪深300"),
    ("sh000905", "中证500"),
]
INDEX_NAMES = {name: symbol for symbol, name in INDEX_PRESETS}


def normalize_symbol(text: str) -> str:
    value = (text or "").strip().lower().replace(" ", "")
    if value in INDEX_NAMES:
        return INDEX_NAMES[value]
    if re.fullmatch(r"(sh|sz|bj)\d{6}", value):
        return value
    if re.fullmatch(r"\d{6}", value):
        if value.startswith(("8", "4", "92")):
            return f"bj{value}"
        if value.startswith(("6", "9")):
            return f"sh{value}"
        return f"sz{value}"
    return ""


def _number(value: float) -> str:
    if abs(value) >= 1e8:
        return f"{value / 1e8:.2f}亿"
    if abs(value) >= 1e4:
        return f"{value / 1e4:.0f}万"
    return f"{value:.0f}"


def _quote_time(value: str) -> str:
    raw = (value or "").strip()
    if len(raw) >= 14 and raw[:14].isdigit():
        return f"{raw[8:10]}:{raw[10:12]}:{raw[12:14]}"
    return raw or "--"


class _QuoteWorker(QThread):
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, provider: QuoteClient, symbol: str, parent=None):
        super().__init__(parent)
        self.provider = provider
        self.symbol = symbol

    def run(self) -> None:
        try:
            self.done.emit(self.provider.quote_symbol(self.symbol))
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc) or exc.__class__.__name__)


class _MinuteWorker(QThread):
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, provider: QuoteClient, symbol: str, parent=None):
        super().__init__(parent)
        self.provider = provider
        self.symbol = symbol

    def run(self) -> None:
        try:
            self.done.emit(self.provider.intraday(self.symbol))
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc) or exc.__class__.__name__)


class _NameWorker(QThread):
    done = Signal(object)

    def __init__(self, provider: QuoteClient, symbols: list[str], parent=None):
        super().__init__(parent)
        self.provider = provider
        self.symbols = symbols

    def run(self) -> None:
        names: dict[str, str] = {}
        for symbol in self.symbols:
            try:
                quote = self.provider.quote_symbol(symbol)
                name = str(quote.get("name") or "").strip()
                if name:
                    names[symbol] = name
            except Exception:  # noqa: BLE001
                continue
        if names:
            self.done.emit(names)


def _session_minute(clock: str) -> int:
    try:
        hour = int(clock[:2])
        minute = int(clock[2:4])
    except (TypeError, ValueError):
        return 0
    total = hour * 60 + minute
    if total <= 11 * 60 + 30:
        return max(0, min(120, total - (9 * 60 + 30)))
    return max(120, min(240, 120 + total - 13 * 60))


class IntradayChart(QWidget):
    """Today's minute price line, average line and previous close."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.points: list[dict] = []
        self.prev_close = 0.0
        self.date = ""
        self.setMinimumHeight(42)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

    def clear(self) -> None:
        self.points = []
        self.prev_close = 0.0
        self.date = ""
        self.update()

    def set_prev_close(self, value: float) -> None:
        self.prev_close = value
        self.update()

    def set_data(self, points: list[dict], prev_close: float, date: str = "") -> None:
        self.points = points
        self.prev_close = prev_close
        self.date = date
        self.update()

    def _xy(self, rect: QRectF, clock: str, price: float, low: float, high: float):
        x = rect.left() + rect.width() * _session_minute(clock) / 240
        y = rect.bottom() - (price - low) / (high - low) * rect.height()
        return x, y

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        plot = QRectF(0, 3, self.width(), self.height() - 14)
        if not self.points:
            painter.setPen(QPen(QColor(DIM), 1, Qt.PenStyle.DashLine))
            painter.drawLine(plot.left(), plot.center().y(), plot.right(), plot.center().y())
            painter.setPen(QColor(DIM))
            painter.setFont(QFont("Microsoft YaHei UI", 7))
            painter.drawText(plot, Qt.AlignmentFlag.AlignCenter, "分时加载中")
            return

        last_price = float(self.points[-1]["price"])
        values = [float(point["price"]) for point in self.points]
        averages = [
            float(point["average"])
            for point in self.points
            if point.get("average") is not None
        ]
        if self.prev_close > 0:
            values.append(self.prev_close)
        low = min(values + averages)
        high = max(values + averages)
        if high <= low:
            high = low + max(0.01, abs(low) * 0.002)
        padding = (high - low) * 0.08
        low -= padding
        high += padding

        # horizontal grid
        painter.setPen(QPen(QColor(46, 64, 88, 100), 1, Qt.PenStyle.DashLine))
        for fraction in (0.25, 0.5, 0.75):
            y = plot.bottom() - plot.height() * fraction
            painter.drawLine(plot.left(), y, plot.right(), y)

        # previous close
        if self.prev_close > 0:
            _, prev_y = self._xy(plot, "0930", self.prev_close, low, high)
            painter.setPen(QPen(QColor(MUTED), 1, Qt.PenStyle.DashLine))
            painter.drawLine(plot.left(), prev_y, plot.right(), prev_y)
            painter.setPen(QColor(DIM))
            painter.setFont(QFont("Microsoft YaHei UI", 7))
            painter.drawText(
                QRectF(plot.right() - 30, prev_y - 11, 30, 10),
                Qt.AlignmentFlag.AlignRight,
                "昨收",
            )

        color = QColor(UP if last_price >= (self.prev_close or values[0]) else DOWN)
        price_path = QPainterPath()
        for index, point in enumerate(self.points):
            x, y = self._xy(plot, point["time"], float(point["price"]), low, high)
            if index == 0:
                price_path.moveTo(x, y)
            else:
                price_path.lineTo(x, y)
        fill = QPainterPath(price_path)
        fill.lineTo(plot.right(), plot.bottom())
        fill.lineTo(plot.left(), plot.bottom())
        fill.closeSubpath()
        gradient = QLinearGradient(0, plot.top(), 0, plot.bottom())
        gradient.setColorAt(0.0, QColor(color.red(), color.green(), color.blue(), 42))
        gradient.setColorAt(1.0, QColor(color.red(), color.green(), color.blue(), 0))
        painter.fillPath(fill, gradient)
        painter.setPen(QPen(color, 1.3))
        painter.drawPath(price_path)

        if averages:
            avg_path = QPainterPath()
            first = True
            for point in self.points:
                if point.get("average") is None:
                    continue
                x, y = self._xy(plot, point["time"], float(point["average"]), low, high)
                if first:
                    avg_path.moveTo(x, y)
                    first = False
                else:
                    avg_path.lineTo(x, y)
            painter.setPen(QPen(QColor("#E2B65C"), 1.0))
            painter.drawPath(avg_path)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        last_x, last_y = self._xy(
            plot, self.points[-1]["time"], float(self.points[-1]["price"]), low, high
        )
        painter.drawEllipse(QRectF(last_x - 2.5, last_y - 2.5, 5, 5))

        painter.setPen(QColor(DIM))
        painter.setFont(QFont("Microsoft YaHei UI", 7))
        label_rect = QRectF(0, self.height() - 11, self.width(), 11)
        painter.drawText(label_rect, Qt.AlignmentFlag.AlignLeft, "09:30")
        painter.drawText(label_rect, Qt.AlignmentFlag.AlignCenter, "11:30 / 13:00")
        painter.drawText(label_rect, Qt.AlignmentFlag.AlignRight, "15:00")


class HistoryRow(QWidget):
    picked = Signal(str)
    removed = Signal(str)

    def __init__(self, symbol: str, name: str, removable: bool = True, parent=None):
        super().__init__(parent)
        self.symbol = symbol
        self.removable = removable
        self.setMouseTracking(True)
        self.setMinimumWidth(240)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._normal_style = (
            "QWidget { background: transparent; }"
            "QLabel { color: #E7EFFA; font-size: 10px; }"
        )
        self._hover_style = (
            "QWidget { background: #16243A; }"
            "QLabel { color: #E7EFFA; font-size: 10px; }"
        )
        self.setStyleSheet(self._normal_style)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 4, 4, 4)
        layout.setSpacing(4)
        code = symbol[2:]
        text = f"{name}   {code}" if name else code
        self.label = QLabel(text)
        self.label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        layout.addWidget(self.label, 1)
        self.delete_button: QToolButton | None = None
        if removable:
            holder = QWidget(self)
            holder.setFixedWidth(20)
            holder_layout = QHBoxLayout(holder)
            holder_layout.setContentsMargins(0, 0, 0, 0)
            self.delete_button = QToolButton(holder)
            self.delete_button.setText("×")
            self.delete_button.setCursor(Qt.CursorShape.PointingHandCursor)
            self.delete_button.setFixedSize(18, 18)
            self.delete_button.setStyleSheet(
                "QToolButton { background: transparent; border: none; color: #9AAABD;"
                "font-size: 12px; }"
                "QToolButton:hover { background: #3A1C24; color: #FF8B8B; border-radius: 8px; }"
            )
            self.delete_button.setToolTip("从历史记录删除")
            self.delete_button.hide()
            self.delete_button.clicked.connect(lambda: self.removed.emit(self.symbol))
            holder_layout.addWidget(self.delete_button)
            layout.addWidget(holder)

    def enterEvent(self, event) -> None:  # noqa: N802
        self.setStyleSheet(self._hover_style)
        if self.delete_button is not None:
            self.delete_button.show()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self.setStyleSheet(self._normal_style)
        QTimer.singleShot(0, self._hide_delete_if_needed)
        super().leaveEvent(event)

    def _hide_delete_if_needed(self) -> None:
        if self.delete_button is None:
            return
        if not self.underMouse() and not self.delete_button.underMouse():
            self.delete_button.hide()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.picked.emit(self.symbol)
        super().mouseReleaseEvent(event)


class FloatingTicker(QWidget):
    def __init__(self, symbol: str | None = None, parent=None):
        super().__init__(parent)
        self.provider = QuoteClient()
        self.settings = QSettings("FloatTicker", "FloatTicker")
        self.symbol = normalize_symbol(symbol or str(self.settings.value("symbol", "sh000001"))) or "sh000001"
        self._name_cache: dict[str, str] = self._load_name_cache()
        self._history: list[dict] = self._load_history()
        self.quote: dict = {}
        self.intraday: dict = {}
        self._worker: _QuoteWorker | None = None
        self._minute_worker: _MinuteWorker | None = None
        self._name_worker: _NameWorker | None = None
        self._busy = False
        self._minute_busy = False
        self._name_busy = False
        self._minute_last = 0.0
        self._last_error_notice = 0.0
        self._drag_offset: QPoint | None = None
        self._resize_edges: tuple[bool, bool, bool, bool] | None = None
        self._resize_start_geometry: QRect | None = None
        self._resize_start_global: QPoint | None = None
        self._quitting = False
        self._locked = str(self.settings.value("locked", "false")).lower() == "true"
        self._on_top = str(self.settings.value("on_top", "true")).lower() == "true"
        self.setWindowTitle(f"{APP_NAME} · 行情悬浮")
        self.setWindowIcon(QIcon(str(resource_path("assets", "icon.ico"))))
        self.setMinimumSize(310, 160)
        self.setMaximumSize(1000, 700)
        saved_size = self.settings.value("size")
        if isinstance(saved_size, QSize) and saved_size.isValid():
            self.resize(saved_size.expandedTo(self.minimumSize()).boundedTo(self.maximumSize()))
        else:
            self.resize(330, 178)
        self.setMouseTracking(True)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
        )
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, self._on_top)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self._build()
        self._build_tray()
        self._restore_position()
        self._apply_symbol(self.symbol)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.poll)
        self._timer.start(3000)
        QTimer.singleShot(250, self.poll)
        QTimer.singleShot(1200, self._resolve_missing_names)
        self._sync_menu()

    # ------------------------------------------------------------ history
    def _load_name_cache(self) -> dict[str, str]:
        raw = self.settings.value("names", "")
        if not raw:
            return {}
        if isinstance(raw, str):
            try:
                values = json.loads(raw)
            except (TypeError, ValueError):
                return {}
        elif isinstance(raw, dict):
            values = raw
        else:
            return {}
        result: dict[str, str] = {}
        for symbol, name in values.items():
            normalized = normalize_symbol(str(symbol))
            if normalized and str(name).strip():
                result[normalized] = str(name).strip()
        return result

    def _save_name_cache(self) -> None:
        values = dict(list(self._name_cache.items())[-50:])
        self.settings.setValue("names", json.dumps(values, ensure_ascii=False))

    def _load_history(self) -> list[dict]:
        raw = self.settings.value("history", "")
        if not raw:
            return []
        if isinstance(raw, str):
            try:
                values = json.loads(raw)
            except (TypeError, ValueError):
                return []
        elif isinstance(raw, list):
            values = raw
        else:
            return []
        result: list[dict] = []
        seen: set[str] = set()
        for item in values:
            if isinstance(item, dict):
                symbol = normalize_symbol(str(item.get("symbol", "")))
                name = str(item.get("name", "") or "")
            else:
                symbol = normalize_symbol(str(item))
                name = ""
            if not symbol or symbol == "sh000001" or symbol in seen:
                continue
            seen.add(symbol)
            if not name:
                name = self._name_cache.get(symbol, "")
            result.append({"symbol": symbol, "name": name})
        return result[:8]

    def _save_history(self) -> None:
        self.settings.setValue(
            "history", json.dumps(self._history, ensure_ascii=False)
        )

    def _remember_history(self, symbol: str, name: str = "", move: bool = True) -> None:
        if symbol == "sh000001":
            return
        name = name or self._name_cache.get(symbol, "")
        existing = next(
            (item for item in self._history if item.get("symbol") == symbol), None
        )
        changed = False
        if existing is not None:
            if name and existing.get("name") != name:
                existing["name"] = name
                changed = True
            if move:
                self._history.remove(existing)
                self._history.insert(0, existing)
                changed = True
        else:
            self._history.insert(0, {"symbol": symbol, "name": name})
            del self._history[8:]
            changed = True
        if changed:
            self._save_history()
            self._rebuild_tray_menu()
            if not name:
                QTimer.singleShot(0, self._resolve_missing_names)

    def _forget_history(self, symbol: str) -> None:
        before = len(self._history)
        self._history = [
            item for item in self._history if item.get("symbol") != symbol
        ]
        if len(self._history) != before:
            self._save_history()
            self._rebuild_tray_menu()

    # ------------------------------------------------------------------ ui
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(15, 9, 15, 8)
        root.setSpacing(1)

        top = QHBoxLayout()
        top.setSpacing(6)
        self.name_label = QLabel("--")
        self.name_label.setStyleSheet(f"color: {TEXT}; font-size: 12px; font-weight: 700;")
        self.name_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        top.addWidget(self.name_label)
        self.code_label = QLabel("--")
        self.code_label.setStyleSheet(f"color: {DIM}; font-size: 9px;")
        self.code_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        top.addWidget(self.code_label)
        self.status_dot = QLabel("●")
        self.status_dot.setStyleSheet(f"color: {MUTED}; font-size: 8px;")
        self.status_dot.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        top.addWidget(self.status_dot)
        self.status_label = QLabel("--")
        self.status_label.setStyleSheet(f"color: {MUTED}; font-size: 9px;")
        self.status_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        top.addWidget(self.status_label)
        top.addStretch(1)
        self.refresh_button = QPushButton("↻")
        self.refresh_button.setObjectName("TickerIcon")
        self.refresh_button.setFixedSize(20, 20)
        self.refresh_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_button.setToolTip("刷新")
        self.refresh_button.clicked.connect(self.poll)
        top.addWidget(self.refresh_button)
        self.close_button = QPushButton("×")
        self.close_button.setObjectName("TickerClose")
        self.close_button.setFixedSize(20, 20)
        self.close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_button.setToolTip("隐藏到托盘")
        self.close_button.clicked.connect(self.hide_to_tray)
        top.addWidget(self.close_button)
        root.addLayout(top)

        price_row = QHBoxLayout()
        price_row.setSpacing(8)
        self.price_label = QLabel("--")
        self.price_label.setStyleSheet(f"color: {TEXT}; font-size: 29px; font-weight: 700;")
        self.price_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        price_row.addWidget(self.price_label)
        self.change_label = QLabel("--")
        self.change_label.setStyleSheet(f"color: {MUTED}; font-size: 12px; font-weight: 600;")
        self.change_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        price_row.addWidget(self.change_label)
        self.pct_label = QLabel("--")
        self.pct_label.setStyleSheet(f"color: {MUTED}; font-size: 12px; font-weight: 600;")
        self.pct_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        price_row.addWidget(self.pct_label)
        price_row.addStretch(1)
        root.addLayout(price_row)

        self.detail_label = QLabel("高 --   低 --   开 --   额 --")
        self.detail_label.setStyleSheet(f"color: {MUTED}; font-size: 9px;")
        self.detail_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        root.addWidget(self.detail_label)

        self.chart = IntradayChart()
        root.addWidget(self.chart, 1)

        bottom = QHBoxLayout()
        self.time_label = QLabel("等待行情")
        self.time_label.setStyleSheet(f"color: {DIM}; font-size: 8px;")
        self.time_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        bottom.addWidget(self.time_label)
        bottom.addStretch(1)
        self.source_label = QLabel("腾讯财经")
        self.source_label.setStyleSheet(f"color: {DIM}; font-size: 8px;")
        self.source_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        bottom.addWidget(self.source_label)
        self.lock_label = QLabel("")
        self.lock_label.setStyleSheet(f"color: {DIM}; font-size: 8px;")
        self.lock_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.lock_label.hide()
        root.addLayout(bottom)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(1, 1, self.width() - 2, self.height() - 2)
        gradient = QLinearGradient(0, 0, 0, self.height())
        gradient.setColorAt(0, QColor(15, 26, 44, 245))
        gradient.setColorAt(1, BG)
        painter.setBrush(gradient)
        painter.setPen(QPen(BORDER, 1))
        painter.drawRoundedRect(rect, 14, 14)
        painter.setPen(QPen(QColor(126, 144, 168, 135), 1))
        for offset in (5, 9, 13):
            painter.drawLine(
                self.width() - offset,
                self.height() - 5,
                self.width() - 5,
                self.height() - offset,
            )
        painter.end()

    # --------------------------------------------------------------- tray
    def _build_tray(self) -> None:
        self.tray: QSystemTrayIcon | None = None
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        icon = QIcon(str(resource_path("assets", "icon.ico")))
        if icon.isNull():
            icon = QIcon(str(resource_path("assets", "icon.png")))
        self.tray = QSystemTrayIcon(icon, self)
        self.tray.setToolTip(APP_NAME)
        self.tray.activated.connect(self._tray_activated)
        self.tray.show()
        self._rebuild_tray_menu()

    def _rebuild_tray_menu(self) -> None:
        if self.tray is None:
            return
        old = getattr(self, "_tray_menu", None)
        self._tray_menu = self._menu(persistent=True)
        self.tray.setContextMenu(self._tray_menu)
        if old is not None:
            old.deleteLater()

    def _tray_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            if self.isVisible():
                self.hide_to_tray()
            else:
                self.show_from_tray()

    def _menu(self, persistent: bool = False) -> QMenu:
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background: #0D1522; color: #E7EFFA; border: 1px solid #1A283C; padding: 5px; }"
            "QMenu::item { padding: 6px 20px; }"
            "QMenu::item:selected { background: #132033; }"
        )
        switch = menu.addMenu("切换标的")
        fixed_row = HistoryRow("sh000001", "上证指数", removable=False)
        fixed_action = QWidgetAction(switch)
        fixed_action.setDefaultWidget(fixed_row)
        switch.addAction(fixed_action)
        fixed_row.picked.connect(
            lambda chosen, submenu=switch: self._pick_history(chosen, submenu)
        )
        if not self._history:
            empty = switch.addAction("暂无历史记录")
            empty.setEnabled(False)
        for item in self._history:
            symbol = str(item.get("symbol") or "")
            name = str(item.get("name") or "")
            if not symbol:
                continue
            row = HistoryRow(symbol, name)
            widget_action = QWidgetAction(switch)
            widget_action.setDefaultWidget(row)
            switch.addAction(widget_action)
            row.picked.connect(
                lambda chosen=symbol, submenu=switch: self._pick_history(chosen, submenu)
            )
            row.removed.connect(
                lambda chosen=symbol, submenu=switch: self._remove_history(chosen, submenu)
            )
        switch.addSeparator()
        custom = switch.addAction("输入代码 / 指数...")
        custom.triggered.connect(self._ask_symbol)
        menu.addSeparator()
        refresh = menu.addAction("刷新行情")
        refresh.triggered.connect(self.poll)
        lock = menu.addAction("锁定位置")
        lock.setCheckable(True)
        lock.setChecked(self._locked)
        lock.triggered.connect(self._set_locked)
        top = menu.addAction("总在最前")
        top.setCheckable(True)
        top.setChecked(self._on_top)
        top.triggered.connect(self._set_on_top)
        auto = menu.addAction("开机自动启动")
        auto.setCheckable(True)
        auto.setChecked(self._autostart_enabled())
        auto.triggered.connect(self._set_autostart)
        menu.addSeparator()
        hide = menu.addAction("隐藏到托盘")
        hide.triggered.connect(self.hide_to_tray)
        quit_action = menu.addAction("退出")
        quit_action.triggered.connect(self.quit_app)
        if persistent:
            self._tray_menu = menu
            self._lock_action = lock
            self._top_action = top
            self._auto_action = auto
        return menu

    def _sync_menu(self) -> None:
        if self.tray is None:
            return
        self.tray.setToolTip(self._tooltip_text())
        if getattr(self, "_lock_action", None) is not None:
            self._lock_action.setChecked(self._locked)
            self._top_action.setChecked(self._on_top)
            self._auto_action.setChecked(self._autostart_enabled())

    def _tooltip_text(self) -> str:
        if not self.quote:
            return f"{APP_NAME} · {self.symbol}"
        return (
            f"{self.quote.get('name', '')} {self.quote.get('price', 0):.2f} "
            f"{self.quote.get('pct', 0):+.2f}%"
        )

    # ------------------------------------------------------------- symbol
    def _close_menu(self, submenu: QMenu) -> None:
        parent = submenu.parentWidget()
        if isinstance(parent, QMenu):
            parent.close()
        popup = QApplication.activePopupWidget()
        if isinstance(popup, QMenu):
            popup.close()
        submenu.close()

    def _pick_history(self, symbol: str, submenu: QMenu) -> None:
        self._close_menu(submenu)
        QTimer.singleShot(0, lambda: self.set_symbol(symbol))

    def _remove_history(self, symbol: str, submenu: QMenu) -> None:
        self._close_menu(submenu)
        QTimer.singleShot(0, lambda: self._forget_history(symbol))

    def _update_history_name(self, symbol: str, name: str) -> None:
        if not name:
            return
        if self._name_cache.get(symbol) != name:
            self._name_cache[symbol] = name
            self._save_name_cache()
        existing = next(
            (item for item in self._history if item.get("symbol") == symbol), None
        )
        if existing is not None and existing.get("name") != name:
            existing["name"] = name
            self._save_history()
            self._rebuild_tray_menu()

    def _resolve_missing_names(self) -> None:
        if self._name_busy:
            return
        missing = [
            item["symbol"]
            for item in self._history
            if not item.get("name") and not self._name_cache.get(item["symbol"])
        ]
        if not missing:
            return
        self._name_busy = True
        worker = _NameWorker(self.provider, missing, self)
        self._name_worker = worker
        worker.done.connect(self._on_names)
        worker.finished.connect(lambda: setattr(self, "_name_worker", None))
        worker.finished.connect(lambda: setattr(self, "_name_busy", False))
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_names(self, names: dict) -> None:
        changed = False
        for symbol, name in names.items():
            if not name:
                continue
            if self._name_cache.get(symbol) != name:
                self._name_cache[symbol] = name
                changed = True
            for item in self._history:
                if item.get("symbol") == symbol and item.get("name") != name:
                    item["name"] = name
                    changed = True
        if changed:
            self._save_name_cache()
            self._save_history()
            self._rebuild_tray_menu()

    def _ask_symbol(self) -> None:
        text, ok = QInputDialog.getText(
            self,
            "切换标的",
            "股票代码或指数代码（如 000636 / sh000001）：",
            text=self.symbol,
        )
        if ok:
            self.set_symbol(text)

    def set_symbol(self, text: str) -> None:
        symbol = normalize_symbol(text)
        if not symbol:
            QMessageBox.warning(self, "代码无效", "请输入 6 位股票代码，或 sh/sz/bj 开头的 6 位指数代码。")
            return
        self.symbol = symbol
        self.settings.setValue("symbol", symbol)
        self._remember_history(symbol)
        self.quote = {}
        self.intraday = {}
        self._minute_last = 0.0
        self._apply_symbol(symbol)
        self._sync_menu()
        self.poll()

    def _apply_symbol(self, symbol: str) -> None:
        preset = dict(INDEX_PRESETS).get(symbol, symbol[2:] if len(symbol) > 2 else symbol)
        self.name_label.setText("加载中")
        self.code_label.setText(preset)
        self.price_label.setText("--")
        self.change_label.setText("--")
        self.pct_label.setText("--")
        self.detail_label.setText("高 --   低 --   开 --   额 --")
        self.time_label.setText("等待行情")
        self.source_label.setText("腾讯财经")
        self.status_label.setText("连接中")
        self.status_dot.setStyleSheet(f"color: {MUTED}; font-size: 8px;")
        self.chart.clear()

    # -------------------------------------------------------------- quote
    def poll(self) -> None:
        if self._busy or not self.isVisible():
            return
        if self._worker is not None:
            try:
                if self._worker.isRunning():
                    return
            except RuntimeError:
                self._worker = None
        self._busy = True
        worker = _QuoteWorker(self.provider, self.symbol, self)
        self._worker = worker
        worker.done.connect(self._on_quote)
        worker.failed.connect(self._on_error)
        worker.finished.connect(lambda: setattr(self, "_worker", None))
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_quote(self, quote: dict) -> None:
        self._busy = False
        self.quote = quote
        price = float(quote.get("price") or 0.0)
        pct = float(quote.get("pct") or 0.0)
        change = float(quote.get("change") or 0.0)
        color = UP if pct >= 0 else DOWN
        if quote.get("symbol") and quote.get("symbol") != self.symbol:
            return
        quote_name = str(quote.get("name") or "")
        self.name_label.setText(quote_name or self.symbol)
        self.code_label.setText(str(quote.get("code") or self.symbol[2:]))
        if quote_name:
            self._update_history_name(self.symbol, quote_name)
        self.price_label.setText(f"{price:.2f}")
        self.price_label.setStyleSheet(f"color: {color}; font-size: 29px; font-weight: 700;")
        self.change_label.setText(f"{change:+.2f}")
        self.change_label.setStyleSheet(f"color: {color}; font-size: 12px; font-weight: 600;")
        self.pct_label.setText(f"{pct:+.2f}%")
        self.pct_label.setStyleSheet(f"color: {color}; font-size: 12px; font-weight: 600;")
        self.detail_label.setText(
            f"高 {float(quote.get('high') or 0):.2f}   "
            f"低 {float(quote.get('low') or 0):.2f}   "
            f"开 {float(quote.get('open') or 0):.2f}   "
            f"额 {_number(float(quote.get('amount') or 0))}"
        )
        self.time_label.setText(f"行情 {_quote_time(str(quote.get('time') or ''))}")
        self.chart.set_prev_close(float(quote.get("prev_close") or 0))
        self._fetch_intraday()
        status, _ = market_status(datetime.now())
        status_color = ACCENT if status == "交易中" else MUTED
        self.status_label.setText(status)
        self.status_label.setStyleSheet(f"color: {status_color}; font-size: 9px;")
        self.status_dot.setStyleSheet(f"color: {status_color}; font-size: 8px;")
        self._sync_menu()
        self._set_interval()

    def _fetch_intraday(self) -> None:
        if self._minute_busy or not self.isVisible():
            return
        if self._minute_worker is not None:
            try:
                if self._minute_worker.isRunning():
                    return
            except RuntimeError:
                self._minute_worker = None
        now = time.monotonic()
        if self.intraday and now - self._minute_last < 20:
            return
        self._minute_busy = True
        worker = _MinuteWorker(self.provider, self.symbol, self)
        self._minute_worker = worker
        worker.done.connect(self._on_intraday)
        worker.failed.connect(self._on_minute_error)
        worker.finished.connect(lambda: setattr(self, "_minute_worker", None))
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_intraday(self, data: dict) -> None:
        self._minute_busy = False
        self._minute_last = time.monotonic()
        if data.get("symbol") != self.symbol:
            return
        self.intraday = data
        points = data.get("points") or []
        if not points:
            return
        prev_close = float(self.quote.get("prev_close") or 0.0)
        self.chart.set_data(points, prev_close, str(data.get("date") or ""))
        day = str(data.get("date") or "")
        if len(day) == 8:
            self.source_label.setText(f"腾讯财经 · {day[4:6]}-{day[6:8]}")

    def _on_minute_error(self, message: str) -> None:
        self._minute_busy = False
        self._minute_last = time.monotonic()
        if not self.intraday:
            self.source_label.setText("分时暂不可用")

    def _on_error(self, message: str) -> None:
        self._busy = False
        self.status_label.setText("连接失败")
        self.status_label.setStyleSheet(f"color: {UP}; font-size: 9px;")
        self.status_dot.setStyleSheet(f"color: {UP}; font-size: 8px;")
        self.time_label.setText(message[:42])
        now = time.monotonic()
        if (
            self.tray is not None
            and self.isVisible()
            and now - self._last_error_notice > 120
        ):
            self.tray.showMessage(
                "行情连接失败",
                message[:120],
                QSystemTrayIcon.MessageIcon.Warning,
                3000,
            )
            self._last_error_notice = now
        self._set_interval(10000)

    def _set_interval(self, value: int | None = None) -> None:
        if value is not None:
            self._timer.setInterval(value)
            return
        status, _ = market_status(datetime.now())
        self._timer.setInterval(3000 if status == "交易中" else 15000)

    # ------------------------------------------------------------- window
    def _restore_position(self) -> None:
        saved = self.settings.value("pos")
        if saved is not None:
            try:
                point = QPoint(int(saved.x()), int(saved.y()))
                screen = QApplication.screenAt(point) or QApplication.primaryScreen()
                if screen and screen.availableGeometry().intersects(self.frameGeometry().translated(point)):
                    self.move(point)
                    return
            except Exception:  # noqa: BLE001
                pass
        self.place_bottom_right()

    def place_bottom_right(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        self.move(
            area.right() - self.width() - 16,
            area.bottom() - self.height() - 16,
        )

    def show_from_tray(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()
        QTimer.singleShot(0, self.poll)

    def hide_to_tray(self) -> None:
        if self.tray is None:
            self.quit_app()
            return
        self.hide()
        self.tray.showMessage(APP_NAME, "行情牌已隐藏到托盘，双击图标恢复。", QSystemTrayIcon.MessageIcon.Information, 2500)

    def _set_locked(self, checked: bool) -> None:
        self._locked = checked
        self.settings.setValue("locked", "true" if checked else "false")
        self.lock_label.setText("已锁定" if checked else "拖动移动")
        self._sync_menu()

    def _set_on_top(self, checked: bool) -> None:
        self._on_top = checked
        self.settings.setValue("on_top", "true" if checked else "false")
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, checked)
        self.show()
        self._sync_menu()

    def _autostart_enabled(self) -> bool:
        if not sys.platform.startswith("win"):
            return False
        try:
            import winreg

            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
            )
            try:
                winreg.QueryValueEx(key, "FloatTicker")
                return True
            finally:
                key.Close()
        except OSError:
            return False

    def _launch_command(self) -> str:
        if getattr(sys, "frozen", False):
            return f'"{sys.executable}"'
        python = Path(sys.executable)
        pythonw = python.with_name("pythonw.exe")
        executable = pythonw if pythonw.exists() else python
        main = Path(__file__).resolve().parent.parent / "main.py"
        return f'"{executable}" "{main}"'

    def _set_autostart(self, checked: bool) -> None:
        if not sys.platform.startswith("win"):
            return
        try:
            import winreg

            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                0,
                winreg.KEY_SET_VALUE,
            )
            try:
                if checked:
                    winreg.SetValueEx(
                        key,
                        "FloatTicker",
                        0,
                        winreg.REG_SZ,
                        self._launch_command(),
                    )
                else:
                    try:
                        winreg.DeleteValue(key, "FloatTicker")
                    except FileNotFoundError:
                        pass
            finally:
                key.Close()
        except OSError as exc:
            QMessageBox.warning(self, "设置失败", f"无法修改开机启动项：{exc}")
        self._sync_menu()

    # -------------------------------------------------------------- mouse
    def _edges_at(self, position: QPoint) -> tuple[bool, bool, bool, bool]:
        margin = 6
        left = position.x() <= margin
        right = position.x() >= self.width() - margin - 1
        top = position.y() <= margin
        bottom = position.y() >= self.height() - margin - 1
        return left, right, top, bottom

    def _cursor_for(self, edges: tuple[bool, bool, bool, bool]):
        left, right, top, bottom = edges
        if (left and top) or (right and bottom):
            return Qt.CursorShape.SizeFDiagCursor
        if (right and top) or (left and bottom):
            return Qt.CursorShape.SizeBDiagCursor
        if left or right:
            return Qt.CursorShape.SizeHorCursor
        if top or bottom:
            return Qt.CursorShape.SizeVerCursor
        return Qt.CursorShape.ArrowCursor

    def _update_edge_cursor(self, position: QPoint) -> None:
        edges = self._edges_at(position)
        if any(edges):
            self.setCursor(self._cursor_for(edges))
        else:
            self.unsetCursor()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        edges = self._edges_at(event.position().toPoint())
        if any(edges):
            self._resize_edges = edges
            self._resize_start_geometry = self.geometry()
            self._resize_start_global = event.globalPosition().toPoint()
            event.accept()
            return
        if not self._locked:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if (
            self._resize_edges is not None
            and self._resize_start_geometry is not None
            and self._resize_start_global is not None
        ):
            now = event.globalPosition().toPoint()
            delta = now - self._resize_start_global
            start = self._resize_start_geometry
            left, right, top, bottom = self._resize_edges
            min_width = self.minimumWidth()
            min_height = self.minimumHeight()
            geometry = QRect(start)
            if left:
                geometry.setLeft(
                    min(start.left() + delta.x(), start.right() - min_width + 1)
                )
            if right:
                geometry.setRight(
                    max(start.right() + delta.x(), start.left() + min_width - 1)
                )
            if top:
                geometry.setTop(
                    min(start.top() + delta.y(), start.bottom() - min_height + 1)
                )
            if bottom:
                geometry.setBottom(
                    max(start.bottom() + delta.y(), start.top() + min_height - 1)
                )
            self.setGeometry(geometry)
            event.accept()
            return
        if self._drag_offset is not None and not self._locked:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        self._update_edge_cursor(event.position().toPoint())
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._resize_edges is not None:
            self._resize_edges = None
            self._resize_start_geometry = None
            self._resize_start_global = None
            self.settings.setValue("size", self.size())
        if self._drag_offset is not None:
            self._drag_offset = None
        self.settings.setValue("pos", self.pos())
        self.settings.setValue("size", self.size())
        self.unsetCursor()
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        if self._resize_edges is None:
            self.unsetCursor()
        super().leaveEvent(event)

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        menu = self._menu()
        menu.exec(event.globalPos())
        menu.deleteLater()

    # --------------------------------------------------------------- close
    def closeEvent(self, event) -> None:  # noqa: N802
        if self._quitting:
            event.accept()
            return
        self.hide_to_tray()
        event.ignore()

    def shutdown(self) -> None:
        self._timer.stop()
        for attr in ("_worker", "_minute_worker", "_name_worker"):
            worker = getattr(self, attr)
            if worker is not None:
                try:
                    if worker.isRunning():
                        if not worker.wait(2500):
                            worker.terminate()
                            worker.wait(1000)
                except RuntimeError:
                    pass
                setattr(self, attr, None)
        if self.tray is not None:
            self.tray.hide()

    def quit_app(self) -> None:
        self._quitting = True
        self.settings.setValue("pos", self.pos())
        self.settings.setValue("size", self.size())
        self.shutdown()
        QApplication.instance().quit()


def run_app(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv
    app = QApplication(argv)
    app.setQuitOnLastWindowClosed(False)
    app.setFont(QFont("Microsoft YaHei UI", 9))
    app.setStyleSheet(
        "QPushButton#TickerClose, QPushButton#TickerIcon {"
        "background: transparent; border: none; color: #7E90A8; font-size: 14px;"
        "border-radius: 10px; }"
        "QPushButton#TickerClose:hover, QPushButton#TickerIcon:hover {"
        "background: #1A283C; color: #E7EFFA; }"
        "QToolTip { background: #0D1522; color: #E7EFFA; border: 1px solid #1A283C; }"
    )

    lock = QLockFile(str(Path(tempfile.gettempdir()) / "FloatTicker.lock"))
    lock.setStaleLockTime(30000)
    if not lock.tryLock(100):
        QMessageBox.information(None, APP_NAME, "行情牌已经在运行。")
        return 0
    app._ticker_lock = lock  # type: ignore[attr-defined]

    symbol = None
    if "--symbol" in argv:
        try:
            symbol = argv[argv.index("--symbol") + 1]
        except IndexError:
            pass
    ticker = FloatingTicker(symbol)
    ticker.show()

    if "--qa-screenshot" in argv:
        try:
            output = argv[argv.index("--qa-screenshot") + 1]
        except IndexError:
            output = "ticker.png"

        def capture() -> None:
            ticker.grab().save(output)
            ticker.quit_app()

        QTimer.singleShot(5500, capture)

    return app.exec()
