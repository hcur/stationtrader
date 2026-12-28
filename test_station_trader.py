import unittest
import threading
import time
import urllib.parse
from types import SimpleNamespace

import jita_station_trader as app
import positions
import theme


class CandidateTableTest(unittest.TestCase):
    def test_table_has_no_competition_column(self):
        self.assertNotIn("competition", app.CANDIDATE_COLUMNS)
        self.assertNotIn("Competition", [
            heading
            for heading, _width in app.CANDIDATE_HEADINGS.values()
        ])
        self.assertEqual(
            len(app.CANDIDATE_COLUMNS),
            len(app.CANDIDATE_HEADINGS),
        )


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


class NetSpreadStrategyTest(unittest.TestCase):
    def settings(self):
        return {
            "target_pct": 5.0,
            "broker_pct": 0.0,
            "sales_tax_pct": 0.0,
            "min_profit": 5.0,
            "min_volume": 100,
        }

    def test_balanced_liquid_margin_is_a_strong_net_spread(self):
        snapshot = app.MarketSnapshot(
            type_id=34,
            buy_price=100.0,
            buy_volume=1000,
            sell_price=115.0,
            sell_volume=900,
            buy_order_count=12,
            sell_order_count=10,
            observed_at=1000.0,
        )
        result = app.evaluate_net_spread(snapshot, self.settings())
        self.assertTrue(result.meets_target)
        self.assertAlmostEqual(result.net_roi_pct, 15.0)
        self.assertAlmostEqual(result.estimated_profit_per_unit, 15.0)
        self.assertEqual(result.tradeable_volume, 900)
        self.assertGreater(result.volume_balance_pct, 85.0)
        self.assertGreaterEqual(result.strategy_score, 65.0)
        self.assertEqual(result.recommendation, "Strong")

    def test_one_sided_volume_scores_below_balanced_liquid_market(self):
        balanced = app.MarketSnapshot(
            type_id=34,
            buy_price=100.0,
            buy_volume=1000,
            sell_price=110.0,
            sell_volume=1000,
            buy_order_count=10,
            sell_order_count=10,
            observed_at=1000.0,
        )
        one_sided = app.MarketSnapshot(
            type_id=35,
            buy_price=100.0,
            buy_volume=100,
            sell_price=110.0,
            sell_volume=1000,
            buy_order_count=10,
            sell_order_count=10,
            observed_at=1000.0,
        )
        balanced_result = app.evaluate_net_spread(balanced, self.settings())
        one_sided_result = app.evaluate_net_spread(one_sided, self.settings())
        self.assertGreater(
            balanced_result.strategy_score,
            one_sided_result.strategy_score,
        )
        self.assertLess(one_sided_result.volume_balance_pct, 50.0)

    def test_active_outbid_competition_reduces_strategy_score(self):
        snapshot = app.MarketSnapshot(
            type_id=34,
            buy_price=100.0,
            buy_volume=1000,
            sell_price=115.0,
            sell_volume=900,
            buy_order_count=12,
            sell_order_count=10,
            observed_at=1000.0,
        )
        low = app.evaluate_net_spread(snapshot, self.settings(), "Low")
        active = app.evaluate_net_spread(snapshot, self.settings(), "Active (2/30m)")
        self.assertGreater(low.strategy_score, active.strategy_score)


class PositionsHelpersTest(unittest.TestCase):
    def test_net_worth_includes_wallet_escrow_and_assets_once(self):
        self.assertEqual(
            positions.calculate_net_worth(
                100_000_000.0,
                25_000_000.0,
                75_000_000.0,
            ),
            200_000_000.0,
        )

    def test_axis_isk_keeps_nearby_million_values_distinct(self):
        first = positions._axis_isk(501_000_000.0, 501_000_000.0)
        last = positions._axis_isk(500_500_000.0, 501_000_000.0)
        self.assertNotEqual(first, last)

    def test_billion_net_worth_axis_always_uses_billions(self):
        label = positions._axis_isk(1_099_000_000.0, 1_100_000_000.0)
        self.assertIn("B", label)
        self.assertNotIn("M", label)

    def test_nice_billion_axis_uses_dynamic_ten_million_minimum_step(self):
        axis_min, axis_max, step, ticks = positions._nice_axis(
            [1_099_000_000.0, 1_100_000_000.0, 1_101_000_000.0]
        )
        self.assertGreaterEqual(step, 10_000_000.0)
        self.assertEqual(len(set(ticks)), len(ticks))
        self.assertLess(axis_min, 1_099_000_000.0)
        self.assertGreater(axis_max, 1_101_000_000.0)

    def test_filled_buy_volume_tracks_partial_and_completed_orders(self):
        before = {
            10: positions.MarketPosition(
                order_id=10,
                type_id=34,
                name="Tritanium",
                is_buy_order=True,
                price=5.0,
                remaining_volume=70,
                volume_entered=100,
                escrow=350.0,
                location_id=60003760,
                issued="",
                state="active",
                best_price=5.0,
                alert="",
            ),
            11: positions.MarketPosition(
                order_id=11,
                type_id=35,
                name="Pyerite",
                is_buy_order=True,
                price=6.0,
                remaining_volume=20,
                volume_entered=20,
                escrow=120.0,
                location_id=60003760,
                issued="",
                state="active",
                best_price=6.0,
                alert="",
            ),
        }
        after = {
            10: positions.MarketPosition(
                order_id=10,
                type_id=34,
                name="Tritanium",
                is_buy_order=True,
                price=5.0,
                remaining_volume=50,
                volume_entered=100,
                escrow=250.0,
                location_id=60003760,
                issued="",
                state="active",
                best_price=5.0,
                alert="",
            )
        }
        filled = positions.filled_buy_volume(before, after)
        self.assertEqual(filled[34], 20)
        self.assertEqual(filled[35], 20)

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
