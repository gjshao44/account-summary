import pandas as pd
import glob
import os
from datetime import datetime
import io
import re

from financial_paths import (
    INPUT_DIR, CONFIG_DIR, OUTPUT_DIR,
    ASSET_ALLOCATION_MAPPING_PATH,
    ensure_dirs,
)

def parse_schwab_multi_account_csv(filepath):
    all_data = []
    current_account = None
    
    with open(filepath, 'r') as f:
        block_lines = []
        for line in f:
            line = line.strip()
            
            unquoted_line = line.strip('"')
            if unquoted_line and '...' in unquoted_line and ',' not in unquoted_line and '"Symbol"' not in line:
                current_account = unquoted_line.split('...')[0].strip()
                continue
            
            if '"Symbol"' in line:
                block_lines = [line]
                continue
                
            if current_account and line.startswith('"'):
                block_lines.append(line)
                
            if not line and block_lines:
                df_block = pd.read_csv(io.StringIO("\n".join(block_lines)))
                df_block['AccountName'] = current_account
                all_data.append(df_block)
                block_lines = []
                
        if block_lines:
            df_block = pd.read_csv(io.StringIO("\n".join(block_lines)))
            df_block['AccountName'] = current_account
            all_data.append(df_block)
            
    return pd.concat(all_data, ignore_index=True)

def parse_fidelity_positions_csv(filepath):
    """
    Parses a Fidelity positions export matching the exact CSV structure provided.
    Enforces index_col=False to prevent column-shifting errors from trailing commas.
    """
    # Enforce index_col=False so columns match up perfectly with their real values
    df = pd.read_csv(filepath, index_col=False)
    
    # Clean up column names right away (remove whitespace, quotes)
    df.columns = df.columns.str.strip().str.replace('"', '').str.replace("'", "")
    
    # Locate the Account Name column dynamically if a casing mismatch occurs
    account_col = next((col for col in df.columns if 'account name' in col.lower()), None)
    
    if not account_col:
        print("Expected an 'Account name' column but found:", df.columns.tolist())
        return pd.DataFrame(columns=['Symbol', 'Description', 'Quantity', 'MarketValue', 'CostBasis', 'AccountName'])

    # Drop explicitly empty rows or footnote rows at the bottom
    df = df.dropna(subset=[account_col])
    df = df[~df[account_col].astype(str).str.contains(r'Total|Notes|\*', case=False, na=False)]
    
    # Target accounts to isolate
    target_accounts = ['min Fidelity', 'fidelity', 'guoqing ira - citi', 'jpmc pension']
    
    def matches_target(acc_name):
        acc_lower = str(acc_name).lower()
        return any(target in acc_lower for target in target_accounts)
        
    # Apply account filtering rules
    df = df[df[account_col].apply(matches_target)].copy()
    
    if df.empty:
        print(f"Note: Found the Fidelity file, but no rows matched your accounts: {target_accounts}")
        return pd.DataFrame(columns=['Symbol', 'Description', 'Quantity', 'MarketValue', 'CostBasis', 'AccountName'])
        
    # Standardize column mappings based on the specific raw headers provided
    standard_df = pd.DataFrame()
    standard_df['AccountName'] = df[account_col].str.strip()
    
    # Find columns dynamically by matching keywords
    symbol_col = next((c for c in df.columns if 'symbol' in c.lower()), 'Symbol')
    desc_col = next((c for c in df.columns if 'description' in c.lower()), 'Description')
    qty_col = next((c for c in df.columns if 'quantity' in c.lower()), 'Quantity')
    value_col = next((c for c in df.columns if 'current value' in c.lower() or 'value' in c.lower()), 'Current value')
    cost_basis_col = next((c for c in df.columns if 'cost basis total' in c.lower() or 'cost basis' in c.lower()), 'Cost basis total')
    
    # Extract asset identifiers
    standard_df['Symbol'] = df[symbol_col].fillna('CASH').astype(str).str.strip()
    standard_df.loc[standard_df['Symbol'] == '', 'Symbol'] = 'CASH'
    standard_df.loc[standard_df['Symbol'].str.contains(r'^\*\*$', na=False), 'Symbol'] = 'CASH'
    
    # Pull description text
    if desc_col in df.columns:
        standard_df['Description'] = df[desc_col].fillna('').astype(str).str.strip()
    else:
        standard_df['Description'] = standard_df['Symbol']
        
    # Map raw value strings
    standard_df['Quantity'] = df[qty_col] if qty_col in df.columns else 0.0
    standard_df['MarketValue'] = df[value_col] if value_col in df.columns else 0.0
    standard_df['CostBasis'] = df[cost_basis_col] if cost_basis_col in df.columns else 0.0
    
    # Clean up standard core cash designations to tidy up output rows
    standard_df = standard_df[~standard_df['Symbol'].str.contains('Pending', case=False, na=False)].copy()
    standard_df.loc[standard_df['Symbol'].str.contains('Cash|Core|VTEB|PMMF|SGOV|XX', case=False, na=False), 'Symbol'] = 'CASH'
    
    return standard_df

