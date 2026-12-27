#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
加密货币 15分钟 成交量激增 + MA55 穿透 + 影线 信号

使用方法：

实时模式：
    python okx_15m.py BTC --live

盘中模式（提前检测当前正在形成的K线）：
    python okx_15m.py BTC --intrabar

模拟模式：
    python okx_15m.py BTC --date 2026-12-13

自定义阈值：
    python okx_15m.py BTC --live --surge-ratio 4.0 --ma55-ratio 2.5 --wick-min-pct 0.4 --wick-recent-bars 5

信号：
    1. 成交量激增：K0 >= K1 × surge_ratio（默认 4.0）
    2. MA55 穿透：
        穿透：K0 实体横跨 MA55（min(open,close) < MA55 < max(open,close)）
        上方实体 = max(open,close) - MA55
        下方实体 = MA55 - min(open,close)
        看空：K0 阴线，下方实体 >= 上方实体 × ratio（默认 3）
        看多：K0 阳线，上方实体 >= 下方实体 × ratio
    3. 影线信号：
        上影线 = high - max(open, close)，幅度% = 上影线 / max(open,close) × 100
        下影线 = min(open, close) - low，幅度% = 下影线 / min(open,close) × 100
        看空：K0 上影线幅度 > 0.25%，且最近 5 根（含 K0）中有 K 的最高价 = 近 50 根最高价
        看多：K0 下影线幅度 > 0.25%，且最近 5 根（含 K0）中有 K 的最低价 = 近 50 根最低价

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

BAR_INTERVAL = "15m"
BAR_DURATION = timedelta(minutes=15)

SIGNAL_COOLDOWN = timedelta(minutes=15)

VOLUME_SURGE_RATIO = 4
MA55_LOOKBACK = 53
MA55_PIERCE_RATIO = 3.0

WICK_LOOKBACK = 37
WICK_MIN_PCT = 0.25
WICK_RECENT_BARS = 5

INTRABAR_MIN_PROGRESS = 1.0 / 3.0
INTRABAR_EXTRAPOLATE = True

LOG_RETENTION_DAYS = 3
STATE_FILE = "okx_15m_state.json"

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
    "XMU":   "-4850300375",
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
    "XMU":   "MU-USDT-SWAP",
}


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

    date_pattern = re.compile(r"_(\d{8})_signal_15m\.txt$")

    for name in os.listdir("."):
        if not name.endswith("_signal_15m.txt"):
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
        "_15m_volume_surge_signal.txt",
        "_15m_ma55_signal.txt",
        "_15m_volume_signal.txt",
        "_15m_body_break_signal.txt",
        "_15m_wick_signal.txt",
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
        print("需要环境变量: TELEGRAM_BOT_TOKEN")
        if symbol:
            print(f"以及: TELEGRAM_15M_CHAT_ID_{symbol.upper()} 或 TELEGRAM_15M_CHAT_ID")
        else:
            print("以及: TELEGRAM_15M_CHAT_ID")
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
# 获取 OKX K线
# ============================================================

def get_candles(inst_id="BTC-USDT", bar=BAR_INTERVAL):
    url = "https://www.okx.com/api/v5/market/candles"
    response = requests.get(
        url,
        params={"instId": inst_id, "bar": bar, "limit": 300},
        timeout=15,
    )
    response.raise_for_status()
    result = response.json()
    if result.get("code") != "0":
        raise RuntimeError(f"OKX接口错误: {result}")

    data = result.get("data", [])
    if not data:
        raise RuntimeError("OKX没有返回K线数据")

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
    df = (
        df.sort_values("ts")
        .drop_duplicates(subset=["ts"], keep="last")
        .reset_index(drop=True)
    )
    return df[["ts", "open", "high", "low", "close", "vol", "confirm"]]


# ============================================================
# 指标
# ============================================================

def add_indicators(df):
    df = df.copy()
    df["change_pct"] = (df["close"] - df["open"]) / df["open"] * 100
    df["ma55"] = df["close"].rolling(MA55_LOOKBACK).mean()
    return df


# ============================================================
# 数据范围检查
# ============================================================

