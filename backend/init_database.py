import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
import requests

# 固定指向專案根目錄的 market_data.db，避免從不同工作目錄執行時產生新的空 DB
DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'market_data.db')

TW_TZ = timezone(timedelta(hours=8))
ORDINARY_STOCK_RE = re.compile(r'^[1-9]\d{3}$')

_SESSION = requests.Session()
_SESSION.headers.update({'User-Agent': 'Mozilla/5.0'})


def now_tw():
    return datetime.now(TW_TZ)


def create_table():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS daily_quotes (
            date TEXT,
            symbol TEXT,
            name TEXT,
            open REAL,
            high REAL,
            low REAL,
            close REAL,
            volume INTEGER,
            PRIMARY KEY (date, symbol)
        )
    ''')
    # 加速 stock_screener.py 的 ORDER BY symbol, date 查詢
    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_daily_quotes_symbol_date
        ON daily_quotes (symbol, date)
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS screened_history (
            date TEXT,
            symbol TEXT,
            name TEXT,
            screened_price REAL,
            strategy TEXT,
            PRIMARY KEY (date, symbol, strategy)
        )
    ''')
    # 產業分類本地快取，避免 FinMind 暫時斷線時低檔科技股變 0 檔
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS stock_industry_cache (
            symbol TEXT PRIMARY KEY,
            industry TEXT,
            updated_at TEXT
        )
    ''')
    conn.commit()
    conn.close()


def cleanup_non_ordinary_stocks():
    """清理舊版 DB 殘留的權證／非四碼普通股，縮小資料庫體積並加速查詢。"""
    if not os.path.exists(DB_PATH):
        return 0
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    # 找出所有不屬於 1000-9999 普通股的 symbol
    cursor.execute("SELECT DISTINCT symbol FROM daily_quotes")
    bad_symbols = [
        row[0] for row in cursor.fetchall()
        if not ORDINARY_STOCK_RE.match(row[0].replace('.TW', '').replace('.TWO', ''))
    ]
    deleted = 0
    if bad_symbols:
        for i in range(0, len(bad_symbols), 500):
            chunk = bad_symbols[i:i + 500]
            placeholders = ','.join('?' * len(chunk))
            cursor.execute(f"DELETE FROM daily_quotes WHERE symbol IN ({placeholders})", chunk)
            deleted += cursor.rowcount
        conn.commit()
        print(f"  🧹 已清理舊版 DB 中 {len(bad_symbols)} 檔非普通股（共 {deleted:,} 筆權證/雜項紀錄）")
    conn.close()
    return deleted


def clean_number(text):
    if not isinstance(text, str):
        return text
    text = text.replace(',', '').strip()
    if text in ('--', '---', '', 'X0.00'):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def fetch_twse(date_str, retries=2):
    url = f"https://www.twse.com.tw/exchangeReport/MI_INDEX?response=json&date={date_str}&type=ALLBUT0999"
    for attempt in range(retries + 1):
        try:
            res = _SESSION.get(url, timeout=15)
            if res.status_code in (404, 429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(3 * (attempt + 1))
                continue
            res.raise_for_status()
            data = res.json()
            if data.get('stat') != 'OK':
                return []

            records = []
            for table in data.get('tables', []):
                fields = table.get('fields', [])
                if len(fields) > 8 and fields[0] == '證券代號':
                    for row in table.get('data', []):
                        if len(row) < 9:
                            continue
                        symbol = row[0].strip()
                        if not ORDINARY_STOCK_RE.match(symbol):
                            continue
                        name = row[1].strip()
                        vol = clean_number(row[2])
                        open_p = clean_number(row[5])
                        high_p = clean_number(row[6])
                        low_p = clean_number(row[7])
                        close_p = clean_number(row[8])

                        if close_p is not None and close_p > 0:
                            records.append((symbol, name, open_p, high_p, low_p, close_p, vol))
                    break
            return records
        except Exception as e:
            if attempt < retries:
                time.sleep(3 * (attempt + 1))
            else:
                print(f"TWSE error for {date_str}: {e}")
    return []


def fetch_tpex(date_str, retries=2):
    # TPEx 使用民國年
    roc_year = int(date_str[:4]) - 1911
    tpex_date = f"{roc_year}/{date_str[4:6]}/{date_str[6:8]}"
    url = (
        "https://www.tpex.org.tw/web/stock/aftertrading/otc_quotes_no1430/"
        f"stk_wn1430_result.php?l=zh-tw&o=json&d={tpex_date}&se=EW"
    )
    for attempt in range(retries + 1):
        try:
            res = _SESSION.get(url, timeout=15)
            if res.status_code in (404, 429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(3 * (attempt + 1))
                continue
            res.raise_for_status()
            data = res.json()

            records = []
            for table in data.get('tables', []):
                rows = table.get('data', [])
                fields = table.get('fields', [])
                if not rows:
                    continue
                # 確認是行情表（第一欄為代號），避免抓到統計表
                if fields and '代號' not in str(fields[0]):
                    continue
                for row in rows:
                    if len(row) < 8:
                        continue
                    symbol = row[0].strip()
                    if not ORDINARY_STOCK_RE.match(symbol):
                        continue
                    name = row[1].strip()
                    close_p = clean_number(row[2])
                    open_p = clean_number(row[4])
                    high_p = clean_number(row[5])
                    low_p = clean_number(row[6])
                    vol = clean_number(row[7])

                    if close_p is not None and close_p > 0:
                        records.append((symbol, name, open_p, high_p, low_p, close_p, vol))
                if records:
                    break
            return records
        except Exception as e:
            if attempt < retries:
                time.sleep(3 * (attempt + 1))
            else:
                print(f"TPEx error for {date_str}: {e}")
    return []


def init_database(days_needed=60, max_lookback_days=None):
    """確保最近 days_needed 個交易日的上市(.TW)與上櫃(.TWO)資料皆完整寫入 DB。"""
    create_table()
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()

    now = now_tw()
    current_date = now.replace(hour=0, minute=0, second=0, microsecond=0)
    # 盤後大表約 14:30 後才齊全，盤中執行時略過今日避免無效請求
    if now.weekday() < 5 and (now.hour < 14 or (now.hour == 14 and now.minute < 30)):
        current_date -= timedelta(days=1)

    if max_lookback_days is None:
        max_lookback_days = max(days_needed * 2 + 40, 60)

    days_collected = 0
    days_checked = 0
    consecutive_empty = 0
    max_consecutive_empty = 20

    print(f"開始檢查/下載最近 {days_needed} 個交易日的大表資料...")

    while days_collected < days_needed and days_checked < max_lookback_days:
        if current_date.weekday() >= 5:
            current_date -= timedelta(days=1)
            continue

        days_checked += 1
        date_str = current_date.strftime('%Y%m%d')
        db_date_str = current_date.strftime('%Y-%m-%d')

        # 分別檢查上市與上櫃是否皆有資料，避免單邊逾時失敗造成永久缺漏
        cursor.execute(
            """
            SELECT
                SUM(CASE WHEN symbol LIKE '%.TW' THEN 1 ELSE 0 END),
                SUM(CASE WHEN symbol LIKE '%.TWO' THEN 1 ELSE 0 END)
            FROM daily_quotes
            WHERE date = ?
            """,
            (db_date_str,)
        )
        tw_cnt, two_cnt = cursor.fetchone()
        tw_cnt = tw_cnt or 0
        two_cnt = two_cnt or 0

        if tw_cnt > 0 and two_cnt > 0:
            days_collected += 1
            consecutive_empty = 0
            current_date -= timedelta(days=1)
            continue

        need_tw = tw_cnt == 0
        need_two = two_cnt == 0
        missing_label = "上市+上櫃" if (need_tw and need_two) else ("上市" if need_tw else "上櫃")
        print(f"下載 {db_date_str} 資料 ({missing_label})...")

        twse_data = fetch_twse(date_str) if need_tw else []
        tpex_data = fetch_tpex(date_str) if need_two else []

        if len(twse_data) == 0 and len(tpex_data) == 0:
            if tw_cnt > 0 or two_cnt > 0:
                # 原本已有另一邊資料，補抓失敗時仍計入天數並提醒
                print(f"  ⚠️ {db_date_str} 補抓 {missing_label} 無資料，暫時略過。")
                days_collected += 1
            else:
                consecutive_empty += 1
                print(f"  {db_date_str} 無資料 (假日或連線異常)，繼續往前找...")
                if consecutive_empty >= max_consecutive_empty:
                    print(f"  ⚠️ 連續 {max_consecutive_empty} 個平日皆無資料，中止回溯（請檢查網路連線或交易所 API）。")
                    break
        else:
            consecutive_empty = 0
            insert_data = []
            for r in twse_data:
                insert_data.append((db_date_str, f"{r[0]}.TW", r[1], r[2], r[3], r[4], r[5], r[6]))
            for r in tpex_data:
                insert_data.append((db_date_str, f"{r[0]}.TWO", r[1], r[2], r[3], r[4], r[5], r[6]))

            cursor.executemany(
                '''
                INSERT OR IGNORE INTO daily_quotes
                (date, symbol, name, open, high, low, close, volume)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ''',
                insert_data
            )
            conn.commit()
            print(f"  {db_date_str}: 成功寫入上市 {len(twse_data)} 檔，上櫃 {len(tpex_data)} 檔。")
            days_collected += 1

        current_date -= timedelta(days=1)
        time.sleep(2.5)  # 避免被證交所/櫃買封鎖

    conn.close()
    print(f"資料庫檢查/更新完成！(已確認 {days_collected} 個交易日)")


if __name__ == '__main__':
    init_database(150)
