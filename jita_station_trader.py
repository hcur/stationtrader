#!/usr/bin/env python3
"""Read-only automatic opportunity scanner for EVE Online's Jita 4-4 market.

Uses CCP's public ESI REST API. It does not authenticate, place orders, or
perform any in-game actions.
"""

from __future__ import annotations

import json
import gzip
import os
import queue
import threading
import time
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Any, Callable

try:
    import orjson
except ImportError:
    orjson = None

JSON_DECODER = "orjson" if orjson is not None else "stdlib json"

ESI_ROOT = "https://esi.evetech.net/latest"
REGION_ID = 10000002  # The Forge
JITA_44_STATION_ID = 60003760  # Jita IV - Moon 4 - Caldari Navy Assembly Plant
JITA_SYSTEM_ID = 30000142
ADJACENT_SYSTEM_IDS = (
    30000140,  # Maurasi
    30000144,  # Perimeter
    30000145,  # New Caldari
    30001363,  # Sobaseki
    30002780,  # Muvolailen
    30000143,  # Niyabainen
    30000138,  # Ikuchi
)
USER_AGENT = "JitaStationTrader/1.1 (read-only market monitor)"


class ESIError(RuntimeError):
    """Raised when ESI returns an error or an unexpected response."""


class ESIClient:
    """Public-ESI client with a local cache and basic error-limit handling."""

    def __init__(self) -> None:
        self._cache: dict[str, tuple[float, Any, dict[str, str]]] = {}
        self._category_cache: dict[int, str] = {}
        self._type_group_cache: dict[int, int] = {}
        self._group_category_cache: dict[int, int] = {}
        self._category_name_cache: dict[int, str] = {}
        self._category_cache_path = (
            Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache")))
            / "oneshot_evetrader"
            / "categories.json"
        )
        self._load_category_cache()
        self._error_pause_until = 0.0
        self._lock = threading.Lock()
        self._market_cache: tuple[float, dict[int, MarketSnapshot], int, frozenset[int]] | None = None
        self._metrics = self._empty_metrics()

    @staticmethod
    def _empty_metrics() -> dict[str, float]:
        return {
            "http_requests": 0,
            "response_cache_hits": 0,
            "market_cache_hits": 0,
            "json_seconds": 0.0,
            "network_wall_seconds": 0.0,
            "filter_seconds": 0.0,
            "evaluation_seconds": 0.0,
            "name_seconds": 0.0,
            "orders_seen": 0,
            "network_bytes": 0.0,
            "decoded_bytes": 0.0,
        }

    def take_metrics(self) -> dict[str, float]:
        with self._lock:
            metrics = dict(self._metrics)
            self._metrics = self._empty_metrics()
            return metrics

    def get_metrics(self) -> dict[str, float]:
        with self._lock:
            return dict(self._metrics)

    def _get_json(self, url: str) -> tuple[Any, dict[str, str]]:
        with self._lock:
            cached = self._cache.get(url)
            if cached and cached[0] > time.time():
                self._metrics["response_cache_hits"] += 1
                return cached[1], cached[2]

        for attempt in range(3):
            delay = self._error_pause_until - time.time()
            if delay > 0:
                time.sleep(delay)
            request = urllib.request.Request(
                url,
                headers={
                    "Accept": "application/json",
                    "Accept-Encoding": "gzip",
                    "User-Agent": USER_AGENT,
                },
            )
            try:
                request_started = time.perf_counter()
                with urllib.request.urlopen(request, timeout=30) as response:
                    headers = {key.lower(): value for key, value in response.headers.items()}
                    encoded = response.read()
                raw = _decompress_response(encoded, headers)
                with self._lock:
                    self._metrics["http_requests"] += 1
                    self._metrics["network_bytes"] += len(encoded)
                    self._metrics["decoded_bytes"] += len(raw)
                decode_started = time.perf_counter()
                payload = _decode_json(raw)
                with self._lock:
                    self._metrics["json_seconds"] += time.perf_counter() - decode_started
                    self._cache[url] = (
                        time.time() + _max_age(headers),
                        payload,
                        headers,
                    )
                remain = _int_header(headers.get("x-esi-error-limit-remain"))
                reset = _int_header(headers.get("x-esi-error-limit-reset"))
                if remain == 0 and reset:
                    self._error_pause_until = max(self._error_pause_until, time.time() + reset)
                return payload, headers
            except urllib.error.HTTPError as error:
                headers = {key.lower(): value for key, value in error.headers.items()}
                if error.code in (420, 429) and attempt < 2:
                    wait = _int_header(headers.get("retry-after"))
                    if wait is None:
                        wait = _int_header(headers.get("x-esi-error-limit-reset")) or 5
                    self._error_pause_until = max(
                        self._error_pause_until, time.time() + min(wait, 60)
                    )
                    continue
                if error.code in (500, 502, 503, 504) and attempt < 2:
                    time.sleep(2 + attempt)
                    continue
                body = error.read().decode("utf-8", errors="replace")
                raise ESIError(f"ESI HTTP {error.code}: {body[:300]}") from error
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
                if attempt < 2:
                    time.sleep(1 + attempt)
                    continue
                raise ESIError(f"ESI request failed: {error}") from error
        raise ESIError("ESI request failed after retries")

    def _post_json(self, path: str, payload: list[int]) -> Any:
        url = f"{ESI_ROOT}{path}?datasource=tranquility"
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=data,
            headers={
                "Accept": "application/json",
                "Accept-Encoding": "gzip",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
            method="POST",
        )
        for attempt in range(3):
            delay = self._error_pause_until - time.time()
            if delay > 0:
                time.sleep(delay)
            try:
                request_started = time.perf_counter()
                with urllib.request.urlopen(request, timeout=30) as response:
                    headers = {key.lower(): value for key, value in response.headers.items()}
                    remain = _int_header(headers.get("x-esi-error-limit-remain"))
                    reset = _int_header(headers.get("x-esi-error-limit-reset"))
                    if remain == 0 and reset:
                        self._error_pause_until = max(self._error_pause_until, time.time() + reset)
                    encoded = response.read()
                raw = _decompress_response(encoded, headers)
                decode_started = time.perf_counter()
                payload = _decode_json(raw)
                with self._lock:
                    self._metrics["http_requests"] += 1
                    self._metrics["network_bytes"] += len(encoded)
                    self._metrics["decoded_bytes"] += len(raw)
                    self._metrics["json_seconds"] += time.perf_counter() - decode_started
                return payload
            except urllib.error.HTTPError as error:
                headers = {key.lower(): value for key, value in error.headers.items()}
                if error.code in (420, 429) and attempt < 2:
                    wait = _int_header(headers.get("retry-after"))
                    if wait is None:
                        wait = _int_header(headers.get("x-esi-error-limit-reset")) or 5
                    self._error_pause_until = max(
                        self._error_pause_until, time.time() + min(wait, 60)
                    )
                    continue
                if error.code in (500, 502, 503, 504) and attempt < 2:
                    time.sleep(2 + attempt)
                    continue
                body = error.read().decode("utf-8", errors="replace")
                raise ESIError(f"ESI HTTP {error.code}: {body[:300]}") from error
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
                if attempt < 2:
                    time.sleep(1 + attempt)
                    continue
                raise ESIError(f"ESI request failed: {error}") from error
        raise ESIError("ESI request failed after retries")

    def resolve_type_names(self, type_ids: list[int]) -> dict[int, str]:
        """Resolve a batch of candidate type IDs to display names."""
        names: dict[int, str] = {}
        for start in range(0, len(type_ids), 500):
            result = self._post_json("/universe/names/", type_ids[start : start + 500])
            for item in result:
                if item.get("category") == "inventory_type":
                    names[int(item["id"])] = str(item["name"])
        return names

    def resolve_market_categories(self, type_ids: list[int]) -> dict[int, str]:
        """Resolve candidate inventory types to their EVE category names."""
        categories: dict[int, str] = {}
        missing = [type_id for type_id in type_ids if type_id not in self._category_cache]
        if not missing:
            return {type_id: self._category_cache[type_id] for type_id in type_ids}

        def resolve_type_group(type_id: int) -> tuple[int, int]:
            type_data, _ = self._get_json(f"{ESI_ROOT}/universe/types/{type_id}/")
            group_id = int(type_data["group_id"])
            return type_id, group_id

        missing = list(dict.fromkeys(missing))
        with ThreadPoolExecutor(max_workers=24, thread_name_prefix="esi-type-category") as executor:
            futures = [executor.submit(resolve_type_group, type_id) for type_id in missing]
            for future in as_completed(futures):
                type_id, group_id = future.result()
                self._type_group_cache[type_id] = group_id

        missing_groups = list(dict.fromkeys(
            group_id
            for type_id in missing
            if (group_id := self._type_group_cache.get(type_id)) not in self._group_category_cache
        ))

        def resolve_group_category(group_id: int) -> tuple[int, int]:
            group_data, _ = self._get_json(f"{ESI_ROOT}/universe/groups/{group_id}/")
            return group_id, int(group_data["category_id"])

        if missing_groups:
            with ThreadPoolExecutor(max_workers=24, thread_name_prefix="esi-group-category") as executor:
                futures = [executor.submit(resolve_group_category, group_id) for group_id in missing_groups]
                for future in as_completed(futures):
                    group_id, category_id = future.result()
                    self._group_category_cache[group_id] = category_id

        missing_category_ids = list(dict.fromkeys(
            category_id
            for type_id in missing
            if (
                category_id := self._group_category_cache.get(
                    self._type_group_cache.get(type_id, -1)
                )
            ) not in self._category_name_cache
        ))

        def resolve_category_name(category_id: int) -> tuple[int, str]:
            category_data, _ = self._get_json(
                f"{ESI_ROOT}/universe/categories/{category_id}/"
            )
            return category_id, str(category_data["name"])

        if missing_category_ids:
            with ThreadPoolExecutor(max_workers=24, thread_name_prefix="esi-category-name") as executor:
                futures = [
                    executor.submit(resolve_category_name, category_id)
                    for category_id in missing_category_ids
                ]
                for future in as_completed(futures):
                    category_id, name = future.result()
                    self._category_name_cache[category_id] = name

        for type_id in type_ids:
            group_id = self._type_group_cache.get(type_id)
            category_id = self._group_category_cache.get(group_id, -1)
            category = self._category_name_cache.get(category_id)
            if category is not None:
                self._category_cache[type_id] = category
                categories[type_id] = category

        self._save_category_cache()
        return categories

    def _load_category_cache(self) -> None:
        try:
            with self._category_cache_path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
            self._category_cache = {
                int(type_id): str(category)
                for type_id, category in data.get("types", {}).items()
            }
            self._type_group_cache = {
                int(type_id): int(group_id)
                for type_id, group_id in data.get("type_groups", {}).items()
            }
            self._group_category_cache = {
                int(group_id): int(category_id)
                for group_id, category_id in data.get("group_categories", {}).items()
            }
            self._category_name_cache = {
                int(category_id): str(name)
                for category_id, name in data.get("category_names", {}).items()
            }
        except (FileNotFoundError, json.JSONDecodeError, OSError, TypeError, ValueError):
            pass

    def _save_category_cache(self) -> None:
        try:
            self._category_cache_path.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "types": {str(type_id): category for type_id, category in self._category_cache.items()},
                "type_groups": {str(type_id): group_id for type_id, group_id in self._type_group_cache.items()},
                "group_categories": {
                    str(group_id): category_id
                    for group_id, category_id in self._group_category_cache.items()
                },
                "category_names": {
                    str(category_id): name
                    for category_id, name in self._category_name_cache.items()
                },
            }
            temporary = self._category_cache_path.with_suffix(".tmp")
            with temporary.open("w", encoding="utf-8") as handle:
                json.dump(data, handle, separators=(",", ":"), sort_keys=True)
            temporary.replace(self._category_cache_path)
        except OSError:
            pass

    def resolve_location_ids(
        self,
        include_adjacent: bool,
    ) -> frozenset[int]:
        """Resolve station locations for Jita and, optionally, 1-jump systems."""
        location_ids = {JITA_44_STATION_ID}
        system_ids = (JITA_SYSTEM_ID,) + (ADJACENT_SYSTEM_IDS if include_adjacent else ())
        for system_id in system_ids:
            system, _ = self._get_json(
                f"{ESI_ROOT}/universe/systems/{system_id}/"
            )
            if not isinstance(system, dict):
                raise ESIError(f"Unexpected system metadata response for {system_id}")
            location_ids.update(int(station_id) for station_id in system.get("stations", []))
        return frozenset(location_ids)

    def market_snapshots(
        self,
        stop_event: threading.Event,
        on_progress: Callable[[int, int], None] | None = None,
        include_adjacent: bool = True,
    ) -> dict[int, MarketSnapshot] | None:
        """Fetch paginated regional orders in bulk, retaining only scoped summaries.

        ESI accepts an omitted `type_id` here and returns all orders in the
        region. This replaces one order-book request per market type with one
        request per regional page.
        """
        market_started = time.perf_counter()
        now = time.time()
        cached = self._market_cache
        location_ids = self.resolve_location_ids(include_adjacent)
        if cached and cached[0] > now and cached[3] == location_ids:
            with self._lock:
                self._metrics["market_cache_hits"] += 1
                self._metrics["network_wall_seconds"] = time.perf_counter() - market_started
            if on_progress:
                on_progress(cached[2], cached[2])
            return cached[1]

        base = (
            f"{ESI_ROOT}/markets/{REGION_ID}/orders/?"
            + urllib.parse.urlencode({"datasource": "tranquility", "order_type": "all"})
        )
        first_url = base + "&page=1"
        first, headers = self._get_json(first_url)
        if not isinstance(first, list):
            raise ESIError("Unexpected bulk market-orders response")
        pages = _int_header(headers.get("x-pages")) or 1
        expiration = time.time() + _max_age(headers)
        # Mutable values: best-buy price/volume, then best-sell price/volume.
        best: dict[int, list[float | int | None]] = {}
        highest_reported_page = 1

        def filter_orders(page: int, page_url: str, orders: list[Any], page_headers: dict[str, str]) -> None:
            nonlocal expiration
            nonlocal highest_reported_page
            if stop_event.is_set():
                return
            if not isinstance(orders, list):
                raise ESIError(f"Unexpected bulk market-orders response on page {page}")
            expiration = min(expiration, time.time() + _max_age(page_headers))
            filter_started = time.perf_counter()
            for order in orders:
                with self._lock:
                    self._metrics["orders_seen"] += 1
                if order.get("location_id") not in location_ids:
                    continue
                volume = order.get("volume_remain", 0)
                if volume <= 0:
                    continue
                type_id = order["type_id"]
                price = order["price"]
                quote = best.get(type_id)
                if quote is None:
                    quote = [None, 0, None, 0]
                    best[type_id] = quote
                if order.get("is_buy_order"):
                    if quote[0] is None or price > quote[0]:
                        quote[0], quote[1] = price, volume
                elif quote[2] is None or price < quote[2]:
                    quote[2], quote[3] = price, volume
            with self._lock:
                self._metrics["filter_seconds"] += time.perf_counter() - filter_started
                self._metrics["network_wall_seconds"] = time.perf_counter() - market_started
            with self._lock:
                self._cache.pop(page_url, None)
            if page > highest_reported_page:
                highest_reported_page = page
                if on_progress:
                    on_progress(highest_reported_page, pages)

        if stop_event.is_set():
            return None
        filter_orders(1, first_url, first, headers)

        if pages > 1:
            with ThreadPoolExecutor(max_workers=24, thread_name_prefix="esi-market") as executor:
                futures = {}
                for page in range(2, pages + 1):
                    page_url = base + f"&page={page}"
                    future = executor.submit(self._get_json, page_url)
                    futures[future] = (page, page_url)

                for future in as_completed(futures):
                    if stop_event.is_set():
                        break
                    page, page_url = futures[future]
                    orders, page_headers = future.result()
                    filter_orders(page, page_url, orders, page_headers)

        observed_at = time.time()
        snapshots = {
            type_id: MarketSnapshot(
                type_id=type_id,
                buy_price=quote[0],
                buy_volume=int(quote[1]),
                sell_price=quote[2],
                sell_volume=int(quote[3]),
                observed_at=observed_at,
            )
            for type_id, quote in best.items()
        }
        if stop_event.is_set():
            return None
        self._market_cache = (expiration, snapshots, pages, location_ids)
        with self._lock:
            self._metrics["network_wall_seconds"] = time.perf_counter() - market_started
        return snapshots