def check_data_range(df, target_date):
    ts_min = df["ts"].min()
    ts_max = df["ts"].max()
    target_start = pd.Timestamp(target_date)
    target_end = target_start + pd.Timedelta(days=1)

    print(f"数据范围: {ts_min} ~ {ts_max}（共 {len(df)} 根）")
    print(f"目标日期: {target_date}（{target_start} ~ {target_end}）")

    in_range = df[(df["ts"] >= target_start) & (df["ts"] < target_end)]
    if in_range.empty:
        if ts_max < target_start:
            print(f"⚠️ 目标日期晚于数据范围（数据最新只到 {ts_max}）")
        elif ts_min >= target_end:
            print(
                f"⚠️ 目标日期早于数据范围（OKX 只返回最近 300 根，"
                f"约 3.1 天，最早只到 {ts_min}）"
            )
            print(f"   请用最近 3 天内的日期")
        else:
            print(f"⚠️ 目标日期在数据范围内，但没有该日的 K 线")
        return False

    print(f"✅ 目标日期共有 {len(in_range)} 根 K 线")
    return True


# ============================================================
# 信号 1：成交量激增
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


# ============================================================
# 信号 2：MA55 穿透
# ============================================================

def detect_ma55_signal(df, ratio=MA55_PIERCE_RATIO):
    if len(df) < MA55_LOOKBACK:
        return None

    k0 = df.iloc[-1]
    ma55 = k0["ma55"]
    if pd.isna(ma55):
        return None

    open_ = k0["open"]
    close = k0["close"]
    body_high = max(open_, close)
    body_low = min(open_, close)

    if not (body_low < ma55 < body_high):
        return None

    upper_body = body_high - ma55
    lower_body = ma55 - body_low

    if upper_body <= 0 or lower_body <= 0:
        return None

    if close < open_:
        if lower_body >= upper_body * ratio:
            return {
                "direction": "short",
                "k0": k0,
                "ma55": ma55,
                "upper_body": upper_body,
                "lower_body": lower_body,
                "body_ratio": lower_body / upper_body,
                "ratio": ratio,
                "ts": k0["ts"],
            }
    elif close > open_:
        if upper_body >= lower_body * ratio:
            return {
                "direction": "long",
                "k0": k0,
                "ma55": ma55,
                "upper_body": upper_body,
                "lower_body": lower_body,
                "body_ratio": upper_body / lower_body,
                "ratio": ratio,
                "ts": k0["ts"],
            }

    return None


# ============================================================
# 信号 3：影线信号（近50根新高/新低 + K0长影线）
# 说明：
#   - "近50根"窗口以 K0 为基准（K0 + 前49根）
#   - "新高/新低"不要求 K0 自己达到，最近 recent_bars 根内
#     有一根 K 的 high/low 达到近50最高/最低即可
#   - 影线幅度看 K0（信号K）
# ============================================================