def estimate_fidelity_income(schwab_df, fidelity_df):
    """
    Estimates income for Fidelity assets using implied yields from Schwab data,
    and applies SWVXX rate or a flat 3% yield to all CASH entries.
    """
    # 1. Calculate implied yields from Schwab positions
    # (Group by Symbol first to handle tickers split across multiple Schwab accounts)
    schwab_grouped = schwab_df.groupby('Symbol').agg({
        'MarketValue': 'sum',
        'EstimatedAnnualIncome': 'sum' # Assumes this column exists in your processed Schwab df
    }).reset_index()
    
    yield_map = {}
    for _, row in schwab_grouped.iterrows():
        symbol = row['Symbol']
        mkt_val = row['MarketValue']
        income = row['EstimatedAnnualIncome']
        
        # Avoid division by zero
        if mkt_val > 0:
            yield_map[symbol] = income / mkt_val
        else:
            yield_map[symbol] = 0.0

    # 2. Apply yields to Fidelity rows to estimate income
    fidelity_df = fidelity_df.copy()
    fidelity_df['EstimatedAnnualIncome'] = 0.0
    
    for idx, row in fidelity_df.iterrows():
        symbol = row['Symbol']
        mkt_val = row['MarketValue']
        
        if symbol == 'CASH':
            # Use Schwab's actual SWVXX (money market) yield as the cash rate,
            # falling back to a flat 3% if SWVXX isn't present in this period's Schwab data
            cash_yield = yield_map.get('SWVXX', 0.03)
            fidelity_df.at[idx, 'EstimatedAnnualIncome'] = mkt_val * cash_yield
        elif symbol in yield_map:
            # Mirror the exact yield from the matching Schwab asset
            fidelity_df.at[idx, 'EstimatedAnnualIncome'] = mkt_val * yield_map[symbol]
        else:
            # Fallback for any ticker not present in Schwab data
            fidelity_df.at[idx, 'EstimatedAnnualIncome'] = 0.0
            
    return fidelity_df

INCOME_FILE_RE = re.compile(r'^XXXX.*_InvestmentIncome_.*-.*\.csv$', re.IGNORECASE)


def find_income_files(directory):
    """Schwab income exports, matched case-insensitively (.CSV or .csv)."""
    return [os.path.join(directory, f) for f in os.listdir(directory) if INCOME_FILE_RE.match(f)]


def load_income_by_account(income_files):
    """Builds one income table from every income export, taking each account's
    rows from the NEWEST file that contains that account.

    Schwab's income export leaves out accounts it has no estimate for yet (e.g. a
    newly opened account), so the newest file alone can be missing an account.
    An older file (or one built by hand) can then fill that account in.
    """
    used = []
    seen_accounts = set()
    for path in sorted(income_files, key=os.path.getmtime, reverse=True):
        try:
            df = pd.read_csv(path, skiprows=1, index_col=False)
        except Exception as e:
            print(f"Note: could not read income file {os.path.basename(path)}: {e}")
            continue
        if 'Account Number' not in df.columns or 'Account Name' not in df.columns:
            continue
        df['Account Number'] = df['Account Number'].astype(str).str.strip()
        df = df[~df['Account Number'].isin(seen_accounts)]
        if df.empty:
            continue
        new_accounts = sorted(df['Account Number'].unique())
        seen_accounts.update(new_accounts)
        used.append(df)
        names = sorted(df['Account Name'].astype(str).str.strip().unique())
        print(f"Income from {os.path.basename(path)}: {', '.join(names)}")

    if not used:
        return pd.DataFrame(columns=['Symbol', 'Account Name', 'Transaction Amount'])
    return pd.concat(used, ignore_index=True)


def clean_currency(value):
    if isinstance(value, str):
        value = value.strip()
        if value.startswith('(') and value.endswith(')'):
            value = '-' + value[1:-1]
        value = value.replace('$', '').replace(',', '')
        if not value or value == '-':
            return 0.0
    return pd.to_numeric(value, errors='coerce')

