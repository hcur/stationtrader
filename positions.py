"""Authenticated EVE Online market positions tab."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import queue
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from PyQt5.QtCore import QSize, QTimer, Qt
from PyQt5.QtGui import (
    QBrush,
    QFont,
    QIcon,
    QLinearGradient,
    QColor,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PyQt5.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QToolTip,
    QVBoxLayout,
    QWidget,
    QSizePolicy,
)

from theme import PALETTE


ESI_ROOT = "https://esi.evetech.net/latest"
SSO_AUTH_ROOT = "https://login.eveonline.com/v2/oauth/authorize"
SSO_TOKEN_URL = "https://login.eveonline.com/v2/oauth/token"
SSO_VERIFY_URL = "https://login.eveonline.com/v2/oauth/verify"
REGION_ID = 10000002
JITA_44_STATION_ID = 60003760
OAUTH_CALLBACK_URI = "http://127.0.0.1:8765/callback"
SCOPES = (
    "esi-markets.read_character_orders.v1",
    "esi-wallet.read_character_wallet.v1",
    "esi-assets.read_assets.v1",
)


@dataclass
class UnlistedAsset:
    type_id: int
    name: str
    quantity: int
    average_cost: float
    filled_at: float


class NetWorthGraph(QWidget):
    """A compact, painted line chart with no third-party chart dependency."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._samples: list[dict[str, float]] = []
        self._hover_index: int | None = None
        self.setMinimumHeight(210)
        self.setMouseTracking(True)
        self.setCursor(Qt.CrossCursor)

    def set_samples(self, samples: list[dict[str, float]]) -> None:
        self._samples = samples[-240:]
        if self._hover_index is not None:
            self._hover_index = min(self._hover_index, max(0, len(self._samples) - 1))
        self.update()

    def mouseMoveEvent(self, event: Any) -> None:
        if len(self._samples) < 2:
            self._hover_index = None
            self.update()
            return
        rect = self.rect()
        left, right = 78.0, 18.0
        plot_left = rect.left() + int(left)
        plot_right = rect.right() - int(right)
        x = max(plot_left, min(plot_right, event.pos().x()))
        ratio = (x - plot_left) / max(1.0, plot_right - plot_left)
        self._hover_index = round(ratio * (len(self._samples) - 1))
        self.update()

    def leaveEvent(self, event: Any) -> None:
        self._hover_index = None
        self.update()

    def paintEvent(self, event: Any) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = self.rect()
        painter.fillRect(rect, QColor(PALETTE["base"]))

        if len(self._samples) < 2:
            painter.setPen(QColor(PALETTE["muted"]))
            painter.drawText(rect.adjusted(12, 12, -12, -12), Qt.AlignCenter, "Collecting net-worth history...")
            return

        left, right, top, bottom = 78.0, 18.0, 16.0, 34.0
        plot = rect.adjusted(int(left), int(top), -int(right), -int(bottom))
        values = [float(sample["net_worth"]) for sample in self._samples]
        minimum, maximum, _step, ticks = _nice_axis(values)
        axis_span = maximum - minimum
        magnitude = max(abs(value) for value in values)

        painter.setPen(QPen(QColor(PALETTE["divider"]), 1))
        font = QFont()
        font.setPixelSize(10)
        painter.setFont(font)
        for label_value in ticks:
            y = plot.bottom() - plot.height() * (label_value - minimum) / axis_span
            painter.drawLine(int(plot.left()), int(y), int(plot.right()), int(y))
            painter.setPen(QColor(PALETTE["muted"]))
            painter.drawText(
                8,
                int(y - 8),
                int(left - 14),
                16,
                Qt.AlignRight | Qt.AlignVCenter,
                _axis_isk(label_value, magnitude),
            )
            painter.setPen(QPen(QColor(PALETTE["divider"]), 1))

        points = []
        for index, sample in enumerate(self._samples):
            x = plot.left() + plot.width() * index / (len(self._samples) - 1)
            value = float(sample["net_worth"])
            y = plot.bottom() - plot.height() * (value - minimum) / axis_span
            points.append((x, y))

        area = QPainterPath()
        area.moveTo(points[0][0], plot.bottom())
        for x, y in points:
            area.lineTo(x, y)
        area.lineTo(points[-1][0], plot.bottom())
        area.closeSubpath()
        gradient = QLinearGradient(0, int(plot.top()), 0, int(plot.bottom()))
        gradient.setColorAt(0.0, QColor(120, 220, 232, 90))
        gradient.setColorAt(1.0, QColor(120, 220, 232, 8))
        painter.fillPath(area, QBrush(gradient))

        painter.setPen(QPen(QColor(PALETTE["cyan"]), 2.5))
        painter.setBrush(Qt.NoBrush)
        line = QPainterPath()
        line.moveTo(points[0][0], points[0][1])
        for x, y in points[1:]:
            line.lineTo(x, y)
        painter.drawPath(line)

        if self._hover_index is not None:
            index = max(0, min(len(points) - 1, self._hover_index))
            x, y = points[index]
            sample = self._samples[index]
            timestamp = int(float(sample["timestamp"]))
            value = float(sample["net_worth"])

            painter.setPen(QPen(QColor(PALETTE["cyan"]), 1))
            painter.drawLine(int(x), int(plot.top()), int(x), int(plot.bottom()))
            painter.setPen(QPen(QColor(PALETTE["base"]), 2))
            painter.setBrush(QColor(PALETTE["cyan"]))
            painter.drawEllipse(int(x - 5), int(y - 5), 10, 10)

            tooltip = (
                f"{time.strftime('%b %d, %Y · %I:%M %p', time.localtime(timestamp)).lstrip('0')}\n"
                f"{format_isk(value)}"
            )
            font = QFont()
            font.setPixelSize(11)
            painter.setFont(font)
            metrics = painter.fontMetrics()
            width = max(
                metrics.horizontalAdvance(line)
                for line in tooltip.splitlines()
            ) + 24
            height = metrics.height() * 2 + 14
            tooltip_x = int(x - width / 2)
            tooltip_x = max(int(plot.left()), min(int(plot.right() - width), tooltip_x))
            tooltip_y = max(int(plot.top()), int(y - height - 14))
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(PALETTE["surface_alt"]))
            painter.drawRoundedRect(tooltip_x, tooltip_y, width, height, 7, 7)
            painter.setPen(QPen(QColor(PALETTE["border"]), 1))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(tooltip_x, tooltip_y, width, height, 7, 7)
            painter.setPen(QColor(PALETTE["text"]))
            painter.drawText(
                tooltip_x + 12,
                tooltip_y + 6,
                width - 24,
                height - 12,
                Qt.AlignLeft | Qt.AlignVCenter,
                tooltip,
            )

        painter.setPen(QColor(PALETTE["muted"]))
        if self._samples:
            first = int(float(self._samples[0]["timestamp"]))
            last = int(float(self._samples[-1]["timestamp"]))
            painter.drawText(
                int(plot.left()),
                int(plot.bottom() + 8),
                int(plot.width() / 2),
                20,
                Qt.AlignLeft | Qt.AlignVCenter,
                time.strftime("%b %d", time.localtime(first)),
            )
            painter.drawText(
                int(plot.right() - plot.width() / 2),
                int(plot.bottom() + 8),
                int(plot.width() / 2),
                20,
                Qt.AlignRight | Qt.AlignVCenter,
                time.strftime("%b %d", time.localtime(last)),
            )