def detect_wick_signal(
    df,
    lookback=WICK_LOOKBACK,
    min_pct=WICK_MIN_PCT,
    recent_bars=WICK_RECENT_BARS,
):
    if len(df) < lookback:
        return None

    k0 = df.iloc[-1]

    # 最近 lookback 根（含K0）作为50根窗口
    window_50 = df.iloc[-lookback:]
    recent_high = float(window_50["high"].max())
    recent_low = float(window_50["low"].min())

    # 最近 recent_bars 根（含K0）
    recent_bars_df = df.iloc[-recent_bars:] if len(df) >= recent_bars else df

    tol = 1e-9
    has_high_in_recent = bool(
        (recent_bars_df["high"] >= recent_high - tol).any()
    )
    has_low_in_recent = bool(
        (recent_bars_df["low"] <= recent_low + tol).any()
    )

    # K0 影线幅度
    open_ = float(k0["open"])
    close = float(k0["close"])
    high = float(k0["high"])
    low = float(k0["low"])

    body_top = max(open_, close)
    body_bottom = min(open_, close)

    upper_wick = high - body_top
    upper_wick_pct = (upper_wick / body_top * 100.0) if body_top > 0 else 0.0

    lower_wick = body_bottom - low
    lower_wick_pct = (lower_wick / body_bottom * 100.0) if body_bottom > 0 else 0.0

    # 看空：最近5根有K达到50最高，且K0上影线 > min_pct
    if has_high_in_recent and upper_wick_pct > min_pct:
        return {
            "direction": "short",
            "k0": k0,
            "wick_type": "upper",
            "wick": upper_wick,
            "wick_pct": upper_wick_pct,
            "recent_high": recent_high,
            "recent_low": recent_low,
            "lookback": lookback,
            "min_pct": min_pct,
            "recent_bars": recent_bars,
            "ts": k0["ts"],
        }

    # 看多：最近5根有K达到50最低，且K0下影线 > min_pct
    if has_low_in_recent and lower_wick_pct > min_pct:
        return {
            "direction": "long",
            "k0": k0,
            "wick_type": "lower",
            "wick": lower_wick,
            "wick_pct": lower_wick_pct,
            "recent_high": recent_high,
            "recent_low": recent_low,
            "lookback": lookback,
            "min_pct": min_pct,
            "recent_bars": recent_bars,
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
    elapsed_sec = (now - bar_start).total_seconds()
    elapsed_sec = max(0.0, min(elapsed_sec, total_sec))
    progress = elapsed_sec / total_sec

    vol_actual = float(k0["vol"])
    if INTRABAR_EXTRAPOLATE and progress > 0:
        vol_est = vol_actual / progress
    else:
        vol_est = vol_actual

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
    text = (
        f"{ts1} ~ {ts2} | "
        f"{k['close']:,.2f} | "
        f"{k['vol']:,.2f} | "
        f"{k['change_pct']:+,.2f}%\n"
    )
    text += (
        f" - 成交量激增信号: "
        f"({result['ratio']:.2f}倍, "
        f"K0 {result['k0_vol']:,.2f} / "
        f"K1 {result['k1_vol']:,.2f})\n"
    )
    return text


def format_ma55_signal(k, result):
    ts1 = k["ts"].strftime("%m-%d %H:%M")
    ts2 = (k["ts"] + BAR_DURATION).strftime("%m-%d %H:%M")
    direction_cn = "看空" if result["direction"] == "short" else "看多"
    text = (
        f"{ts1} ~ {ts2} | "
        f"{k['close']:,.2f} | "
        f"{k['change_pct']:+,.2f}%\n"
    )
    text += (
        f" - MA55 穿透信号（{direction_cn}）: "
        f"MA55 {result['ma55']:,.2f} | "
        f"上实体 {result['upper_body']:,.2f} / "
        f"下实体 {result['lower_body']:,.2f} = "
        f"{result['body_ratio']:.2f}x "
        f"(阈值 {result['ratio']:.1f}x)\n"
    )
    return text


def format_wick_signal(k, result):
    ts1 = k["ts"].strftime("%m-%d %H:%M")
    ts2 = (k["ts"] + BAR_DURATION).strftime("%m-%d %H:%M")
    direction_cn = "看空" if result["direction"] == "short" else "看多"
    wick_cn = "上影线" if result["wick_type"] == "upper" else "下影线"
    text = (
        f"{ts1} ~ {ts2} | "
        f"{k['close']:,.2f} | "
        f"{k['change_pct']:+,.2f}%\n"
    )
    text += (
        f" - {wick_cn}信号（{direction_cn}）: "
        f"K0 幅度 {result['wick_pct']:.2f}% "
        f"(阈值 {result['min_pct']:.2f}%) | "
        f"近{result['lookback']}高 {result['recent_high']:,.2f} / "
        f"近{result['lookback']}低 {result['recent_low']:,.2f} | "
        f"近{result['recent_bars']}根内有K达到\n"
    )
    return text


# ============================================================
# 模拟模式扫描
# ============================================================

def scan_date(
    df, symbol_name, target_date,
    surge_ratio=VOLUME_SURGE_RATIO,
    ma55_ratio=MA55_PIERCE_RATIO,
    wick_min_pct=WICK_MIN_PCT,
    wick_recent_bars=WICK_RECENT_BARS,
):
    print(f"开始模拟扫描 {symbol_name} 日期 {target_date}...")

    df = df[df["confirm"] == "1"].copy().reset_index(drop=True)

    if not check_data_range(df, target_date):
        print("❌ 无法扫描：目标日期不在 OKX 返回的数据范围内")
        return

    target_start = pd.Timestamp(target_date)
    target_end = target_start + pd.Timedelta(days=1)

    log_file = (
        f"{symbol_name}_"
        f"{target_date.strftime('%Y%m%d')}_signal_15m.txt"
    )

    total_volume_surge = 0
    total_ma55 = 0
    total_wick = 0
    out_lines = []

    # 成交量激增
    for i in range(1, len(df)):
        k0 = df.iloc[i]
        if not (target_start <= k0["ts"] < target_end):
            continue
        sub = df.iloc[:i + 1]
        result = detect_volume_surge_signal(sub, surge_ratio=surge_ratio)
        if result:
            out_lines.append(
                format_volume_surge_signal(k0, result) + "-" * 30 + "\n"
            )
            total_volume_surge += 1

    # MA55 穿透
    for i in range(MA55_LOOKBACK, len(df)):
        k0 = df.iloc[i]
        if not (target_start <= k0["ts"] < target_end):
            continue
        sub = df.iloc[:i + 1]
        result = detect_ma55_signal(sub, ratio=ma55_ratio)
        if result:
            out_lines.append(
                format_ma55_signal(k0, result) + "-" * 30 + "\n"
            )
            total_ma55 += 1

    # 影线信号
    for i in range(WICK_LOOKBACK - 1, len(df)):
        k0 = df.iloc[i]
        if not (target_start <= k0["ts"] < target_end):
            continue
        sub = df.iloc[:i + 1]
        result = detect_wick_signal(
            sub, min_pct=wick_min_pct, recent_bars=wick_recent_bars
        )
        if result:
            out_lines.append(
                format_wick_signal(k0, result) + "-" * 30 + "\n"
            )
            total_wick += 1

    with open(log_file, "w", encoding="utf-8") as f:
        f.write(f"成交量激增阈值: {surge_ratio:.2f}x\n")
        f.write(f"MA55 穿透倍数阈值: {ma55_ratio:.2f}x\n")
        f.write(f"影线最小幅度阈值: {wick_min_pct:.2f}%\n")
        f.write(f"影线新高/新低回溯根数: {wick_recent_bars}\n")
        f.write(f"成交量激增信号数量: {total_volume_surge}\n")
        f.write(f"MA55 穿透信号数量: {total_ma55}\n")
        f.write(f"影线信号数量: {total_wick}\n\n")
        for line in out_lines:
            f.write(line)

    print("\n========== 模拟扫描结果 ==========")
    print(f"交易对: {symbol_name}")
    print(f"日期: {target_date}")
    print(f"成交量激增阈值: {surge_ratio:.2f}x")
    print(f"MA55 穿透倍数阈值: {ma55_ratio:.2f}x")
    print(f"影线最小幅度阈值: {wick_min_pct:.2f}%")
    print(f"影线新高/新低回溯根数: {wick_recent_bars}")
    print(f"成交量激增信号: {total_volume_surge}")
    print(f"MA55 穿透信号: {total_ma55}")
    print(f"影线信号: {total_wick}")
    print(f"结果文件: {log_file}")

    if out_lines:
        print(f"\n=== {symbol_name} {target_date} 信号明细 ===")
        for line in out_lines:
            print(line)


# ============================================================
# 实时：成交量激增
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

    if not allow_signal("volume_surge", symbol_name, now_ts, SIGNAL_COOLDOWN):
        print(f"{symbol_name} 成交量激增信号已发送或冷却中")
        return

    ts1 = k0["ts"].strftime("%Y-%m-%d %H:%M")
    ts2 = (k0["ts"] + BAR_DURATION).strftime("%Y-%m-%d %H:%M")

    tag = "（盘中预估）" if intrabar_ctx else ""
    msg = f"🚨 {symbol_name} 15m 成交量激增信号{tag}\n"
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
            f"{symbol_name}_15m_volume_surge_signal.txt",
            "a", encoding="utf-8",
        ) as f:
            f.write(msg + "\n\n")
        print(f"已发送 {symbol_name} 成交量激增信号")