def run_portfolio_workflow():
    ensure_dirs()

    # 0. If Schwab API sync is enabled, refresh INPUT_DIR from the API first.
    # Everything below this is untouched -- the API sync's only job is to
    # drop a correctly-shaped file before the existing glob-and-parse logic
    # runs, so manual CSV upload keeps working as a permanent fallback.
    from schwab_client import load_automation_config
    if load_automation_config().get('data_source_mode') == 'api':
        from schwab_sync_backend import run_schwab_api_sync
        try:
            run_schwab_api_sync()
        except Exception as e:
            # e.g. expired token -- fall back to the newest positions file on disk.
            print(f"WARNING: Schwab API sync failed, using latest positions CSV instead: {e}")

    # 1. Locate the latest files
    schwab_files = glob.glob(os.path.join(INPUT_DIR, 'All-Accounts-Positions-*-*-*.csv'))
    income_files = find_income_files(INPUT_DIR)
    fidelity_files = glob.glob(os.path.join(INPUT_DIR, 'Portfolio_Positions*'))
    mapping_file = ASSET_ALLOCATION_MAPPING_PATH
    
    if not (schwab_files and income_files):
        print("Error: Required Schwab or Income input files not found in directory.")
        return
        
    latest_schwab = max(schwab_files, key=os.path.getmtime)
    
    # 2. Process Schwab Positions
    print(f"Schwab positions: {os.path.basename(latest_schwab)}")
    schwab_pos = parse_schwab_multi_account_csv(latest_schwab)
    schwab_pos = schwab_pos[schwab_pos['Symbol'] != 'Positions Total']

    target_cols = ['Symbol', 'Description', 'Qty (Quantity)', 'Mkt Val (Market Value)', 'Cost Basis', 'AccountName']
    schwab_pos = schwab_pos[target_cols].copy()
    schwab_pos.columns = ['Symbol', 'Description', 'Quantity', 'MarketValue', 'CostBasis', 'AccountName']
    schwab_pos['Symbol'] = schwab_pos['Symbol'].replace('Cash & Cash Investments', 'CASH')

    # 3. Process Fidelity Positions (If file exists)
    fidelity_pos = pd.DataFrame()
    if fidelity_files:
        latest_fidelity = max(fidelity_files, key=os.path.getmtime)
        print(f"Fidelity positions: {os.path.basename(latest_fidelity)}")
        fidelity_pos = parse_fidelity_positions_csv(latest_fidelity)
    else:
        print("Note: No Fidelity file found matching 'Portfolio_Positions*'. Skipping Fidelity.")

    # Clean currencies right away so math functions work.
    # NOTE: CostBasis is intentionally NOT filled with 0 here - we need to distinguish
    # a genuinely missing cost basis (NaN) from a real cost basis of $0 (e.g. employer
    # stock grants, DRIP shares, or gifted shares with basis tracked elsewhere).
    for col in ['Quantity', 'MarketValue']:
        schwab_pos[col] = schwab_pos[col].apply(clean_currency).fillna(0)
        if not fidelity_pos.empty:
            fidelity_pos[col] = fidelity_pos[col].apply(clean_currency).fillna(0)

    schwab_pos['CostBasis'] = schwab_pos['CostBasis'].apply(clean_currency)
    if not fidelity_pos.empty:
        fidelity_pos['CostBasis'] = fidelity_pos['CostBasis'].apply(clean_currency)

    # 4. Process Income (Schwab Only)
    income_df = load_income_by_account(income_files)
    income_df['Symbol'] = income_df['Symbol'].replace(['NO NUMBER', 'NO NUMB'], 'CASH')
    
    income_df['Transaction Amount'] = pd.to_numeric(
        income_df['Transaction Amount'].replace(r'[\$,]', '', regex=True), 
        errors='coerce'
    ).fillna(0)
    
    income_df['Account Name'] = income_df['Account Name'].str.strip()
    
    account_income = income_df.groupby(['Symbol', 'Account Name'])['Transaction Amount'].sum().reset_index()
    account_income.columns = ['Symbol', 'AccountName', 'AnnualIncome']

    # Normalize Account Names for the Merge
    account_income['MergeKey'] = account_income['AccountName'].str.lower().str.replace(' ', '', regex=False).str.replace('_', '', regex=False)
    schwab_pos['MergeKey'] = schwab_pos['AccountName'].str.lower().str.replace(' ', '', regex=False).str.replace('_', '', regex=False)
    
    # Merge income onto Schwab data first
    schwab_master = pd.merge(
        account_income, 
        schwab_pos, 
        on=['Symbol', 'MergeKey'], 
        how='right'
    )
    schwab_master['AccountName'] = schwab_master['AccountName_y'].fillna(schwab_master['AccountName_x'])
    schwab_master = schwab_master.drop(columns=['MergeKey', 'AccountName_x', 'AccountName_y'])
    schwab_master['AnnualIncome'] = schwab_master['AnnualIncome'].fillna(0)
    # SGOV is the cash-sweep ETF; relabel only after the income merge so its
    # income stays matched to its own position row.
    schwab_master.loc[schwab_master['Symbol'] == 'SGOV', 'Symbol'] = 'CASH'

    # Estimate Fidelity income using the mapped Schwab yields
    if not fidelity_pos.empty:
        schwab_for_estimate = schwab_master.rename(columns={'AnnualIncome': 'EstimatedAnnualIncome'})
        fidelity_pos = estimate_fidelity_income(schwab_for_estimate, fidelity_pos)
        fidelity_pos = fidelity_pos.rename(columns={'EstimatedAnnualIncome': 'AnnualIncome'})
    else:
        fidelity_pos['AnnualIncome'] = 0.0

    # Combine Schwab master and Fidelity assets 
    master_df = pd.concat([schwab_master, fidelity_pos], ignore_index=True)
    # Backfill only genuinely MISSING cost basis (NaN) with MarketValue, so Gain reads as
    # neutral (0) when we truly have no data. A real cost basis of $0 (e.g. employer stock
    # grants, DRIP shares) is left alone so its actual gain still shows up correctly.
    master_df['CostBasis'] = master_df['CostBasis'].fillna(master_df['MarketValue'])

    # Aggregate cross-brokerage summary profiles neatly
    master_df = master_df.groupby(['Symbol', 'AccountName', 'Description']).agg({
        'Quantity': 'sum', 
        'MarketValue': 'sum', 
        'CostBasis': 'sum',
        'AnnualIncome': 'sum'
    }).reset_index()

    # Classify clean descriptive types 
    def determine_account_type(name):
        name_str = str(name).lower()
        if 'ira' in name_str: return 'IRA'
        if 'roth' in name_str: return 'Roth'
        if 'pension' in name_str: return 'IRA'
        if 'fidelity' in name_str: return 'Investment'
        return 'Investment'

    master_df['AccountType'] = master_df['AccountName'].apply(determine_account_type)

    # --- INCORPORATE ASSET ALLOCATION MAPPING ---
    if os.path.exists(mapping_file):
        # Read allocation mapping (Assumes columns like 'Symbol' and 'Allocation')
        mapping_df = pd.read_csv(mapping_file)
        mapping_df.columns = mapping_df.columns.str.strip()
        mapping_df['Symbol'] = mapping_df['Symbol'].str.strip()
        
        # Merge allocation definitions based on Symbol
        master_df = pd.merge(master_df, mapping_df[['Symbol', 'Allocation']], on='Symbol', how='left')
    else:
        print(f"Warning: Mapping file not found at {mapping_file}. Creating empty Allocation column.")
        master_df['Allocation'] = pd.NA
        
    # Normalize casing/whitespace on Allocation labels first, so overrides and mapped
    # values merge into the same bucket instead of fragmenting (e.g. "Bond" vs "bond")
    master_df['Allocation'] = master_df['Allocation'].astype(str).str.strip().str.title()
    master_df['Allocation'] = master_df['Allocation'].replace('Nan', pd.NA)

    # Apply override rule: force CASH symbols to be classified as Bond
    master_df.loc[master_df['Symbol'] == 'CASH', 'Allocation'] = 'Bond'
    # Fill remaining unmatched assets with a default category if desired
    master_df['Allocation'] = master_df['Allocation'].fillna('Other/Unmapped')

    # Enforce standard presentation column alignment including Allocation
    final_cols = ['Symbol', 'Description', 'Allocation', 'AccountName', 'AccountType', 'Quantity', 'MarketValue', 'CostBasis', 'AnnualIncome']
    master_df = master_df[final_cols]
    
    # 5. Generate Output
    timestamp = datetime.now().strftime("%Y%m%d")
    master_summary_path = os.path.join(OUTPUT_DIR, f'Master_Account_Summary_{timestamp}.csv')
    
    master_df.to_csv(master_summary_path, index=False)
    print(f"Workflow complete. File generated: {master_summary_path}")

    # Per-account totals, so an account that dropped out (e.g. a Fidelity file
    # that couldn't be read) is obvious in the run output.
    by_account = master_df.groupby('AccountName')[['MarketValue', 'AnnualIncome']].sum()
    print(f"Accounts ({len(by_account)}):")
    for name, row in by_account.iterrows():
        print(f"    {name:<24} ${row['MarketValue']:>14,.0f}   income ${row['AnnualIncome']:>10,.0f}")
    print(f"    {'TOTAL':<24} ${by_account['MarketValue'].sum():>14,.0f}   "
          f"income ${by_account['AnnualIncome'].sum():>10,.0f}")    
if __name__ == "__main__":
    run_portfolio_workflow()