@dataclass(frozen=True)
class MarketPosition:
    order_id: int
    type_id: int
    name: str
    is_buy_order: bool
    price: float
    remaining_volume: int
    volume_entered: int
    escrow: float
    location_id: int
    issued: str
    state: str
    best_price: float | None
    alert: str


def format_isk(value: float) -> str:
    return f"{value:,.2f} ISK"


def _compact_isk(value: float) -> str:
    absolute = abs(value)
    if absolute >= 1_000_000_000:
        scaled = value / 1_000_000_000
        return f"{scaled:.2f}B"
    if absolute >= 1_000_000:
        scaled = value / 1_000_000
        return f"{scaled:.2f}M"
    if absolute >= 1_000:
        scaled = value / 1_000
        return f"{scaled:.2f}K"
    return f"{value:,.2f}"


def _axis_isk(value: float, magnitude: float) -> str:
    if magnitude >= 1_000_000_000:
        return f"{value / 1_000_000_000:.3f}B"
    if magnitude >= 1_000_000:
        return f"{value / 1_000_000:.2f}M"
    if magnitude >= 1_000:
        return f"{value / 1_000:.2f}K"
    return f"{value:,.2f}"


def _nice_axis(values: list[float], target_ticks: int = 5) -> tuple[float, float, float, list[float]]:
    if not values:
        return 0.0, 1.0, 0.25, [0.0, 0.25, 0.5, 0.75, 1.0]

    data_min = min(values)
    data_max = max(values)
    data_span = max(0.0, data_max - data_min)
    magnitude = max(abs(data_min), abs(data_max))

    if magnitude >= 1_000_000_000:
        minimum_step = 10_000_000.0
    elif magnitude >= 100_000_000:
        minimum_step = 1_000_000.0
    elif magnitude >= 10_000_000:
        minimum_step = 100_000.0
    elif magnitude >= 1_000_000:
        minimum_step = 10_000.0
    elif magnitude >= 1_000:
        minimum_step = 1.0
    else:
        minimum_step = 0.01

    if data_span <= minimum_step * 0.01:
        data_span = max(magnitude * 0.002, minimum_step * 2.0)
        data_min = data_min - data_span * 0.5
        data_max = data_max + data_span * 0.5

    rough_step = max((data_max - data_min) / max(1, target_ticks - 1), minimum_step)
    exponent = 10.0 ** math.floor(math.log10(rough_step))
    fraction = rough_step / exponent
    if fraction <= 1.0:
        nice_fraction = 1.0
    elif fraction <= 2.0:
        nice_fraction = 2.0
    elif fraction <= 5.0:
        nice_fraction = 5.0
    else:
        nice_fraction = 10.0
    step = max(minimum_step, nice_fraction * exponent)

    padding = max(data_span * 0.08, step)
    axis_min = math.floor((data_min - padding) / step) * step
    axis_max = math.ceil((data_max + padding) / step) * step
    if axis_max <= axis_min:
        axis_max = axis_min + step

    ticks = []
    tick = axis_min
    while tick <= axis_max + step * 0.001:
        ticks.append(tick)
        tick += step
        if len(ticks) > 100:
            break
    return axis_min, axis_max, step, ticks


def calculate_net_worth(wallet: float, escrow: float, assets: float) -> float:
    return float(wallet) + float(escrow) + float(assets)


def filled_buy_volume(
    previous: dict[int, MarketPosition],
    current: dict[int, MarketPosition],
) -> dict[int, int]:
    """Return volumes that became inventory from buy-order progress."""
    filled: dict[int, int] = {}
    for order_id, before in previous.items():
        after = current.get(order_id)
        if not before.is_buy_order:
            continue
        remaining_after = after.remaining_volume if after else 0
        received = max(0, before.remaining_volume - remaining_after)
        if after is None:
            received = max(0, before.remaining_volume)
            received = max(received, before.volume_entered - before.remaining_volume)
        if received:
            filled[before.type_id] = filled.get(before.type_id, 0) + received
    return filled
def pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_authorization_url(
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
) -> str:
    query = urllib.parse.urlencode({
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "client_id": client_id.strip(),
        "scope": " ".join(SCOPES),
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    })
    return f"{SSO_AUTH_ROOT}?{query}"


def position_status(
    is_buy_order: bool,
    order_price: float,
    best_price: float | None,
) -> tuple[str, str]:
    if best_price is None:
        return "No market quote", ""
    if is_buy_order:
        if order_price >= best_price:
            return "Best buy", ""
        return "Outbid", f"Buying at {format_isk(order_price)}; best buy is {format_isk(best_price)}"
    if order_price <= best_price:
        return "Best sell", ""
    return "Undercut", f"Selling at {format_isk(order_price)}; best sell is {format_isk(best_price)}"


def _decode_json(raw: bytes) -> Any:
    return json.loads(raw)


def open_json_request(request: urllib.request.Request) -> Any:
    """Open a SSO request, retrying enhanced-rate-limit responses."""
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return _decode_json(response.read())
        except urllib.error.HTTPError as error:
            body = error.read().decode("utf-8", errors="replace").strip()
            if error.code in (420, 429) and attempt < 3:
                wait = 5 * (attempt + 1)
                retry_after = error.headers.get("Retry-After")
                if retry_after:
                    try:
                        wait = max(1, int(retry_after))
                    except ValueError:
                        pass
                time.sleep(min(wait, 60))
                continue
            detail = f": {body[:300]}" if body else ""
            raise RuntimeError(f"EVE SSO HTTP {error.code}{detail}") from error


