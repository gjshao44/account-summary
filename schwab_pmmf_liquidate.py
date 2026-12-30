"""
Phase 2/3: from the first NYSE trading day of each configured quarter-start
month (Jan/Apr/Jul/Oct by default) through day `liquidate_last_day` (the
4th by default -- the user's quarterly transfer to Fidelity pulls the cash
on the 5th), sell the sweep ETF (sweep_symbol) back to cash in every
Role=sweep_target or Role=liquidate_only account with TradingEnabled=true.

How much is sold depends on the account's CashTarget column in
schwab_accounts.csv:
  - blank: sell the whole position.
  - a dollar amount N: sell just enough that the account's cash reaches N,
    counting the cash already there (nothing is sold if cash is already >= N).
    If the position is too small to reach N, all of it is sold and the
    shortfall is reported (the cron driver emails it).

Each cron run retries any account whose sell hasn't FILLED yet this quarter
(laptop off, crash, rejected order...), so one missed run doesn't skip the
whole quarter. Failures still email via schwab_cron_driver.py.

Uses pandas_market_calendars for the NYSE holiday calendar rather than a
hand-rolled holiday list, since "first trading day of the month" is wrong
if it naively assumes the 1st is always a trading day (e.g. Jan 1 is always
a market holiday).
"""
import math
from datetime import date, datetime

import pandas_market_calendars as mcal

from schwab_client import (
    load_automation_config, load_state, save_state,
    get_liquidation_accounts, get_cash_target, get_position_quantity,
    get_cash_balance, get_quote, place_equity_order,
    TERMINAL_ORDER_STATUSES,
)

_NYSE = mcal.get_calendar('NYSE')

# A market sell fills at the bid, a little under the last price used to size
# it, so size the sell as if the price were 0.2% lower to still reach the target.
PRICE_CUSHION = 0.998


def compute_liquidation_order(client, account_hash, symbol, cash_target):
    """How many shares to sell: all of them when cash_target is None, else just
    enough (whole shares, rounded up) to bring cash up to cash_target."""
    held = math.floor(get_position_quantity(client, account_hash, symbol))
    if cash_target is None:
        return {"shares": held, "held_shares": held, "cash_target": None}

    cash = get_cash_balance(client, account_hash)
    needed = cash_target - cash
    calc = {"held_shares": held, "cash_target": cash_target, "cash_balance": cash}
    if needed <= 0:
        return {**calc, "shares": 0, "cash_needed": 0.0}

    price = get_quote(client, symbol)
    wanted = math.ceil(needed / (price * PRICE_CUSHION)) if price > 0 else held
    shares = min(held, wanted)
    calc.update({"shares": shares, "price": price, "cash_needed": needed})
    if wanted > held:
        calc["shortfall"] = round(needed - held * price, 2)
    return calc


def _quarter_label(today):
    return f"{today.year}-Q{(today.month - 1) // 3 + 1}"


def is_in_liquidation_window(today, cfg=None):
    """True on any NYSE trading day from the 1st through liquidate_last_day
    of a liquidation month."""
    cfg = cfg or load_automation_config()
    if today.month not in cfg['liquidate_months'] or today.day > cfg['liquidate_last_day']:
        return False
    return len(_NYSE.valid_days(start_date=today.isoformat(), end_date=today.isoformat())) > 0


def _has_open_sell(client, account_hash, symbol, today):
    """Guards against stacking a second sell on top of one still working
    from an earlier run today."""
    resp = client.get_orders_for_account(
        account_hash, from_entered_datetime=datetime.combine(today, datetime.min.time()))
    resp.raise_for_status()
    for o in resp.json():
        leg = o['orderLegCollection'][0]
        if (leg['instrument'].get('symbol') == symbol and leg['instruction'] == 'SELL'
                and o.get('status') not in TERMINAL_ORDER_STATUSES):
            return True
    return False


def run_liquidation(client=None, today=None):
    cfg = load_automation_config()
    today = today or date.today()
    state = load_state()
    quarter = _quarter_label(today)

    if not cfg['automation_enabled']:
        return {"status": "SKIPPED", "reason": "automation_enabled is false"}
    if not is_in_liquidation_window(today, cfg):
        return {"status": "SKIPPED", "reason": f"{today} is not in a quarterly liquidation window"}

    # Carry over this quarter's progress; a new quarter starts fresh.
    last = state.get('last_liquidation') or {}
    if last.get('quarter') != quarter or last.get('dry_run') != cfg['dry_run']:
        last = {"quarter": quarter, "dry_run": cfg['dry_run'], "done_accounts": [], "results": {}}
    done = set(last.get('done_accounts', []))

    pending = {n: r for n, r in get_liquidation_accounts().items() if n not in done}
    if not pending:
        return {"status": "SKIPPED", "reason": f"{quarter} already liquidated"}

    from schwab_client import get_client
    client = client or get_client()

    symbol = cfg['sweep_symbol']
    results = {}
    for canonical_name, row in pending.items():
        if not cfg['dry_run'] and _has_open_sell(client, row['HashValue'], symbol, today):
            results[canonical_name] = {"status": "SKIPPED", "reason": "an earlier sell is still open"}
            continue
        order_calc = compute_liquidation_order(client, row['HashValue'], symbol, get_cash_target(row))
        result = place_equity_order(
            client, row['HashValue'], symbol, order_calc['shares'], 'SELL', dry_run=cfg['dry_run']
        )
        result.update(order_calc)
        results[canonical_name] = result
        # Done = nothing left to sell, a dry run, or a live sell that FILLED.
        # Anything else (rejected, still working) is retried next run.
        if result['status'] != 'LIVE' or result.get('order_status') == 'FILLED':
            done.add(canonical_name)

    last.update({"date": today.isoformat(), "done_accounts": sorted(done)})
    last['results'].update(results)
    state['last_liquidation'] = last
    save_state(state)
    return {"status": "OK", "results": results}


if __name__ == "__main__":
    print(run_liquidation())
