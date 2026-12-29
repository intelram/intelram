# Going live

The gate is currently **closed**: the backtest check fails because the strategy's expectancy is not reliably above zero. There is no override flag. Follow these steps only if a future strategy version passes.

1. **Paper trade** for at least 30 days with 3 or more closed trades on the version you intend to use.
2. **Test the emergency stop**, then `resume`:
   ```bash
   python -m bot stop --flatten
   ```
3. **Create a separate Coinbase portfolio** holding only the bot's money, at most 50 CAD. The bot never deposits.
4. **Create an API key** in the Coinbase Developer Platform, limited to that portfolio, with **View and Trade only**. Transfer must be off: the bot refuses keys that can transfer. Add an IP allowlist if your address is static.
5. **Save the key file** outside this repository. Use the JSON file Coinbase provides as it is (`name` or `id`, plus `privateKey`).
   ```bash
   chmod 600 /path/to/coinbase_key.json
   ```
   On Windows, restrict the file to your own user in its security settings; the bot cannot check that for you.
6. **Point the bot at it** and review the checklist. This also reads your real fees, minimum sizes and whether each pair is open to your account.
   ```bash
   export COINBASE_KEY_FILE=/path/to/coinbase_key.json
   python -m bot gate
   ```
7. **Authorize.** You must type a full sentence. It applies to that one strategy version and is cleared by any change.
   ```bash
   python -m bot authorize-live
   ```
8. **Fund the ledger once.** This places a real USDC-CAD order. Use `--adopt-usdc` if you already hold USDC.
   ```bash
   python -m bot fund --cad 50
   ```
9. **Start.**
   ```bash
   BOT_MODE=live python -m bot serve
   ```
   With Docker, run the earlier steps through the live compose file so they share its data volume, for example `docker compose -f docker-compose.yml -f docker-compose.live.yml run --rm bot python -m bot gate`, then `up -d`. The key file must be readable by user id 1000.

## If something goes wrong

| Situation | What happens | What you do |
|---|---|---|
| Bot or computer goes offline | Stop and target orders stay on Coinbase | Restart; it reconciles by order id |
| Three API failures in a row | New trades halt | Check Coinbase status, then `resume` |
| Balance does not match the ledger | New trades halt | Compare with Coinbase before `resume` |
| Dashboard unreachable | Trading continues | `python -m bot stop --flatten`, or cancel and sell in Coinbase |
| Key may be exposed | | Delete it in Coinbase first, then stop the bot |

Watch the first entry, its stop order and its exit in the Coinbase app. This path has not been run against a real account.