# ============================================================
# 实时：MA55 穿透
# ============================================================

def check_ma55_latest(
    df, symbol_name="BTC",
    ma55_ratio=MA55_PIERCE_RATIO,
    intrabar_ctx=None,
):
    result = detect_ma55_signal(df, ratio=ma55_ratio)
    if not result:
        print(f"{symbol_name} 最新K线无 MA55 穿透信号")
        return

    k0 = result["k0"]
    now_ts = result["ts"]
    direction = result["direction"]
    direction_cn = "看空" if direction == "short" else "看多"
    emoji = "🔴" if direction == "short" else "🟢"

    print(
        f"{symbol_name} 检测到 MA55 穿透信号（{direction_cn}，"
        f"实体比 {result['body_ratio']:.2f}x）"
    )

    if not allow_signal("ma55", symbol_name, now_ts, SIGNAL_COOLDOWN):
        print(f"{symbol_name} MA55 信号已发送或冷却中")
        return

    ts1 = k0["ts"].strftime("%Y-%m-%d %H:%M")
    ts2 = (k0["ts"] + BAR_DURATION).strftime("%Y-%m-%d %H:%M")

    tag = "（盘中）" if intrabar_ctx else ""
    msg = f"{emoji} {symbol_name} 15m MA55 穿透信号（{direction_cn}）{tag}\n"
    msg += f"⏰ 时间: {ts1} ~ {ts2}\n"
    msg += f"💰 价格: {k0['close']:,.2f}\n"
    msg += f"📉 涨跌幅: {k0['change_pct']:+,.2f}%\n"
    msg += f"📊 MA55: {result['ma55']:,.2f}\n"
    msg += f"🕯️ 实体: {k0['open']:,.2f} → {k0['close']:,.2f}\n"
    msg += (
        f"📐 上实体 {result['upper_body']:,.2f} / "
        f"下实体 {result['lower_body']:,.2f} = "
        f"{result['body_ratio']:.2f}x "
        f"(阈值 {ma55_ratio:.2f}x)\n"
    )

    if intrabar_ctx:
        msg += f"⏳ 盘中进度: {intrabar_ctx['progress']*100:.0f}%\n"

    msg += "\n"
    if direction == "short":
        msg += (
            f"🔴 条件: 阴线穿透 MA55，"
            f"下方实体 >= 上方实体 × {ma55_ratio:.2f}"
        )
    else:
        msg += (
            f"🟢 条件: 阳线穿透 MA55，"
            f"上方实体 >= 下方实体 × {ma55_ratio:.2f}"
        )

    if send_message(msg, symbol_name):
        mark_signal_sent("ma55", symbol_name, now_ts)
        with open(
            f"{symbol_name}_15m_ma55_signal.txt",
            "a", encoding="utf-8",
        ) as f:
            f.write(msg + "\n\n")
        print(f"已发送 {symbol_name} MA55 穿透信号（{direction_cn}）")


