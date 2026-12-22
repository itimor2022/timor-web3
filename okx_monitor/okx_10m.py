#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
加密货币 10分钟（2×5m）成交量激增 + 前高/前低突破反转 信号

OKX 无 10m 周期 → 请求 5m K 线，每 2 根合并成 1 根 10m。

报警时机：
    默认只在 10m K 线刚收盘后的那一分钟（北京时间 x:10 / x:20 / x:30 ...）
    才真正发送 Telegram，避免在非边界时刻误报。
    --intrabar 盘中模式不受此限制。

信号：
    1. 成交量激增：K0 >= K1 × surge_ratio（默认 4.0）
    2. 前高/前低突破反转：
        看空：前4根K线中的最高价 == 最近30根K线的最高价
              且当前K收盘价 < 前4根每根K线的实体下沿（min(open, close)）
        看多：前4根K线中的最低价 == 最近30根K线的最低价
              且当前K收盘价 > 前4根每根K线的实体上沿（max(open, close)）

时间：北京时间 UTC+8
"""

import os
import re
import sys
import json
import argparse
import traceback
import requests
import pandas as pd

from datetime import timedelta, datetime, timezone
from dotenv import load_dotenv

load_dotenv()

# ============================================================
# 基础配置
# ============================================================

pd.set_option("display.max_columns", 1000)
pd.set_option("display.max_rows", 1000)
pd.set_option("display.width", 1000)
pd.set_option("display.max_colwidth", 1000)

TIMEZONE_OFFSET = 8

OKX_BAR_INTERVAL = "5m"
BAR_INTERVAL = "10m"
BAR_DURATION = timedelta(minutes=10)

SIGNAL_COOLDOWN = timedelta(minutes=10)

# 是否只在 10m K 线刚收盘时刻（x:10/x:20/...）才报警
ALERT_AT_BAR_CLOSE_ONLY = True

VOLUME_SURGE_RATIO = 4

# ★ 新的前高/前低突破反转信号参数
BREAKOUT_LOOKBACK = 49     # 近49K
BREAKOUT_PREV_BARS = 4     # 前4K
BREAKOUT_EPS = 1e-9        # 浮点比较容差

INTRABAR_MIN_PROGRESS = 1.0 / 3.0
INTRABAR_EXTRAPOLATE = True

LOG_RETENTION_DAYS = 3
STATE_FILE = "okx_10m_state.json"

TARGET_5M_BARS = 600

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
BASE_URL = f"https://api.telegram.org/bot{TOKEN}" if TOKEN else ""

CHAT_ID_MAP = {
    "BTC":   "-5068436114",
    "ETH":   "-5068436114",
    "SOL":   "-5068436114",
    "XQQQ":  "-4850300375",
    "XSOXL": "-4850300375",
    "XSNDK": "-4850300375",
    "XNVDA": "-4850300375",
    "XANT":  "-4850300375",
    "XMU":  "-4850300375",
    "ZEC":   "-4836241115",
    "HYPE":  "-4836241115",
    "XAU":   "-4836241115",
}


def get_chat_id(symbol):
    return CHAT_ID_MAP.get((symbol or "").upper(), "")


SYMBOL_MAP = {
    "BTC":   "BTC-USDT-SWAP",
    "ETH":   "ETH-USDT-SWAP",
    "SOL":   "SOL-USDT-SWAP",
    "ZEC":   "ZEC-USDT-SWAP",
    "HYPE":  "HYPE-USDT-SWAP",
    "XAU":   "AU-USDT-SWAP",
    "XQQQ":  "QQQ-USDT-SWAP",
    "XSNDK": "SNDK-USDT-SWAP",
    "XSOXL": "SOXL-USDT-SWAP",
    "XNVDA": "NVDA-USDT-SWAP",
    "XANT":  "ANT-USDT-SWAP",
    "XMU":  "MU-USDT-SWAP",
}


# ============================================================
# 报警时间窗口
# ============================================================

def should_alert_now(intrabar=False):
    """
    是否在允许报警的时间窗口内。
    - intrabar=True → 盘中模式，不限制
    - ALERT_AT_BAR_CLOSE_ONLY=False → 不限制
    - 否则要求北京时间分钟数 % 10 == 0（即 x:10, x:20, x:30... 那一分钟）
    """
    if intrabar or not ALERT_AT_BAR_CLOSE_ONLY:
        return True
    now = (
        pd.Timestamp.now(tz="UTC").tz_localize(None)
        + pd.Timedelta(hours=TIMEZONE_OFFSET)
    )
    return now.minute % 10 == 0


# ============================================================
# 状态管理
# ============================================================

def load_state():
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        print(f"读取状态文件失败: {e}")
        return {}


def save_state(state):
    temp_file = STATE_FILE + ".tmp"
    try:
        with open(temp_file, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=4)
        os.replace(temp_file, STATE_FILE)
    except Exception as e:
        print(f"保存状态文件失败: {e}")


def allow_signal(signal_type, symbol, ts, cooldown):
    state = load_state()
    key = f"{symbol}_{signal_type}"
    last_value = state.get(key)
    if not last_value:
        return True
    try:
        last_ts = pd.Timestamp(last_value)
        current_ts = pd.Timestamp(ts)
        if current_ts <= last_ts:
            return False
        if current_ts - last_ts < cooldown:
            return False
        return True
    except Exception:
        return True


def mark_signal_sent(signal_type, symbol, ts):
    state = load_state()
    state[f"{symbol}_{signal_type}"] = pd.Timestamp(ts).isoformat()
    save_state(state)


# ============================================================
# 日志清理
# ============================================================

def cleanup_old_logs(retention_days=LOG_RETENTION_DAYS):
    if retention_days <= 0:
        return

    now = (
        datetime.now(timezone.utc).replace(tzinfo=None)
        + timedelta(hours=TIMEZONE_OFFSET)
    )
    cutoff = now - timedelta(days=retention_days)
    cutoff_day = cutoff.replace(hour=0, minute=0, second=0, microsecond=0)

    removed_files = 0
    trimmed_files = 0

    date_pattern = re.compile(r"_(\d{8})_signal_10m\.txt$")

    for name in os.listdir("."):
        if not name.endswith("_signal_10m.txt"):
            continue
        m = date_pattern.search(name)
        if not m:
            continue
        try:
            file_date = datetime.strptime(m.group(1), "%Y%m%d")
        except ValueError:
            continue
        if file_date + timedelta(days=1) <= cutoff_day:
            try:
                os.remove(name)
                removed_files += 1
                print(f"[清理] 删除过期日志: {name}")
            except Exception as e:
                print(f"[清理] 删除 {name} 失败: {e}")

    append_suffixes = (
        "_10m_volume_surge_signal.txt",
        "_10m_breakout_signal.txt",
    )

    ts_pattern = re.compile(
        r"⏰\s*时间:\s*(\d{4})-(\d{2})-(\d{2})\s+\d{2}:\d{2}"
    )

    for name in os.listdir("."):
        if not any(name.endswith(s) for s in append_suffixes):
            continue

        try:
            with open(name, "r", encoding="utf-8") as f:
                content = f.read()
        except Exception as e:
            print(f"[清理] 读取 {name} 失败: {e}")
            continue

        blocks = content.split("\n\n")
        kept_blocks = []

        for block in blocks:
            if not block.strip():
                continue
            m = ts_pattern.search(block)
            if not m:
                kept_blocks.append(block)
                continue
            try:
                block_dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                kept_blocks.append(block)
                continue
            if block_dt >= cutoff_day:
                kept_blocks.append(block)

        new_content = "\n\n".join(kept_blocks)
        if new_content:
            new_content += "\n\n"

        if new_content != content:
            try:
                temp_file = name + ".tmp"
                with open(temp_file, "w", encoding="utf-8") as f:
                    f.write(new_content)
                os.replace(temp_file, name)
                trimmed_files += 1
                print(f"[清理] 截断过期记录: {name}")
            except Exception as e:
                print(f"[清理] 截断 {name} 失败: {e}")

    if removed_files or trimmed_files:
        print(
            f"[清理] 完成：删除 {removed_files} 个文件，"
            f"截断 {trimmed_files} 个文件"
        )


# ============================================================
# Telegram
# ============================================================

def send_message(msg, symbol=None):
    chat_id = get_chat_id(symbol)
    if not TOKEN or not chat_id:
        print("Telegram 配置缺失")
        return False
    try:
        response = requests.post(
            f"{BASE_URL}/sendMessage",
            data={"chat_id": chat_id, "text": msg},
            timeout=15,
        )
        response.raise_for_status()
        result = response.json()
        if not result.get("ok"):
            print(f"Telegram 返回失败: {result}")
            return False
        print("Telegram 消息发送成功")
        return True
    except requests.exceptions.RequestException as e:
        print(f"Telegram 网络异常: {e}")
        return False
    except Exception as e:
        print(f"Telegram 发送异常: {e}")
        return False


# ============================================================
# 获取 OKX K线（5m）并合并为 10m
# ============================================================

def _parse_okx_data(data):
    if not data:
        return None
    df = pd.DataFrame(
        data,
        columns=[
            "ts", "open", "high", "low", "close",
            "vol", "volCcy", "volCcyQuote", "confirm",
        ],
    )
    df["ts"] = (
        pd.to_datetime(df["ts"].astype("int64"), unit="ms")
        + pd.Timedelta(hours=TIMEZONE_OFFSET)
    )
    for col in ["open", "high", "low", "close", "vol"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["confirm"] = df["confirm"].astype(str)
    df = df.dropna(subset=["open", "high", "low", "close", "vol"])
    return df[["ts", "open", "high", "low", "close", "vol", "confirm"]]


def merge_5m_to_10m(df5):
    if df5 is None or df5.empty:
        return pd.DataFrame(
            columns=["ts", "open", "high", "low", "close", "vol", "confirm"]
        )

    df5 = df5.copy()
    df5["group"] = df5["ts"].dt.floor("10min")
    last_group = df5["group"].iloc[-1]

    rows = []
    for group_ts, g in df5.groupby("group", sort=True):
        g = g.sort_values("ts")
        n = len(g)
        is_last = (group_ts == last_group)

        if n < 2 and not is_last:
            continue

        open_ = float(g["open"].iloc[0])
        high = float(g["high"].max())
        low = float(g["low"].min())
        close = float(g["close"].iloc[-1])
        vol = float(g["vol"].sum())

        if n >= 2 and (g["confirm"] == "1").all():
            confirm = "1"
        else:
            confirm = "0"

        rows.append({
            "ts": group_ts,
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "vol": vol,
            "confirm": confirm,
        })

    if not rows:
        return pd.DataFrame(
            columns=["ts", "open", "high", "low", "close", "vol", "confirm"]
        )
    return pd.DataFrame(rows)


def get_candles(inst_id="BTC-USDT", total_5m_bars=TARGET_5M_BARS):
    df5_parts = []

    url = "https://www.okx.com/api/v5/market/candles"
    response = requests.get(
        url,
        params={"instId": inst_id, "bar": OKX_BAR_INTERVAL, "limit": 300},
        timeout=15,
    )
    response.raise_for_status()
    result = response.json()
    if result.get("code") != "0":
        raise RuntimeError(f"OKX接口错误: {result}")

    data = result.get("data", [])
    if not data:
        raise RuntimeError("OKX没有返回K线数据")

    df5 = _parse_okx_data(data)
    df5_parts.append(df5)

    while sum(len(p) for p in df5_parts) < total_5m_bars:
        oldest_ts = df5_parts[-1]["ts"].min()
        oldest_utc = pd.Timestamp(oldest_ts) - pd.Timedelta(hours=TIMEZONE_OFFSET)
        after_ms = int(oldest_utc.value // 10**6)

        url2 = "https://www.okx.com/api/v5/market/history-candles"
        try:
            response2 = requests.get(
                url2,
                params={
                    "instId": inst_id,
                    "bar": OKX_BAR_INTERVAL,
                    "limit": 100,
                    "after": str(after_ms),
                },
                timeout=15,
            )
            if response2.status_code != 200:
                break
            result2 = response2.json()
            if result2.get("code") != "0":
                break
            data2 = result2.get("data", [])
            if not data2:
                break
            df5_extra = _parse_okx_data(data2)
            if df5_extra is None or df5_extra.empty:
                break
            df5_parts.append(df5_extra)
        except Exception as e:
            print(f"[历史数据] 获取失败: {e}")
            break

    df5_all = pd.concat(df5_parts, ignore_index=True)
    df5_all = (
        df5_all.sort_values("ts")
        .drop_duplicates(subset=["ts"], keep="last")
        .reset_index(drop=True)
    )

    df10 = merge_5m_to_10m(df5_all)
    df10 = (
        df10.sort_values("ts")
        .drop_duplicates(subset=["ts"], keep="last")
        .reset_index(drop=True)
    )
    return df10


# ============================================================
# 指标
# ============================================================

def add_indicators(df):
    df = df.copy()
    df["change_pct"] = (df["close"] - df["open"]) / df["open"] * 100
    return df


# ============================================================
# 数据范围检查
# ============================================================

def check_data_range(df, target_date):
    ts_min = df["ts"].min()
    ts_max = df["ts"].max()
    target_start = pd.Timestamp(target_date)
    target_end = target_start + pd.Timedelta(days=1)

    print(f"数据范围: {ts_min} ~ {ts_max}（共 {len(df)} 根 10m）")
    print(f"目标日期: {target_date}（{target_start} ~ {target_end}）")

    in_range = df[(df["ts"] >= target_start) & (df["ts"] < target_end)]
    if in_range.empty:
        if ts_max < target_start:
            print(f"⚠️ 目标日期晚于数据范围（数据最新只到 {ts_max}）")
        elif ts_min >= target_end:
            print(
                f"⚠️ 目标日期早于数据范围（5m 最多约 {TARGET_5M_BARS} 根，"
                f"合并后约 {TARGET_5M_BARS // 2} 根 10m，最早只到 {ts_min}）"
            )
            print(f"   请用最近 2 天内的日期")
        else:
            print(f"⚠️ 目标日期在数据范围内，但没有该日的 K 线")
        return False

    print(f"✅ 目标日期共有 {len(in_range)} 根 K 线")
    return True


# ============================================================
# 信号检测函数
# ============================================================

def detect_volume_surge_signal(df, surge_ratio=VOLUME_SURGE_RATIO):
    if len(df) < 2:
        return None
    k0 = df.iloc[-1]
    k1 = df.iloc[-2]
    if k1["vol"] <= 0:
        return None
    ratio = k0["vol"] / k1["vol"]
    if ratio >= surge_ratio:
        return {
            "k0": k0, "k1": k1,
            "k0_vol": k0["vol"], "k1_vol": k1["vol"],
            "ratio": ratio, "surge_ratio": surge_ratio,
            "ts": k0["ts"],
        }
    return None


def detect_breakout_signal(
    df,
    lookback=BREAKOUT_LOOKBACK,
    prev_bars=BREAKOUT_PREV_BARS,
    eps=BREAKOUT_EPS,
):
    """
    前高/前低突破反转信号：

    看空：
        前 prev_bars 根K线中的最高价 == 近 lookback 根K线的最高价
        且 当前K收盘价 < 前 prev_bars 根每根的实体下沿 min(open, close)

    看多：
        前 prev_bars 根K线中的最低价 == 近 lookback 根K线的最低价
        且 当前K收盘价 > 前 prev_bars 根每根的实体上沿 max(open, close)
    """
    min_len = max(lookback, prev_bars + 1)
    if len(df) < min_len:
        return None

    k0 = df.iloc[-1]
    prev = df.iloc[-(prev_bars + 1):-1]     # 前 prev_bars 根（不含当前K）
    recent = df.iloc[-lookback:]            # 近 lookback 根（含当前K）

    if prev.empty or recent.empty:
        return None

    close = k0["close"]
    if pd.isna(close):
        return None

    # 前 prev_bars 根的极值
    prev_max_high = float(prev["high"].max())
    prev_min_low = float(prev["low"].min())

    # 近 lookback 根的极值
    recent_max_high = float(recent["high"].max())
    recent_min_low = float(recent["low"].min())

    # 前 prev_bars 根每根的实体上下沿
    prev_body_high = prev[["open", "close"]].max(axis=1).astype(float)
    prev_body_low = prev[["open", "close"]].min(axis=1).astype(float)

    # 看空：前4根最高价 == 近30K最高价，且 close < 前4根每根实体下沿
    if abs(prev_max_high - recent_max_high) < eps:
        if bool((close < prev_body_low).all()):
            return {
                "direction": "short",
                "k0": k0,
                "prev_extreme": prev_max_high,
                "recent_extreme": recent_max_high,
                "prev_body_low": float(prev_body_low.max()),
                "prev_body_high": float(prev_body_high.min()),
                "lookback": lookback,
                "prev_bars": prev_bars,
                "ts": k0["ts"],
            }

    # 看多：前4根最低价 == 近30K最低价，且 close > 前4根每根实体上沿
    if abs(prev_min_low - recent_min_low) < eps:
        if bool((close > prev_body_high).all()):
            return {
                "direction": "long",
                "k0": k0,
                "prev_extreme": prev_min_low,
                "recent_extreme": recent_min_low,
                "prev_body_low": float(prev_body_low.max()),
                "prev_body_high": float(prev_body_high.min()),
                "lookback": lookback,
                "prev_bars": prev_bars,
                "ts": k0["ts"],
            }

    return None


# ============================================================
# 盘中上下文
# ============================================================

def get_intrabar_context(df):
    if df.empty:
        return None
    open_df = df[df["confirm"] != "1"]
    if open_df.empty:
        return None

    k0 = open_df.iloc[-1]
    bar_start = pd.Timestamp(k0["ts"])
    bar_end = bar_start + BAR_DURATION

    now = (
        pd.Timestamp.now(tz="UTC").tz_localize(None)
        + pd.Timedelta(hours=TIMEZONE_OFFSET)
    )
    total_sec = BAR_DURATION.total_seconds()
    elapsed_sec = max(0.0, min((now - bar_start).total_seconds(), total_sec))
    progress = elapsed_sec / total_sec

    vol_actual = float(k0["vol"])
    vol_est = vol_actual / progress if (INTRABAR_EXTRAPOLATE and progress > 0) else vol_actual

    work_df = df.copy()
    vol_col = work_df.columns.get_loc("vol")
    work_df.iat[-1, vol_col] = vol_est

    return {
        "work_df": work_df,
        "k0_ts": bar_start,
        "bar_end": bar_end,
        "progress": progress,
        "elapsed_sec": elapsed_sec,
        "vol_actual": vol_actual,
        "vol_est": vol_est,
    }


# ============================================================
# 模拟模式格式化
# ============================================================

def format_volume_surge_signal(k, result):
    ts1 = k["ts"].strftime("%m-%d %H:%M")
    ts2 = (k["ts"] + BAR_DURATION).strftime("%m-%d %H:%M")
    return (
        f"{ts1} ~ {ts2} | {k['close']:,.2f} | {k['vol']:,.2f} | "
        f"{k['change_pct']:+,.2f}%\n"
        f" - 成交量激增信号: ({result['ratio']:.2f}倍, "
        f"K0 {result['k0_vol']:,.2f} / K1 {result['k1_vol']:,.2f})\n"
    )


def format_breakout_signal(k, result):
    ts1 = k["ts"].strftime("%m-%d %H:%M")
    ts2 = (k["ts"] + BAR_DURATION).strftime("%m-%d %H:%M")
    direction_cn = "看多" if result["direction"] == "long" else "看空"
    if result["direction"] == "short":
        extreme_label = "前4K最高 = 近30K最高"
    else:
        extreme_label = "前4K最低 = 近30K最低"
    return (
        f"{ts1} ~ {ts2} | {k['close']:,.2f} | {k['change_pct']:+,.2f}%\n"
        f" - 前高/前低突破反转信号（{direction_cn}）: "
        f"{extreme_label} {result['prev_extreme']:,.2f} | "
        f"前4K实体区间 {result['prev_body_low']:,.2f} ~ {result['prev_body_high']:,.2f}\n"
    )


# ============================================================
# 模拟模式扫描
# ============================================================

def scan_date(
    df, symbol_name, target_date,
    surge_ratio=VOLUME_SURGE_RATIO,
):
    print(f"开始模拟扫描 {symbol_name} 日期 {target_date}...")

    df = df[df["confirm"] == "1"].copy().reset_index(drop=True)

    if not check_data_range(df, target_date):
        print("❌ 无法扫描：目标日期不在 OKX 返回的数据范围内")
        return

    target_start = pd.Timestamp(target_date)
    target_end = target_start + pd.Timedelta(days=1)
    log_file = f"{symbol_name}_{target_date.strftime('%Y%m%d')}_signal_10m.txt"

    total_volume_surge = 0
    total_breakout = 0
    out_lines = []

    for i in range(1, len(df)):
        k0 = df.iloc[i]
        if not (target_start <= k0["ts"] < target_end):
            continue
        result = detect_volume_surge_signal(df.iloc[:i + 1], surge_ratio=surge_ratio)
        if result:
            out_lines.append(format_volume_surge_signal(k0, result) + "-" * 30 + "\n")
            total_volume_surge += 1

    min_idx = max(BREAKOUT_LOOKBACK, BREAKOUT_PREV_BARS + 1)
    for i in range(min_idx - 1, len(df)):
        k0 = df.iloc[i]
        if not (target_start <= k0["ts"] < target_end):
            continue
        result = detect_breakout_signal(df.iloc[:i + 1])
        if result:
            out_lines.append(format_breakout_signal(k0, result) + "-" * 30 + "\n")
            total_breakout += 1

    with open(log_file, "w", encoding="utf-8") as f:
        f.write(f"成交量激增阈值: {surge_ratio:.2f}x\n")
        f.write(
            f"前高/前低突破反转: 前{BREAKOUT_PREV_BARS}K极值 == "
            f"近{BREAKOUT_LOOKBACK}K极值\n"
        )
        f.write(f"成交量激增信号数量: {total_volume_surge}\n")
        f.write(f"前高/前低突破信号数量: {total_breakout}\n\n")
        for line in out_lines:
            f.write(line)

    print("\n========== 模拟扫描结果 ==========")
    print(f"交易对: {symbol_name}")
    print(f"日期: {target_date}")
    print(f"成交量激增信号: {total_volume_surge}")
    print(f"前高/前低突破信号: {total_breakout}")
    print(f"结果文件: {log_file}")

    if out_lines:
        print(f"\n=== {symbol_name} {target_date} 信号明细 ===")
        for line in out_lines:
            print(line)


# ============================================================
# 实时检测
# ============================================================

def check_volume_surge_latest(
    df, symbol_name="BTC",
    surge_ratio=VOLUME_SURGE_RATIO,
    intrabar_ctx=None,
):
    result = detect_volume_surge_signal(df, surge_ratio=surge_ratio)
    if not result:
        print(f"{symbol_name} 最新K线无成交量激增信号")
        return

    k0 = result["k0"]
    now_ts = result["ts"]
    print(
        f"{symbol_name} 检测到成交量激增信号 "
        f"{result['ratio']:.2f}倍（阈值 {surge_ratio:.2f}x）"
    )

    if not should_alert_now(intrabar=bool(intrabar_ctx)):
        print(f"{symbol_name} 不在报警时间窗口（北京时间整点10分）内，跳过")
        return

    if not allow_signal("volume_surge", symbol_name, now_ts, SIGNAL_COOLDOWN):
        print(f"{symbol_name} 成交量激增信号已发送或冷却中")
        return

    ts1 = k0["ts"].strftime("%Y-%m-%d %H:%M")
    ts2 = (k0["ts"] + BAR_DURATION).strftime("%Y-%m-%d %H:%M")

    tag = "（盘中预估）" if intrabar_ctx else ""
    msg = f"🚨 {symbol_name} 10m 成交量激增信号{tag}\n"
    msg += f"⏰ 时间: {ts1} ~ {ts2}\n"
    msg += f"💰 价格: {k0['close']:,.2f}\n"
    msg += f"📉 涨跌幅: {k0['change_pct']:+,.2f}%\n\n"

    if intrabar_ctx:
        msg += (
            f"⏳ 进度: {intrabar_ctx['progress']*100:.0f}%"
            f"（已过 {intrabar_ctx['elapsed_sec']/60:.1f} 分钟）\n"
        )
        msg += f"🔥 实际成交量: {intrabar_ctx['vol_actual']:,.2f}\n"
        msg += f"📈 估算完整量: {intrabar_ctx['vol_est']:,.2f}\n"
    else:
        msg += f"🔥 当前成交量: {result['k0_vol']:,.2f}\n"

    msg += f"📊 前1根成交量: {result['k1_vol']:,.2f}\n"
    msg += f"⚡ 激增倍数: {result['ratio']:.2f}x\n\n"
    msg += f"🔴 条件: K0 >= K1 × {surge_ratio:.2f}"

    if send_message(msg, symbol_name):
        mark_signal_sent("volume_surge", symbol_name, now_ts)
        with open(
            f"{symbol_name}_10m_volume_surge_signal.txt", "a", encoding="utf-8"
        ) as f:
            f.write(msg + "\n\n")
        print(f"已发送 {symbol_name} 成交量激增信号")


def check_breakout_latest(df, symbol_name="BTC", intrabar_ctx=None):
    result = detect_breakout_signal(df)
    if not result:
        print(f"{symbol_name} 最新K线无前高/前低突破信号")
        return

    k0 = result["k0"]
    now_ts = result["ts"]
    direction = result["direction"]
    direction_cn = "看多" if direction == "long" else "看空"
    emoji = "🔴" if direction == "short" else "🟢"

    print(f"{symbol_name} 检测到前高/前低突破反转信号（{direction_cn}）")

    if not should_alert_now(intrabar=bool(intrabar_ctx)):
        print(f"{symbol_name} 不在报警时间窗口（北京时间整点10分）内，跳过")
        return

    if not allow_signal("breakout", symbol_name, now_ts, SIGNAL_COOLDOWN):
        print(f"{symbol_name} 前高/前低突破信号已发送或冷却中")
        return

    ts1 = k0["ts"].strftime("%Y-%m-%d %H:%M")
    ts2 = (k0["ts"] + BAR_DURATION).strftime("%Y-%m-%d %H:%M")

    tag = "（盘中）" if intrabar_ctx else ""
    msg = f"{emoji} {symbol_name} 10m 前高/前低突破反转信号（{direction_cn}）{tag}\n"
    msg += f"⏰ 时间: {ts1} ~ {ts2}\n"
    msg += f"💰 价格: {k0['close']:,.2f}\n"
    msg += f"📉 涨跌幅: {k0['change_pct']:+,.2f}%\n"

    if direction == "short":
        msg += f"📈 前4K最高 = 近30K最高: {result['prev_extreme']:,.2f}\n"
        msg += f"🕯️ 当前收盘: {k0['close']:,.2f} < 前4K实体下沿 {result['prev_body_low']:,.2f}\n"
    else:
        msg += f"📉 前4K最低 = 近30K最低: {result['prev_extreme']:,.2f}\n"
        msg += f"🕯️ 当前收盘: {k0['close']:,.2f} > 前4K实体上沿 {result['prev_body_high']:,.2f}\n"

    if intrabar_ctx:
        msg += f"⏳ 盘中进度: {intrabar_ctx['progress']*100:.0f}%\n"

    msg += "\n"
    if direction == "short":
        msg += (
            f"🔴 条件: 前4K最高价是近30K最高价，"
            f"且当前K收盘低于前4K所有实体下沿"
        )
    else:
        msg += (
            f"🟢 条件: 前4K最低价是近30K最低价，"
            f"且当前K收盘高于前4K所有实体上沿"
        )

    if send_message(msg, symbol_name):
        mark_signal_sent("breakout", symbol_name, now_ts)
        with open(
            f"{symbol_name}_10m_breakout_signal.txt", "a", encoding="utf-8"
        ) as f:
            f.write(msg + "\n\n")
        print(f"已发送 {symbol_name} 前高/前低突破反转信号（{direction_cn}）")


# ============================================================
# 实时模式入口
# ============================================================

def run_live(
    df, symbol_name,
    surge_ratio=VOLUME_SURGE_RATIO,
    intrabar=False,
):
    print("\n========== 实时监控 ==========")
    print(f"交易对: {symbol_name}")
    print(
        f"模式: "
        f"{'盘中（检测未收盘K线）' if intrabar else '收盘后（检测最新已收盘K线）'}"
    )
    print(f"成交量激增阈值: {surge_ratio:.2f}x")
    print(
        f"前高/前低突破反转: "
        f"前{BREAKOUT_PREV_BARS}K极值 == 近{BREAKOUT_LOOKBACK}K极值"
    )
    print(f"仅在整点10分报警: {ALERT_AT_BAR_CLOSE_ONLY and not intrabar}")

    if intrabar:
        ctx = get_intrabar_context(df)
        if ctx is None:
            print("当前没有未收盘K线，回退到已收盘K线检测")
            intrabar = False
        else:
            print(
                f"盘中 K0: {ctx['k0_ts']} ~ {ctx['bar_end']}，"
                f"进度 {ctx['progress']*100:.1f}%"
            )
            print(
                f"实际成交量 {ctx['vol_actual']:,.2f} → "
                f"估算完整量 {ctx['vol_est']:,.2f}"
            )
            check_breakout_latest(df, symbol_name, ctx)

            if ctx["progress"] < INTRABAR_MIN_PROGRESS:
                print(
                    f"盘中进度过低（<{INTRABAR_MIN_PROGRESS*100:.0f}%），"
                    f"跳过成交量激增检测"
                )
            else:
                check_volume_surge_latest(
                    ctx["work_df"], symbol_name, surge_ratio, ctx
                )
            print("\n========== 盘中检测完成 ==========")
            return

    closed_df = (
        df[df["confirm"] == "1"]
        .copy()
        .sort_values("ts")
        .reset_index(drop=True)
    )
    min_len = max(BREAKOUT_LOOKBACK, 2)
    if len(closed_df) < min_len:
        print(f"已收盘K线不足 {min_len} 根，无法检测")
        return

    print(f"已收盘K线数量: {len(closed_df)}")
    latest = closed_df.iloc[-1]
    print(f"最新已收盘K线: {latest['ts']}")
    print(f"最新收盘价格: {latest['close']:,.2f}")
    print(f"最新成交量: {latest['vol']:,.2f}")
    print(f"最新涨跌幅: {latest['change_pct']:+.2f}%")

    check_breakout_latest(closed_df, symbol_name)
    check_volume_surge_latest(closed_df, symbol_name, surge_ratio)

    print("\n========== 实时检测完成 ==========")


# ============================================================
# 参数
# ============================================================

def parse_args():
    parser = argparse.ArgumentParser(
        description="加密货币 10m（2×5m）成交量激增 + 前高/前低突破反转",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument("symbol", help="交易对，例如 BTC / ETH / SOL")
    parser.add_argument("--live", action="store_true",
                        help="实时模式：检测最新已收盘K线并推送Telegram")
    parser.add_argument("--intrabar", action="store_true",
                        help="盘中模式：提前检测当前正在形成的K线")
    parser.add_argument("--date", type=str, default=None,
                        help="模拟模式指定日期 YYYY-MM-DD（必须在最近 2 天内）")
    parser.add_argument("--surge-ratio", type=float, default=VOLUME_SURGE_RATIO,
                        help=f"成交量激增阈值（默认 {VOLUME_SURGE_RATIO:.1f}）")
    return parser.parse_args()


# ============================================================
# 主程序
# ============================================================

def main():
    args = parse_args()

    cleanup_old_logs(LOG_RETENTION_DAYS)

    symbol = args.symbol.upper()
    if symbol not in SYMBOL_MAP:
        print(f"不支持的交易对: {symbol}")
        print(f"支持的交易对: {', '.join(SYMBOL_MAP.keys())}")
        sys.exit(1)

    inst_id = SYMBOL_MAP[symbol]
    surge_ratio = args.surge_ratio

    if surge_ratio <= 0:
        print("--surge-ratio 必须大于 0")
        sys.exit(1)

    live = args.live or args.intrabar
    intrabar = args.intrabar

    print("=" * 60)
    print(f"{symbol} {BAR_INTERVAL} 策略启动（数据源: OKX {OKX_BAR_INTERVAL}×2 合并）")
    print(f"交易对: {inst_id}")
    print(
        f"北京时间: "
        f"{datetime.now(timezone.utc) + timedelta(hours=TIMEZONE_OFFSET)}"
    )
    print(f"运行模式: {'盘中' if intrabar else ('实时' if live else '模拟')}")
    print(
        f"前高/前低突破反转: "
        f"前{BREAKOUT_PREV_BARS}K极值 == 近{BREAKOUT_LOOKBACK}K极值"
    )
    print(f"仅在整点10分报警: {ALERT_AT_BAR_CLOSE_ONLY and not intrabar}")

    target_date = None
    if not live:
        if args.date:
            try:
                target_date = datetime.strptime(args.date, "%Y-%m-%d").date()
            except ValueError:
                print(f"--date 格式错误: {args.date}")
                sys.exit(1)
        else:
            target_date = (
                datetime.now(timezone.utc) + timedelta(hours=TIMEZONE_OFFSET)
            ).date()
        print(f"目标日期: {target_date}")

    chat_id = get_chat_id(symbol)
    if chat_id:
        print(f"Telegram Chat ID: {chat_id} ({symbol})")
    else:
        print(f"Telegram Chat ID: 未配置 ({symbol})")
    print("=" * 60)

    try:
        df = get_candles(inst_id, total_5m_bars=TARGET_5M_BARS)
        if df.empty:
            print("没有获取到K线数据")
            return

        df = add_indicators(df)
        print(f"获取 10m K线数量: {len(df)}")

        if live:
            run_live(
                df, symbol, surge_ratio,
                intrabar=intrabar,
            )
        else:
            scan_date(
                df, symbol, target_date,
                surge_ratio=surge_ratio,
            )
    except Exception as e:
        print(f"运行出错: {e}")
        traceback.print_exc()


if __name__ == "__main__":
    main()