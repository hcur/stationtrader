# stationtrader

Heavily vibecoded EVE Online station trading app built with Copilot as an experiment with agentic programming.

# how to run

stationtrader comes with a nix-shell file; just navigate to the project's directory and run

    nix-shell
    python3 jita_station_trader.py

# authenticated market positions

The `Market Positions` tab uses EVE SSO and PKCE. Create a public EVE
Developer application with a callback URL of `http://127.0.0.1:8765/callback`,
entering the callback value exactly, with no trailing slash or alternate host,
then press `Authenticate with EVE Online`. On the first login, the tab asks
for the application's Client ID and saves it locally for future use. You can
also set `EVE_ESI_CLIENT_ID` before starting the app:

    EVE_ESI_CLIENT_ID=your-client-id python3 jita_station_trader.py

The tab requests read access for character market orders and wallet balance.
Its refresh token and character ID are stored in
`$XDG_CACHE_HOME/oneshot_evetrader/esi_positions.json` with owner-only file
permissions.

and the GUI will open.