# ============================================================
# 实时：影线信号
# ============================================================

def check_wick_latest(
    df, symbol_name="BTC",
    wick_min_pct=WICK_MIN_PCT,
    wick_recent_bars=WICK_RECENT_BARS,
    intrabar_ctx=None,
):
    result = detect_wick_signal(
        df, min_pct=wick_min_pct, recent_bars=wick_recent_bars
    )
    if not result:
        print(f"{symbol_name} 最新K线无影线信号")
        return

    k0 = result["k0"]
    now_ts = result["ts"]
    direction = result["direction"]
    direction_cn = "看空" if direction == "short" else "看多"
    emoji = "🔴" if direction == "short" else "🟢"
    wick_cn = "上影线" if result["wick_type"] == "upper" else "下影线"

    print(
        f"{symbol_name} 检测到{wick_cn}信号（{direction_cn}，"
        f"K0幅度 {result['wick_pct']:.2f}%）"
    )

    if not allow_signal("wick", symbol_name, now_ts, SIGNAL_COOLDOWN):
        print(f"{symbol_name} 影线信号已发送或冷却中")
        return

    ts1 = k0["ts"].strftime("%Y-%m-%d %H:%M")
    ts2 = (k0["ts"] + BAR_DURATION).strftime("%Y-%m-%d %H:%M")

    tag = "（盘中）" if intrabar_ctx else ""
    msg = f"{emoji} {symbol_name} 15m {wick_cn}信号（{direction_cn}）{tag}\n"
    msg += f"⏰ 时间: {ts1} ~ {ts2}\n"
    msg += f"💰 价格: {k0['close']:,.2f}\n"
    msg += f"📉 涨跌幅: {k0['change_pct']:+,.2f}%\n"
    msg += (
        f"🕯️ 开/高/低/收: {k0['open']:,.2f} / {k0['high']:,.2f} / "
        f"{k0['low']:,.2f} / {k0['close']:,.2f}\n"
    )
    msg += (
        f"📏 K0 {wick_cn}幅度: {result['wick_pct']:.2f}% "
        f"(阈值 {wick_min_pct:.2f}%)\n"
    )
    msg += f"📊 近{result['lookback']}根最高: {result['recent_high']:,.2f}\n"
    msg += f"📊 近{result['lookback']}根最低: {result['recent_low']:,.2f}\n"
    msg += (
        f"🔎 新高/新低由近 {result['recent_bars']} 根内某 K 达到"
        f"（含 K0）\n"
    )

    if intrabar_ctx:
        msg += f"⏳ 盘中进度: {intrabar_ctx['progress']*100:.0f}%\n"

    msg += "\n"
    if direction == "short":
        msg += (
            f"🔴 条件: K0 上影线 > {wick_min_pct:.2f}%，"
            f"且近{result['recent_bars']}根内有 K 达到近"
            f"{result['lookback']}根最高价"
        )
    else:
        msg += (
            f"🟢 条件: K0 下影线 > {wick_min_pct:.2f}%，"
            f"且近{result['recent_bars']}根内有 K 达到近"
            f"{result['lookback']}根最低价"
        )

    if send_message(msg, symbol_name):
        mark_signal_sent("wick", symbol_name, now_ts)
        with open(
            f"{symbol_name}_15m_wick_signal.txt",
            "a", encoding="utf-8",
        ) as f:
            f.write(msg + "\n\n")
        print(f"已发送 {symbol_name} {wick_cn}信号（{direction_cn}）")


