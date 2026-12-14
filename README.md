# Live OI Dashboard

A free, self-hosted **options open interest dashboard for the Indian market (NSE)**. It pulls the live option chain, saves every snapshot on your own computer, and shows what Call and Put writers are doing across NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY, NIFTYNXT50 and F&O stocks.

> **Status: early version.** Built and tested with generated sample data. The live NSE connection is written but has not yet been verified against NSE's real responses, and NSE's website API is unofficial and can change. Please open an issue if something breaks.

![Open Interest tab (sample data)](docs/open-interest.png)

## What it does

| Tab | What you get |
|---|---|
| **Open Interest** | Sentiment card, Call vs Put OI change and total OI, PCR donut, a table of OI change for every timeframe (1m to 3h), strike chart with OI / increase / decrease, strike table with buildup tags |
| **Multi OI & Volume** | Pick up to 6 strikes and compare OI, change in OI and volume through the day |
| **Put-Call Ratio** | PCR (OI), change PCR and volume PCR against spot, by expiry |
| **Max Pain** | Max pain strike, payout curve, how it moved through the day |
| **Gamma Exposure** | Call wall, put wall, approximate gamma flip, net gamma by strike |
| **Option Chain** | OI, change in OI, volume, IV and Greeks (Delta, Gamma, Theta, Vega) |

Also: symbol search with recent and starred symbols, live / historical mode, replay of the day, 30-second auto-refresh with a countdown, "Show Lot" and "Put First" chart settings, dark and light themes, and a plain-language guide for each symbol.

![Gamma Exposure (sample data)](docs/gamma-exposure.png)

## Quick start (Windows)

1. Download or clone this repository.
2. Double-click **`START-Live-OI.bat`**. It installs Python through winget if needed, installs the two packages, starts the app and opens your browser.
3. Open `http://127.0.0.1:5000` if the browser doesn't open by itself.

### Any system

```bash
pip install -r requirements.txt
python app.py              # live NSE data
python app.py --demo       # generated data, works when the market is closed
```

Options: `--interval 30` (seconds between fetches, minimum 30), `--expiries 3` (nearest expiries to track), `--port 5000`.

Keep it running from 9:15 to 15:30 IST. The short timeframes, replay and trend charts are built from the snapshots the app saves itself (`oi_data.db`).

### Share a live link

`START-Share-Link.bat` starts the app and a free Cloudflare quick tunnel and prints a public `trycloudflare.com` link. Anyone with the link can see your dashboard while your computer stays on. Only share it with people you trust.

## How it works

```
NSE option chain (every 30s)  ->  app.py (Flask + SQLite)  ->  dashboard.html (Chart.js)
                                     |
                                     +-- saves each snapshot, computes PCR, max pain, Greeks, gamma
```

- `app.py`: fetches NSE data, stores snapshots, serves the JSON endpoints (`/api/oi`, `/api/pcr`, `/api/maxpain`, `/api/gex`, `/api/chain`, `/api/multi`, `/api/symbols`).
- `dashboard.html`: the whole front end in one file.
- Greeks are calculated with Black-Scholes from the IV that NSE publishes (7% interest rate), so small differences from your broker are normal.
- Gamma exposure assumes market makers are long calls and short puts. This is a common rough assumption, not a fact.

## Limits to know

- NSE data is delayed and NSE may throttle or block frequent requests. Keep the interval at 30 seconds or more.
- SENSEX and BANKEX are BSE indices and are not available from the NSE feed.
- OI is treated as number of lots and multiplied by lot size where needed. Check lot sizes before relying on rupee figures.
- This is a learning and analysis tool. It is **not trading advice**. Options carry a high risk of loss.

## Roadmap

- Verify against live NSE responses and fix any differences
- Optional broker API feed (Upstox, Dhan, Fyers) for a more reliable source
- BSE indices
- Alerts

## Licence

MIT. See [LICENSE](LICENSE).

Built by [Krunal Maheshwari](https://github.com/krunal6649). Inspired by the layout of public OI tools such as StockMojo; this project is independent and not affiliated with them or with NSE.
