#!/usr/bin/env python3
"""Read-only automatic opportunity scanner for EVE Online's Jita 4-4 market.

Uses CCP's public ESI REST API. It does not authenticate, place orders, or
perform any in-game actions.
"""

from __future__ import annotations

import gzip
import json
import math
import os
import queue
import threading
import time
import sys
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable

import orjson
from PyQt5.QtCore import QSize, QTimer, Qt, qInstallMessageHandler
from PyQt5.QtGui import QColor, QIcon, QPixmap
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from positions import PositionsTab
from theme import apply_oxocarbon_theme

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
DEFAULT_DISABLED_CATEGORIES = {
    "personalization",
    "skin",
    "skins",
    "special edition assets",
    "commodity",
    "blueprint",
    "apparel",
    "ancient relics",
}
CANDIDATE_COLUMNS = (
    "item", "strategy", "score", "roi", "profit",
    "buy", "buy_orders", "buy_vol",
    "sell", "sell_orders", "sell_vol",
    "quality",
)
CANDIDATE_HEADINGS = {
    "item": ("Item", 245),
    "strategy": ("Recommendation", 110),
    "score": ("Net Spread Score", 115),
    "roi": ("Net ROI", 100),
    "profit": ("ISK / unit", 130),
    "buy": ("Best buy", 125),
    "buy_orders": ("Buy orders", 85),
    "buy_vol": ("Buy vol", 90),
    "sell": ("Best sell", 125),
    "sell_orders": ("Sell orders", 85),
    "sell_vol": ("Sell vol", 90),
    "quality": ("Market quality", 125),
}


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
        self._market_download_lock = threading.Lock()
        self._market_cache: tuple[float, dict[int, MarketSnapshot], int, frozenset[int]] | None = None
        self._regional_market_cache: tuple[float, int, list[Any]] | None = None
        self._metrics = self._empty_metrics()

    @staticmethod
    def _empty_metrics() -> dict[str, float]:
        return {
            "http_requests": 0,
            "market_cache_hits": 0,
            "network_bytes": 0.0,
        }

    def take_metrics(self) -> dict[str, float]:
        with self._lock:
            metrics = dict(self._metrics)
            self._metrics = self._empty_metrics()
            return metrics

    def get_metrics(self) -> dict[str, float]:
        with self._lock:
            return dict(self._metrics)

    def _get_json(
        self,
        url: str,
        *,
        cacheable: bool = True,
    ) -> tuple[Any, dict[str, str]]:
        with self._lock:
            if cacheable:
                now = time.time()
                expired_urls = [
                    cached_url
                    for cached_url, cached in self._cache.items()
                    if cached[0] <= now
                ]
                for cached_url in expired_urls:
                    del self._cache[cached_url]
                if len(self._cache) > 2048:
                    oldest_urls = sorted(
                        self._cache,
                        key=lambda cached_url: self._cache[cached_url][0],
                    )[: len(self._cache) - 2048]
                    for cached_url in oldest_urls:
                        del self._cache[cached_url]
            cached = self._cache.get(url) if cacheable else None
            if cacheable and cached and cached[0] > time.time():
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
                with urllib.request.urlopen(request, timeout=30) as response:
                    headers = {key.lower(): value for key, value in response.headers.items()}
                    encoded = response.read()
                raw = _decompress_response(encoded, headers)
                with self._lock:
                    self._metrics["http_requests"] += 1
                    self._metrics["network_bytes"] += len(encoded)
                payload = _decode_json(raw)
                if cacheable:
                    with self._lock:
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
                with urllib.request.urlopen(request, timeout=30) as response:
                    headers = {key.lower(): value for key, value in response.headers.items()}
                    remain = _int_header(headers.get("x-esi-error-limit-remain"))
                    reset = _int_header(headers.get("x-esi-error-limit-reset"))
                    if remain == 0 and reset:
                        self._error_pause_until = max(self._error_pause_until, time.time() + reset)
                    encoded = response.read()
                raw = _decompress_response(encoded, headers)
                payload = _decode_json(raw)
                with self._lock:
                    self._metrics["http_requests"] += 1
                    self._metrics["network_bytes"] += len(encoded)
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
                self._type_group_cache.pop(type_id, None)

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
            for type_id in self._category_cache:
                self._type_group_cache.pop(type_id, None)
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

    def _download_regional_orders(
        self,
        stop_event: threading.Event,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> tuple[float, int, list[Any]] | None:
        base = (
            f"{ESI_ROOT}/markets/{REGION_ID}/orders/?"
            + urllib.parse.urlencode({"datasource": "tranquility", "order_type": "all"})
        )
        first_url = base + "&page=1"
        first, headers = self._get_json(first_url, cacheable=False)
        if not isinstance(first, list):
            raise ESIError("Unexpected bulk market-orders response")

        pages = _int_header(headers.get("x-pages")) or 1
        expiration = time.time() + _max_age(headers)
        orders: list[Any] = [
            order for order in first
            if isinstance(order, dict)
        ]
        if on_progress:
            on_progress(1, pages)

        if pages > 1:
            with ThreadPoolExecutor(
                max_workers=24,
                thread_name_prefix="esi-market",
            ) as executor:
                futures = {}
                for page in range(2, pages + 1):
                    page_url = base + f"&page={page}"
                    future = executor.submit(
                        self._get_json,
                        page_url,
                        cacheable=False,
                    )
                    futures[future] = (page, page_url)

                completed_pages = 1
                for future in as_completed(futures):
                    if stop_event.is_set():
                        break
                    page, page_url = futures[future]
                    page_orders, page_headers = future.result()
                    if not isinstance(page_orders, list):
                        raise ESIError(
                            f"Unexpected bulk market-orders response on page {page}"
                        )
                    expiration = min(
                        expiration,
                        time.time() + _max_age(page_headers),
                    )
                    orders.extend(
                        order for order in page_orders
                        if isinstance(order, dict)
                    )
                    completed_pages = max(completed_pages, page)
                    if on_progress:
                        on_progress(completed_pages, pages)

        if stop_event.is_set():
            return None
        return expiration, pages, orders

    def market_snapshots(
        self,
        stop_event: threading.Event,
        on_progress: Callable[[int, int], None] | None = None,
        include_adjacent: bool = True,
        include_exact_jita: bool = False,
    ) -> dict[int, MarketSnapshot] | None:
        """Fetch The Forge once and derive scoped snapshots from the shared record."""
        location_ids = (
            frozenset({JITA_44_STATION_ID})
            if include_exact_jita
            else self.resolve_location_ids(include_adjacent)
        )

        scoped_cache = self._market_cache
        if (
            scoped_cache
            and scoped_cache[0] > time.time()
            and scoped_cache[3] == location_ids
        ):
            with self._lock:
                self._metrics["market_cache_hits"] += 1
            if on_progress:
                on_progress(scoped_cache[2], scoped_cache[2])
            return scoped_cache[1]

        with self._market_download_lock:
            if stop_event.is_set():
                return None

            regional = self._regional_market_cache
            if regional is None or regional[0] <= time.time():
                regional = self._download_regional_orders(
                    stop_event,
                    on_progress,
                )
                if regional is None:
                    return None
                self._regional_market_cache = regional
            else:
                with self._lock:
                    self._metrics["market_cache_hits"] += 1
                if on_progress:
                    on_progress(regional[1], regional[1])

        expiration, pages, orders = regional
        if stop_event.is_set():
            return None

        best: dict[int, MarketQuote] = {}
        for order in orders:
            if order.get("location_id") not in location_ids:
                continue
            volume = order.get("volume_remain", 0)
            if volume <= 0:
                continue
            type_id = order["type_id"]
            price = order["price"]
            quote = best.get(type_id)
            if quote is None:
                quote = MarketQuote()
                best[type_id] = quote
            if order.get("is_buy_order"):
                quote.buy_order_count += 1
                if quote.buy_price is None or price > quote.buy_price:
                    quote.buy_price = price
                    quote.buy_volume = volume
                elif price == quote.buy_price:
                    quote.buy_volume += volume
            else:
                quote.sell_order_count += 1
                if quote.sell_price is None or price < quote.sell_price:
                    quote.sell_price = price
                    quote.sell_volume = volume
                elif price == quote.sell_price:
                    quote.sell_volume += volume

        observed_at = time.time()
        snapshots = {
            type_id: MarketSnapshot(
                type_id=type_id,
                buy_price=quote.buy_price,
                buy_volume=quote.buy_volume,
                sell_price=quote.sell_price,
                sell_volume=quote.sell_volume,
                buy_order_count=quote.buy_order_count,
                sell_order_count=quote.sell_order_count,
                observed_at=observed_at,
            )
            for type_id, quote in best.items()
        }
        if stop_event.is_set():
            return None
        self._market_cache = (expiration, snapshots, pages, location_ids)
        return snapshots


@dataclass(frozen=True)
class MarketSnapshot:
    type_id: int
    buy_price: float | None
    buy_volume: int
    sell_price: float | None
    sell_volume: int
    observed_at: float
    buy_order_count: int = 0
    sell_order_count: int = 0


@dataclass
class MarketQuote:
    buy_price: float | None = None
    buy_volume: int = 0
    sell_price: float | None = None
    sell_volume: int = 0
    buy_order_count: int = 0
    sell_order_count: int = 0


@dataclass(frozen=True)
class Opportunity:
    net_roi_pct: float | None
    estimated_profit_per_unit: float | None
    meets_target: bool
    strategy_score: float = 0.0
    gross_spread_pct: float | None = None
    tradeable_volume: int = 0
    volume_balance_pct: float = 0.0
    order_depth: int = 0
    recommendation: str = "No trade"
    market_quality: str = "Insufficient data"


# Public name for the dedicated strategy implementation.
NetSpreadOpportunity = Opportunity


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def evaluate_net_spread(
    snapshot: MarketSnapshot,
    settings: dict[str, float],
    competition: str = "Low",
) -> Opportunity:
    """Score a net-spread flip using margin, liquidity, balance, and competition."""
    if snapshot.buy_price is None or snapshot.sell_price is None or snapshot.buy_price <= 0:
        return Opportunity(None, None, False)
    broker = settings["broker_pct"] / 100.0
    sales_tax = settings["sales_tax_pct"] / 100.0
    all_in_buy = snapshot.buy_price * (1 + broker)
    net_sell = snapshot.sell_price * (1 - broker - sales_tax)
    profit = net_sell - all_in_buy
    roi = profit / all_in_buy * 100
    gross_spread = (snapshot.sell_price - snapshot.buy_price) / snapshot.buy_price * 100

    meets_target = (
        roi >= settings["target_pct"]
        and profit >= settings["min_profit"]
        and snapshot.buy_volume >= settings["min_volume"]
        and snapshot.sell_volume >= settings["min_volume"]
    )

    tradeable_volume = min(snapshot.buy_volume, snapshot.sell_volume)
    volume_max = max(snapshot.buy_volume, snapshot.sell_volume)
    volume_balance = (
        100.0 * tradeable_volume / volume_max
        if volume_max > 0
        else 0.0
    )
    buy_order_depth = snapshot.buy_order_count
    sell_order_depth = snapshot.sell_order_count
    order_max = max(buy_order_depth, sell_order_depth)
    order_balance = (
        100.0 * min(buy_order_depth, sell_order_depth) / order_max
        if order_max > 0
        else 0.0
    )

    roi_score = _clamp(roi / 20.0 * 100.0)
    profit_score = _clamp(profit / 5000.0 * 100.0)
    depth_score = _clamp(tradeable_volume / 1000.0 * 100.0)
    order_score = _clamp((buy_order_depth + sell_order_depth) / 20.0 * 100.0)
    balance_score = (volume_balance * 0.7) + (order_balance * 0.3)

    competition_penalty = 0.0
    if competition.startswith("High"):
        competition_penalty = 45.0
    elif competition.startswith("Active"):
        competition_penalty = 30.0
    elif competition.startswith("Watch"):
        competition_penalty = 15.0

    strategy_score = _clamp(
        roi_score * 0.25
        + profit_score * 0.20
        + depth_score * 0.25
        + balance_score * 0.20
        + order_score * 0.10
        - competition_penalty
    )

    if meets_target and strategy_score >= 65:
        recommendation = "Strong"
    elif meets_target and strategy_score >= 45:
        recommendation = "Consider"
    elif meets_target:
        recommendation = "Speculative"
    else:
        recommendation = "Below target"

    if snapshot.buy_volume == 0 or snapshot.sell_volume == 0:
        market_quality = "No two-sided depth"
    elif volume_balance < 50.0:
        market_quality = "One-sided volume"
    elif tradeable_volume >= 500 and volume_balance >= 75.0:
        market_quality = "Balanced and liquid"
    elif tradeable_volume >= 100:
        market_quality = "Balanced"
    else:
        market_quality = "Thin"

    return Opportunity(
        roi,
        profit,
        meets_target,
        strategy_score,
        gross_spread,
        tradeable_volume,
        volume_balance,
        buy_order_depth + sell_order_depth,
        recommendation,
        market_quality,
    )


def _decode_json(raw: bytes) -> Any:
    return orjson.loads(raw)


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
    def __init__(self, root: QMainWindow) -> None:
        self.root = root
        self.root.setWindowTitle("Jita 4-4 Market Opportunity Scanner")
        self.root.resize(1120, 720)
        icon_path = Path(__file__).resolve().with_name("icon.png")
        if icon_path.is_file():
            self._app_icon = QIcon(str(icon_path))
            self.root.setWindowIcon(self._app_icon)
        self._apply_dark_mode()
        self.client = ESIClient()
        self._icon_cache_dir = (
            Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache")))
            / "oneshot_evetrader"
            / "icons"
        )
        self._icon_images: dict[str, QPixmap] = {}
        self._icon_job_token = 0
        self._previous_buy_quotes: dict[int, tuple[float | None, float]] = {}
        self._outbid_events: dict[int, deque[float]] = {}
        self._candidate_competition: dict[str, str] = {}
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.stop_event = threading.Event()
        self.scan_thread: threading.Thread | None = None
        self._candidate_rows: list[tuple[str, ...]] = []
        self._candidate_categories: dict[str, str] = {}
        self._candidate_type_ids: list[int] = []
        self.category_checks: dict[str, QCheckBox] = {}
        self.category_enabled: set[str] = set()
        self._categories_initialized = False
        self._category_popup: QDialog | None = None
        self._category_job_token = 0
        self._include_adjacent = True
        self._restart_after_stop = False
        self._settings_popup: QDialog | None = None
        self._build_ui()
        QTimer.singleShot(100, self._process_events)
        # The app begins discovering opportunities automatically.
        QTimer.singleShot(500, self.start_scan)

    def _apply_dark_mode(self) -> None:
        self._palette = apply_oxocarbon_theme(QApplication.instance())

    def _build_ui(self) -> None:
        self.market_update_label = QLabel("Market data · Waiting for the first sweep")
        self.market_diagnostics_label = QLabel("Not available yet")
        central = QWidget()
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(8, 8, 8, 8)

        notebook = QTabWidget()
        market_tab = QWidget()
        positions_tab = QWidget()
        notebook.addTab(positions_tab, "Market Positions")
        notebook.addTab(market_tab, "Station Trading")
        notebook.setCurrentWidget(positions_tab)
        main_layout.addWidget(notebook)

        PositionsTab(
            positions_tab,
            self.root,
            self.client,
            market_status_callback=self._update_market_status,
        )

        outer = QVBoxLayout(market_tab)
        outer.setContentsMargins(16, 14, 16, 14)
        title = QLabel("Automatic Jita 4-4 Opportunity Scanner")
        title.setStyleSheet("font-size: 16px; font-weight: 400;")
        outer.addWidget(title)
        subtitle = QLabel(
            "Net Spread Strategy: find fast-moving Jita items with enough buy and sell depth "
            "to buy into the market and flip for net margin."
        )
        subtitle.setWordWrap(True)
        subtitle.setStyleSheet(f"color: {self._palette['muted']};")
        outer.addWidget(subtitle)

        self.target_edit = QLineEdit("5.0")
        self.broker_edit = QLineEdit("1.0")
        self.tax_edit = QLineEdit("4.5")
        self.min_profit_edit = QLineEdit("1000")
        self.min_volume_edit = QLineEdit("5")
        self.interval_edit = QLineEdit("60")
        self.adjacent_check = QCheckBox("Include Jita + 1-jump systems")
        self.adjacent_check.setChecked(True)

        controls = QHBoxLayout()
        self.settings_button = QPushButton("Scanning settings")
        self.settings_button.clicked.connect(self._open_settings_popup)
        self.start_button = QPushButton("Start / apply criteria")
        self.start_button.clicked.connect(self.start_scan)
        self.stop_button = QPushButton("Stop scanning")
        self.stop_button.clicked.connect(self.stop_scan)
        self.stop_button.setEnabled(False)
        self.category_button = QPushButton("Item categories")
        self.category_button.clicked.connect(self._open_category_popup)
        self.category_button.setEnabled(False)
        controls.addWidget(self.settings_button)
        controls.addWidget(self.start_button)
        controls.addWidget(self.stop_button)
        controls.addWidget(self.category_button)
        controls.addStretch()
        outer.addLayout(controls)
        self.progress_label = QLabel("Starting automatically…")

        columns = CANDIDATE_COLUMNS
        headings = CANDIDATE_HEADINGS
        self.table = QTableWidget(market_tab)
        self.table.setColumnCount(len(columns))
        self.table.setHorizontalHeaderLabels([headings.get(column, (column,))[0] for column in columns])
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setIconSize(QSize(32, 32))
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        for index, key in enumerate(columns):
            self.table.setColumnWidth(index, headings[key][1])
        self.table.horizontalHeader().sectionClicked.connect(
            lambda index: self._sort_table(columns[index])
        )
        self._sort_column = None
        self._sort_reverse = False
        self._candidate_rows: list[tuple[str, ...]] = []
        outer.addWidget(self.table)

        volatility = QLabel(
            "Outbid activity since app opened: "
            "amber = 1 in 30m · orange = 2 in 30m · red = 3+ in 30m. "
            "Volatile items are flagged; this is not historical competitiveness."
        )
        volatility.setWordWrap(True)
        volatility.setStyleSheet(f"color: {self._palette['muted']};")
        outer.addWidget(volatility)

        status_bar = QHBoxLayout()
        self.market_update_label.setStyleSheet("font-weight: 400;")
        self.market_diagnostics_label.setStyleSheet(f"color: {self._palette['muted']};")
        status_bar.addWidget(self.market_update_label)
        status_bar.addStretch()
        status_bar.addWidget(self.market_diagnostics_label)
        main_layout.addLayout(status_bar)
        self.root.setCentralWidget(central)

    def _update_market_status(
        self,
        update_text: str,
        diagnostics: str | None = None,
    ) -> None:
        self.market_update_label.setText(update_text)
        if diagnostics is not None:
            self.market_diagnostics_label.setText(diagnostics)

    def _outbid_status(
        self,
        type_id: int,
        snapshot: MarketSnapshot,
    ) -> str:
        previous = self._previous_buy_quotes.get(type_id)
        if (
            previous is not None
            and previous[0] is not None
            and snapshot.buy_price is not None
            and snapshot.buy_price > previous[0]
        ):
            events = self._outbid_events.setdefault(type_id, deque())
            events.append(snapshot.observed_at)

        self._previous_buy_quotes[type_id] = (
            snapshot.buy_price,
            snapshot.observed_at,
        )

        cutoff = snapshot.observed_at - (30 * 60)
        events = self._outbid_events.setdefault(type_id, deque())
        while events and events[0] < cutoff:
            events.popleft()

        if len(events) >= 3:
            return f"High ({len(events)}/30m)"
        if len(events) == 2:
            return "Active (2/30m)"
        if len(events) == 1:
            return "Watch (1/30m)"
        return "Low"

    def _competition_status(
        self,
        type_id: int,
        snapshot: MarketSnapshot,
    ) -> str:
        """Backward-compatible name for the session-local outbid status."""
        return self._outbid_status(type_id, snapshot)

    @staticmethod
    def _outbid_activity_rank(value: str) -> int:
        if value.startswith("High"):
            return 3
        if value.startswith("Active"):
            return 2
        if value.startswith("Watch"):
            return 1
        return 0

    @staticmethod
    def _outbid_activity_label(value: str) -> str:
        if value.startswith("High"):
            count = value.split("(", 1)[1].split("/", 1)[0]
            return f"{count} recent best-buy outbids in 30m"
        if value.startswith("Active"):
            return "2 recent best-buy outbids in 30m"
        if value.startswith("Watch"):
            return "1 recent best-buy outbid in 30m"
        return "No recent best-buy outbids since app opened"

    def _sort_table(self, column: str) -> None:
        if self._sort_column == column:
            self._sort_reverse = not self._sort_reverse
        else:
            self._sort_column = column
            self._sort_reverse = False

        column_index = CANDIDATE_COLUMNS.index(column)

        def sort_key(row: tuple[str, ...]) -> tuple[bool, float | str]:
            value = row[column_index]
            if value == "—":
                return (True, "")
            if column == "item":
                return (False, value.lower())
            try:
                return (False, float(value.replace(",", "").replace("%", "")))
            except ValueError:
                return (False, value)

        self._candidate_rows.sort(key=sort_key, reverse=self._sort_reverse)
        self._refresh_candidate_table()

    def _refresh_candidate_table(self) -> None:
        self.table.setRowCount(0)
        visible_rows = 0
        for values in self._candidate_rows:
            type_id = values[-1]
            category = self._candidate_categories.get(type_id)
            if category:
                category_var = self.category_checks.get(category)
                if category_var and not category_var.isChecked():
                    continue
            visible_rows += 1
            competition = self._candidate_competition.get(type_id)
            if competition is not None and competition.startswith("High"):
                color = Qt.red
            elif competition is not None and competition.startswith("Active"):
                color = Qt.yellow
            elif competition is not None and competition.startswith("Watch"):
                color = Qt.yellow
            else:
                color = Qt.gray
            row = self.table.rowCount()
            self.table.setRowCount(row + 1)
            for column, value in enumerate(values[:-1]):
                item = QTableWidgetItem(str(value))
                item.setTextAlignment(
                    Qt.AlignLeft | Qt.AlignVCenter
                    if column == 0
                    else Qt.AlignRight | Qt.AlignVCenter
                )
                item.setForeground(color)
                self.table.setItem(row, column, item)
            image = self._icon_images.get(type_id)
            first = self.table.item(row, 0)
            if first is not None:
                first.setData(Qt.UserRole, type_id)
                first.setToolTip(
                    self._outbid_activity_label(
                        competition or "Low"
                    )
                )
            if image is not None:
                if first is not None:
                    first.setIcon(QIcon(image))
        if visible_rows == 0:
            row = self.table.rowCount()
            self.table.setRowCount(row + 1)
            message = (
                "No opportunities match the selected item categories."
                if self.category_enabled
                else "No item categories are selected."
            )
            if not self._candidate_rows:
                message = "No opportunities match the current criteria."
            item = QTableWidgetItem(message)
            item.setTextAlignment(Qt.AlignCenter | Qt.AlignVCenter)
            item.setForeground(QColor(self._palette["muted"]))
            self.table.setItem(row, 0, item)
            self.table.setSpan(row, 0, 1, self.table.columnCount())

    def _category_changed(self) -> None:
        self.category_enabled = {
            category
            for category, var in self.category_checks.items()
            if var.isChecked()
        }
        self._refresh_candidate_table()

    def _apply_categories(self, categories: dict[int, str]) -> None:
        self._candidate_categories = {
            str(type_id): category
            for type_id, category in categories.items()
        }
        resolved_categories = set(categories.values())
        if not self._categories_initialized:
            self.category_enabled = {
                category
                for category in resolved_categories
                if category.strip().casefold() not in DEFAULT_DISABLED_CATEGORIES
            }
            self._categories_initialized = True
        else:
            new_categories = resolved_categories - set(self.category_checks)
            self.category_enabled = (
                self.category_enabled & resolved_categories
            ) | {
                category
                for category in new_categories
                if category.strip().casefold() not in DEFAULT_DISABLED_CATEGORIES
            }
        self.category_checks = {
            category: QCheckBox(category)
            for category in sorted(resolved_categories)
        }
        for category, checkbox in self.category_checks.items():
            checkbox.setChecked(category in self.category_enabled)

    def _open_settings_popup(self) -> None:
        if self._settings_popup is not None and self._settings_popup.isVisible():
            self._settings_popup.raise_()
            self._settings_popup.activateWindow()
            return

        popup = QDialog(self.root)
        popup.setWindowTitle("Scanning settings")
        popup.resize(520, 390)
        popup_layout = QVBoxLayout(popup)
        header = QLabel("Scanning settings")
        header.setStyleSheet("font-size: 16px; font-weight: 400;")
        popup_layout.addWidget(header)
        popup_hint = QLabel(
            "Tune Net Spread Strategy thresholds: net margin, ISK / unit, "
            "two-sided volume, and scan timing."
        )
        popup_hint.setStyleSheet(f"color: {self._palette['muted']};")
        popup_layout.addWidget(popup_hint)
        body = QWidget()
        body_layout = QVBoxLayout(body)
        fields = (
            ("Minimum net ROI %", self.target_edit),
            ("Broker fee % per order", self.broker_edit),
            ("Sales tax %", self.tax_edit),
            ("Minimum ISK / unit", self.min_profit_edit),
            ("Minimum volume at best order", self.min_volume_edit),
            ("Pause between sweeps (sec)", self.interval_edit),
        )
        for label_text, variable in fields:
            row = QHBoxLayout()
            row.addWidget(QLabel(label_text))
            row.addStretch()
            variable.setMaximumWidth(180)
            row.addWidget(variable)
            body_layout.addLayout(row)
        body_layout.addWidget(self.adjacent_check)
        popup_layout.addWidget(body)
        footer = QHBoxLayout()
        footer.addStretch()
        cancel = QPushButton("Cancel")
        apply = QPushButton("Apply & start")
        cancel.clicked.connect(popup.close)
        apply.clicked.connect(lambda: (popup.close(), self.start_scan()))
        footer.addWidget(cancel)
        footer.addWidget(apply)
        popup_layout.addLayout(footer)
        self._settings_popup = popup
        popup.open()

    def _open_category_popup(self) -> None:
        if self._category_popup is not None and self._category_popup.isVisible():
            self._category_popup.raise_()
            self._category_popup.activateWindow()
            return

        popup = QDialog(self.root)
        popup.setWindowTitle("Item categories")
        popup.resize(460, 520)
        layout = QVBoxLayout(popup)
        header = QLabel("Show item categories")
        header.setStyleSheet("font-size: 15px; font-weight: 400;")
        layout.addWidget(header)
        status = QLabel("Resolving candidate categories…")
        status.setWordWrap(True)
        layout.addWidget(status)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        category_frame = QWidget()
        category_layout = QVBoxLayout(category_frame)
        category_layout.setAlignment(Qt.AlignTop)
        scroll.setWidget(category_frame)
        layout.addWidget(scroll)
        popup.status_label = status
        popup.category_frame = category_frame
        popup.category_layout = category_layout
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

    def _start_icon_loading(self, type_ids: list[int]) -> None:
        missing = [str(type_id) for type_id in type_ids if str(type_id) not in self._icon_images]
        if not missing:
            return
        self._icon_job_token += 1
        token = self._icon_job_token
        threading.Thread(
            target=self._icon_worker,
            args=(missing, token),
            daemon=True,
        ).start()

    def _icon_worker(self, type_ids: list[str], token: int) -> None:
        try:
            self._icon_cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

        def fetch_icon(type_id: str) -> tuple[str, str] | None:
            try:
                cache_path = self._icon_cache_dir / f"{type_id}.png"
                if cache_path.is_file():
                    if cache_path.stat().st_size == 0:
                        cache_path.unlink()
                    else:
                        return type_id, str(cache_path)
                if not cache_path.is_file():
                    url = f"https://images.evetech.net/types/{type_id}/icon?size=32"
                    request = urllib.request.Request(
                        url,
                        headers={"User-Agent": USER_AGENT},
                    )
                    with urllib.request.urlopen(request, timeout=15) as response:
                        data = response.read()
                    temporary = cache_path.with_suffix(".tmp")
                    temporary.write_bytes(data)
                    temporary.replace(cache_path)
                if not data:
                    return None
                return type_id, str(cache_path)
            except (OSError, urllib.error.URLError, TimeoutError):
                return None

        with ThreadPoolExecutor(
            max_workers=8,
            thread_name_prefix="eve-item-icon",
        ) as executor:
            futures = [executor.submit(fetch_icon, type_id) for type_id in type_ids]
            for future in as_completed(futures):
                result = future.result()
                if result is not None:
                    self.events.put(("icons_ready", (token, result)))

    def _populate_category_popup(self) -> None:
        popup = self._category_popup
        if popup is None or not popup.isVisible():
            return
        layout = popup.category_layout
        while layout.count():
            item = layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        for category in sorted(self.category_checks):
            var = self.category_checks[category]
            var.toggled.connect(lambda _checked, _category=category: self._category_changed())
            layout.addWidget(var)
        popup.status_label.setText(
            f"{len(self.category_enabled)} categories · "
            f"{len(self._candidate_type_ids)} matching item types"
        )

    def _read_settings(self) -> tuple[dict[str, float], int]:
        settings = {
            "target_pct": float(self.target_edit.text()),
            "broker_pct": float(self.broker_edit.text()),
            "sales_tax_pct": float(self.tax_edit.text()),
            "min_profit": float(self.min_profit_edit.text()),
            "min_volume": float(self.min_volume_edit.text()),
        }
        if any(value < 0 for value in settings.values()):
            raise ValueError("Criteria and fee values must be non-negative.")
        if any(not math.isfinite(value) for value in settings.values()):
            raise ValueError("Criteria and fee values must be valid numbers.")
        if settings["broker_pct"] + settings["sales_tax_pct"] >= 100:
            raise ValueError("Broker fee plus sales tax must be less than 100%.")
        interval = float(self.interval_edit.text())
        if not math.isfinite(interval):
            raise ValueError("Sweep pause must be a valid number.")
        pause = max(10, int(interval))
        return settings, pause

    def start_scan(self) -> None:
        if self.scan_thread and self.scan_thread.is_alive():
            # Applying criteria restarts the sweep so the worker uses the new values.
            self.stop_event.set()
            self.progress_label.setText("Stopping current request; new criteria will apply when it finishes…")
            self._restart_after_stop = True
            return
        try:
            settings, pause = self._read_settings()
        except ValueError as error:
            QMessageBox.critical(self.root, "Invalid criteria", str(error))
            return
        self.stop_event.clear()
        self._restart_after_stop = False
        self._include_adjacent = self.adjacent_check.isChecked()
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.progress_label.setText("Fetching paginated The Forge orders…")
        self.scan_thread = threading.Thread(
            target=self._scan_worker,
            args=(settings, pause),
            daemon=True,
        )
        self.scan_thread.start()

    def stop_scan(self) -> None:
        self.stop_event.set()
        self._restart_after_stop = False
        self.progress_label.setText("Stopping after the current ESI request…")
        self.stop_button.setEnabled(False)

    def _scan_worker(
        self,
        settings: dict[str, float],
        pause: int,
    ) -> None:
        while not self.stop_event.is_set():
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
                            page,
                            total,
                            self.client.get_metrics(),
                        ))
                    ),
                    include_adjacent=self._include_adjacent,
                )
                if snapshots is not None and not self.stop_event.is_set():
                    self.events.put(("evaluation_progress", (len(snapshots),)))
                    for type_id, snapshot in snapshots.items():
                        competition = self._outbid_status(type_id, snapshot)
                        opportunity = evaluate_net_spread(
                            snapshot,
                            settings,
                            competition,
                        )
                        if opportunity.meets_target:
                            candidates.append((type_id, snapshot, opportunity))
                    candidates.sort(
                        key=lambda candidate: candidate[2].strategy_score,
                        reverse=True,
                    )

                    try:
                        names = self.client.resolve_type_names(
                            [type_id for type_id, _, _ in candidates]
                        )
                    except Exception as error:
                        errors += 1
                        error_samples.append(f"Item-name lookup: {error}")
                    categories: dict[int, str] = {}
                    if candidates and not self.stop_event.is_set():
                        try:
                            categories = self.client.resolve_market_categories(
                                [type_id for type_id, _, _ in candidates]
                            )
                        except Exception as error:
                            errors += 1
                            error_samples.append(f"Item-category lookup: {error}")
                    if not self.stop_event.is_set():
                        self.events.put(("scan_results", (candidates, names, categories)))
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
                    "sweep_done",
                    (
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
                    page, total, metrics = payload
                    network_mib = metrics["network_bytes"] / (1024 * 1024)
                    self.progress_label.setText(
                        f"Market sweep · page {page:,}/{total:,}"
                    )
                    self._update_market_status(
                        f"Updating Jita market data · page {page:,}/{total:,}",
                        (
                            f"{network_mib:.1f} MiB · "
                            f"{int(metrics['http_requests']):,} requests"
                        ),
                    )
                elif kind == "evaluation_progress":
                    count = payload[0]
                    self.progress_label.setText(f"Evaluating {count:,} item types")
                    self._update_market_status(
                        f"Updating Jita market data · evaluating {count:,} types",
                        "Processing market results",
                    )
                elif kind == "scan_results":
                    candidates, names, categories = payload
                    self._candidate_rows = []
                    self._candidate_competition = {}
                    self._candidate_type_ids = [type_id for type_id, _, _ in candidates]
                    if candidates:
                        observed_at = max(snapshot.observed_at for _, snapshot, _ in candidates)
                        self._update_market_status(
                            f"Last updated: {time.strftime('%H:%M:%S', time.localtime(observed_at))}",
                        )
                    if self._candidate_type_ids:
                        self.category_button.setEnabled(True)
                    else:
                        self.category_button.setEnabled(False)
                    for type_id, snapshot, opportunity in candidates:
                        competition = self._outbid_status(type_id, snapshot)
                        self._candidate_competition[str(type_id)] = competition
                        values = (
                            names.get(type_id, f"Type {type_id}"),
                            opportunity.recommendation,
                            f"{opportunity.strategy_score:.0f}",
                            f"{opportunity.net_roi_pct:.2f}%" if opportunity.net_roi_pct is not None else "—",
                            (
                                f"{opportunity.estimated_profit_per_unit:,.2f}"
                                if opportunity.estimated_profit_per_unit is not None
                                else "—"
                            ),
                            f"{snapshot.buy_price:,.2f}" if snapshot.buy_price is not None else "—",
                            f"{snapshot.buy_order_count:,}",
                            f"{snapshot.buy_volume:,}",
                            f"{snapshot.sell_price:,.2f}" if snapshot.sell_price is not None else "—",
                            f"{snapshot.sell_order_count:,}",
                            f"{snapshot.sell_volume:,}",
                            opportunity.market_quality,
                        )
                        self._candidate_rows.append(values + (str(type_id),))
                    self._candidate_rows.sort(
                        key=lambda row: float(row[2]) if row[2] != "—" else -1,
                        reverse=True,
                    )
                    self._apply_categories(categories)
                    self._refresh_candidate_table()
                    self._start_icon_loading(self._candidate_type_ids)
                elif kind == "icons_ready":
                    token, icons = payload
                    if token != self._icon_job_token:
                        continue
                    type_id, icon_path = icons
                    if type_id in self._icon_images:
                        continue
                    try:
                        icon = QPixmap(icon_path).scaled(32, 32, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                        self._icon_images[type_id] = icon
                    except (OSError, RuntimeError):
                        continue
                    for row in range(self.table.rowCount()):
                        first = self.table.item(row, 0)
                        if first is not None and first.data(Qt.UserRole) == type_id:
                            first.setIcon(QIcon(icon))
                elif kind == "categories_ready":
                    token, categories = payload
                    if token != self._category_job_token:
                        continue
                    self._apply_categories(categories)
                    self._populate_category_popup()
                    self._category_changed()
                elif kind == "categories_error":
                    token, error = payload
                    if token != self._category_job_token:
                        continue
                    popup = self._category_popup
                    if popup is not None and popup.isVisible():
                        popup.status_label.setText(f"Category lookup failed: {error}")
                elif kind == "sweep_done":
                    elapsed, errors, metrics, error_samples, type_count, candidate_count = payload
                    detail = f" · {errors} errors" if errors else ""
                    diagnostics = (
                        f"Sweep complete · {elapsed:,} sec · "
                        f"{type_count:,} types · {candidate_count:,} matches · "
                        f"{metrics['network_bytes'] / (1024 * 1024):.1f} MiB · "
                        f"{int(metrics['http_requests']):,} requests"
                        f"{detail}"
                    )
                    self.market_update_label.setText(
                        f"Last updated: {time.strftime('%H:%M:%S', time.localtime())}"
                    )
                    self.market_diagnostics_label.setText(diagnostics)
                    self.progress_label.setText(
                        f"{candidate_count:,} opportunities · Sweep complete"
                    )
                elif kind == "stopped":
                    self.scan_thread = None
                    self.stop_button.setEnabled(False)
                    self.start_button.setEnabled(True)
                    if self._restart_after_stop:
                        self._restart_after_stop = False
                        self.start_scan()
                    else:
                        self.progress_label.setText("Scanning stopped. Start scanning to resume.")
        except queue.Empty:
            pass
        QTimer.singleShot(100, self._process_events)


def main() -> None:
    if not os.environ.get("QT_QPA_PLATFORM"):
        os.environ["QT_QPA_PLATFORM"] = "xcb"

    def qt_message_handler(mode, context, message):
        ignored = (
            "Could not find the Qt platform plugin \"wayland\"",
            "QSettings::value: Empty key passed",
        )
        if any(text in message for text in ignored):
            return
        sys.stderr.write(message + "\n")

    qInstallMessageHandler(qt_message_handler)
    app = QApplication([])
    app.setOrganizationName("hcur")
    app.setOrganizationDomain("local")
    app.setApplicationName("stationtrader")
    app.setApplicationDisplayName("Station Trader")
    apply_oxocarbon_theme(app)
    root = QMainWindow()
    JitaTraderApp(root)
    root.show()
    app.exec_()


if __name__ == "__main__":
    main()