# ============================================================
# 实时模式入口
# ============================================================

def run_live(
    df, symbol_name,
    surge_ratio=VOLUME_SURGE_RATIO,
    ma55_ratio=MA55_PIERCE_RATIO,
    wick_min_pct=WICK_MIN_PCT,
    wick_recent_bars=WICK_RECENT_BARS,
    intrabar=False,
):
    print("\n========== 实时监控 ==========")
    print(f"交易对: {symbol_name}")
    print(
        f"模式: "
        f"{'盘中（检测未收盘K线）' if intrabar else '收盘后（检测最新已收盘K线）'}"
    )
    print(f"成交量激增阈值: {surge_ratio:.2f}x")
    print(f"MA55 穿透倍数阈值: {ma55_ratio:.2f}x")
    print(f"影线最小幅度阈值: {wick_min_pct:.2f}%")
    print(f"影线新高/新低回溯根数: {wick_recent_bars}")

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
            check_ma55_latest(df, symbol_name, ma55_ratio, ctx)
            check_wick_latest(
                df, symbol_name, wick_min_pct, wick_recent_bars, ctx
            )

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
    min_len = max(MA55_LOOKBACK, WICK_LOOKBACK, 2)
    if len(closed_df) < min_len:
        print(f"已收盘K线不足 {min_len} 根，无法检测")
        return

    print(f"已收盘K线数量: {len(closed_df)}")
    latest = closed_df.iloc[-1]
    print(f"最新已收盘K线: {latest['ts']}")
    print(f"最新收盘价格: {latest['close']:,.2f}")
    print(f"最新成交量: {latest['vol']:,.2f}")
    print(f"最新涨跌幅: {latest['change_pct']:+.2f}%")
    ma55_val = latest["ma55"]
    print(
        f"最新 MA55: {ma55_val:,.2f}"
        if not pd.isna(ma55_val)
        else "最新 MA55: N/A"
    )

    check_ma55_latest(closed_df, symbol_name, ma55_ratio)
    check_volume_surge_latest(closed_df, symbol_name, surge_ratio)
    check_wick_latest(
        closed_df, symbol_name, wick_min_pct, wick_recent_bars
    )

    print("\n========== 实时检测完成 ==========")