class PositionsTab:
    """A self-contained notebook tab for authenticated market positions."""

    def __init__(
        self,
        parent: QWidget,
        root: QMainWindow,
        client: Any,
        market_status_callback: Any = None,
    ) -> None:
        self.parent = parent
        self.root = root
        self.client = client
        self.market_status_callback = market_status_callback
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.stop_event = threading.Event()
        self._refresh_now_event = threading.Event()
        self.monitor_thread: threading.Thread | None = None
        self._auth_thread: threading.Thread | None = None
        self._auth_cancel_event = threading.Event()
        self._refresh_token: str | None = None
        self._access_token: str | None = None
        self._character_id: int | None = None
        self._character_name: str | None = None
        self._previous_alerts: set[str] = set()
        self._previous_orders: dict[int, MarketPosition] = {}
        self._previous_asset_quantities: dict[int, int] = {}
        self._unlisted_assets: dict[int, UnlistedAsset] = {}
        self._net_worth_history: list[dict[str, float]] = []
        self._asset_value = 0.0
        self._escrow_value = 0.0
        self._unlisted_value = 0.0
        self._icon_cache_dir = (
            Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache")))
            / "oneshot_evetrader"
            / "position-icons"
        )
        self._icon_images: dict[int, QPixmap] = {}
        self._icon_job_token = 0
        self._portrait_cache_dir = (
            Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache")))
            / "oneshot_evetrader"
            / "portraits"
        )
        self._portrait_image: QPixmap | None = None
        self._token_path = (
            Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache")))
            / "oneshot_evetrader"
            / "esi_positions.json"
        )
        self._config_path = (
            Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache")))
            / "oneshot_evetrader"
            / "esi_config.json"
        )
        self._wealth_base_path = (
            Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache")))
            / "oneshot_evetrader"
            / "wealth"
        )
        self._build_ui()
        self._load_saved_session()
        QTimer.singleShot(100, self._process_events)

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self.parent)
        outer.setContentsMargins(16, 14, 16, 14)
        title = QLabel("Market Positions")
        title.setStyleSheet("font-size: 16px; font-weight: 400;")
        outer.addWidget(title)
        subtitle = QLabel("Authenticate a character to monitor live wallet balance and open market orders.")
        subtitle.setWordWrap(True)
        subtitle.setStyleSheet(f"color: {PALETTE['muted']};")
        outer.addWidget(subtitle)

        auth = QWidget()
        auth_layout = QHBoxLayout(auth)
        auth_layout.setContentsMargins(10, 8, 10, 8)
        outer.addWidget(auth)
        self.client_id_edit = QLineEdit(os.environ.get("EVE_ESI_CLIENT_ID", ""))
        self.callback_uri_edit = QLineEdit(OAUTH_CALLBACK_URI)
        setup_button = QPushButton("ESI setup")
        setup_button.clicked.connect(self._open_setup_popup)
        auth_layout.addWidget(setup_button)
        self.login_button = QPushButton("Authenticate with EVE Online")
        self.login_button.clicked.connect(self.start_login)
        self.login_button.setObjectName("accent")
        auth_layout.addWidget(self.login_button)
        self.cancel_login_button = QPushButton("Cancel login")
        self.cancel_login_button.clicked.connect(self.cancel_login)
        self.cancel_login_button.setEnabled(False)
        auth_layout.addWidget(self.cancel_login_button)
        self.logout_button = QPushButton("Log out")
        self.logout_button.clicked.connect(self.logout)
        self.logout_button.setEnabled(False)
        auth_layout.addWidget(self.logout_button)
        auth_layout.addStretch()

        summary = QHBoxLayout()
        self.portrait_label = QLabel()
        self.portrait_label.setFixedSize(32, 32)
        summary.addWidget(self.portrait_label)
        self.character_label = QLabel("Not authenticated")
        self.wallet_label = QLabel("Wallet: —")
        character_label = self.character_label
        character_label.setStyleSheet("font-weight: 400;")
        summary.addWidget(character_label)
        summary.addSpacing(20)
        summary.addWidget(self.wallet_label)
        summary.addStretch()
        outer.addLayout(summary)

        wealth = QHBoxLayout()
        wealth.setSpacing(8)
        self.net_worth_label = QLabel("Net worth: —")
        self.asset_label = QLabel("Assets: —")
        self.escrow_label = QLabel("Escrow: —")
        self.unlisted_label = QLabel("Unlisted assets: —")
        for label in (
            self.net_worth_label,
            self.asset_label,
            self.escrow_label,
            self.unlisted_label,
        ):
            label.setStyleSheet(
                "background: transparent;"
                f"border: none; border-bottom: 1px solid {PALETTE['divider']};"
                " padding: 8px 4px;"
            )
            wealth.addWidget(label)
        wealth.addStretch()
        outer.addLayout(wealth)

        graph_title = QLabel("Net worth trend")
        graph_title.setStyleSheet("font-size: 14px; font-weight: 400;")
        outer.addWidget(graph_title)
        self.net_worth_graph = NetWorthGraph(self.parent)
        self.net_worth_graph.setStyleSheet("background: transparent;")
        self.net_worth_graph.setSizePolicy(
            QSizePolicy.Expanding,
            QSizePolicy.Preferred,
        )
        outer.addWidget(self.net_worth_graph)

        unlisted_title = QLabel("Unlisted assets")
        unlisted_title.setStyleSheet("font-size: 14px; font-weight: 400;")
        outer.addWidget(unlisted_title)
        unlisted_columns = ("Item", "Quantity", "Average cost", "Invested")
        self.unlisted_table = QTableWidget(self.parent)
        self.unlisted_table.setColumnCount(len(unlisted_columns))
        self.unlisted_table.setHorizontalHeaderLabels(unlisted_columns)
        self.unlisted_table.setAlternatingRowColors(True)
        self.unlisted_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.unlisted_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.unlisted_table.setSelectionMode(QTableWidget.SingleSelection)
        self.unlisted_table.verticalHeader().setVisible(False)
        self.unlisted_table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.unlisted_table.horizontalHeader().setStretchLastSection(True)
        self.unlisted_table.setShowGrid(False)
        self.unlisted_table.setMinimumHeight(110)
        self.unlisted_table.setMaximumHeight(180)
        self.unlisted_table.setStyleSheet(
            f"QTableWidget {{ background: transparent; alternate-background-color: "
            f"{PALETTE['surface']}; border: none; }} "
            f"QHeaderView::section {{ border-bottom: 1px solid {PALETTE['divider']}; }}"
        )
        for index, width in enumerate((220, 100, 130, 130)):
            self.unlisted_table.setColumnWidth(index, width)
        self.unlisted_table.setMaximumHeight(150)
        outer.addWidget(self.unlisted_table)

        controls = QHBoxLayout()
        self.interval_edit = QLineEdit("30")
        self.status_label = QLabel("Waiting for authentication.")
        controls.addWidget(self.status_label)
        controls.addStretch()
        self.refresh_button = QPushButton("Refresh now")
        self.refresh_button.clicked.connect(self.start_monitoring)
        self.stop_positions_button = QPushButton("Stop monitoring")
        self.stop_positions_button.clicked.connect(self.stop_monitoring)
        self.stop_positions_button.setEnabled(False)
        controls.addWidget(self.refresh_button)
        controls.addWidget(self.stop_positions_button)
        outer.addLayout(controls)

        self.notification_label = QLabel("No position alerts.")
        notification = self.notification_label
        notification.setStyleSheet(f"color: {PALETTE['amber']};")
        notification.setWordWrap(True)
        outer.addWidget(notification)

        columns = (
            "side",
            "item",
            "price",
            "remaining",
            "entered",
            "escrow",
            "best",
            "status",
            "location",
        )
        headings = {
            "side": ("Side", 70),
            "item": ("Item", 220),
            "price": ("Order price", 125),
            "remaining": ("Remaining", 100),
            "entered": ("Entered", 100),
            "escrow": ("Escrow / value", 130),
            "best": ("Best price", 125),
            "status": ("Position", 100),
            "location": ("Location", 115),
        }
        self.table = QTableWidget(self.parent)
        self.table.setColumnCount(len(columns))
        self.table.setHorizontalHeaderLabels([headings[key][0] for key in columns])
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setIconSize(QSize(32, 32))
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setShowGrid(False)
        self.table.setStyleSheet(
            f"QTableWidget {{ background: transparent; alternate-background-color: "
            f"{PALETTE['surface']}; border: none; }} "
            f"QHeaderView::section {{ border-bottom: 1px solid {PALETTE['divider']}; }}"
        )
        for index, key in enumerate(columns):
            self.table.setColumnWidth(index, headings[key][1])
        outer.addWidget(self.table)

    def _load_saved_session(self) -> None:
        try:
            data = json.loads(self._config_path.read_text(encoding="utf-8"))
            saved_client_id = str(data.get("client_id") or "")
            saved_callback_uri = str(data.get("callback_uri") or "")
            if saved_client_id:
                self.client_id_edit.setText(saved_client_id)
            if saved_callback_uri:
                self.callback_uri_edit.setText(saved_callback_uri)
        except (FileNotFoundError, json.JSONDecodeError, OSError, TypeError, ValueError):
            pass

        try:
            data = json.loads(self._token_path.read_text(encoding="utf-8"))
            refresh_token = str(data.get("refresh_token") or "")
            if refresh_token:
                self._refresh_token = refresh_token
                self._character_id = int(data.get("character_id") or 0) or None
                self._character_name = str(data.get("character_name") or "")
                saved_client_id = str(data.get("client_id") or "")
                if saved_client_id:
                    self.client_id_edit.setText(saved_client_id)
                if self._character_name:
                    self.character_label.setText(self._character_name)
                    if self._character_id:
                        self._load_character_portrait(self._character_id)
                        self._load_wealth_state()
                self.login_button.setEnabled(False)
                self.logout_button.setEnabled(True)
                self.status_label.setText("Saved authentication found. Start monitoring.")
                self._log_positions_event(
                    f"Saved session loaded for character {self._character_name}"
                )
                self.start_monitoring()
        except (FileNotFoundError, json.JSONDecodeError, OSError, TypeError, ValueError):
            pass

    def _wealth_paths(self) -> tuple[Path, Path]:
        character_id = self._character_id or 0
        return (
            self._wealth_base_path / f"{character_id}_history.json",
            self._wealth_base_path / f"{character_id}_unlisted.json",
        )

    def _load_wealth_state(self) -> None:
        if not self._character_id:
            return
        self._previous_orders = {}
        self._previous_asset_quantities = {}
        history_path, unlisted_path = self._wealth_paths()
        try:
            data = json.loads(history_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                self._net_worth_history = [
                    {
                        "timestamp": float(item["timestamp"]),
                        "net_worth": float(item["net_worth"]),
                    }
                    for item in data
                    if isinstance(item, dict)
                    and "timestamp" in item
                    and "net_worth" in item
                ][-240:]
                self.net_worth_graph.set_samples(self._net_worth_history)
        except (FileNotFoundError, json.JSONDecodeError, OSError, TypeError, ValueError):
            pass
        try:
            data = json.loads(unlisted_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                self._unlisted_assets = {}
                for item in data:
                    if not isinstance(item, dict):
                        continue
                    asset = UnlistedAsset(
                        type_id=int(item["type_id"]),
                        name=str(item.get("name") or f"Type {item['type_id']}"),
                        quantity=int(item.get("quantity") or 0),
                        average_cost=float(item.get("average_cost") or 0.0),
                        filled_at=float(item.get("filled_at") or time.time()),
                    )
                    if asset.quantity > 0:
                        self._unlisted_assets[asset.type_id] = asset
                self._refresh_unlisted_table()
        except (FileNotFoundError, json.JSONDecodeError, OSError, KeyError, TypeError, ValueError):
            pass

    def _save_wealth_state(self) -> None:
        if not self._character_id:
            return
        history_path, unlisted_path = self._wealth_paths()
        try:
            self._wealth_base_path.mkdir(parents=True, exist_ok=True)
            for path, data in (
                (history_path, self._net_worth_history[-240:]),
                (
                    unlisted_path,
                    [
                        {
                            "type_id": asset.type_id,
                            "name": asset.name,
                            "quantity": asset.quantity,
                            "average_cost": asset.average_cost,
                            "filled_at": asset.filled_at,
                        }
                        for asset in sorted(
                            self._unlisted_assets.values(),
                            key=lambda item: item.name.casefold(),
                        )
                        if asset.quantity > 0
                    ],
                ),
            ):
                temporary = path.with_suffix(".tmp")
                temporary.write_text(
                    json.dumps(data, separators=(",", ":")),
                    encoding="utf-8",
                )
                os.chmod(temporary, 0o600)
                temporary.replace(path)
                os.chmod(path, 0o600)
        except OSError:
            pass

    def logout(self) -> None:
        self.cancel_login()
        self.stop_monitoring()
        self._refresh_token = None
        self._access_token = None
        self._character_id = None
        self._character_name = None
        try:
            self._token_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass
        self.character_label.setText("Not authenticated")
        self.portrait_label.clear()
        self._portrait_image = None
        self.wallet_label.setText("Wallet: —")
        self.net_worth_label.setText("Net worth: —")
        self.asset_label.setText("Assets: —")
        self.escrow_label.setText("Escrow: —")
        self.unlisted_label.setText("Unlisted assets: —")
        self._net_worth_history = []
        self._unlisted_assets = {}
        self._previous_orders = {}
        self._previous_asset_quantities = {}
        self.net_worth_graph.set_samples([])
        self._refresh_unlisted_table()
        self.status_label.setText("Logged out.")
        self.login_button.setEnabled(True)
        self.logout_button.setEnabled(False)
        self.stop_positions_button.setEnabled(False)
        self.refresh_button.setEnabled(True)

    def _save_client_id(self, client_id: str) -> None:
        try:
            self._config_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._config_path.with_suffix(".tmp")
            temporary.write_text(
                json.dumps({
                    "client_id": client_id,
                    "callback_uri": self.callback_uri_edit.text().strip(),
                }),
                encoding="utf-8",
            )
            os.chmod(temporary, 0o600)
            temporary.replace(self._config_path)
            os.chmod(self._config_path, 0o600)
        except OSError:
            pass

    def _copy_text(self, text: str) -> None:
        QApplication.clipboard().setText(text)
        self.status_label.setText("Callback URL copied. Register it exactly in the EVE application.")

    def _log_positions_event(self, message: str) -> None:
        try:
            log_path = self._token_path.parent / "positions.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as log:
                log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
        except OSError:
            pass

    def _load_character_portrait(self, character_id: int) -> None:
        threading.Thread(
            target=self._portrait_worker,
            args=(character_id,),
            daemon=True,
        ).start()

    def _portrait_worker(self, character_id: int) -> None:
        cache_path = self._portrait_cache_dir / f"{character_id}.png"
        try:
            self._portrait_cache_dir.mkdir(parents=True, exist_ok=True)
            if not cache_path.is_file():
                url = f"https://images.evetech.net/characters/{character_id}/portrait?size=64"
                request = urllib.request.Request(
                    url,
                    headers={"User-Agent": "stationtrader/2.0"},
                )
                with urllib.request.urlopen(request, timeout=15) as response:
                    data = response.read()
                if data:
                    temporary = cache_path.with_suffix(".tmp")
                    temporary.write_bytes(data)
                    temporary.replace(cache_path)
            if cache_path.stat().st_size > 0:
                self.events.put(("portrait_ready", (character_id, str(cache_path))))
        except (OSError, urllib.error.URLError, TimeoutError):
            pass

    def _open_setup_popup(self) -> None:
        popup = QDialog(self.root)
        popup.setWindowTitle("EVE SSO setup")
        popup.setWindowModality(Qt.ApplicationModal)
        popup.resize(520, 180)
        layout = QVBoxLayout(popup)
        title = QLabel("EVE Developer application")
        title.setStyleSheet("font-weight: 400;")
        layout.addWidget(title)
        client_row = QHBoxLayout()
        client_row.addWidget(QLabel("Client ID"))
        self.client_id_edit.setEchoMode(QLineEdit.Password)
        self.client_id_edit.setMaximumWidth(520)
        client_row.addWidget(self.client_id_edit)
        layout.addLayout(client_row)
        callback_row = QHBoxLayout()
        callback_row.addWidget(QLabel("Callback URL"))
        callback_entry = QLineEdit(self.callback_uri_edit.text())
        callback_entry.setMaximumWidth(520)
        callback_row.addWidget(callback_entry)
        layout.addLayout(callback_row)

        def save_setup() -> None:
            self.callback_uri_edit.setText(callback_entry.text().strip())
            self._save_client_id(self.client_id_edit.text().strip())
            popup.close()
            self.status_label.setText("ESI setup saved.")

        buttons = QHBoxLayout()
        open_app = QPushButton("Open EVE developer applications")
        open_app.clicked.connect(lambda: webbrowser.open("https://developers.eveonline.com/applications"))
        copy_button = QPushButton("Copy callback")
        copy_button.clicked.connect(lambda: self._copy_text(callback_entry.text().strip()))
        buttons.addWidget(open_app)
        buttons.addWidget(copy_button)
        buttons.addStretch()
        save_button = QPushButton("Save")
        save_button.clicked.connect(save_setup)
        cancel_button = QPushButton("Cancel")
        cancel_button.clicked.connect(popup.close)
        buttons.addWidget(save_button)
        buttons.addWidget(cancel_button)
        layout.addLayout(buttons)
        popup.open()
        popup.raise_()
        popup.activateWindow()

    def start_login(self) -> None:
        client_id = self.client_id_edit.text().strip()
        callback_uri = self.callback_uri_edit.text().strip()
        try:
            parsed_callback = urllib.parse.urlparse(callback_uri)
            if (
                parsed_callback.scheme != "http"
                or parsed_callback.hostname not in ("127.0.0.1", "localhost")
                or parsed_callback.port is None
                or parsed_callback.query
                or parsed_callback.fragment
            ):
                raise ValueError
        except (TypeError, ValueError):
            QMessageBox.critical(
                self.root,
                "Invalid callback URL",
                "Use a loopback callback such as:\n"
                "http://127.0.0.1:8765/callback",
            )
            return
        self.callback_uri_edit.setText(callback_uri)
        if not client_id:
            webbrowser.open("https://developers.eveonline.com/applications")
            client_id, accepted = QInputDialog.getText(
                self.root,
                "EVE application setup",
                "Create a public EVE application and register this callback exactly:\n"
                f"{callback_uri}\n\n"
                "Paste the application's Client ID:",
            )
            if not accepted or not client_id or not client_id.strip():
                self.status_label.setText("EVE application setup cancelled.")
                return
            client_id = client_id.strip()
            self.client_id_edit.setText(client_id)
            self._save_client_id(client_id)
        elif client_id:
            self._save_client_id(client_id)
        self._auth_cancel_event.clear()
        self.login_button.setEnabled(False)
        self.cancel_login_button.setEnabled(True)
        self.status_label.setText("Waiting for EVE SSO callback…")
        self._auth_thread = threading.Thread(
            target=self._login_worker,
            args=(client_id,),
            daemon=True,
        )
        self._auth_thread.start()

    def cancel_login(self) -> None:
        self._auth_cancel_event.set()
        self.cancel_login_button.setEnabled(False)
        self.login_button.setEnabled(not bool(self._refresh_token))
        if self._auth_thread and self._auth_thread.is_alive():
            self.status_label.setText("Cancelling EVE login…")

    def _login_worker(self, client_id: str) -> None:
        redirect_uri = self.callback_uri_edit.text().strip()
        parsed_callback = urllib.parse.urlparse(redirect_uri)
        callback_port = parsed_callback.port or 8765
        verifier, challenge = pkce_pair()
        state = secrets.token_urlsafe(24)
        callback_result: dict[str, str] = {}

        class CallbackHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                params = urllib.parse.parse_qs(parsed.query)
                callback_result.update({
                    key: values[0]
                    for key, values in params.items()
                    if values
                })
                body = (
                    b"<html><body><h1>ESI authentication complete</h1>"
                    b"<p>You can close this window and return to stationtrader.</p></body></html>"
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                return

        try:
            server = HTTPServer(("127.0.0.1", callback_port), CallbackHandler)
        except OSError as error:
            self.events.put(("auth_error", f"Could not start local callback server: {error}"))
            return

        try:
            url = build_authorization_url(client_id, redirect_uri, state, challenge)
            webbrowser.open(url)
            server.timeout = 1.0
            deadline = time.time() + 300
            while not callback_result and not self._auth_cancel_event.is_set():
                if time.time() >= deadline:
                    raise TimeoutError("Timed out waiting for the EVE login callback.")
                server.handle_request()
            if self._auth_cancel_event.is_set():
                raise TimeoutError("EVE login cancelled.")
            if callback_result.get("state") != state:
                raise RuntimeError("EVE SSO returned an unexpected state value.")
            if callback_result.get("error"):
                raise RuntimeError(
                    callback_result.get("error_description")
                    or callback_result["error"]
                )
            code = callback_result.get("code")
            if not code:
                raise RuntimeError("EVE SSO did not return an authorization code.")

            form = urllib.parse.urlencode({
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "code_verifier": verifier,
                "redirect_uri": redirect_uri,
            }).encode("ascii")
            request = urllib.request.Request(
                SSO_TOKEN_URL,
                data=form,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/x-www-form-urlencoded",
                    "User-Agent": "stationtrader/2.0",
                },
                method="POST",
            )
            tokens = open_json_request(request)

            access_token = str(tokens["access_token"])
            refresh_token = str(tokens["refresh_token"])
            verify_request = urllib.request.Request(
                SSO_VERIFY_URL,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "User-Agent": "stationtrader/2.0",
                },
            )
            identity = open_json_request(verify_request)

            character_id = int(identity["CharacterID"])
            character_name = str(identity["CharacterName"])
            session = {
                "refresh_token": refresh_token,
                "character_id": character_id,
                "character_name": character_name,
                "client_id": client_id,
            }
            self._token_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._token_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(session), encoding="utf-8")
            os.chmod(temporary, 0o600)
            temporary.replace(self._token_path)
            os.chmod(self._token_path, 0o600)

            self._refresh_token = refresh_token
            self._access_token = access_token
            self._character_id = character_id
            self._character_name = character_name
            self.events.put(("authenticated", character_name))
        except (
            urllib.error.URLError,
            urllib.error.HTTPError,
            TimeoutError,
            KeyError,
            ValueError,
            RuntimeError,
        ) as error:
            self.events.put(("auth_error", str(error)))
        finally:
            server.server_close()

    def _refresh_access_token(self) -> str:
        if not self._refresh_token:
            raise RuntimeError("No refresh token is available.")
        form = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": self._refresh_token,
            "client_id": self.client_id_edit.text().strip(),
        }).encode("ascii")
        request = urllib.request.Request(
            SSO_TOKEN_URL,
            data=form,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "stationtrader/2.0",
            },
            method="POST",
        )
        tokens = open_json_request(request)
        access_token = str(tokens["access_token"])
        if tokens.get("refresh_token"):
            self._refresh_token = str(tokens["refresh_token"])
            try:
                data = json.loads(self._token_path.read_text(encoding="utf-8"))
                data["refresh_token"] = self._refresh_token
                temporary = self._token_path.with_suffix(".tmp")
                temporary.write_text(json.dumps(data), encoding="utf-8")
                os.chmod(temporary, 0o600)
                temporary.replace(self._token_path)
            except (FileNotFoundError, json.JSONDecodeError, OSError, TypeError, ValueError):
                pass
        self._access_token = access_token
        return access_token

    def _authenticated_json(self, path: str, access_token: str) -> Any:
        separator = "&" if "?" in path else "?"
        url = f"{ESI_ROOT}{path}{separator}datasource=tranquility"
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {access_token}",
                "User-Agent": "stationtrader/2.0",
            },
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            return _decode_json(response.read())

    def _fetch_character_assets(self, access_token: str) -> list[dict[str, Any]]:
        if not self._character_id:
            return []
        assets: list[dict[str, Any]] = []
        page = 1
        while True:
            url = (
                f"{ESI_ROOT}/characters/{self._character_id}/assets/"
                f"?datasource=tranquility&page={page}"
            )
            request = urllib.request.Request(
                url,
                headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {access_token}",
                    "User-Agent": "stationtrader/2.0",
                },
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = _decode_json(response.read())
                try:
                    pages = max(1, int(response.headers.get("X-Pages", "1")))
                except (TypeError, ValueError):
                    pages = 1
            if isinstance(payload, list):
                assets.extend(item for item in payload if isinstance(item, dict))
            if page >= pages:
                break
            page += 1
        return assets

    def start_monitoring(self) -> None:
        if not self._refresh_token:
            QMessageBox.critical(self.root, "Authentication required", "Authenticate a character first.")
            return
        if self.monitor_thread and self.monitor_thread.is_alive():
            self._refresh_now_event.set()
            self.stop_positions_button.setEnabled(True)
            self.refresh_button.setEnabled(True)
            self._log_positions_event("Market position monitoring started")
            self.status_label.setText("Refresh requested…")
            self._log_positions_event("Manual refresh requested")
            return
        try:
            interval = max(10, int(float(self.interval_edit.text())))
        except (TypeError, ValueError):
            QMessageBox.critical(self.root, "Invalid interval", "Refresh interval must be at least 10 seconds.")
            return
        self.stop_event.clear()
        self._refresh_now_event.clear()
        self.status_label.setText("Starting market-position refresh…")
        self.stop_positions_button.setEnabled(True)
        self.refresh_button.setEnabled(True)
        self.monitor_thread = threading.Thread(
            target=self._monitor_worker,
            args=(interval,),
            daemon=True,
        )
        self.monitor_thread.start()

    def stop_monitoring(self) -> None:
        self.stop_event.set()
        self._refresh_now_event.set()
        self.status_label.setText("Stopping after the current ESI request…")
        self.stop_positions_button.setEnabled(False)
        self.refresh_button.setEnabled(True)

    def _fetch_public_best_prices(
        self,
        type_ids: list[int],
        location_ids: set[int],
    ) -> dict[tuple[int, int], dict[str, float | None]]:
        quotes: dict[tuple[int, int], dict[str, float | None]] = {}
        for type_id in type_ids:
            if self.stop_event.is_set():
                break
            base_url = (
                f"{ESI_ROOT}/markets/{REGION_ID}/orders/"
                f"?datasource=tranquility&order_type=all&type_id={type_id}"
            )
            request = urllib.request.Request(
                base_url,
                headers={"Accept": "application/json", "User-Agent": "stationtrader/2.0"},
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                orders = _decode_json(response.read())
                pages = 1
                try:
                    pages = max(1, int(response.headers.get("X-Pages", "1")))
                except (TypeError, ValueError):
                    pass
            if isinstance(orders, list) and pages > 1:
                for page in range(2, pages + 1):
                    if self.stop_event.is_set():
                        break
                    request = urllib.request.Request(
                        f"{base_url}&page={page}",
                        headers={
                            "Accept": "application/json",
                            "User-Agent": "stationtrader/2.0",
                        },
                    )
                    with urllib.request.urlopen(request, timeout=30) as response:
                        page_orders = _decode_json(response.read())
                    if isinstance(page_orders, list):
                        orders.extend(page_orders)
            if not isinstance(orders, list):
                continue
            for location_id in location_ids:
                buy: float | None = None
                sell: float | None = None
                for order in orders:
                    if not isinstance(order, dict):
                        continue
                    if int(order.get("location_id", 0)) != location_id:
                        continue
                    if int(order.get("volume_remain", 0)) <= 0:
                        continue
                    price = float(order["price"])
                    if order.get("is_buy_order"):
                        buy = price if buy is None else max(buy, price)
                    else:
                        sell = price if sell is None else min(sell, price)
                quotes[(type_id, location_id)] = {"buy": buy, "sell": sell}
        return quotes

    def _resolve_names(self, type_ids: list[int], access_token: str) -> dict[int, str]:
        names: dict[int, str] = {}
        for start in range(0, len(type_ids), 500):
            batch = type_ids[start:start + 500]
            url = f"{ESI_ROOT}/universe/names/?datasource=tranquility"
            data = json.dumps(batch).encode("utf-8")
            request = urllib.request.Request(
                url,
                data=data,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {access_token}",
                    "User-Agent": "stationtrader/2.0",
                },
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = _decode_json(response.read())
            for item in payload if isinstance(payload, list) else []:
                if item.get("category") == "inventory_type":
                    names[int(item["id"])] = str(item["name"])
        return names

    def _monitor_worker(self, interval: int) -> None:
        cycle = 0
        while not self.stop_event.is_set():
            cycle += 1
            try:
                access_token = self._refresh_access_token()
                if not self._character_id:
                    raise RuntimeError("Character ID is unavailable.")
                wallet = self._authenticated_json(
                    f"/characters/{self._character_id}/wallet/",
                    access_token,
                )
                orders = self._authenticated_json(
                    f"/characters/{self._character_id}/orders/",
                    access_token,
                )
                if not isinstance(orders, list):
                    raise RuntimeError("Unexpected character-orders response.")
                assets = self._fetch_character_assets(access_token)
                if not self.stop_event.is_set():
                    self.events.put(("wallet", (cycle, float(wallet))))
                    self._log_positions_event(
                        f"Wallet refresh cycle {cycle} returned {float(wallet):.2f} ISK"
                    )

                type_ids = sorted({
                    int(order["type_id"])
                    for order in orders
                    if isinstance(order, dict) and order.get("type_id")
                } | {
                    int(asset["type_id"])
                    for asset in assets
                    if isinstance(asset, dict) and asset.get("type_id")
                })
                location_ids = {
                    int(order["location_id"])
                    for order in orders
                    if isinstance(order, dict) and order.get("location_id")
                }
                names = self._resolve_names(type_ids, access_token)
                quotes = self._fetch_public_best_prices(type_ids, location_ids)

                positions: list[MarketPosition] = []
                alerts: list[str] = []
                for order in orders:
                    if not isinstance(order, dict):
                        continue
                    type_id = int(order["type_id"])
                    location_id = int(order["location_id"])
                    is_buy = bool(order.get("is_buy_order"))
                    price = float(order["price"])
                    quote = quotes.get((type_id, location_id), {})
                    best = quote["buy"] if is_buy else quote["sell"]
                    status, alert = position_status(is_buy, price, best)
                    name = names.get(type_id, f"Type {type_id}")
                    if alert:
                        alerts.append(f"{name}: {alert}")
                    positions.append(MarketPosition(
                        order_id=int(order["order_id"]),
                        type_id=type_id,
                        name=name,
                        is_buy_order=is_buy,
                        price=price,
                        remaining_volume=int(order.get("volume_remain", 0)),
                        volume_entered=int(order.get("volume_total", 0)),
                        escrow=float(order.get("escrow", 0.0) or 0.0),
                        location_id=location_id,
                        issued=str(order.get("issued", "")),
                        state=str(order.get("state", "active")),
                        best_price=best,
                        alert=alert,
                        ))

                asset_quantities: dict[int, int] = {}
                for asset in assets:
                    type_id = int(asset["type_id"])
                    quantity = int(asset.get("quantity", 1))
                    asset_quantities[type_id] = asset_quantities.get(type_id, 0) + quantity

                current_orders = {position.order_id: position for position in positions}
                filled = filled_buy_volume(self._previous_orders, current_orders)
                for type_id, quantity in filled.items():
                    if self._previous_asset_quantities:
                        asset_increase = max(
                            0,
                            asset_quantities.get(type_id, 0)
                            - self._previous_asset_quantities.get(type_id, 0),
                        )
                        quantity = min(quantity, asset_increase)
                    if quantity <= 0:
                        continue
                    existing = self._unlisted_assets.get(type_id)
                    average_cost = next(
                        (
                            position.price
                            for position in self._previous_orders.values()
                            if position.is_buy_order and position.type_id == type_id
                        ),
                        0.0,
                    )
                    if existing:
                        total_quantity = existing.quantity + quantity
                        total_cost = (
                            existing.average_cost * existing.quantity
                            + average_cost * quantity
                        )
                        existing.quantity = total_quantity
                        existing.average_cost = (
                            total_cost / total_quantity if total_quantity else 0.0
                        )
                        existing.filled_at = time.time()
                    else:
                        self._unlisted_assets[type_id] = UnlistedAsset(
                            type_id=type_id,
                            name=names.get(type_id, f"Type {type_id}"),
                            quantity=quantity,
                            average_cost=average_cost,
                            filled_at=time.time(),
                        )

                # A type should leave "unlisted" once it is placed back on a sell order.
                for position in positions:
                    if not position.is_buy_order:
                        remaining = position.remaining_volume
                        asset = self._unlisted_assets.get(position.type_id)
                        if asset and remaining > 0:
                            asset.quantity = max(0, asset.quantity - remaining)
                            if asset.quantity == 0:
                                del self._unlisted_assets[position.type_id]

                escrow_value = sum(
                    position.escrow
                    for position in positions
                )

                asset_value = 0.0
                snapshots = None
                if hasattr(self.client, "market_snapshots"):
                    snapshots = self.client.market_snapshots(
                        self.stop_event,
                        include_adjacent=False,
                        include_exact_jita=True,
                    )
                if snapshots:
                    for type_id, quantity in asset_quantities.items():
                        snapshot = snapshots.get(type_id)
                        if snapshot is None:
                            continue
                        buy = snapshot.buy_price
                        sell = snapshot.sell_price
                        if buy is not None and sell is not None:
                            unit_value = (buy + sell) / 2.0
                        elif sell is not None:
                            unit_value = sell
                        elif buy is not None:
                            unit_value = buy
                        else:
                            unit_value = 0.0
                        asset_value += unit_value * quantity

                unlisted_value = sum(
                    asset.quantity * asset.average_cost
                    for asset in self._unlisted_assets.values()
                )
                self._save_wealth_state()
                net_worth = calculate_net_worth(wallet, escrow_value, asset_value)
                now = time.time()
                if (
                    not self._net_worth_history
                    or now - float(self._net_worth_history[-1]["timestamp"]) >= 60
                ):
                    self._net_worth_history.append({
                        "timestamp": now,
                        "net_worth": net_worth,
                    })
                    self._net_worth_history = self._net_worth_history[-240:]
                    self._save_wealth_state()

                self._previous_orders = current_orders
                self._previous_asset_quantities = dict(asset_quantities)
                self._asset_value = asset_value
                self._escrow_value = escrow_value
                self._unlisted_value = unlisted_value
                if not self.stop_event.is_set():
                    self.events.put((
                        "positions",
                        (
                            cycle,
                            float(wallet),
                            positions,
                            alerts,
                            asset_value,
                            escrow_value,
                            unlisted_value,
                            list(self._net_worth_history),
                        ),
                    ))
            except (
                urllib.error.URLError,
                urllib.error.HTTPError,
                TimeoutError,
                KeyError,
                ValueError,
                RuntimeError,
            ) as error:
                if not self.stop_event.is_set():
                    self.events.put(("monitor_error", (cycle, str(error))))
                    self._log_positions_event(
                        f"Monitor refresh cycle {cycle} failed: {error}"
                    )

            if self.stop_event.is_set():
                break
            if self._refresh_now_event.wait(interval):
                self._refresh_now_event.clear()
        self.events.put(("monitor_stopped", None))

    def _process_events(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "authenticated":
                    self.character_label.setText(str(payload))
                    if self._character_id:
                        self._load_character_portrait(self._character_id)
                        self._load_wealth_state()
                    self.status_label.setText("Authenticated. Starting monitoring…")
                    self.login_button.setEnabled(False)
                    self.cancel_login_button.setEnabled(False)
                    self.logout_button.setEnabled(True)
                    self.start_monitoring()
                elif kind == "wallet":
                    cycle, wallet = payload
                    self.wallet_label.setText(f"Wallet: {format_isk(wallet)}")
                    self.status_label.setText(
                        f"Wallet updated"
                    )
                    if self.market_status_callback:
                        updated_at = time.strftime("%I:%M %p", time.localtime()).lstrip("0")
                        self.market_status_callback(
                            f"{self._character_name or 'Character'} · {format_isk(wallet)}",
                            f"Wallet updated {updated_at}",
                        )
                elif kind == "auth_error":
                    self.status_label.setText(f"Authentication failed: {payload}")
                    self.login_button.setEnabled(True)
                    self.cancel_login_button.setEnabled(False)
                elif kind == "positions":
                    (
                        cycle,
                        wallet,
                        positions,
                        alerts,
                        asset_value,
                        escrow_value,
                        unlisted_value,
                        history,
                    ) = payload
                    self.wallet_label.setText(f"Wallet: {format_isk(wallet)}")
                    self.asset_label.setText(f"Assets: {format_isk(asset_value)}")
                    self.escrow_label.setText(f"Escrow: {format_isk(escrow_value)}")
                    self.unlisted_label.setText(
                        f"Unlisted assets: {format_isk(unlisted_value)}"
                    )
                    net_worth = calculate_net_worth(
                        wallet,
                        escrow_value,
                        asset_value,
                    )
                    self.net_worth_label.setText(
                        f"Net worth: {format_isk(net_worth)}"
                    )
                    self.status_label.setText(
                        f"{len(positions):,} open orders · "
                        f"Net worth: {format_isk(net_worth)}"
                    )
                    self._refresh_position_table(positions)
                    self._refresh_unlisted_table()
                    self.net_worth_graph.set_samples(history)
                    if alerts:
                        self.notification_label.setText("Alerts: " + " · ".join(alerts))
                        if set(alerts) != self._previous_alerts:
                            self.root.bell()
                            self._send_desktop_notifications(alerts)
                    else:
                        self.notification_label.setText("No position alerts.")
                    self._previous_alerts = set(alerts)
                    if self.market_status_callback:
                        updated_at = time.strftime("%I:%M %p", time.localtime()).lstrip("0")
                        self.market_status_callback(
                            f"{self._character_name or 'Character'} · {format_isk(wallet)}",
                            (
                                f"Market positions updated {updated_at} · "
                                f"{len(positions):,} open orders · "
                                f"{len(alerts):,} alerts"
                            ),
                        )
                elif kind == "monitor_error":
                    cycle, error = payload
                    self.status_label.setText(f"Refresh failed: {error}")
                    if self.market_status_callback:
                        self.market_status_callback(
                            f"{self._character_name or 'Character'} · market positions",
                            f"Position refresh failed · {error}",
                        )
                elif kind == "monitor_stopped":
                    self.monitor_thread = None
                    self.status_label.setText("Position monitoring stopped.")
                    self.stop_positions_button.setEnabled(False)
                    self.refresh_button.setEnabled(True)
                elif kind == "portrait_ready":
                    character_id, portrait_path = payload
                    if character_id != self._character_id:
                        continue
                    try:
                        portrait = QPixmap(portrait_path).scaled(32, 32, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                        self._portrait_image = portrait
                        self.portrait_label.setPixmap(portrait)
                    except (OSError, RuntimeError):
                        pass
                elif kind == "icons_ready":
                    token, type_id, icon_path = payload
                    if token != self._icon_job_token:
                        continue
                    try:
                        icon = QPixmap(icon_path).scaled(32, 32, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                        self._icon_images[type_id] = icon
                    except (OSError, RuntimeError):
                        continue
                    for row in range(self.table.rowCount()):
                        item_name = self.table.item(row, 1)
                        if item_name is not None and item_name.data(Qt.UserRole) == type_id:
                            item_name.setIcon(QIcon(icon))
        except queue.Empty:
            pass
        except (RuntimeError, ValueError, AttributeError, TypeError) as error:
            message = f"Market Positions UI error: {error}"
            self.status_label.setText(message)
            try:
                log_path = self._token_path.parent / "positions.log"
                with log_path.open("a", encoding="utf-8") as log:
                    log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
            except OSError:
                pass
        QTimer.singleShot(100, self._process_events)

    def _refresh_position_table(self, positions: list[MarketPosition]) -> None:
        self._position_rows = positions
        self._refresh_position_table_from_cache()

    def _refresh_unlisted_table(self) -> None:
        assets = sorted(
            (
                asset
                for asset in self._unlisted_assets.values()
                if asset.quantity > 0
            ),
            key=lambda item: (item.name.casefold(), item.type_id),
        )
        self.unlisted_table.setRowCount(0)
        for asset in assets:
            row = self.unlisted_table.rowCount()
            self.unlisted_table.setRowCount(row + 1)
            self.unlisted_table.setRowHeight(row, 38)
            values = (
                asset.name,
                f"{asset.quantity:,}",
                format_isk(asset.average_cost),
                format_isk(asset.quantity * asset.average_cost),
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setTextAlignment(
                    Qt.AlignLeft | Qt.AlignVCenter
                    if column == 0
                    else Qt.AlignRight | Qt.AlignVCenter
                )
                self.unlisted_table.setItem(row, column, item)
        if not assets:
            self.unlisted_table.setRowCount(1)
            item = QTableWidgetItem("No tracked unlisted inventory.")
            item.setTextAlignment(Qt.AlignCenter | Qt.AlignVCenter)
            item.setForeground(Qt.gray)
            self.unlisted_table.setItem(0, 0, item)

    def _refresh_position_table_from_cache(self) -> None:
        positions = getattr(self, "_position_rows", [])
        self.table.setRowCount(0)
        type_ids: list[int] = []
        for position in sorted(
            positions,
            key=lambda item: (item.alert == "", item.is_buy_order, item.name.casefold()),
        ):
            order_value = (
                position.escrow
                if position.is_buy_order
                else position.price * position.remaining_volume
            )
            values = (
                "Buy" if position.is_buy_order else "Sell",
                position.name,
                format_isk(position.price),
                f"{position.remaining_volume:,}",
                f"{position.volume_entered:,}",
                format_isk(order_value),
                format_isk(position.best_price)
                if position.best_price is not None
                else "—",
                position.alert.split(";")[0] if position.alert else "Best price",
                str(position.location_id),
            )
            row = self.table.rowCount()
            self.table.setRowCount(row + 1)
            self.table.setRowHeight(row, 42)
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setTextAlignment(
                    Qt.AlignLeft | Qt.AlignVCenter
                    if column in (0, 1, 7)
                    else Qt.AlignRight | Qt.AlignVCenter
                )
                if position.alert:
                    item.setForeground(Qt.red)
                else:
                    item.setForeground(Qt.green)
                self.table.setItem(row, column, item)
            icon = self._icon_images.get(position.type_id)
            item_name = self.table.item(row, 1)
            if item_name is not None:
                item_name.setData(Qt.UserRole, position.type_id)
            if icon is not None:
                if item_name is not None:
                    item_name.setIcon(QIcon(icon))
            type_ids.append(position.type_id)
        self._start_icon_loading(type_ids)

    def _send_desktop_notifications(self, alerts: list[str]) -> None:
        executable = shutil.which("notify-send")
        if executable is None:
            return
        try:
            subprocess.Popen(
                [
                    executable,
                    "--app-name=stationtrader",
                    "Market position alert",
                    "\n".join(alerts[:5]),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            pass

    def _start_icon_loading(self, type_ids: list[int]) -> None:
        missing = sorted({
            type_id
            for type_id in type_ids
            if type_id not in self._icon_images
        })
        if not missing:
            return
        self._icon_job_token += 1
        token = self._icon_job_token
        threading.Thread(
            target=self._icon_worker,
            args=(missing, token),
            daemon=True,
        ).start()

    def _icon_worker(self, type_ids: list[int], token: int) -> None:
        try:
            self._icon_cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            return

        def fetch_icon(type_id: int) -> tuple[int, str] | None:
            cache_path = self._icon_cache_dir / f"{type_id}.png"
            try:
                if not cache_path.is_file():
                    url = f"https://images.evetech.net/types/{type_id}/icon?size=32"
                    request = urllib.request.Request(
                        url,
                        headers={"User-Agent": "stationtrader/2.0"},
                    )
                    with urllib.request.urlopen(request, timeout=15) as response:
                        data = response.read()
                    if not data:
                        return None
                    temporary = cache_path.with_suffix(".tmp")
                    temporary.write_bytes(data)
                    temporary.replace(cache_path)
                if cache_path.stat().st_size == 0:
                    return None
                return type_id, str(cache_path)
            except (OSError, urllib.error.URLError, TimeoutError):
                return None

        with ThreadPoolExecutor(
            max_workers=8,
            thread_name_prefix="eve-position-icon",
        ) as executor:
            futures = [
                executor.submit(fetch_icon, type_id)
                for type_id in type_ids
            ]
            for future in as_completed(futures):
                result = future.result()
                if result is not None:
                    type_id, icon_path = result
                    self.events.put(("icons_ready", (token, type_id, icon_path)))