@dataclass(frozen=True)
class MarketSnapshot:
    type_id: int
    buy_price: float | None
    buy_volume: int
    sell_price: float | None
    sell_volume: int
    observed_at: float


@dataclass(frozen=True)
class Opportunity:
    net_roi_pct: float | None
    estimated_profit_per_unit: float | None
    meets_target: bool


class Strategy:
    """Strategy extension point: implement evaluate() for new approaches."""

    name = "Base strategy"

    def evaluate(self, snapshot: MarketSnapshot, settings: dict[str, float]) -> Opportunity:
        raise NotImplementedError


class NetSpreadStrategy(Strategy):
    """Estimate returns from joining the best buy and sell order prices."""

    name = "Net spread after fees"

    def evaluate(self, snapshot: MarketSnapshot, settings: dict[str, float]) -> Opportunity:
        if snapshot.buy_price is None or snapshot.sell_price is None or snapshot.buy_price <= 0:
            return Opportunity(None, None, False)
        broker = settings["broker_pct"] / 100.0
        sales_tax = settings["sales_tax_pct"] / 100.0
        all_in_buy = snapshot.buy_price * (1 + broker)
        net_sell = snapshot.sell_price * (1 - broker - sales_tax)
        profit = net_sell - all_in_buy
        roi = profit / all_in_buy * 100

        meets_target = (
            roi >= settings["target_pct"] and
            profit >= settings["min_profit"] and
            snapshot.buy_volume >= settings["min_volume"] and
            snapshot.sell_volume >= settings["min_volume"]
        )
        
        return Opportunity(roi, profit, meets_target)


