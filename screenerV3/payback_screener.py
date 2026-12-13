from dotenv import load_dotenv
from .sheet import Sheet
from .utilities import Handler, FMPTransportError
from .scan_coverage import ScanCoverage
import pandas as pd
import aiohttp
import os
from math import isfinite

load_dotenv()


class PaybackScreener:
    def __init__(self, ticker_path: str, sheet_path:str = "./service_account.json", sheet_name: str = "Screener") -> None:
        self.sheet_client = Sheet(sheet_path= sheet_path, file_name=sheet_name)
        self.handler = Handler()
        self.tickers = self.handler.process_tickers(self.sheet_client,ticker_path)
        self.profile_fstr_arr = self.__format_request_str(1000)
        self.hist_fstr_arr = self.__format_request_str(300)
        self.key = os.environ['FMP_KEY']
        self.results = {}
        self.empty_evidence = None
        self.floats = None
 
    def __get_ticker_count(self) -> int:
        num = 0
        for k, v in self.tickers.items():
            num += len(v)
        return num
 
    def __calculate_packback_rating(self, debug: bool = False) -> None:
        """
        Calculates the payback rating for the screening results.

        Returns:
        - `None`
        """
        negative_payback_rating = []
        for k, v in self.results.items():
            cash_equivalents = v.get("Cash & Equivalents", 0)
            earnings_average = v.get("5Y average", 0)
            market_cap = v.get("Market Capitalization", 0)
            if cash_equivalents > market_cap:
                v["Payback Rating"] = 0.5
            elif market_cap <= (cash_equivalents + earnings_average):
                v["Payback Rating"] = 1
            elif market_cap <= (cash_equivalents + (earnings_average * 2)):
                v["Payback Rating"] = 2
            elif market_cap <= (cash_equivalents + (earnings_average * 3)):
                v["Payback Rating"] = 3
            else:
                negative_payback_rating.append(k)

        for i in negative_payback_rating:
            self.results.pop(i)
        print(f"{len(negative_payback_rating)} tickers removed for negative payback rating.") if debug else None

    def __format_request_str(self, limit:int=300) -> str:
        """
        Formats the tickers into a single request string, limited by the specified number.

        Parameters:
        - `limit` (int): The maximum number of tickers to include in the request string.

        Returns:
        - `str`: A formatted string of tickers, separated by commas.
        """
        all_tickers = []
        for country, tickers in self.tickers.items():
            for ticker in tickers:
                all_tickers.append(ticker)

        request_strings = [
            ",".join(all_tickers[i:i + limit]) 
            for i in range(0, len(all_tickers), limit)
        ]
        
        return request_strings
    
    def __find_float_from_ticker(self, ticker) -> int:
        """
        Finds the float (outstanding shares) for a given ticker.

        Parameters:
        - `ticker` (str): The stock ticker symbol.

        Returns:
        - `int`: The number of outstanding shares, or 0 if not found.
        """
        for v in self.floats:
            if v['symbol'] == ticker:
                return v['outstandingShares']
        
        return 0 # if ticker can't be found, return 0
    
    def __sort_results(self) -> None:
        # sort first on NCAV (lowest -> highest)
        # second on upside (highest -> lowest)
        self.results = dict(sorted(self.results.items(), key=lambda x: (x[1]["NCAV Ratio"], x[1]["FV Upside Metric"])))
    
    async def run_async(self, debug:bool=False) -> dict:
        stk_res = {}
        blacklist = ["CN", "HK"]
        issues = []
        requests_sent = 0
        starting_stocks = self.__get_ticker_count()
        self.empty_evidence = None
        coverage = ScanCoverage(
            (symbol for symbols in self.tickers.values() for symbol in symbols),
            source_inventory_known=getattr(self.handler, 'nonempty_source_inventory', False))
        print(f"Screening {starting_stocks} stocks...")
        async with aiohttp.ClientSession() as session: 
            async for string, res in self.handler.map_requests(
                    session, self.handler.get_profile, self.profile_fstr_arr):
                requests_sent += 1
                if not isinstance(res, list):
                    raise FMPTransportError('invalid_profile_batch_shape')
                for profile in res:
                    symbol = coverage.profile(profile)
                    if symbol is None:
                        continue
                    try:
                        cap = profile['mktCap']
                        country = profile['country']
                        industry = profile['industry']
                        if not isinstance(cap, (int, float)) or isinstance(cap, bool):
                            # Legacy FMP market cap is a JSON number; malformed
                            # values cannot establish that a company failed a rule.
                            continue
                        if not isinstance(country, str) or not isinstance(industry, str):
                            continue
                        if 'companyName' not in profile or 'exchange' not in profile:
                            continue
                        div = float(profile.get('lastDiv', 0))
                        if not all(map(isfinite, (cap, div))):
                            continue
                    except (KeyError, ValueError, TypeError, OverflowError):
                        continue
                    coverage.usable_profiles.add(symbol)
                    if (int(cap) <= 0 or country in blacklist
                            or industry.startswith(('Banks', 'Insurance', 'Financial', 'Investment'))
                            or industry == 'Asset Management'):
                        issues.append(symbol)
                        continue

                    stk_res[profile['symbol']] = {
                        "Name": profile["companyName"],
                        "Market Cap": profile['mktCap'],
                        "HQ Location": profile["country"],
                        "Exchange Location": profile["exchange"],
                        "Industry": profile["industry"],
                        "Has Dividends or Buybacks":div 
                    }

            # get all cashflow
            starting_stocks = len(stk_res)
            print(f"Phase I complete.\n{len(issues)} stocks removed.\n{starting_stocks} remaining.") if debug else None
            issues = []
            coverage.begin('cash flow', stk_res)
            async for k, cf in self.handler.map_requests(
                    session, self.handler.get_cashflow, stk_res):
                v = stk_res[k]
                requests_sent += 1
                try:
                    # Read and validate the fields before counting a rule reject.
                    fcf = [i['freeCashFlow'] for i in cf]
                    cash = cf[0]['cashAtEndOfPeriod']
                    if not all(map(isfinite, (*fcf, cash))):
                        raise ValueError('unusable cash flow')
                    if v['Has Dividends or Buybacks'] < 1:
                        buyback = sum([i["commonStockRepurchased"]
                                      for i in cf])
                        if buyback < 0:
                            v['Has Dividends or Buybacks'] = 'buyback'
                    coverage.usable('cash flow', k)
                    five_year_fcf_average = sum(fcf)/5
                    average_yield = round(
                        (five_year_fcf_average/v['Market Cap'])*100, 2)
                    if average_yield < 10:
                        issues.append(k)
                        continue
                    v['5Y average yield > 10%'] = average_yield
                    v['5Y average'] = five_year_fcf_average
                    v["Cash & Equivalents"] = cash
                    if v['Has Dividends or Buybacks'] == 0:
                        issues.append(k)
                        continue
                    v['fcfSum'] = fcf
                except Exception as ex:
                    issues.append(k)
                    print(f"removing for: {ex}") if debug else None
                    continue
            for i in issues:
                stk_res.pop(i)
            
            starting_stocks = len(stk_res)
            print(f"Phase II complete.\n{len(issues)} stocks removed.\n{starting_stocks} remaining.") if debug else None
            issues = []
            coverage.begin('balance sheet', stk_res)
            async for k, bs in self.handler.map_requests(
                    session, self.handler.get_balance_sheet, stk_res):
                v = stk_res[k]
                requests_sent += 1
                try:
                    net_debt = int(bs[0]["netDebt"])
                    current_assets = int(bs[0]["totalCurrentAssets"])
                    total_liabilities = int(bs[0]["totalLiabilities"])
                    coverage.usable('balance sheet', k)
                    if net_debt > 0:
                        issues.append(k)
                        continue
                    ncav = current_assets - total_liabilities
                    if ncav < 0:
                        issues.append(k)
                        continue
                    v['NCAV'] = ncav
                    v['NCAV Ratio'] = round(v['Market Cap']/ncav, 1)
                except:
                    issues.append(k)
                    continue
            
            for i in issues:
                stk_res.pop(i)
            
            starting_stocks = len(stk_res)
            print(f"Phase III complete.\n{len(issues)} stocks removed.\n{starting_stocks} remaining.") if debug else None

            issues = []
            coverage.begin('price history', stk_res)
            async for k, hist in self.handler.map_requests(
                    session, self.handler.get_historical, stk_res):
                v = stk_res[k]
                requests_sent += 1 
                try:
                    five_year_max = round(max([i['close'] for i in hist['historical']]), 2)
                    five_year_price_metric = ((five_year_max - hist['historical'][0]['close'])/hist['historical'][0]['close']) * 100
                    v['5Y Price Metric'] = round(five_year_price_metric)
                    v['Current Price'] = round(hist['historical'][0]['close'], 2)
                    v['5Y Max'] = five_year_max
                    coverage.usable('price history', k)
                except:
                    issues.append(k)
                    continue
            
            for i in issues:
                stk_res.pop(i)
            starting_stocks = len(stk_res)
            print(f"Phase IV complete.\n{len(issues)} stocks removed.\n{starting_stocks} remaining.") if debug else None

            issues = []
            for k, v in stk_res.items():
                try:
                    fv_upside = (v['5Y average'] * 7) + v["Cash & Equivalents"]
                    upside_percentage = ((fv_upside-v['Market Cap'])/v['Market Cap']) * 100
                    v['FV Upside Metric'] = round(upside_percentage)
                except:
                    issues.append(k)
            
            for i in issues:
                stk_res.pop(i)
            
            starting_stocks = len(stk_res)
            print(f"Phase V complete.\n{len(issues)} stocks removed.\n{starting_stocks} remaining.") if debug else None

            if stk_res:
                self.floats = await self.handler.get_floats()
            requests_sent +=1

            async for k, key_metrics_ttm in self.handler.map_requests(
                    session, self.handler.get_key_metrics, stk_res):
                v = stk_res[k]
                requests_sent += 1
                try:
                    free_float = self.__find_float_from_ticker(k)
                    y_0_ttm = key_metrics_ttm[0]['freeCashFlowPerShareTTM'] * free_float
                    total = y_0_ttm + sum(v['fcfSum'])
                    five_year_fcf_average = total / 5 
                    v['EV/aFCF'] = round(key_metrics_ttm[0]['enterpriseValueTTM']/five_year_fcf_average)

                except:
                    v['EV/aFCF'] = 100

        print(f"{requests_sent} requests sent") if debug else None
        self.results = stk_res
        self.__calculate_packback_rating(debug)
        self.__sort_results()
        coverage.note(len(self.results))
        self.empty_evidence = coverage.evidence() if not self.results and coverage.verified_empty() else None
        for k, v in self.results.items():
            v.pop('fcfSum', None)
        return self.results
    
    def update_google_sheet(self, debug:bool=False) -> None:
        self.sheet_client.create_alpha_module_tab()
        self.sheet_client.add_alpha_row_data(self.results)
        print("Google Sheet updated.") if debug else None
    
    def create_xlsx(self, file_path:str) -> None:
        """
        Creates an Excel file with the screening results.

        Parameters:
        - `file_path` (str): The path to the Excel file.

        Returns:
        - `None`
        """
        if len(self.results) == 0:
            print(f'ERROR: results dictionary is empty. Execute `Screener.run()` to screen the stocks. If you are still seeing this after running `Screener.run()`, there are no new stocks from the previous execution.')
        else:
            df = pd.DataFrame.from_dict(self.results, orient='index')
            df.to_excel(file_path)
            print(f"File saved to {file_path}")