# ============================================================
# 参数
# ============================================================

def parse_args():
    parser = argparse.ArgumentParser(
        description="加密货币 15m 成交量激增 + MA55 穿透 + 影线",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument("symbol", help="交易对，例如 BTC / ETH / SOL")

    parser.add_argument(
        "--live", action="store_true",
        help="实时模式：检测最新已收盘K线并推送Telegram",
    )
    parser.add_argument(
        "--intrabar", action="store_true",
        help="盘中模式：提前检测当前正在形成的K线",
    )
    parser.add_argument(
        "--date", type=str, default=None,
        help="模拟模式指定日期 YYYY-MM-DD（必须在最近 3 天内）",
    )
    parser.add_argument(
        "--surge-ratio", type=float, default=VOLUME_SURGE_RATIO,
        help=f"成交量激增阈值（默认 {VOLUME_SURGE_RATIO:.1f}）",
    )
    parser.add_argument(
        "--ma55-ratio", type=float, default=MA55_PIERCE_RATIO,
        help=(
            "MA55 穿透倍数阈值：\n"
            "  阴线：下方实体 >= 上方实体 × ratio  → 看空\n"
            "  阳线：上方实体 >= 下方实体 × ratio  → 看多\n"
            f"默认 {MA55_PIERCE_RATIO:.1f}"
        ),
    )
    parser.add_argument(
        "--wick-min-pct", type=float, default=WICK_MIN_PCT,
        help=f"影线最小幅度百分比（默认 {WICK_MIN_PCT:.2f}%）",
    )
    parser.add_argument(
        "--wick-recent-bars", type=int, default=WICK_RECENT_BARS,
        help=(
            "影线信号中，新高/新低可由最近多少根 K 达到"
            "（含当前 K，默认 %d）" % WICK_RECENT_BARS
        ),
    )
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
    ma55_ratio = args.ma55_ratio
    wick_min_pct = args.wick_min_pct
    wick_recent_bars = args.wick_recent_bars

    if surge_ratio <= 0:
        print("--surge-ratio 必须大于 0")
        sys.exit(1)
    if ma55_ratio <= 0:
        print("--ma55-ratio 必须大于 0")
        sys.exit(1)
    if wick_min_pct <= 0:
        print("--wick-min-pct 必须大于 0")
        sys.exit(1)
    if wick_recent_bars < 1:
        print("--wick-recent-bars 必须 >= 1")
        sys.exit(1)

    live = args.live or args.intrabar
    intrabar = args.intrabar

    print("=" * 60)
    print(f"{symbol} {BAR_INTERVAL} 策略启动")
    print(f"交易对: {inst_id}")
    print(
        f"北京时间: "
        f"{datetime.now(timezone.utc) + timedelta(hours=TIMEZONE_OFFSET)}"
    )
    print(
        f"运行模式: "
        f"{'盘中' if intrabar else ('实时' if live else '模拟')}"
    )
    print(f"成交量激增阈值: {surge_ratio:.2f}x")
    print(f"MA55 穿透倍数阈值: {ma55_ratio:.2f}x")
    print(f"影线最小幅度阈值: {wick_min_pct:.2f}%")
    print(f"影线新高/新低回溯根数: {wick_recent_bars}")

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
        df = get_candles(inst_id, BAR_INTERVAL)
        if df.empty:
            print("没有获取到K线数据")
            return

        df = add_indicators(df)
        print(f"获取K线数量: {len(df)}")

        if live:
            run_live(
                df, symbol, surge_ratio,
                ma55_ratio,
                wick_min_pct=wick_min_pct,
                wick_recent_bars=wick_recent_bars,
                intrabar=intrabar,
            )
        else:
            scan_date(
                df, symbol, target_date,
                surge_ratio=surge_ratio,
                ma55_ratio=ma55_ratio,
                wick_min_pct=wick_min_pct,
                wick_recent_bars=wick_recent_bars,
            )

    except Exception as e:
        print(f"运行出错: {e}")
        traceback.print_exc()


if __name__ == "__main__":
    main()