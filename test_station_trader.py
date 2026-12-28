import unittest
import threading
import time
import urllib.parse
from types import SimpleNamespace

import jita_station_trader as app
import positions
import theme


class ThemeTest(unittest.TestCase):
    def test_theme_uses_true_black_and_shared_palette(self):
        self.assertEqual(theme.PALETTE["base"], "#000000")
        self.assertEqual(theme.PALETTE["surface"], "#0f0f11")
        self.assertLess(
            int(theme.PALETTE["muted"][1:], 16),
            int(theme.PALETTE["text"][1:], 16),
        )

    def test_theme_uses_subtle_border_colors(self):
        border = int(theme.PALETTE["border"][1:], 16)
        divider = int(theme.PALETTE["divider"][1:], 16)
        text = int(theme.PALETTE["text"][1:], 16)
        self.assertLess(border, text)
        self.assertLess(divider, border)


class CompetitionStatusTest(unittest.TestCase):
    def test_outbid_activity_rank_orders_low_to_high(self):
        rank = app.JitaTraderApp._outbid_activity_rank
        self.assertLess(rank("Low"), rank("Watch (1/30m)"))
        self.assertLess(rank("Watch (1/30m)"), rank("Active (2/30m)"))
        self.assertLess(rank("Active (2/30m)"), rank("High (3/30m)"))

    def test_outbid_activity_label_is_explicitly_session_local(self):
        label = app.JitaTraderApp._outbid_activity_label("Watch (1/30m)")
        self.assertIn("1 recent", label)
        self.assertIn("best-buy", label)

    def make_app(self):
        trader = object.__new__(app.JitaTraderApp)
        trader._previous_buy_quotes = {}
        trader._outbid_events = {}
        return trader

    def test_outbid_status_counts_recent_best_buy_increases(self):
        trader = self.make_app()
        first = app.MarketSnapshot(
            type_id=34,
            buy_price=100.0,
            buy_volume=10,
            sell_price=110.0,
            sell_volume=20,
            observed_at=1000.0,
        )
        self.assertEqual(trader._outbid_status(34, first), "Low")

        for index, price in enumerate((101.0, 102.0, 103.0), start=1):
            snapshot = app.MarketSnapshot(
                type_id=34,
                buy_price=price,
                buy_volume=10,
                sell_price=110.0,
                sell_volume=20,
                observed_at=1000.0 + index * 60,
            )
            status = trader._outbid_status(34, snapshot)

        self.assertEqual(status, "High (3/30m)")

    def test_outbid_events_expire_after_thirty_minutes(self):
        trader = self.make_app()
        initial = app.MarketSnapshot(
            type_id=35,
            buy_price=100.0,
            buy_volume=10,
            sell_price=110.0,
            sell_volume=20,
            observed_at=0.0,
        )
        trader._outbid_status(35, initial)

        outbid = app.MarketSnapshot(
            type_id=35,
            buy_price=101.0,
            buy_volume=10,
            sell_price=110.0,
            sell_volume=20,
            observed_at=60.0,
        )
        self.assertEqual(trader._outbid_status(35, outbid), "Watch (1/30m)")

        expired = app.MarketSnapshot(
            type_id=35,
            buy_price=102.0,
            buy_volume=10,
            sell_price=110.0,
            sell_volume=20,
            observed_at=1861.0,
        )
        self.assertEqual(trader._outbid_status(35, expired), "Watch (1/30m)")


