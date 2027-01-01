import concurrent.futures
import json
import math
import os
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests
import yfinance as yf

from init_database import (
    DB_PATH,
    ORDINARY_STOCK_RE,
    TW_TZ,
    cleanup_non_ordinary_stocks,
    create_table,
    init_database,
    now_tw,
)

# 解決 Windows 終端機 Unicode 輸出問題
if sys.platform == 'win32':
    sys.stdout.reconfigure(encoding='utf-8')


def _load_dotenv():
    """載入專案根目錄的 .env（方便設定 FINMIND_TOKEN）。"""
    env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '.env')
    if not os.path.exists(env_path):
        return
    with open(env_path, 'r', encoding='utf-8') as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, val = line.split('=', 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


_load_dotenv()

FINMIND_API = "https://api.finmindtrade.com/api/v4/data"
ETF_FREQ_TIMES = {'月配息': 12, '季配息': 4, '半年配': 2, '年配息': 1}

# 0050 成分股清單 (台灣50指數，建議每季依臺灣指數公司公告定期核對)
FIFTY_SYMBOLS = {
    '2330', '2454', '2317', '2308', '2382', '3711', '2303', '2881', '2891', '2882',
    '2886', '3034', '2412', '2884', '3231', '2357', '6669', '1303', '2002', '1301',
    '2880', '5880', '1326', '5871', '2892', '3037', '2885', '2883', '3661', '4904',
    '2887', '6505', '1101', '2395', '3045', '2207', '4938', '9910', '2603', '2301',
    '5876', '2327', '1216', '2379', '6446', '8046', '3017', '8069', '2345', '6526',
}

# ---------------------------------------------------------------------------
# 技術指標計算
# ---------------------------------------------------------------------------


def calculate_macd(df, fast=12, slow=26, signal=9):
    exp1 = df['close'].ewm(span=fast, adjust=False).mean()
    exp2 = df['close'].ewm(span=slow, adjust=False).mean()
    macd = exp1 - exp2
    signal_line = macd.ewm(span=signal, adjust=False).mean()
    histogram = macd - signal_line
    return macd, signal_line, histogram


def calculate_indicators(df):
    """計算常用均線與布林通道，維持純數值型別 (NaN)，不轉為 Python None 避免後續運算 TypeError。"""
    df['ma5'] = df['close'].rolling(window=5).mean()
    df['ma10'] = df['close'].rolling(window=10).mean()
    df['ma20'] = df['close'].rolling(window=20).mean()
    df['ma60'] = df['close'].rolling(window=60).mean()
    df['ma248'] = df['close'].rolling(window=248).mean()
    std20 = df['close'].rolling(window=20).std()
    df['bb_upper'] = df['ma20'] + (2 * std20)
    df['bb_lower'] = df['ma20'] - (2 * std20)
    return df


# ---------------------------------------------------------------------------
# 資料來源
# ---------------------------------------------------------------------------


def get_db_data():
    conn = sqlite3.connect(DB_PATH)
    query = (
        "SELECT date, symbol, name, open, high, low, close, volume "
        "FROM daily_quotes ORDER BY symbol, date"
    )
    df = pd.read_sql_query(query, conn)
    conn.close()
    return df


def _finmind_get(dataset, data_id=None, start_date=None, retries=2):
    """呼叫 FinMind API，回傳 DataFrame（失敗回傳空 DataFrame）。支援 FINMIND_TOKEN 環境變數。"""
    params = {'dataset': dataset}
    if data_id:
        params['data_id'] = data_id
    if start_date:
        params['start_date'] = start_date
    token = os.environ.get('FINMIND_TOKEN')
    if token:
        params['token'] = token

    for attempt in range(retries + 1):
        try:
            res = requests.get(FINMIND_API, params=params, timeout=20)
            data = res.json()
            if data.get('status') == 200:
                return pd.DataFrame(data.get('data', []))
            print(f"  FinMind {dataset} {data_id or ''} 回應異常: {data.get('msg')}")
        except Exception as e:
            print(f"  FinMind {dataset} {data_id or ''} 連線失敗 ({attempt + 1}): {e}")
        if attempt < retries:
            time.sleep(0.8 * (attempt + 1))
    return pd.DataFrame()


def get_stock_industry_map():
    """取得台股全市場產業類別對應表，並寫入 SQLite 本地快取作為斷線備援。"""
    create_table()
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()

    # 若本地快取在 7 天內更新過，優先讀取快取減少外部 API 依賴
    cursor.execute("SELECT MAX(updated_at), COUNT(*) FROM stock_industry_cache")
    last_updated, cache_cnt = cursor.fetchone()
    today = now_tw()
    if last_updated and cache_cnt and cache_cnt > 500:
        try:
            last_dt = datetime.strptime(last_updated[:10], '%Y-%m-%d').replace(tzinfo=TW_TZ)
            if (today - last_dt).days < 7:
                cursor.execute("SELECT symbol, industry FROM stock_industry_cache")
                cached_map = dict(cursor.fetchall())
                conn.close()
                return cached_map
        except ValueError:
            pass

    # 從 FinMind 更新（合併同一 stock_id 的所有非空產業標籤，避免多筆紀錄覆蓋遺失）
    df = _finmind_get('TaiwanStockInfo')
    if not df.empty and 'stock_id' in df.columns:
        merged = {}
        for _, r in df.iterrows():
            sid = str(r.get('stock_id') or '').strip()
            cat = str(r.get('industry_category') or '').strip()
            if not sid:
                continue
            merged.setdefault(sid, set())
            if cat:
                merged[sid].add(cat)
        industry_map = {sid: '/'.join(sorted(cats)) for sid, cats in merged.items()}
        now_str = today.strftime('%Y-%m-%d %H:%M:%S')
        cursor.executemany(
            '''
            INSERT OR REPLACE INTO stock_industry_cache (symbol, industry, updated_at)
            VALUES (?, ?, ?)
            ''',
            [(k, v, now_str) for k, v in industry_map.items()]
        )
        conn.commit()
        conn.close()
        return industry_map

    # FinMind 失敗時降級使用舊快取
    cursor.execute("SELECT symbol, industry FROM stock_industry_cache")
    fallback_map = dict(cursor.fetchall())
    conn.close()
    if fallback_map:
        print(f"  ⚠️ FinMind 產業類別更新失敗，改用本地快取（{len(fallback_map)} 檔）")
    else:
        print("  ⚠️ 無法取得產業類別且無本地快取，低檔科技股策略將暫時無法篩選。")
    return fallback_map


_YF_LOCK = threading.Lock()


def _download_yf(symbol, period="2y", auto_adjust=True, retries=2):
    """
    統一的長天期日線下載入口。
    1. 優先透過 _YF_LOCK 序列化呼叫 yfinance (避免 curl_cffi 多執行緒共用 Session 碰撞)。
    2. 若台股 (.TW / .TWO) 在 Yahoo 偶發逾時無資料，自動以 FinMind TaiwanStockPrice 備援，確保零漏選。
    """
    for attempt in range(retries + 1):
        try:
            with _YF_LOCK:
                df = yf.Ticker(symbol).history(period=period, auto_adjust=auto_adjust)
            if not df.empty:
                if df.index.tz is not None:
                    df.index = df.index.tz_localize(None)
                return df
        except Exception:
            pass
        if attempt < retries:
            time.sleep(0.6 * (attempt + 1))

    # 台股備援：Yahoo 偶發失敗時改從 FinMind 取得歷史日線
    if symbol.endswith('.TW') or symbol.endswith('.TWO'):
        clean_sym = symbol.split('.')[0]
        years_map = {'6mo': 1, '1y': 1, '2y': 2, '3y': 3, '5y': 5, '10y': 10}
        years = years_map.get(period, 3)
        start_str = f"{now_tw().year - years - 1}-01-01"
        px = _finmind_get('TaiwanStockPrice', clean_sym, start_str)
        if not px.empty and 'close' in px.columns:
            px = px[pd.to_numeric(px['close'], errors='coerce') > 0]
            if not px.empty:
                df_fm = pd.DataFrame(
                    {
                        'Open': px['open'].astype(float).values,
                        'High': px['max'].astype(float).values,
                        'Low': px['min'].astype(float).values,
                        'Close': px['close'].astype(float).values,
                        'Volume': px['Trading_Volume'].astype(float).values,
                    },
                    index=pd.to_datetime(px['date']),
                ).sort_index()
                return df_fm[~df_fm.index.duplicated(keep='last')]

    return pd.DataFrame()


# ---------------------------------------------------------------------------
# 篩選輔助函數
# ---------------------------------------------------------------------------


def check_monthly_macd_shrink(symbol, yf_df=None):
    """檢查月 MACD 是否呈現綠柱 2 連縮。使用 10 年以上資料讓 EMA(26) 充分收斂。"""
    try:
        if yf_df is None:
            yf_df = _download_yf(symbol, period="10y", auto_adjust=True)
        if yf_df.empty:
            return False, yf_df

        m_df = yf_df['Close'].resample('ME').last().to_frame(name='close').dropna()
        if len(m_df) < 26:
            return False, yf_df
        _, _, m_hist = calculate_macd(m_df)

        h0, h1, h2 = float(m_hist.iloc[-1]), float(m_hist.iloc[-2]), float(m_hist.iloc[-3])
        if any(math.isnan(v) for v in (h0, h1, h2)):
            return False, yf_df
        return (h0 < 0 and h1 < 0 and h2 < 0 and h0 > h1 and h1 > h2), yf_df
    except Exception:
        return False, pd.DataFrame()


def check_institutional_buy_2_days(symbol):
    """檢查近兩日外資或投信是否有連續買超（修正空資料誤判為 True 的假陽性 Bug）。"""
    try:
        clean_symbol = symbol.split('.')[0]
        start_date = (now_tw() - timedelta(days=12)).strftime('%Y-%m-%d')
        df = _finmind_get('TaiwanStockInstitutionalInvestorsBuySell', clean_symbol, start_date)
        if df.empty or 'date' not in df.columns:
            return False

        dates = sorted(df['date'].unique())
        if len(dates) < 2:
            return False

        foreign_buy_streak = True
        trust_buy_streak = True

        for d in dates[-2:]:
            day_df = df[df['date'] == d]
            foreign = day_df[day_df['name'] == 'Foreign_Investor']
            trust = day_df[day_df['name'] == 'Investment_Trust']

            # 必須當日確有買賣紀錄且淨買超 > 0，無紀錄一律視為未買超
            if foreign.empty or float(foreign['buy'].sum() - foreign['sell'].sum()) <= 0:
                foreign_buy_streak = False
            if trust.empty or float(trust['buy'].sum() - trust['sell'].sum()) <= 0:
                trust_buy_streak = False

        return foreign_buy_streak or trust_buy_streak
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 格式化輸出
# ---------------------------------------------------------------------------


def _safe_round(val, decimals):
    if pd.isna(val):
        return None
    val_f = float(val)
    if math.isnan(val_f) or math.isinf(val_f):
        return None
    return round(val_f, decimals)


def format_history(df, sym, yf_raw_cache=None):
    """
    將本地 DB 資料轉為前端 K 線格式。
    優先使用本地 DB 已算好的未還原 MA248；若本地歷史尚不足 248 個交易日，
    改用 yfinance 未還原收盤價 (auto_adjust=False) 補算 MA248，確保與 K 線基準一致。
    """
    chart_df = df.tail(60)

    has_local_ma248 = 'ma248' in chart_df.columns and chart_df['ma248'].notna().any()
    ma248_lookup = {}
    if not has_local_ma248:
        yf_df = (
            yf_raw_cache
            if (yf_raw_cache is not None and not yf_raw_cache.empty)
            else _download_yf(sym, period="2y", auto_adjust=False)
        )
        if not yf_df.empty and 'Close' in yf_df.columns:
            ma248_s = yf_df['Close'].rolling(window=248).mean()
            for d, val in ma248_s.items():
                if pd.notna(val):
                    ma248_lookup[d.strftime('%Y-%m-%d')] = round(float(val), 2)

    history_data = []
    for _, r in chart_df.iterrows():
        local_ma248 = _safe_round(r['ma248'], 2) if 'ma248' in r else None
        ma248_val = local_ma248 if local_ma248 is not None else ma248_lookup.get(r['date'])
        history_data.append({
            'date': r['date'],
            'open': _safe_round(r['open'], 2),
            'high': _safe_round(r['high'], 2),
            'low': _safe_round(r['low'], 2),
            'close': _safe_round(r['close'], 2),
            'volume': int(r['volume'] / 1000) if pd.notna(r['volume']) else 0,
            'ma5': _safe_round(r['ma5'], 2),
            'ma10': _safe_round(r['ma10'], 2),
            'ma60': _safe_round(r['ma60'], 2),
            'ma248': ma248_val,
            'bb_upper': _safe_round(r['bb_upper'], 2),
            'bb_lower': _safe_round(r['bb_lower'], 2),
            'macd': _safe_round(r['macd'], 4),
            'signal': _safe_round(r['Signal'], 4),
            'hist': _safe_round(r['Hist'], 4),
        })
    return history_data


def format_stock_output(stock_info, yf_raw_cache=None):
    """格式化單檔股票輸出，防護除零與缺值。"""
    last_day = stock_info['last_day']
    prev_day = stock_info['prev_day']
    df = stock_info['df']

    close_val = float(last_day['close'])
    prev_close = float(prev_day['close']) if pd.notna(prev_day['close']) else 0.0
    price = round(close_val, 2)
    change = round(close_val - prev_close, 2) if prev_close > 0 else 0.0
    change_percent = round((change / prev_close) * 100, 2) if prev_close > 0 else 0.0

    recent_lows = df['low'].tail(5).dropna()
    suggested_buy = round(float(recent_lows.min()), 2) if not recent_lows.empty else price
    vol_lots = int(last_day['volume'] / 1000) if pd.notna(last_day['volume']) else 0

    return {
        "symbol": stock_info['symbol'].split('.')[0],
        "name": stock_info['name'],
        "price": price,
        "change": change,
        "change_percent": change_percent,
        "volume": vol_lots,
        "suggested_buy_price": suggested_buy,
        "date": last_day['date'],
        "history": format_history(df, stock_info['symbol'], yf_raw_cache),
    }


# ---------------------------------------------------------------------------
# 主選股邏輯
# ---------------------------------------------------------------------------


def run_screener():
    print("【第一步】更新本地資料庫 (自動補齊最新交易日)...")
    create_table()
    cleanup_non_ordinary_stocks()

    conn_check = sqlite3.connect(DB_PATH)
    cursor_check = conn_check.cursor()
    # 統計「上市與上櫃皆齊全」的完整交易日數，以及近 150 個交易日內是否有單邊缺漏需要補齊
    cursor_check.execute('''
        SELECT
            COUNT(*),
            MAX(date),
            SUM(CASE WHEN tw_cnt = 0 OR two_cnt = 0 THEN 1 ELSE 0 END)
        FROM (
            SELECT
                date,
                SUM(CASE WHEN symbol LIKE '%.TW' THEN 1 ELSE 0 END) AS tw_cnt,
                SUM(CASE WHEN symbol LIKE '%.TWO' THEN 1 ELSE 0 END) AS two_cnt
            FROM daily_quotes
            GROUP BY date
            ORDER BY date DESC
            LIMIT 150
        )
    ''')
    recent_days, max_date_str, incomplete_recent = cursor_check.fetchone()
    recent_days = recent_days or 0
    incomplete_recent = incomplete_recent or 0
    conn_check.close()

    if recent_days < 150 or incomplete_recent > 0:
        print(f"  資料庫近 150 日完整度檢查 (已有 {recent_days} 日，單邊待補 {incomplete_recent} 日)，自動補齊至 150 個完整交易日...")
        init_database(150)
    else:
        if max_date_str:
            gap_days = max(1, (now_tw().replace(tzinfo=None) - datetime.strptime(max_date_str, '%Y-%m-%d')).days + 2)
            init_database(min(gap_days, 150))
        else:
            init_database(5)

    print("【第二步】載入全市場歷史資料與產業分類...")
    stock_industry = get_stock_industry_map()
    target_electronic_keywords = ['電子', '半導體', '零組件', '光電', '電腦', '通信', '資訊服務']

    df_all = get_db_data()
    if df_all.empty:
        print("資料庫為空！")
        return {"tea": [], "moon": [], "fifty": []}

    latest_db_date = df_all['date'].max()
    print(f"  資料庫最新行情基準日：{latest_db_date}")

    symbol_groups = df_all.groupby('symbol', sort=False)

    tea_candidates = []
    moon_candidates = []
    fifty_candidates = []

    for symbol, df in symbol_groups:
        if len(df) < 35:
            continue
        clean_symbol = symbol.split('.')[0]
        # 只保留台股普通股 (1000-9999)，排除 00xx ETF 與權證
        if not ORDINARY_STOCK_RE.match(clean_symbol):
            continue

        df = df.sort_values('date').reset_index(drop=True)
        last_day = df.iloc[-1]

        # 排除已下市、停牌或未更新至最新交易日的個股
        if last_day['date'] != latest_db_date:
            continue
        if pd.isna(last_day['volume']) or pd.isna(last_day['close']):
            continue

        macd, signal, hist = calculate_macd(df)
        df = df.assign(macd=macd, Signal=signal, Hist=hist)
        df = calculate_indicators(df)

        last_day = df.iloc[-1]
        prev_day_1 = df.iloc[-2]
        prev_day_2 = df.iloc[-3]

        vol_shares = float(last_day['volume'])
        h0, h1, h2 = last_day['Hist'], prev_day_1['Hist'], prev_day_2['Hist']
        if pd.isna(h0) or pd.isna(h1) or pd.isna(h2) or pd.isna(last_day['macd']):
            continue

        shrink_2 = (h0 < 0 and h1 < 0 and h2 < 0 and h0 > h1 and h1 > h2)

        stock_info = {
            'symbol': symbol,
            'name': last_day['name'],
            'last_day': last_day,
            'prev_day': prev_day_1,
            'df': df,
        }

        # Tea (法人篇): 成交量 > 3000 張, 日 MACD > 0, 綠柱 2 連縮
        if vol_shares > 3_000_000 and last_day['macd'] > 0 and shrink_2:
            tea_candidates.append(stock_info)

        # Fifty (元大50): 0050 成分股 + 日線綠柱 2 連縮
        if clean_symbol in FIFTY_SYMBOLS and shrink_2:
            fifty_candidates.append(stock_info)

        # Moon (低檔科技股): 電子/半導體等族群 + 成交量 >= 100 張 + 近 3 日觸及 2 個月低點
        cat = stock_industry.get(clean_symbol, '')
        is_electronic_sector = any(k in cat for k in target_electronic_keywords)
        if is_electronic_sector and len(df) >= 42 and vol_shares >= 100_000:
            lows_2m = df.tail(42)['low'].dropna()
            recent_3_lows = df.tail(3)['low'].dropna()
            if not lows_2m.empty and not recent_3_lows.empty:
                if float(recent_3_lows.min()) <= float(lows_2m.min()):
                    moon_candidates.append(stock_info)

    print(f"初篩通過數 -> 茶葉:{len(tea_candidates)} 止月:{len(moon_candidates)} 50大:{len(fifty_candidates)}")

    # ------------------
    # Process Tea (多執行緒：yf 週 MACD + 法人連買 2 日 + K 線)
    # ------------------
    tea_results = []
    print("【進階處理】觀察區法人篇...")

    def process_tea(s):
        sym = s['symbol']
        try:
            yf_adj = _download_yf(sym, period="3y", auto_adjust=True)
            if yf_adj.empty:
                return None
            w_df = yf_adj['Close'].resample('W-FRI').last().to_frame(name='close').dropna()
            if len(w_df) < 26:
                return None
            w_macd, _, _ = calculate_macd(w_df)
            if pd.isna(w_macd.iloc[-1]) or float(w_macd.iloc[-1]) <= 0:
                return None
        except Exception:
            return None
        if not check_institutional_buy_2_days(sym):
            return None
        return format_stock_output(s)

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        for res in executor.map(process_tea, tea_candidates):
            if res:
                tea_results.append(res)

    # ------------------
    # Process Moon (多執行緒：生成 K 線，本地有 MA248 時免爬 Yahoo)
    # ------------------
    moon_results = []
    print("【進階處理】觀察區低檔科技股...")

    def process_moon(s):
        return format_stock_output(s)

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        for res in executor.map(process_moon, moon_candidates):
            if res:
                moon_results.append(res)

    # ------------------
    # Process Fifty (多執行緒：10 年月 MACD 檢查 + K 線)
    # ------------------
    fifty_results = []
    print("【進階處理】觀察區元大50 (月MACD檢查)...")

    def process_fifty(s):
        yf_10y = _download_yf(s['symbol'], period="10y", auto_adjust=True)
        passed, _ = check_monthly_macd_shrink(s['symbol'], yf_10y)
        if passed:
            return format_stock_output(s)
        return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        for res in executor.map(process_fifty, fifty_candidates):
            if res:
                fifty_results.append(res)

    return {
        "tea": tea_results,
        "moon": moon_results,
        "fifty": fifty_results,
    }


# ---------------------------------------------------------------------------
# ETF 專區
# ---------------------------------------------------------------------------


def _twse_realtime_quotes(symbols):
    """TWSE MIS 即時/當日報價。回傳 {sym: {date, open, high, low, close, prev_close, volume}}"""
    out = {}
    try:
        ex_ch = '|'.join(f"tse_{s}.tw" for s in symbols)
        res = requests.get(
            "https://mis.twse.com.tw/stock/api/getStockInfo.jsp",
            params={'ex_ch': ex_ch, 'json': 1, 'delay': 0},
            timeout=15,
        )
        for q in res.json().get('msgArray', []):
            def _num(k):
                try:
                    val = float(q.get(k))
                    return val if val > 0 else None
                except (TypeError, ValueError):
                    return None

            trade_z = None
            if isinstance(q.get('trade'), dict):
                try:
                    v = float(q['trade'].get('z'))
                    trade_z = v if v > 0 else None
                except (TypeError, ValueError):
                    trade_z = None

            # TWSE MIS 無最新撮合時 z 常為 "-"，此時嘗試以最佳買價首檔備援（僅限已有成交量時）
            best_bid = None
            vol_lots = _num('v') or 0
            if vol_lots > 0 and isinstance(q.get('b'), str):
                for part in q['b'].split('_'):
                    try:
                        bv = float(part)
                        if bv > 0:
                            best_bid = bv
                            break
                    except ValueError:
                        continue

            close = _num('z') or _num('pz') or trade_z or best_bid
            if close is None or not q.get('d'):
                continue
            out[q['c']] = {
                'date': pd.Timestamp(datetime.strptime(q['d'], '%Y%m%d')),
                'open': _num('o') or close,
                'high': _num('h') or close,
                'low': _num('l') or close,
                'close': close,
                'prev_close': _num('y'),
                'volume': vol_lots * 1000,  # MIS 的 v 單位是「張」
            }
    except Exception as e:
        print(f"  TWSE MIS 即時報價取得失敗: {e}")
    return out


def _yf_etf_fallback(sym, start_date):
    """yfinance 備援：回傳與 FinMind 相同欄位格式的未調整日線。"""
    try:
        df = yf.Ticker(f"{sym}.TW").history(start=start_date, auto_adjust=False)
        if df.empty:
            return pd.DataFrame()
        df = df.dropna(subset=['Close'])
        return pd.DataFrame(
            {
                'open': df['Open'].values,
                'high': df['High'].values,
                'low': df['Low'].values,
                'close': df['Close'].values,
                'volume': df['Volume'].values,
            },
            index=pd.DatetimeIndex(df.index.tz_localize(None) if df.index.tz else df.index),
        )
    except Exception:
        return pd.DataFrame()


def _infer_div_freq(div_dates):
    """依除息日間隔中位數推估配息頻率。"""
    if len(div_dates) < 2:
        return None
    gaps = pd.Series(sorted(div_dates)).diff().dropna().dt.days.tail(4)
    g = float(gaps.median())
    if g <= 45:
        return '月配息'
    if g <= 135:
        return '季配息'
    if g <= 270:
        return '半年配'
    return '年配息'


def process_etfs():
    long_etf_symbols = ['0050', '006208', '00631L', '00981A', '0052', '00662', '009816']
    high_div_etf_symbols = ['0056', '00878', '00919', '00929']

    freq_override = {'00631L': '不配息', '009816': '不配息', '00662': '不配息'}

    ch_names = {
        '0050': '元大台灣50', '006208': '富邦台50', '00631L': '元大台灣50正2',
        '00981A': '主動統一台股增長', '0052': '富邦科技', '00662': '富邦NASDAQ',
        '009816': '凱基台灣TOP50',
        '0056': '元大高股息', '00878': '國泰永續高股息',
        '00919': '群益台灣精選高息', '00929': '復華台灣科技優息',
    }

    all_symbols = long_etf_symbols + high_div_etf_symbols
    today = now_tw()
    # 往前多抓一年 (today.year - 3)，確保元旦跨年尚未開盤時 (curr_date 仍屬去年) 依然有前年底收盤價可算去年報酬
    start_date = f"{today.year - 3}-12-01"
    realtime = _twse_realtime_quotes(all_symbols)
    is_intraday = today.weekday() < 5 and (9 <= today.hour < 13 or (today.hour == 13 and today.minute < 35))

    def _process_single_etf(sym):
        try:
            name = ch_names.get(sym, sym)
            source = 'FinMind'

            px = _finmind_get('TaiwanStockPrice', sym, start_date)
            if not px.empty:
                px = px[px['close'] > 0]
                df = pd.DataFrame(
                    {
                        'open': px['open'].astype(float).values,
                        'high': px['max'].astype(float).values,
                        'low': px['min'].astype(float).values,
                        'close': px['close'].astype(float).values,
                        'volume': px['Trading_Volume'].astype(float).values,
                    },
                    index=pd.to_datetime(px['date']),
                )
            else:
                df = _yf_etf_fallback(sym, start_date)
                source = 'yfinance(備援)'
            if df.empty:
                return None
            df = df.sort_index()
            df = df[~df.index.duplicated(keep='last')]

            # 補上「今天」：FinMind 盤後約傍晚才更新，先用 TWSE MIS 當日報價
            rt = realtime.get(sym)
            used_realtime = False
            if rt and rt['date'] > df.index[-1]:
                if rt['prev_close'] and abs(rt['prev_close'] - df['close'].iloc[-1]) > 0.011:
                    print(f"  ⚠️ {sym} 昨收不一致：TWSE={rt['prev_close']} / {source}={df['close'].iloc[-1]}")
                df.loc[rt['date']] = [rt['open'], rt['high'], rt['low'], rt['close'], rt['volume']]
                source += '+TWSE盤中' if is_intraday else '+TWSE即時'
                used_realtime = True

            current_price = float(df['close'].iloc[-1])
            prev_price = float(df['close'].iloc[-2]) if len(df) > 1 else current_price
            change = current_price - prev_price
            change_percent = (change / prev_price) * 100 if prev_price else 0
            volume = int(df['volume'].iloc[-1] / 1000)
            recent_low = float(df['low'].tail(5).min())
            curr_date = df.index[-1]
            date_str = curr_date.strftime('%Y-%m-%d')
            curr_year, last_year = curr_date.year, curr_date.year - 1

            div_df = _finmind_get('TaiwanStockDividendResult', sym, start_date)
            split_df = _finmind_get('TaiwanStockSplitPrice', sym, start_date)

            divs = []
            if not div_df.empty:
                for _, r in div_df.iterrows():
                    cash = float(r.get('stock_and_cache_dividend') or 0)
                    before = float(r.get('before_price') or 0)
                    if cash > 0 and before > 0:
                        divs.append({
                            'date': pd.Timestamp(r['date']),
                            'cash': cash,
                            'before': before,
                            'after': float(r.get('after_price') or before - cash),
                        })
            elif source.startswith('yfinance'):
                try:
                    for d, v in yf.Ticker(f"{sym}.TW").dividends.items():
                        d = pd.Timestamp(d.date())
                        prev = df[df.index < d]
                        if v > 0 and not prev.empty:
                            b = float(prev['close'].iloc[-1])
                            divs.append({'date': d, 'cash': float(v), 'before': b, 'after': b - float(v)})
                except Exception:
                    pass
            divs.sort(key=lambda x: x['date'])

            splits = []
            if not split_df.empty:
                for _, r in split_df.iterrows():
                    b, a = float(r.get('before_price') or 0), float(r.get('after_price') or 0)
                    if b > 0 and a > 0:
                        splits.append({
                            'date': pd.Timestamp(r['date']),
                            'ratio': b / a,
                            'before': b,
                            'after': a,
                        })

            adj = df['close'].copy()
            for ev in splits:
                adj[adj.index < ev['date']] *= ev['after'] / ev['before']

            listing_date = df.index[0]
            listing_price_adj = float(df['open'].iloc[0]) * float(adj.iloc[0] / df['close'].iloc[0])
            fetched_from_start = listing_date > pd.Timestamp(start_date) + pd.Timedelta(days=10)

            def _year_end(y):
                s = adj[adj.index.year == y]
                return float(s.iloc[-1]) if not s.empty else None

            def _year_end_raw(y):
                s = df['close'][df.index.year == y]
                return (s.index[-1].strftime('%m/%d'), float(s.iloc[-1])) if not s.empty else (None, None)

            end_last = _year_end(last_year)
            end_before = _year_end(last_year - 1)
            end_last_md, end_last_raw = _year_end_raw(last_year)
            _, end_before_raw = _year_end_raw(last_year - 1)

            ytd_note = None
            if end_last:
                ytd = (float(adj.iloc[-1]) / end_last - 1) * 100
            elif fetched_from_start:
                ytd = (float(adj.iloc[-1]) / listing_price_adj - 1) * 100
                ytd_note = '上市起'
            else:
                ytd = None

            ly_note = None
            if end_last and end_before:
                last_year_perf = (end_last / end_before - 1) * 100
            elif end_last and fetched_from_start and listing_date.year == last_year:
                last_year_perf = (end_last / listing_price_adj - 1) * 100
                ly_note = '上市起'
            else:
                last_year_perf = None

            def _split_factor_after(d):
                f = 1.0
                for s in splits:
                    if s['date'] > d:
                        f *= s['ratio']
                return f

            ytd_divs = [d for d in divs if d['date'].year == curr_year]
            ly_divs = [d for d in divs if d['date'].year == last_year]
            ttm_divs = [d for d in divs if d['date'] > curr_date - pd.Timedelta(days=365)]

            ytd_yield = sum(d['cash'] / d['before'] for d in ytd_divs) * 100
            last_year_yield = sum(d['cash'] / d['before'] for d in ly_divs) * 100
            ttm_cash = sum(d['cash'] / _split_factor_after(d['date']) for d in ttm_divs)
            ttm_yield = ttm_cash / current_price * 100 if current_price else 0

            freq_str = freq_override.get(sym) or _infer_div_freq([d['date'] for d in divs])
            if not freq_str:
                freq_str = '尚未配息' if not divs else '未知'
            n_times = ETF_FREQ_TIMES.get(freq_str, 0)

            latest = divs[-1] if divs else None
            if latest and n_times:
                annualized_yield = round(latest['cash'] / latest['before'] * n_times * 100, 2)
            else:
                annualized_yield = None

            # 去年投入 100 萬台幣之總損益 (含價差 + 現金股息 + 股票分割)
            ly_1m_profit = None
            ly_1m_price_profit = None
            ly_1m_div_profit = None
            if end_last_raw is not None:
                p_start_ly = end_before_raw if end_before_raw is not None else (
                    float(df['open'][df.index.year == last_year].iloc[0])
                    if (fetched_from_start and listing_date.year == last_year) else None
                )
                if p_start_ly and p_start_ly > 0:
                    shares_1m = 1_000_000.0 / p_start_ly
                    ly_events = []
                    for s in splits:
                        if s['date'].year == last_year:
                            ly_events.append(('split', s['date'], s['ratio']))
                    for d in ly_divs:
                        ly_events.append(('div', d['date'], d['cash']))
                    ly_events.sort(key=lambda x: x[1])
                    cash_received = 0.0
                    for etype, _, val in ly_events:
                        if etype == 'split':
                            shares_1m *= val
                        elif etype == 'div':
                            cash_received += shares_1m * val
                    end_stock_val = shares_1m * end_last_raw
                    ly_1m_price_profit = round(end_stock_val - 1_000_000.0)
                    ly_1m_div_profit = round(cash_received)
                    ly_1m_profit = round((end_stock_val + cash_received) - 1_000_000.0)

            etf_data = {
                "symbol": sym,
                "name": name,
                "price": round(current_price, 2),
                "change": round(change, 2),
                "change_percent": round(change_percent, 2),
                "volume": volume,
                "suggested_buy_price": round(recent_low, 2),
                "date": date_str,
                "is_intraday": bool(used_realtime and is_intraday),
                "ytd": round(ytd, 2) if ytd is not None else None,
                "ytd_note": ytd_note,
                "last_year_perf": round(last_year_perf, 2) if last_year_perf is not None else None,
                "last_year_note": ly_note,
                "last_year_close": round(end_last_raw, 2) if end_last_raw is not None else None,
                "last_year_close_adj": round(end_last, 2) if end_last is not None else None,
                "last_year_end_md": end_last_md,
                "before_year_close": round(end_before_raw, 2) if end_before_raw is not None else None,
                "before_year_close_adj": round(end_before, 2) if end_before is not None else None,
                "last_year_1m_profit": ly_1m_profit,
                "last_year_1m_price_profit": ly_1m_price_profit,
                "last_year_1m_div_profit": ly_1m_div_profit,
                "listing_date": listing_date.strftime('%Y-%m-%d') if fetched_from_start else None,
                "div_freq": freq_str,
                "latest_div": round(latest['cash'], 4) if latest else None,
                "latest_ex_date": latest['date'].strftime('%Y-%m-%d') if latest else None,
                "annualized_yield": annualized_yield,
                "ttm_cash": round(ttm_cash, 4),
                "ttm_yield": round(ttm_yield, 2) if divs else None,
                "ytd_yield": round(ytd_yield, 2) if ytd_divs else None,
                "last_year_yield": round(last_year_yield, 2) if ly_divs else None,
                "ytd_div_count": len(ytd_divs),
                "last_year_div_count": len(ly_divs),
                "splits": [
                    {
                        "date": s['date'].strftime('%Y-%m-%d'),
                        "ratio": int(round(s['ratio'])),
                        "before": round(s['before'], 2),
                        "after": round(s['after'], 2),
                    }
                    for s in splits if s['date'].year >= last_year
                ],
                "data_source": source,
            }
            return (sym, etf_data)
        except Exception as e:
            print(f"Error processing ETF {sym}: {e}")
            return None

    long_etfs = []
    high_div_etfs = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        for result in executor.map(_process_single_etf, all_symbols):
            if result is None:
                continue
            sym, etf_data = result
            if sym in long_etf_symbols:
                long_etfs.append(etf_data)
            if sym in high_div_etf_symbols:
                high_div_etfs.append(etf_data)

    return long_etfs, high_div_etfs


# ---------------------------------------------------------------------------
# 全球指數
# ---------------------------------------------------------------------------


def _fetch_sox_constituent_volumes():
    """抓取費城半導體 30 檔成分股每日成交股數加總（失敗則以 SOXX ETF 備援）。"""
    sox_tickers = [
        'NVDA', 'TSM', 'AVGO', 'AMD', 'QCOM', 'TXN', 'MU', 'AMAT', 'INTC', 'LRCX',
        'ADI', 'KLAC', 'ASML', 'MRVL', 'NXPI', 'MPWR', 'ON', 'MCHP', 'TER', 'ENTG',
        'STM', 'SWKS', 'GFS', 'ONTO', 'LSCC', 'QRVO', 'AMKR', 'MTSI', 'COHR', 'ARM',
    ]
    vol_map = {}
    try:
        # 透過 _YF_LOCK 與 threads=2 避免 curl_cffi 多連線碰撞逾時
        with _YF_LOCK:
            df_sox = yf.download(sox_tickers, period='6mo', progress=False, threads=2)
        if not df_sox.empty and 'Volume' in df_sox:
            ok_cnt = int(df_sox['Volume'].dropna(how='all', axis=1).shape[1])
            if ok_cnt >= 25:
                vol_series = df_sox['Volume'].sum(axis=1)
                for d, val in vol_series.items():
                    if pd.notna(val) and val > 0:
                        vol_map[d.strftime('%Y-%m-%d')] = int(val)
    except Exception as e:
        print(f"Warning: SOX constituent volume fetch error: {e}")

    if not vol_map:
        try:
            df_soxx = _download_yf('SOXX', period='6mo')
            for d, row in df_soxx.iterrows():
                if pd.notna(row['Volume']):
                    vol_map[d.strftime('%Y-%m-%d')] = int(row['Volume'])
        except Exception:
            pass
    return vol_map


def _fetch_taiex_finmind():
    """從 FinMind 取得台股加權指數 K 線與台幣成交金額 (單位: 億元)，必要時補上 TWSE MIS 當日報價。"""
    start_str = (now_tw() - timedelta(days=200)).strftime('%Y-%m-%d')
    df = _finmind_get("TaiwanStockPrice", "TAIEX", start_str)
    if df is None or df.empty:
        return None
    df = df.sort_values('date').reset_index(drop=True)
    for col in ('close', 'open', 'max', 'min', 'Trading_money'):
        df[col] = pd.to_numeric(df[col], errors='coerce')
    df['Trading_money'] = df['Trading_money'].fillna(0)
    df = df.dropna(subset=['open', 'max', 'min', 'close'])
    if df.empty:
        return None

    # 若 FinMind 尚未更新今日加權指數，嘗試以 TWSE MIS tse_t00.tw 補齊今日 K 線
    rt_map = _twse_realtime_quotes(['t00'])
    rt = rt_map.get('t00')
    if rt:
        rt_date_str = rt['date'].strftime('%Y-%m-%d')
        if rt_date_str > str(df['date'].iloc[-1]):
            new_row = pd.DataFrame([{
                'date': rt_date_str,
                'open': rt['open'],
                'max': rt['high'],
                'min': rt['low'],
                'close': rt['close'],
                'Trading_money': 0.0,  # MIS 大盤端無精確總金額，顯示時以 0 略過
            }])
            df = pd.concat([df, new_row], ignore_index=True)

    df['ma5'] = df['close'].rolling(window=5).mean()
    df['ma20'] = df['close'].rolling(window=20).mean()

    current = float(df['close'].iloc[-1])
    prev = float(df['close'].iloc[-2]) if len(df) > 1 else current
    change = current - prev
    change_percent = (change / prev) * 100 if prev else 0

    history_data = []
    for _, row in df.tail(60).iterrows():
        money_100m = round(float(row['Trading_money']) / 1e8, 2)
        history_data.append({
            "date": str(row['date']),
            "open": round(float(row['open']), 2),
            "close": round(float(row['close']), 2),
            "low": round(float(row['min']), 2),
            "high": round(float(row['max']), 2),
            "volume": money_100m,
            "ma5": _safe_round(row['ma5'], 2),
            "ma20": _safe_round(row['ma20'], 2),
        })

    return {
        "symbol": "^TWII",
        "name": "台股加權指數",
        "price": round(current, 2),
        "change": round(change, 2),
        "change_percent": round(change_percent, 2),
        "volume_unit": "億元",
        "history": history_data,
    }


def fetch_indices():
    indices_list = [
        {'symbol': '^TWII', 'name': '台股加權指數'},
        {'symbol': '^SOX', 'name': '費城半導體'},
        {'symbol': '^DJI', 'name': '道瓊工業'},
        {'symbol': '^IXIC', 'name': 'NASDAQ'},
        {'symbol': '^GSPC', 'name': 'S&P 500'},
        {'symbol': '^N225', 'name': '日經225'},
        {'symbol': '^HSI', 'name': '香港恒生'},
    ]
    chart_symbols = {'^TWII', '^SOX', '^DJI', '^IXIC', '^GSPC'}

    sox_vol_map = _fetch_sox_constituent_volumes()

    def _fetch_single_index(idx):
        try:
            if idx['symbol'] == '^TWII':
                taiex_item = _fetch_taiex_finmind()
                if taiex_item:
                    return taiex_item

            # 非 K 線指數 (如日經 ^N225、恒生 ^HSI) 改抓 1mo，避免跨年或連假休市超過 5 天導致無資料
            period = '6mo' if idx['symbol'] in chart_symbols else '1mo'
            df = _download_yf(idx['symbol'], period=period)
            if df.empty:
                return None

            df = df.dropna(subset=['Open', 'High', 'Low', 'Close'])
            if df.empty:
                return None

            current = float(df['Close'].iloc[-1])
            prev = float(df['Close'].iloc[-2]) if len(df) > 1 else current
            change = current - prev
            change_percent = (change / prev) * 100 if prev else 0

            item = {
                "symbol": idx['symbol'],
                "name": idx['name'],
                "price": round(current, 2),
                "change": round(change, 2),
                "change_percent": round(change_percent, 2),
                "volume_unit": "股",
            }

            if idx['symbol'] in chart_symbols:
                df['ma5'] = df['Close'].rolling(window=5).mean()
                df['ma20'] = df['Close'].rolling(window=20).mean()
                history_data = []
                for d, row in df.tail(60).iterrows():
                    date_str = d.strftime('%Y-%m-%d')
                    vol_val = int(row['Volume']) if pd.notna(row['Volume']) else 0
                    if idx['symbol'] == '^SOX' and vol_val == 0:
                        vol_val = sox_vol_map.get(date_str, 0)
                    history_data.append({
                        "date": date_str,
                        "open": round(float(row['Open']), 2),
                        "close": round(float(row['Close']), 2),
                        "low": round(float(row['Low']), 2),
                        "high": round(float(row['High']), 2),
                        "volume": vol_val,
                        "ma5": _safe_round(row['ma5'], 2),
                        "ma20": _safe_round(row['ma20'], 2),
                    })
                item["history"] = history_data

            return item
        except Exception as e:
            print(f"Error fetching index {idx['symbol']}: {e}")
            return None

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        for res in executor.map(_fetch_single_index, indices_list):
            if res:
                results.append(res)
    return results


# ---------------------------------------------------------------------------
# JSON 輸出與清理
# ---------------------------------------------------------------------------


def scrub_nans(obj):
    """遞迴將 NaN/Inf 轉為 None，確保 JSON 輸出安全。"""
    if isinstance(obj, dict):
        return {k: scrub_nans(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [scrub_nans(v) for v in obj]
    elif isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return obj
    return obj


# ---------------------------------------------------------------------------
# 主程式
# ---------------------------------------------------------------------------


if __name__ == "__main__":
    if not os.path.exists(DB_PATH):
        init_database(150)

    data = run_screener()

    if os.environ.get('GITHUB_ACTIONS') == 'true':
        output_file = 'data.json'
    else:
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        output_file = os.path.join(base_dir, 'frontend', 'data.json')

    print("【進階處理】長期ETF區與高股息ETF區...")
    long_etfs_res, high_div_etfs_res = process_etfs()

    print("抓取全球指數資料...")
    indices_res = fetch_indices()

    # 記錄篩選歷史（以個股實際行情基準日 rec['date'] 寫入，避免週末／盤中寫錯日期）
    print("記錄篩選歷史...")
    now = now_tw()
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    for strat, records in [('tea', data['tea']), ('moon', data['moon']), ('fifty', data['fifty'])]:
        for rec in records:
            rec_date = rec.get('date') or now.strftime("%Y-%m-%d")
            cursor.execute(
                '''
                INSERT OR IGNORE INTO screened_history (date, symbol, name, screened_price, strategy)
                VALUES (?, ?, ?, ?, ?)
                ''',
                (rec_date, rec['symbol'], rec['name'], rec['price'], strat),
            )
    conn.commit()

    # 清理 60 天前舊篩選紀錄
    screened_cutoff = (now - timedelta(days=60)).strftime("%Y-%m-%d")
    cursor.execute("DELETE FROM screened_history WHERE date < ?", (screened_cutoff,))

    # 保留 400 個日曆天 (~265 個交易日)，兼顧 MA248 本地計算且不與 150 天補齊邏輯衝突
    quote_cutoff = (now - timedelta(days=400)).strftime("%Y-%m-%d")
    cursor.execute("DELETE FROM daily_quotes WHERE date < ?", (quote_cutoff,))
    conn.commit()
    cursor.execute("VACUUM")
    conn.close()

    # 匯出 JSON
    print("匯出資料至 JSON...")
    output = {
        "updated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "data": {
            "tea": sorted(data['tea'], key=lambda x: x['symbol']),
            "moon": sorted(data['moon'], key=lambda x: x['symbol']),
            "fifty": sorted(data['fifty'], key=lambda x: x['symbol']),
            "long_etf": long_etfs_res,
            "high_div": high_div_etfs_res,
            "indices": indices_res,
        },
    }

    clean_output = scrub_nans(output)
    with open(output_file, 'w', encoding='utf-8') as f:
        json.dump(clean_output, f, ensure_ascii=False, separators=(',', ':'))

    # 同步輸出 data.js，支援直接雙擊 index.html (file://) 免伺服器讀取最新本地資料
    js_output_file = os.path.splitext(output_file)[0] + '.js'
    with open(js_output_file, 'w', encoding='utf-8') as f:
        f.write('window.__LOCAL_STOCK_DATA__ = ')
        json.dump(clean_output, f, ensure_ascii=False, separators=(',', ':'))
        f.write(';\n')

    print(f"分析完成！法人篇:{len(data['tea'])} 低檔科技:{len(data['moon'])} 元大50:{len(data['fifty'])}")
