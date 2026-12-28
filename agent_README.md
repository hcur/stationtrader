# Jita 4-4 Market Opportunity Scanner

A read-only Python/PyQt app that automatically searches for station-trading spread opportunities at **Jita IV - Moon 4 - Caldari Navy Assembly Plant**. It uses CCP's official public ESI REST API and the Nix shell supplies its GUI dependencies.

## Run

Enter the Nix shell so the PyQt/Qt runtime and plugins are available:

```bash
nix-shell
python3 jita_station_trader.py
```

Requires `orjson` in the Python environment (`python3 -m pip install orjson`).

The scanner starts automatically. It fetches The Forge's paginated regional order feed in bulk, aggregates Jita 4-4 orders by item type, and displays only items that meet the configured criteria. Use **Start / apply criteria** to restart the sweep with edited settings, or **Stop scanning** to pause it.

## Criteria

- Minimum net ROI after configured fees
- Minimum estimated ISK profit per unit
- Minimum remaining volume at both the best buy and best sell orders
- Broker fee per order and sales tax
- Pause between completed full-market sweeps

The included `NetSpreadStrategy` estimates returns from buying at the highest current Jita 4-4 buy-order price and selling at the lowest current Jita 4-4 sell-order price. To add another analysis approach, implement the `Strategy` interface (`evaluate(snapshot, settings)`) and register the strategy in `STRATEGIES`.

## Data scope and limits

- ESI exposes regional market orders, not a station-specific order-book endpoint. The app requests The Forge's paginated all-orders feed (without a `type_id` filter), then filters orders to Jita 4-4 and, by default, all NPC stations in the seven systems one jump from Jita. Perimeter is included in that scope. It does not request other regions.
- ESI market history is published only as daily regional aggregates. It does not expose station-level order depth or the current Jita 4-4 order book's historical state. Because of that, the interface does not label these opportunities with historical "competition" scores. Its yellow/red "VOLATILE" flags measure only higher best-buy prices observed in completed app sweeps during the last 30 minutes of the current app session.
- Market pages are downloaded concurrently (up to 24 at a time) and each response requests gzip content encoding. The app discards downloaded page payloads after building compact Jita/adjacent-station summaries. A 426-page benchmark completes in roughly 16 seconds from the app rather than about 46 seconds at four/six workers.
- Results can be filtered from an on-demand, scrollable item-category popup. Category metadata is resolved for candidate matches before the initial table is shown, and filtering categories does not reduce the regional download. Personalization, Skin, Special Edition Assets, Commodity, Blueprint, Apparel, and Ancient Relics categories are excluded initially.
- Candidate items show 16 px EVE item icons from a 32 px cached source. Icons are downloaded in the background and appear individually as soon as they are ready.
- The interface uses a dark Oxocarbon-inspired theme and responsive settings layout.
- The live status line reports the current highest completed page, transferred MiB, and request count. The completed-sweep status reports elapsed time, scoped item count, matches, transferred MiB, request count, and cache hits.
- Market JSON responses request gzip content encoding, reducing the network payload before the response is decompressed and decoded locally.
- ESI returns this feed in pages, so a full sweep still requires multiple requests and downloads regional orders that will be discarded. However, it avoids issuing one order-book request per type. Progress, errors, and current matches are shown in the app.
- ESI's published cache lifetime is honored using `Cache-Control: max-age` or, when ESI sends only `Cache-Control: public`, its `Expires`/`Date` headers. ESI error-limit responses are handled with a pause/retry. The sweep pause cannot make ESI publish fresh data sooner.
- The app reads public market/type-name data only. It does not access wallet or transaction history, authenticate, place orders, or perform any in-game action.

These top-of-book estimates are not guaranteed fills or profit. They do not model order competition, depth beyond the best order, price changes, order duration, available ISK, or character-specific costs beyond the fee inputs. Adjust fees to match your skills and standings, then verify prices in-game before trading. Default fee values are examples, not authoritative rates.
