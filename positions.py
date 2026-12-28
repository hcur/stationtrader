"""Authenticated EVE Online market positions tab."""

from __future__ import annotations

import base64
import hashlib
import json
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
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from PyQt5.QtCore import QSize, QTimer, Qt
from PyQt5.QtGui import QIcon, QPixmap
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
    QVBoxLayout,
    QWidget,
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
                self.login_button.setEnabled(False)
                self.logout_button.setEnabled(True)
                self.status_label.setText("Saved authentication found. Start monitoring.")
                self._log_positions_event(
                    f"Saved session loaded for character {self._character_name}"
                )
                self.start_monitoring()
        except (FileNotFoundError, json.JSONDecodeError, OSError, TypeError, ValueError):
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
                if not self.stop_event.is_set():
                    self.events.put(("wallet", (cycle, float(wallet))))
                    self._log_positions_event(
                        f"Wallet refresh cycle {cycle} returned {float(wallet):.2f} ISK"
                    )

                type_ids = sorted({
                    int(order["type_id"])
                    for order in orders
                    if isinstance(order, dict) and order.get("type_id")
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
                if not self.stop_event.is_set():
                    self.events.put(("positions", (cycle, float(wallet), positions, alerts)))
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
                    cycle, wallet, positions, alerts = payload
                    self.wallet_label.setText(f"Wallet: {format_isk(wallet)}")
                    self.status_label.setText(
                        f"{len(positions):,} open orders"
                    )
                    self._refresh_position_table(positions)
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
                    self.status_label.setText(f"Refresh {cycle} failed: {error}")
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