STRATEGIES: list[Strategy] = [NetSpreadStrategy()]


def _decode_json(raw: bytes) -> Any:
    """Use the optional fast decoder when installed; otherwise use stdlib JSON."""
    if orjson is not None:
        return orjson.loads(raw)
    return json.loads(raw)


def _decompress_response(raw: bytes, headers: dict[str, str]) -> bytes:
    """Decompress an HTTP content encoding before JSON decoding."""
    encoding = headers.get("content-encoding", "").lower().strip()
    if encoding == "gzip":
        return gzip.decompress(raw)
    if encoding == "deflate":
        try:
            return zlib.decompress(raw)
        except zlib.error:
            return zlib.decompress(raw, -zlib.MAX_WBITS)
    return raw


def _max_age(headers: dict[str, str]) -> int:
    """Return the server-published cache lifetime, including ESI's Expires header."""
    for directive in headers.get("cache-control", "").split(","):
        key, separator, value = directive.strip().partition("=")
        if separator and key.lower() == "max-age":
            try:
                return max(1, int(value.strip('"')))
            except ValueError:
                break

    # Current ESI responses commonly send `Cache-Control: public` plus an
    # `Expires` timestamp rather than a max-age directive.
    expires = headers.get("expires")
    if expires:
        try:
            expiration = parsedate_to_datetime(expires).timestamp()
            server_date = headers.get("date")
            reference = parsedate_to_datetime(server_date).timestamp() if server_date else time.time()
            return max(1, int(expiration - reference))
        except (TypeError, ValueError, OverflowError):
            pass
    return 60


