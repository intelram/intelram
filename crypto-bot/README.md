# Crypto bot

Automated, long-only spot trading on Coinbase Advanced with a hard cap of 50 CAD. It runs in **paper mode** by default. Live trading is refused in code until the live gate passes. The owner can waive the two evidence checks by typing an explicit acceptance; the account and safety checks cannot be waived.

## Read this first

**The strategy's edge is not proven, so live trading is locked unless you explicitly accept that.**

| Test (net of 0.60% maker / 1.20% taker fees, spread, slippage) | Return | Worst drop | Trades | Average per trade |
|---|---|---|---|---|
| Tuning data, Aug 2018 to Dec 2022 | +21.8% | −3.8% | 24 | +0.84R |
| **Unseen data, Jan 2023 to Dec 2026** | **+2.9%** | −6.5% | 31 | +0.10R (90% interval −0.26 to +0.48) |
| Walk-forward, re-tuned yearly, 2020 to 2026 | +19.3% | −15.2% | 79 | +0.22R (90% interval −0.07 to +0.54) |
| Holding BTC, Jan 2023 to Dec 2026 | +196% | −66% | 1 | |

R is the amount risked per trade (1% of equity, about 0.50 CAD).

- On 50 CAD, +2.9% over four years is about **1.43 CAD**. The interval includes zero, so it could be luck.
- Only 19 of the 64 tested configurations made money on the unseen data.
- Gains came from bull markets (+32.9%). It lost a little in bear (−2.4%) and sideways (−3.4%) markets.
- Risking 1% with stops 10% or more away means positions of only a few dollars. Most of the capital stays in USDC.
- Coins were chosen from those listed today, which flatters any backtest (survivorship bias).
- Electricity or hosting will probably cost more than the bot earns at this size.

## Facts that shaped the design

- **Coinbase has one CAD market: USDC-CAD.** There is no BTC-CAD. Capital is converted to USDC once, then the bot trades `*-USDC` pairs. That costs about 0.30 CAD at assumed fees and leaves you exposed to USD/CAD.
- **Entry-tier fees make short-term trading unworkable.** Published figures range from 0.50/0.90% to 0.60/1.20% maker/taker. Paper mode assumes the higher; live mode reads your real tier.
- **Machine learning was tested and rejected.** Logistic regression, random forest and gradient boosting scored 0.47 to 0.48 AUC out of sample (0.50 is a coin flip). A return forecast had no useful correlation. XGBoost and LightGBM were not run separately; they are the same model family as gradient boosting.
- **The Fear and Greed filter lowered returns** at every threshold tested, so it is displayed but not traded on. News can block a trade, never cause one, because no free history exists to validate it.

## Install

Needs Python 3.12+ and Node 22+, or Docker.

```bash
docker compose up -d --build
```

Or without Docker (on Windows use `.venv\Scripts\activate`):

```bash
cd frontend && npm ci && npm run build && cd ../backend
python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
python -m bot serve
```

Open http://127.0.0.1:8000. The emergency stop asks for the token stored in `control_token` in the data folder:

```bash
docker compose exec bot cat /data/control_token
```

Run the tests from `backend`:

```bash
python -m pytest -q
```

## Commands

Run as `python -m bot <command>` (in Docker: `docker compose exec bot python -m bot <command>`).

| Command | Purpose |
|---|---|
| `serve` | Run the engine and dashboard |
| `status`, `gate` | Account state; live-trading checklist |
| `stop [--flatten]` | Halt entries; optionally sell the position |
| `resume` | Clear halts after investigating |
| `research [--refresh]` | Re-run validation. Registers a candidate, never deploys it |
| `strategies`, `activate <version>` | List, promote or roll back. Clears live authorization |
| `authorize-live [--accept-unproven]`, `revoke-live`, `fund` | See [docs/LIVE.md](docs/LIVE.md) |

## How it works

```
public APIs -> data/aggregator -> indicators -> strategy -> costs -> risk -> engine -> broker
                                                                               |     (paper | coinbase)
                                                       React dashboard <- api <- SQLite -> evaluate
```

| Module (`backend/bot`) | Role |
|---|---|
| `data/http.py`, `providers.py` | Host allowlist, throttling, caching, circuit breakers, validated parsing |
| `data/aggregator.py` | WebSocket prices with REST fallback. Before a trade: fresh book, spread, depth, agreement with independent prices, USDC peg |
| `indicators.py` | RSI, MACD, EMA 9/21, SMA 50/200, Bollinger, ATR, VWAP, volume, support/resistance, condition detection |
| `strategy/technical.py` | Four rule sets. Active: a 20-day breakout, only when the coin and BTC are above their 200-day averages |
| `strategy/ml.py`, `sentiment.py` | ML study (not deployed); headline scoring and news veto |
| `costs.py` | Sizes from stop distance plus all costs; refuses if net reward/risk is under 1.5 or the minimum order breaks the risk limit |
| `risk.py` | Daily loss lock, 20% drawdown halt, API-failure halt, one position, two entries a day, capital cap |
| `engine.py` | One state machine for paper and live: entry, partial fills, stop and target, trailing, exit, reconciliation |
| `broker/coinbase.py` | Official SDK. Spot orders and reads only; it contains no transfer or withdrawal code |
| `backtest.py`, `research.py` | Same sizing code as live, holdout, walk-forward, cost stress |
| `evaluate.py`, `gate.py` | Trade reviews, versioned strategies, live gate |

Signals are recalculated every 6 hours, positions are checked about every 5 seconds. "Technical confirmations" count agreeing indicators; they are not a probability of profit.

## Data sources

Checked 29 December 2026 from a US server. Review each provider's terms for your own use.

| Source | Use | Status |
|---|---|---|
| Coinbase REST, WebSocket | Prices, books, candles | No key |
| Kraken | Independent price check | No key |
| CoinGecko | Price check, market cap, dominance | No key, strict limits; attribution shown |
| Alternative.me, DefiLlama, Bank of Canada, Blockchain.com | Context display | No key. Blockchain.com's stats endpoint failed, so only its ticker is used |
| CoinDesk, Cointelegraph, Decrypt, Federal Reserve RSS | News veto, context | No key |
| Binance | Optional price check | **Off.** Main API returned HTTP 451 (region blocked) and Binance does not serve Canada |
| CoinCap, CryptoCompare | Not integrated | Both returned 401: an API key is now required |

## Security

- The dashboard binds to localhost, checks Host and Origin, and its only write action is the emergency stop.
- Keys come from a private file outside the repo and are never logged, stored in the database or sent to the browser.
- The data folder holds no secrets except the emergency-stop token.
- The container runs non-root with a read-only filesystem and no capabilities.

## Limits

- Not tested against a real Coinbase account. The adapter is checked against the official SDK's signatures and simulated failures only.
- Paper fills assume a trade through your price; real fills can be worse.
- Coinbase stops can fill below the stop price in a fast market, so a loss can exceed 1%, and the 1 CAD daily limit stops new trades rather than guaranteeing a maximum loss.
- Crypto sales are taxable events in Canada. The trades table has the records you need.

This is software, not financial advice.
