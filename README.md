# Summary
The python scripts handle both portfolio and expense from outside sources, generate a dashboard for summary review. Users only need to download the necessary files in input directories, with some minor config file for mapping in the input. 
## Portfolio data
Under finacial_data/input, take position and income files from schwab (positions are pulled automatically by the Schwab API, see below), supplemented by position file from fidelity, generate a account summary csv file, with account, sumbol, market value, cost basis and estimated annual income. 
## Budget data
Under financial_data/input, take downloaded transaction file from Empower Personal Dashboard (usually YTD), combined with a multi-year Yearly_budget.xlsx spreadsheet, the run will produce a pivot style output with detailed expense, income and transfer organized monthly, update the Yearly_budget.xlsx
## Dashboard
Both outputs are reflected in the common dashboard, with Portfolio and Expense tabs, plus a Schwab Automation tab

# Steps
## Download portoflio data
- Schwab positions: pulled automatically by cron every Tue/Fri (see Schwab automation). Only download by hand, or click "Run Schwab Sync Now" on the dashboard, if you need a fresher file
- Go to schwab income, select next 12 month, and download estimated incomes (the API can't provide this)
- Go to fidelity positions, and download all positions
- Put all csv files under subdirectory financial_data/input
## Download budget data
- Go to Empower personal dashboard transactions, and download all transactions for the year
- Setup a Yearly_budget.xlsx as a multi-year tracking with income and expense tabs
- Setup category_type_mapping.csv for any category you want to map to expense/income/transfer
- Setup budget_category_aiases.csv for any customized category you want to use
- Put all speadsheet files under subdirectory financial_data/input

## Run
```bash
streamlit run dashboard.py
```
go to http://localhost:8501 on your browser, the data is loaded automatically if present in the output directory already, otherwise, manually click the run button for synching brokerage data and/or budget data as needed.

"Sync Brokerage Data" / "Sync All" do NOT call Schwab; they rebuild the summary from the newest files already in financial_data/input.

## Further Analysis
One can also look at the account_summary csv file and *transaction_processed.csv/Yearly_budget.xlsx in the output directory and conduct other excel related activities as needed, such as reading detailed positions, generate pivot table or graphics

# Command-line reference
Each script also has notes at the top of its file. This section is the summary; the dashboard buttons run the same scripts.

| Command | What it does |
|---|---|
| `.venv/bin/python portfolio_backend.py` | Builds `output/Master_Account_Summary_<date>.csv` from the newest positions files. Income for each account comes from the newest `XXXX*_InvestmentIncome_*` file that includes that account, so an account missing from Schwab's latest export (e.g. a new account) is filled from an older or hand-built file. The run prints which file each account's income came from |
| `.venv/bin/python expense_budget_backend.py` | Builds `output/<year>_transactions_processed.xlsx` and an updated `output/Yearly_budget.xlsx` from the Empower transactions file |
| `.venv/bin/python portfolio_history_backend.py` | Regular run: writes this year's column (Ending Value, Cash Flow, Gain, Return) to `output/Portfolio_History.xlsx`, starting from `input/Portfolio_History.xlsx`. Prior years are never changed. Review it, then copy it over the input copy |
| `.venv/bin/python portfolio_history_backend.py --merge NEW OLD1 OLD2 ...` | When accounts are combined: replaces the OLD rows in `input/Portfolio_History.xlsx` with one NEW row holding their sums for every year (backup saved in `financial_data/backup/`). Update `account_mapping.csv` to the NEW name first, then do a regular run. Used in Dec 2026: `--merge Min_and_Guoqing_Joint Guoqing_Invest Min_Invest` |
| `.venv/bin/python portfolio_history_backend.py --seed` | One time only: rebuilds `input/Portfolio_History.xlsx` from `input/summary_investment_eoy.xlsx` (1996-2025). **Overwrites the working copy**, losing the current year's column and any manual cash flow entries |
| `.venv/bin/python schwab_auth_init.py` | Weekly Schwab re-authorization (see below) |
| `.venv/bin/python schwab_account_discovery.py` | Read only: lists the Schwab accounts linked to the API app with their hash values, for filling in `schwab_accounts.csv` when an account is added |
| `.venv/bin/python schwab_cron_driver.py` | What cron runs (see below); safe to run by hand, it acts at most once per day |

Cash flow in Portfolio History: accounts with `CashFlowSource=Auto` in `account_mapping.csv` get it from Empower transactions (categories in `cashflow_categories.csv`; Fidelity core sweeps and ACAT transfers are excluded). `Manual` accounts are never overwritten: type the year's cash flow into the CashFlow sheet of `input/Portfolio_History.xlsx`.

The `stock-calc-*.py` scripts are standalone price/return explorations using Yahoo Finance and are not part of the pipeline.

# Schwab automation
Cron runs `schwab_cron_driver.py` every weekday at :35 past each hour from 6:35 to 12:35 Pacific (`financial_data/config/schwab.cron`). Hourly runs mean a laptop that is asleep for part of the morning still gets a run; every job below is guarded so it only acts once per day. Cron only runs while the laptop and WSL are awake; missed runs are not caught up.

## What each run does
| Job | When | What |
|---|---|---|
| Token check | every run | Emails a warning when the Schwab refresh token is within `warn_token_days` (2) of expiring |
| Positions pull | Tue, Fri (`positions_sync_days`) | Writes `All-Accounts-Positions-<timestamp>.csv` into financial_data/input for all 5 accounts, then deletes older ones, keeping the newest `positions_keep_files` (2: the new file plus the last known good one). If any account comes back empty, no file is written and nothing is deleted. Once per day; retried next hour if it fails. Runs even if the market is closed |
| Cash sweep | Tue, Fri (`sweep_days`), market open | Buys `floor(cash / price)` shares of SGOV (or `sweep_symbol`) in each `sweep_target` account with `TradingEnabled=true` (none at the moment, see below). Skipped from the last day of Dec/Mar/Jun/Sep through day 7 (`sweep_blackout_end_day`) of Jan/Apr/Jul/Oct |
| Quarterly sell | Jan/Apr/Jul/Oct, trading days 1st-4th (`liquidate_last_day`), market open | Sells SGOV (or `sweep_symbol`) in each `sweep_target` or `liquidate_only` account with `TradingEnabled=true`, so cash is ready for the Fidelity transfer on the 6th. With `CashTarget` blank it sells everything; with a dollar amount it sells just enough (whole shares, rounded up) for the account's cash to reach that amount, counting cash already there. If there isn't enough SGOV to reach it, it sells all of it and emails how much it fell short. Retried every run until FILLED |

**Trading is currently off**: `TradingEnabled` is `false` for every account in `schwab_accounts.csv`, so the sweep and quarterly sell place no orders, while the positions pull and token check still run. To turn trading back on, set `TradingEnabled=true` for `Min_and_Guoqing_Joint`.

Trading is skipped on NYSE holidays and outside market hours. Any crash, failed connection or order that isn't FILLED sends one "Schwab automation: action needed" email per day to `alert_email_to`.

## Where things live
- Settings: `financial_data/config/schwab_automation_config.json` (missing keys use the defaults in `schwab_client.py`). `dry_run: true` logs orders without placing them; `automation_enabled: false` turns off everything except the token check, including the positions pull (to stop only trading, set `TradingEnabled=false` in `schwab_accounts.csv` instead)
- Accounts: `financial_data/config/schwab_accounts.csv`. `Role` is one of:
  - `sweep_target`: swept and sold quarterly
  - `liquidate_only`: sold quarterly, never swept (e.g. an IRA you take a quarterly withdrawal from)
  - `sync_only`: only read

  Nothing trades unless `TradingEnabled` is `true`. `CashTarget` (optional, dollars, e.g. `16000`) sets how much cash the quarterly sell raises; blank means sell all
- Don't set `sweep_symbol` to PMMF: Schwab blocks buying it, even by hand (rejected 2026-10-27: "Opening transactions are now restricted for this security")
- What happened last: `financial_data/config/schwab_automation_state.json`, the cron log `financial_data/output/schwab_cron.log`, and the dashboard Schwab Automation tab
- Secrets (git-ignored): `schwab_credentials.json`, `schwab_token.json`, `schwab_notify.json`

## Weekly chore: re-authorize (every 7 days)
Schwab refresh tokens expire after 7 days. When the warning email arrives:
```bash
.venv/bin/python schwab_auth_init.py
```
Log in, tick all 5 accounts, then paste the full `https://127.0.0.1/...` URL quickly (the code expires in about 30 seconds).

## Install / change the cron schedule
```bash
crontab financial_data/config/schwab.cron   # replaces your crontab with this file
crontab -l                                  # check
```