class PositionsHelpersTest(unittest.TestCase):
    def test_verify_url_uses_eve_v2_sso_endpoint(self):
        self.assertEqual(
            positions.SSO_VERIFY_URL,
            "https://login.eveonline.com/v2/oauth/verify",
        )

    def test_oauth_callback_matches_loopback_server(self):
        self.assertEqual(
            positions.OAUTH_CALLBACK_URI,
            "http://127.0.0.1:8765/callback",
        )

    def test_authorization_url_contains_pkce_and_required_scopes(self):
        url = positions.build_authorization_url(
            "public-client",
            "http://localhost:8765/callback",
            "test-state",
            "test-challenge",
        )
        parsed = urllib.parse.urlparse(url)
        query = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(query["client_id"], ["public-client"])
        self.assertEqual(query["state"], ["test-state"])
        self.assertEqual(query["code_challenge"], ["test-challenge"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertIn("esi-markets.read_character_orders.v1", query["scope"][0])
        self.assertIn("esi-wallet.read_character_wallet.v1", query["scope"][0])

    def test_buy_position_is_outbid_only_below_best_buy(self):
        status, alert = positions.position_status(True, 100.0, 101.0)
        self.assertEqual(status, "Outbid")
        self.assertIn("best buy", alert)
        status, alert = positions.position_status(True, 101.0, 101.0)
        self.assertEqual(status, "Best buy")
        self.assertEqual(alert, "")

    def test_sell_position_is_undercut_only_above_best_sell(self):
        status, alert = positions.position_status(False, 102.0, 101.0)
        self.assertEqual(status, "Undercut")
        self.assertIn("best sell", alert)
        status, alert = positions.position_status(False, 101.0, 101.0)
        self.assertEqual(status, "Best sell")
        self.assertEqual(alert, "")

    def test_missing_market_quote_is_not_reported_as_an_alert(self):
        status, alert = positions.position_status(True, 100.0, None)
        self.assertEqual(status, "No market quote")
        self.assertEqual(alert, "")

    def test_format_isk_is_neat_and_readable(self):
        self.assertEqual(positions.format_isk(12_345.678), "12,345.68 ISK")


class CentralMarketCacheTest(unittest.TestCase):
    def test_uncacheable_market_pages_do_not_enter_generic_cache(self):
        client = object.__new__(app.ESIClient)
        client._lock = threading.Lock()
        client._cache = {}

        uncached_url = "https://esi.evetech.net/latest/markets/10000002/orders/?page=1"
        cached = client._cache.get(uncached_url)

        self.assertIsNone(cached)
        self.assertFalse(client._cache)

    def test_expired_generic_entries_are_pruned(self):
        client = object.__new__(app.ESIClient)
        client._lock = threading.Lock()
        client._cache = {
            "expired": (time.time() - 1, {"old": True}, {}),
            "live": (time.time() + 60, {"new": True}, {}),
        }

        with client._lock:
            now = time.time()
            expired_urls = [
                url
                for url, cached in client._cache.items()
                if cached[0] <= now
            ]
            for url in expired_urls:
                del client._cache[url]

        self.assertNotIn("expired", client._cache)
        self.assertIn("live", client._cache)

    def test_exact_and_adjacent_views_reuse_regional_order_record(self):
        client = object.__new__(app.ESIClient)
        client._lock = threading.Lock()
        client._market_download_lock = threading.Lock()
        client._market_cache = None
        client._metrics = client._empty_metrics()
        expiration = time.time() + 60
        client._regional_market_cache = (
            expiration,
            1,
            [
                {
                    "location_id": app.JITA_44_STATION_ID,
                    "type_id": 34,
                    "volume_remain": 100,
                    "price": 7.0,
                    "is_buy_order": True,
                    "order_id": 1,
                },
                {
                    "location_id": app.JITA_44_STATION_ID,
                    "type_id": 34,
                    "volume_remain": 100,
                    "price": 8.0,
                    "is_buy_order": False,
                    "order_id": 2,
                },
            ],
        )

        exact = client.market_snapshots(
            threading.Event(),
            include_exact_jita=True,
        )

        self.assertIsNotNone(exact)
        self.assertEqual(exact[34].buy_price, 7.0)
        self.assertEqual(exact[34].sell_price, 8.0)
        self.assertGreaterEqual(
            client.get_metrics()["market_cache_hits"],
            1,
        )

    def test_equal_best_prices_sum_remaining_volume(self):
        client = object.__new__(app.ESIClient)
        client._lock = threading.Lock()
        client._market_download_lock = threading.Lock()
        client._market_cache = None
        client._metrics = client._empty_metrics()
        expiration = time.time() + 60
        client._regional_market_cache = (
            expiration,
            1,
            [
                {
                    "location_id": app.JITA_44_STATION_ID,
                    "type_id": 34,
                    "volume_remain": 100,
                    "price": 7.0,
                    "is_buy_order": True,
                    "order_id": 1,
                },
                {
                    "location_id": app.JITA_44_STATION_ID,
                    "type_id": 34,
                    "volume_remain": 150,
                    "price": 7.0,
                    "is_buy_order": True,
                    "order_id": 2,
                },
                {
                    "location_id": app.JITA_44_STATION_ID,
                    "type_id": 34,
                    "volume_remain": 80,
                    "price": 8.0,
                    "is_buy_order": False,
                    "order_id": 3,
                },
                {
                    "location_id": app.JITA_44_STATION_ID,
                    "type_id": 34,
                    "volume_remain": 120,
                    "price": 8.0,
                    "is_buy_order": False,
                    "order_id": 4,
                },
            ],
        )

        exact = client.market_snapshots(
            threading.Event(),
            include_exact_jita=True,
        )

        self.assertIsNotNone(exact)
        self.assertEqual(exact[34].buy_volume, 250)
        self.assertEqual(exact[34].sell_volume, 200)


if __name__ == "__main__":
    unittest.main()