def _int_header(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


class JitaTraderApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Jita 4-4 Market Opportunity Scanner")
        self.root.geometry("1120x720")
        self._apply_dark_mode()
        self.client = ESIClient()
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.stop_event = threading.Event()
        self.scan_thread: threading.Thread | None = None
        self._build_ui()
        self.root.after(100, self._process_events)
        # The app begins discovering opportunities automatically.
        self.root.after(500, self.start_scan)
        self._candidate_rows: list[tuple[str, ...]] = []
        self._candidate_categories: dict[str, str] = {}
        self._candidate_type_ids: list[int] = []
        self.category_checks: dict[str, tk.BooleanVar] = {}
        self.category_enabled: set[str] = set()
        self._category_popup: tk.Toplevel | None = None
        self._category_job_token = 0

    def _apply_dark_mode(self) -> None:
        palette = {
            "base": "#161616",
            "surface": "#262626",
            "surface_alt": "#393939",
            "border": "#525252",
            "text": "#f2f4f8",
            "muted": "#dde1e6",
            "accent": "#78a9ff",
            "cyan": "#3ddbd9",
            "green": "#42be65",
        }
        self.root.configure(bg=palette["base"])
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(".", background=palette["base"], foreground=palette["text"])
        style.configure("TFrame", background=palette["base"])
        style.configure("TLabelframe", background=palette["base"], foreground=palette["muted"], bordercolor=palette["border"])
        style.configure("TLabelframe.Label", background=palette["base"], foreground=palette["cyan"])
        style.configure("TLabel", background=palette["base"], foreground=palette["text"])
        style.configure("TCheckbutton", background=palette["base"], foreground=palette["text"])
        style.map(
            "TCheckbutton",
            background=[("active", palette["surface_alt"])],
            foreground=[("active", palette["accent"])],
        )
        style.configure(
            "TEntry",
            fieldbackground=palette["surface"],
            foreground=palette["text"],
            insertcolor=palette["text"],
            bordercolor=palette["border"],
        )
        style.configure(
            "TButton",
            background=palette["surface_alt"],
            foreground=palette["text"],
            bordercolor=palette["border"],
            padding=(8, 5),
        )
        style.map(
            "TButton",
            background=[("active", palette["accent"]), ("pressed", palette["cyan"])],
            foreground=[("active", palette["base"])],
        )
        style.configure(
            "Treeview",
            background=palette["surface"],
            fieldbackground=palette["surface"],
            foreground=palette["text"],
            bordercolor=palette["border"],
        )
        style.configure(
            "Treeview.Heading",
            background=palette["surface_alt"],
            foreground=palette["cyan"],
            bordercolor=palette["border"],
            relief="flat",
        )
        style.map(
            "Treeview",
            background=[("selected", palette["accent"])],
            foreground=[("selected", palette["base"])],
        )
        style.map(
            "Treeview.Heading",
            background=[("active", palette["border"])],
            foreground=[("active", palette["text"])],
        )
        self._palette = palette

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=10)
        outer.pack(fill="both", expand=True)

        ttk.Label(
            outer,
            text="Automatic Jita 4-4 Opportunity Scanner",
            font=("TkDefaultFont", 14, "bold"),
        ).pack(anchor="w")
        ttk.Label(
            outer,
            text=(
                "Fetches The Forge's paginated regional order feed in bulk, then filters orders to Jita 4-4 "
                "and optionally to stations in all systems one jump away. It does not download another region."
            ),
            wraplength=1080,
        ).pack(anchor="w", pady=(3, 10))

        settings = ttk.LabelFrame(outer, text="Opportunity criteria and costs", padding=8)
        settings.pack(fill="x")
        self.settings_frame = settings
        self._setting_frames: list[ttk.Frame] = []
        self.target_var = tk.StringVar(value="5.0")
        self.broker_var = tk.StringVar(value="1.0")
        self.tax_var = tk.StringVar(value="4.5")
        self.min_profit_var = tk.StringVar(value="1000")
        self.min_volume_var = tk.StringVar(value="5")
        self.interval_var = tk.StringVar(value="60")
        self.adjacent_var = tk.BooleanVar(value=True)
        self._setting_frames.append(self._setting(settings, "Minimum net ROI %", self.target_var))
        self._setting_frames.append(self._setting(settings, "Broker fee % per order", self.broker_var))
        self._setting_frames.append(self._setting(settings, "Sales tax %", self.tax_var))
        self._setting_frames.append(self._setting(settings, "Minimum ISK / unit", self.min_profit_var))
        self._setting_frames.append(self._setting(settings, "Minimum volume at each best order", self.min_volume_var))
        self._setting_frames.append(self._setting(settings, "Pause between full sweeps (sec)", self.interval_var))
        adjacent_frame = ttk.Frame(settings)
        ttk.Checkbutton(
            adjacent_frame,
            text="Include Jita + 1-jump systems",
            variable=self.adjacent_var,
        ).pack(anchor="w", pady=(15, 0))
        self._setting_frames.append(adjacent_frame)
        self.category_checks: dict[str, tk.BooleanVar] = {}
        self.category_enabled: set[str] = set()
        settings.bind("<Configure>", lambda event: self._layout_settings())

        controls = ttk.Frame(outer)
        controls.pack(fill="x", pady=8)
        self.start_button = ttk.Button(controls, text="Start / apply criteria", command=self.start_scan)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(controls, text="Stop scanning", command=self.stop_scan, state="disabled")
        self.stop_button.pack(side="left", padx=(6, 0))
        self.category_button = ttk.Button(
            controls,
            text="Item categories",
            command=self._open_category_popup,
        )
        self.category_button.configure(state="disabled")
        self.category_button.pack(side="left", padx=(6, 0))
        self.progress_var = tk.StringVar(value="Starting automatically…")
        ttk.Label(controls, textvariable=self.progress_var).pack(side="left", padx=12)

        columns = ("item", "buy", "buy_vol", "sell", "sell_vol", "roi", "profit", "updated")
        self.table = ttk.Treeview(outer, columns=columns, show="headings", selectmode="browse")
        self._sort_column = None
        self._sort_reverse = False
        self._candidate_rows: list[tuple[str, ...]] = []
        headings = {
            "item": ("Item", 245), "buy": ("Best buy", 125), "buy_vol": ("Buy vol", 90),
            "sell": ("Best sell", 125), "sell_vol": ("Sell vol", 90), "roi": ("Net ROI", 100),
            "profit": ("ISK / unit", 130), "updated": ("Updated", 130),
        }
        for key, (label, width) in headings.items():
            self.table.heading(key, text=label, command=lambda column=key: self._sort_table(column))
            self.table.column(key, width=width, anchor="w" if key == "item" else "e")
        self.table.pack(fill="both", expand=True)
        self.table.tag_configure("good", foreground="#08752a")

        ttk.Label(
            outer,
            text=(
                "Read-only ESI estimates, not guaranteed fills or profit. The first full-market sweep can take "
                "a long time because ESI provides regional order books and cache-limited data; "
                "responses are gzip-compressed and downloaded concurrently. "
                "Set fees to match your skills, standings, and account."
            ),
            wraplength=1080,
        ).pack(anchor="w", pady=(8, 0))

    @staticmethod
    def _setting(parent: ttk.Frame, label: str, variable: tk.StringVar) -> ttk.Frame:
        frame = ttk.Frame(parent)
        ttk.Label(frame, text=label).pack(anchor="w")
        ttk.Entry(frame, textvariable=variable, width=10).pack(anchor="w")
        return frame

    def _layout_settings(self) -> None:
        width = self.settings_frame.winfo_width()
        columns = max(1, min(6, width // 155))
        for frame in self._setting_frames:
            frame.grid_forget()
        for index, frame in enumerate(self._setting_frames):
            frame.grid(
                row=index // columns,
                column=index % columns,
                padx=(0, 12),
                pady=(0, 6),
                sticky="w",
            )
        for column in range(columns):
            self.settings_frame.columnconfigure(column, weight=1)

    def _sort_table(self, column: str) -> None:
        if self._sort_column == column:
            self._sort_reverse = not self._sort_reverse
        else:
            self._sort_column = column
            self._sort_reverse = False

        column_index = self.table["columns"].index(column)

        def sort_key(row: tuple[str, ...]) -> tuple[bool, float | str]:
            value = row[column_index]
            if value == "—":
                return (True, "")
            if column == "item":
                return (False, value.lower())
            if column == "updated":
                return (False, value)
            try:
                return (False, float(value.replace(",", "").replace("%", "")))
            except ValueError:
                return (False, value)

        self._candidate_rows.sort(key=sort_key, reverse=self._sort_reverse)
        for row_id in self.table.get_children():
            self.table.delete(row_id)
        for values in self._candidate_rows:
            type_id = values[-1]
            category = self._candidate_categories.get(type_id)
            if category:
                category_var = self.category_checks.get(category)
                if category_var and not category_var.get():
                    continue
            self.table.insert(
                "", "end", iid=type_id, values=values[:-1], tags=("good",)
            )

    def _category_changed(self) -> None:
        self.category_enabled = {
            category
            for category, var in self.category_checks.items()
            if var.get()
        }
        for row_id in self.table.get_children():
            self.table.delete(row_id)
        for values in self._candidate_rows:
            type_id = values[-1]
            category = self._candidate_categories.get(type_id)
            if category and category not in self.category_enabled:
                continue
            self.table.insert(
                "", "end", iid=type_id, values=values[:-1], tags=("good",)
            )

    def _open_category_popup(self) -> None:
        if self._category_popup is not None and self._category_popup.winfo_exists():
            self._category_popup.lift()
            self._category_popup.focus()
            return

        popup = tk.Toplevel(self.root)
        popup.title("Item categories")
        popup.geometry("460x520")
        popup.configure(bg=self._palette["base"])
        popup.transient(self.root)

        header = ttk.Label(
            popup,
            text="Show item categories",
            font=("TkDefaultFont", 12, "bold"),
        )
        header.pack(anchor="w", padx=12, pady=(10, 4))

        status_var = tk.StringVar(value="Resolving candidate categories…")
        status = ttk.Label(popup, textvariable=status_var, wraplength=420)
        status.pack(anchor="w", padx=12, pady=(0, 8))

        container = ttk.Frame(popup)
        container.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        canvas = tk.Canvas(
            container,
            background=self._palette["surface"],
            highlightthickness=0,
        )
        scrollbar = ttk.Scrollbar(container, orient="vertical", command=canvas.yview)
        category_frame = ttk.Frame(canvas)
        category_frame.bind(
            "<Configure>",
            lambda event: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        canvas.create_window((0, 0), window=category_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        popup.status_var = status_var
        popup.category_frame = category_frame
        popup.canvas = canvas
        self._category_popup = popup

        self._category_job_token += 1
        token = self._category_job_token
        type_ids = list(self._candidate_type_ids)
        threading.Thread(
            target=self._resolve_categories_worker,
            args=(type_ids, token),
            daemon=True,
        ).start()

    def _resolve_categories_worker(self, type_ids: list[int], token: int) -> None:
        try:
            categories = self.client.resolve_market_categories(type_ids)
        except Exception as error:
            categories = {}
            self.events.put(("categories_error", (token, str(error))))
        else:
            self.events.put(("categories_ready", (token, categories)))

    def _populate_category_popup(self) -> None:
        popup = self._category_popup
        if popup is None or not popup.winfo_exists():
            return
        frame = popup.category_frame
        for child in frame.winfo_children():
            child.destroy()

        for category in sorted(self.category_checks):
            var = self.category_checks[category]
            ttk.Checkbutton(
                frame,
                text=category,
                variable=var,
                command=self._category_changed,
            ).pack(anchor="w", padx=8, pady=3)
        popup.status_var.set(
            f"{len(self.category_enabled)} categories · "
            f"{len(self._candidate_type_ids)} matching item types"
        )

    def _read_settings(self) -> tuple[dict[str, float], int]:
        settings = {
            "target_pct": float(self.target_var.get()),
            "broker_pct": float(self.broker_var.get()),
            "sales_tax_pct": float(self.tax_var.get()),
            "min_profit": float(self.min_profit_var.get()),
            "min_volume": float(self.min_volume_var.get()),
        }
        if any(value < 0 for value in settings.values()):
            raise ValueError("Criteria and fee values must be non-negative.")
        pause = max(10, int(float(self.interval_var.get())))
        return settings, pause

    def start_scan(self) -> None:
        if self.scan_thread and self.scan_thread.is_alive():
            # Applying criteria restarts the sweep so the worker uses the new values.
            self.stop_event.set()
            self.progress_var.set("Stopping current request; new criteria will apply when it finishes…")
            self._restart_after_stop = True
            return
        try:
            settings, pause = self._read_settings()
        except ValueError as error:
            messagebox.showerror("Invalid criteria", str(error))
            return
        self.stop_event.clear()
        self._restart_after_stop = False
        self._include_adjacent = bool(self.adjacent_var.get())
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.progress_var.set("Fetching paginated The Forge orders…")
        self.scan_thread = threading.Thread(
            target=self._scan_worker,
            args=(settings, pause),
            daemon=True,
        )
        self.scan_thread.start()

    def stop_scan(self) -> None:
        self.stop_event.set()
        self._restart_after_stop = False
        self.progress_var.set("Stopping after the current ESI request…")
        self.stop_button.configure(state="disabled")

    def _scan_worker(
        self,
        settings: dict[str, float],
        pause: int,
    ) -> None:
        cycle = 0
        while not self.stop_event.is_set():
            cycle += 1
            started = time.time()
            self.client.take_metrics()
            errors = 0
            error_samples: list[str] = []
            snapshots: dict[int, MarketSnapshot] | None = None
            candidates: list[tuple[int, MarketSnapshot, Opportunity]] = []
            names: dict[int, str] = {}

            try:
                snapshots = self.client.market_snapshots(
                    self.stop_event,
                    lambda page, total: self.events.put(
                        ("market_progress", (
                            cycle,
                            page,
                            total,
                            self.client.get_metrics(),
                        ))
                    ),
                    include_adjacent=getattr(self, "_include_adjacent", True),
                )
                if snapshots is not None and not self.stop_event.is_set():
                    self.events.put(("evaluation_progress", (cycle, len(snapshots))))
                    evaluation_started = time.perf_counter()
                    for type_id, snapshot in snapshots.items():
                        opportunity = STRATEGIES[0].evaluate(snapshot, settings)
                        if opportunity.meets_target:
                            candidates.append((type_id, snapshot, opportunity))
                    with self.client._lock:
                        self.client._metrics["evaluation_seconds"] += (
                            time.perf_counter() - evaluation_started
                        )

                    try:
                        name_started = time.perf_counter()
                        names = self.client.resolve_type_names(
                            [type_id for type_id, _, _ in candidates]
                        )
                        with self.client._lock:
                            self.client._metrics["name_seconds"] += (
                                time.perf_counter() - name_started
                            )
                    except Exception as error:
                        errors += 1
                        error_samples.append(f"Item-name lookup: {error}")
                    if not self.stop_event.is_set():
                        self.events.put(("scan_results", (candidates, names)))
            except Exception as error:
                # A failed page makes the bulk snapshot incomplete. Keep the
                # last complete result set and report the failing request.
                errors += 1
                error_samples.append(str(error))

            if self.stop_event.is_set():
                break
            elapsed = int(time.time() - started)
            metrics = self.client.take_metrics()
            self.events.put(
                (
                    "cycle_done",
                    (
                        cycle,
                        elapsed,
                        errors,
                        metrics,
                        error_samples[:3],
                        len(snapshots) if snapshots is not None else 0,
                        len(candidates),
                    ),
                )
            )
            if self.stop_event.wait(pause):
                break
        self.events.put(("stopped", None))

    def _process_events(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "market_progress":
                    cycle, page, total, metrics = payload
                    network_mib = metrics["network_bytes"] / (1024 * 1024)
                    self.progress_var.set(
                        f"Sweep {cycle} · page {page:,}/{total:,} · "
                        f"{network_mib:.1f} MiB · "
                        f"{int(metrics['http_requests']):,} requests"
                    )
                elif kind == "evaluation_progress":
                    cycle, count = payload
                    self.progress_var.set(
                        f"Sweep {cycle}: evaluating Jita 4-4 orders for {count:,} item types…"
                    )
                elif kind == "scan_results":
                    candidates, names = payload
                    self._candidate_rows = []
                    self._candidate_categories = {}
                    self._candidate_type_ids = [type_id for type_id, _, _ in candidates]
                    if self._candidate_type_ids:
                        self.category_button.configure(state="normal")
                    else:
                        self.category_button.configure(state="disabled")
                    for row_id in self.table.get_children():
                        self.table.delete(row_id)
                    for type_id, snapshot, opportunity in candidates:
                        values = (
                            names.get(type_id, f"Type {type_id}"),
                            f"{snapshot.buy_price:,.2f}" if snapshot.buy_price is not None else "—",
                            f"{snapshot.buy_volume:,}",
                            f"{snapshot.sell_price:,.2f}" if snapshot.sell_price is not None else "—",
                            f"{snapshot.sell_volume:,}",
                            f"{opportunity.net_roi_pct:.2f}%" if opportunity.net_roi_pct is not None else "—",
                            f"{opportunity.estimated_profit_per_unit:,.2f}" if opportunity.estimated_profit_per_unit is not None else "—",
                            time.strftime("%H:%M:%S", time.localtime(snapshot.observed_at)),
                        )
                        self._candidate_rows.append(values + (str(type_id),))
                        self.table.insert(
                            "", "end", iid=str(type_id), values=values, tags=("good",)
                        )
                elif kind == "categories_ready":
                    token, categories = payload
                    if token != self._category_job_token:
                        continue
                    self._candidate_categories = {
                        str(type_id): category
                        for type_id, category in categories.items()
                    }
                    resolved_categories = set(categories.values())
                    if not self.category_enabled:
                        self.category_enabled = resolved_categories
                    else:
                        new_categories = resolved_categories - set(self.category_checks)
                        self.category_enabled = (
                            self.category_enabled & resolved_categories
                        ) | new_categories
                    self.category_checks = {}
                    for category in resolved_categories:
                        self.category_checks[category] = tk.BooleanVar(
                            value=category in self.category_enabled,
                            master=self.root,
                        )
                    self.category_checks = dict(sorted(self.category_checks.items()))
                    self._populate_category_popup()
                    self._category_changed()
                elif kind == "categories_error":
                    token, error = payload
                    if token != self._category_job_token:
                        continue
                    popup = self._category_popup
                    if popup is not None and popup.winfo_exists():
                        popup.status_var.set(f"Category lookup failed: {error}")
                elif kind == "cycle_done":
                    cycle, elapsed, errors, metrics, error_samples, type_count, candidate_count = payload
                    detail = f" · {errors} errors" if errors else ""
                    self.progress_var.set(
                        f"Sweep {cycle} complete · {elapsed:,} sec · "
                        f"{type_count:,} Jita types · {candidate_count:,} matches · "
                        f"{metrics['network_bytes'] / (1024 * 1024):.1f} MiB · "
                        f"{int(metrics['http_requests']):,} requests · "
                        f"{int(metrics['market_cache_hits']):,} cache hit(s)"
                        f"{detail}"
                    )
                elif kind == "fatal":
                    self.progress_var.set(f"Scan failed: {payload}")
                    messagebox.showerror("ESI scan error", str(payload))
                elif kind == "stopped":
                    self.scan_thread = None
                    self.stop_button.configure(state="disabled")
                    self.start_button.configure(state="normal")
                    if getattr(self, "_restart_after_stop", False):
                        self._restart_after_stop = False
                        self.start_scan()
                    else:
                        self.progress_var.set("Scanning stopped. Start scanning to resume.")
        except queue.Empty:
            pass
        self.root.after(100, self._process_events)


def main() -> None:
    root = tk.Tk()
    JitaTraderApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
