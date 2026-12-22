#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
加密货币 5分钟 K线 合并信号策略（从整点开始）

使用方法：

模拟模式：
    python okx_5m.py BTC

指定日期：
    python okx_5m.py BTC --date 2026-11-04

实时模式（单次检测，适合定时任务）：
    python okx_5m.py BTC --live

环境变量：
    TELEGRAM_BOT_TOKEN              必填，bot token

策略：
    K线周期：5分钟
    从最近的整点（minute==0）开始取 23 根K线（按时间顺序）：
      第1根（整点）到第12根 → h0（12根 = 60分钟）
      第13根到第23根       → h1（11根 = 55分钟）

    看多：h0 阳线 且 h1 阳线
    看空：h0 阴线 且 h1 阴线

    阳线：close > open
    阴线：close < open

时间：
    北京时间 UTC+8
"""

import os
import re
import sys
import json
import argparse
import traceback
import requests
import pandas as pd

from datetime import timedelta, datetime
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

# K线周期：5分钟
BAR_INTERVAL = "5m"

# 单根K线时长
BAR_DURATION = timedelta(minutes=5)

# 信号冷却：60分钟（约 12 根 5m K线）
SIGNAL_COOLDOWN = timedelta(minutes=60)

# 日志保留天数
LOG_RETENTION_DAYS = 3

# 状态文件
STATE_FILE = "okx_1h_5m_state.json"

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

BASE_URL = (
    f"https://api.telegram.org/bot{TOKEN}"
    if TOKEN else ""
)

CHAT_ID_MAP = {
    "BTC":   "-5068436114",
    "ETH":   "-5068436114",
    "SOL":   "-5068436114",
    "XQQQ":  "-4850300375",
    "XSOXL": "-4850300375",
    "XSNDK": "-4850300375",
    "XNVDA": "-4850300375",
    "XANT": "-4850300375",
    "XMU":  "-4850300375",
    "ZEC":   "-4836241115",
    "HYPE":  "-4836241115",
    "XAU":   "-4836241115",
}


def get_chat_id(symbol):
    return CHAT_ID_MAP.get((symbol or "").upper(), "")


# ============================================================
# 交易对映射
# ============================================================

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
    key = f"{symbol}_{signal_type}"
    state[key] = pd.Timestamp(ts).isoformat()
    save_state(state)


# ============================================================
# 日志清理
# ============================================================

def cleanup_old_logs(retention_days=LOG_RETENTION_DAYS):
    if retention_days <= 0:
        return

    now = datetime.utcnow() + timedelta(hours=TIMEZONE_OFFSET)
    cutoff = now - timedelta(days=retention_days)
    cutoff_day = cutoff.replace(
        hour=0, minute=0, second=0, microsecond=0
    )

    removed_files = 0
    trimmed_files = 0

    # 1. 模拟扫描日志：{symbol}_YYYYMMDD_signal_5m_1h.txt
    date_pattern = re.compile(r"_(\d{8})_signal_5m_1h\.txt$")

    for name in os.listdir("."):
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

    # 2. 实时追加日志：{symbol}_5m_hourly_signal.txt
    ts_pattern = re.compile(
        r"⏰\s*时间:\s*(\d{4})-(\d{2})-(\d{2})\s+\d{2}:\d{2}"
    )

    for name in os.listdir("."):
        if not name.endswith("_5m_hourly_signal.txt"):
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
                block_dt = datetime(
                    int(m.group(1)),
                    int(m.group(2)),
                    int(m.group(3))
                )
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
        return False

    try:
        response = requests.post(
            f"{BASE_URL}/sendMessage",
            data={"chat_id": chat_id, "text": msg},
            timeout=15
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

def get_candles(inst_id="BTC-USDT-SWAP", bar=BAR_INTERVAL):
    url = "https://www.okx.com/api/v5/market/candles"
    response = requests.get(
        url,
        params={"instId": inst_id, "bar": bar, "limit": 300},
        timeout=15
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
            "ts", "open", "high", "low", "close", "vol",
            "volCcy", "volCcyQuote", "confirm"
        ]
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
    df["is_bull"] = df["close"] > df["open"]
    df["is_bear"] = df["close"] < df["open"]
    df["change_pct"] = (
        (df["close"] - df["open"]) / df["open"] * 100
    )
    df["amplitude"] = df["high"] - df["low"]
    return df


# ============================================================
# 合并信号检测（从整点开始取 23 根 5m）
# ============================================================

def detect_hourly_signal(df, start_idx=None):
    """
    从最近的整点（minute==0）开始取 23 根 5m K线（按时间顺序）：
      第1根（整点）到第12根 → h0（12根 = 60分钟）
      第13根到第23根       → h1（11根 = 55分钟）

    看多：h0 阳线 且 h1 阳线
    看空：h0 阴线 且 h1 阴线

    参数:
        df        : 已收盘K线 DataFrame
        start_idx : 可选，指定第1根（整点）所在索引；
                    None 时自动选择最近的、其后 23 根完整的整点 K 线

    返回 None 或结果 dict。
    """
    if len(df) < 23:
        return None

    if start_idx is None:
        # 从后往前找最近的整点 K 线，且其后至少有 23 根
        start_idx = None
        for i in range(len(df) - 23, -1, -1):
            ts = df.iloc[i]["ts"]
            if ts.minute == 0:
                start_idx = i
                break
        if start_idx is None:
            return None
    else:
        if start_idx < 0 or start_idx + 23 > len(df):
            return None
        ts = df.iloc[start_idx]["ts"]
        if ts.minute != 0:
            return None

    win = df.iloc[start_idx:start_idx + 23].reset_index(drop=True)
    # index: 0~11 = 第1~12根 = h0
    #        12~23 = 第13~23根 = h1

    h0_rows = win.iloc[0:12]
    h1_rows = win.iloc[12:23]

    # h0 = 第1~12根
    h0_open = float(h0_rows.iloc[0]["open"])
    h0_close = float(h0_rows.iloc[-1]["close"])
    h0_high = float(h0_rows["high"].max())
    h0_low = float(h0_rows["low"].min())
    h0_is_bull = h0_close > h0_open
    h0_is_bear = h0_close < h0_open

    # h1 = 第13~23根
    h1_open = float(h1_rows.iloc[0]["open"])
    h1_close = float(h1_rows.iloc[-1]["close"])
    h1_high = float(h1_rows["high"].max())
    h1_low = float(h1_rows["low"].min())
    h1_is_bull = h1_close > h1_open
    h1_is_bear = h1_close < h1_open

    if h0_is_bull and h1_is_bull:
        signal = "bull"
    elif h0_is_bear and h1_is_bear:
        signal = "bear"
    else:
        return None

    h0_start = h0_rows.iloc[0]["ts"]
    h0_end = h0_rows.iloc[-1]["ts"] + BAR_DURATION
    h1_start = h1_rows.iloc[0]["ts"]
    h1_end = h1_rows.iloc[-1]["ts"] + BAR_DURATION

    h0_change_pct = (
        (h0_close - h0_open) / h0_open * 100 if h0_open else 0
    )
    h1_change_pct = (
        (h1_close - h1_open) / h1_open * 100 if h1_open else 0
    )

    return {
        "signal": signal,
        "ts": h1_rows.iloc[-1]["ts"],   # 用于冷却判断
        "start_ts": h0_rows.iloc[0]["ts"],  # 起点（整点）
        "h0": {
            "start": h0_start,
            "end": h0_end,
            "open": h0_open,
            "close": h0_close,
            "high": h0_high,
            "low": h0_low,
            "is_bull": h0_is_bull,
            "is_bear": h0_is_bear,
            "change_pct": h0_change_pct,
            "count": 12,
        },
        "h1": {
            "start": h1_start,
            "end": h1_end,
            "open": h1_open,
            "close": h1_close,
            "high": h1_high,
            "low": h1_low,
            "is_bull": h1_is_bull,
            "is_bear": h1_is_bear,
            "change_pct": h1_change_pct,
            "count": 11,
        },
    }


# ============================================================
# 实时检测
# ============================================================

def check_hourly_latest(df, symbol_name="BTC"):
    result = detect_hourly_signal(df)

    if not result:
        print(f"{symbol_name} 未找到从整点开始且23根完整的窗口，或形态不满足")
        return

    signal = result["signal"]
    now_ts = result["ts"]

    signal_type = "hourly_bull" if signal == "bull" else "hourly_bear"

    print(
        f"{symbol_name} 检测到 {signal_type} 信号 "
        f"(起点 {result['start_ts']})"
    )

    if not allow_signal(
        signal_type, symbol_name, now_ts, SIGNAL_COOLDOWN
    ):
        print(f"{symbol_name} {signal_type} 信号已经发送或处于冷却中")
        return

    h0 = result["h0"]
    h1 = result["h1"]

    h0_start = h0["start"].strftime("%Y-%m-%d %H:%M")
    h0_end = h0["end"].strftime("%Y-%m-%d %H:%M")
    h1_start = h1["start"].strftime("%Y-%m-%d %H:%M")
    h1_end = h1["end"].strftime("%Y-%m-%d %H:%M")

    if signal == "bull":
        emoji = "📈"
        title = f"{symbol_name} 1h 看多信号（h0 & h1 双阳线）"
    else:
        emoji = "📉"
        title = f"{symbol_name} 1h 看空信号（h0 & h1 双阴线）"

    msg = f"{emoji} {title}\n"
    msg += f"⏰ 时间: {h1_end}\n"
    msg += f"🎯 起点: {h0_start}（整点对齐）\n\n"
    msg += f"【h0 · 第1~12根 · 12×5m · 60分钟】\n"
    msg += f"⏰ {h0_start} ~ {h0_end}\n"
    msg += f"开: {h0['open']:,.2f} | 收: {h0['close']:,.2f}\n"
    msg += f"高: {h0['high']:,.2f} | 低: {h0['low']:,.2f}\n"
    msg += f"涨跌: {h0['change_pct']:+.2f}%\n"
    msg += f"形态: {'阳线 ✅' if h0['is_bull'] else '阴线 ✅'}\n\n"
    msg += f"【h1 · 第13~23根 · 11×5m · 55分钟】\n"
    msg += f"⏰ {h1_start} ~ {h1_end}\n"
    msg += f"开: {h1['open']:,.2f} | 收: {h1['close']:,.2f}\n"
    msg += f"高: {h1['high']:,.2f} | 低: {h1['low']:,.2f}\n"
    msg += f"涨跌: {h1['change_pct']:+.2f}%\n"
    msg += f"形态: {'阳线 ✅' if h1['is_bull'] else '阴线 ✅'}"

    if send_message(msg, symbol_name):
        mark_signal_sent(signal_type, symbol_name, now_ts)
        log_file = f"{symbol_name}_5m_hourly_signal.txt"
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(msg + "\n\n")
        print(f"已发送 {symbol_name} {signal_type} 信号")


# ============================================================
# 模拟模式
# ============================================================

def scan_date(df, symbol_name, target_date):
    print(f"开始模拟扫描 {symbol_name} 日期 {target_date}...")

    df = df[df["confirm"] == "1"].copy().reset_index(drop=True)

    target_start = pd.Timestamp(target_date)
    target_end = target_start + pd.Timedelta(days=1)

    log_file = (
        f"{symbol_name}_{target_date.strftime('%Y%m%d')}_signal_5m_1h.txt"
    )

    total_bull = 0
    total_bear = 0
    out_lines = []

    # i 为第23根（最新）的索引，start_idx = i - 23
    for i in range(23, len(df)):
        k1 = df.iloc[i]

        if not (target_start <= k1["ts"] < target_end):
            continue

        start_idx = i - 23
        if df.iloc[start_idx]["ts"].minute != 0:
            continue

        sub = df.iloc[:i + 1]
        result = detect_hourly_signal(sub, start_idx=start_idx)

        if not result:
            continue

        signal = result["signal"]
        if signal == "bull":
            total_bull += 1
            emoji = "📈"
            title = "看多信号（h0 & h1 双阳线）"
        else:
            total_bear += 1
            emoji = "📉"
            title = "看空信号（h0 & h1 双阴线）"

        h0 = result["h0"]
        h1 = result["h1"]

        ts = k1["ts"].strftime("%m-%d %H:%M")
        start_ts = h0["start"].strftime("%m-%d %H:%M")

        text = f"[{ts}] {emoji} {title}\n"
        text += f"  起点: {start_ts}（整点）\n"
        text += (
            f"  h0: 开 {h0['open']:,.2f} / 收 {h0['close']:,.2f} / "
            f"涨跌 {h0['change_pct']:+.2f}% | "
            f"{'阳' if h0['is_bull'] else '阴'}\n"
        )
        text += (
            f"  h1: 开 {h1['open']:,.2f} / 收 {h1['close']:,.2f} / "
            f"涨跌 {h1['change_pct']:+.2f}% | "
            f"{'阳' if h1['is_bull'] else '阴'}\n"
        )

        out_lines.append(text + "-" * 40 + "\n")

    with open(log_file, "w", encoding="utf-8") as f:
        f.write(f"=== {symbol_name} {target_date} 信号汇总 ===\n\n")
        f.write(f"看多信号数量: {total_bull}\n")
        f.write(f"看空信号数量: {total_bear}\n\n")
        for line in out_lines:
            f.write(line)

    print("\n========== 模拟扫描结果 ==========")
    print(f"交易对: {symbol_name}")
    print(f"日期: {target_date}")
    print(f"看多信号: {total_bull}")
    print(f"看空信号: {total_bear}")
    print(f"结果文件: {log_file}")

    if out_lines:
        print(f"\n=== {symbol_name} {target_date} 信号明细 ===")
        for line in out_lines:
            print(line)


# ============================================================
# 实时模式
# ============================================================

def run_live(df, symbol_name):
    print("\n========== 实时监控 ==========")
    print(f"交易对: {symbol_name}")
    print(f"K线周期: {BAR_INTERVAL}")
    print(f"原始K线数量: {len(df)}")

    unclosed = df[df["confirm"] != "1"]
    print(f"未收盘K线数量: {len(unclosed)}")

    closed_df = df[df["confirm"] == "1"].copy()
    closed_df = closed_df.sort_values("ts").reset_index(drop=True)

    if len(closed_df) < 23:
        print("已收盘K线不足23根，无法检测")
        return

    print(f"已收盘K线数量: {len(closed_df)}")

    # 找最近整点窗口
    auto_start = None
    for i in range(len(closed_df) - 23, -1, -1):
        if closed_df.iloc[i]["ts"].minute == 0:
            auto_start = i
            break

    if auto_start is None:
        print("\n未找到合适的整点起始窗口，无法检测")
        return

    win = closed_df.iloc[auto_start:auto_start + 23].reset_index(drop=True)

    h0_rows = win.iloc[0:12]
    h1_rows = win.iloc[12:23]

    h0_start = h0_rows.iloc[0]["ts"]
    h0_end = h0_rows.iloc[-1]["ts"] + BAR_DURATION
    h1_start = h1_rows.iloc[0]["ts"]
    h1_end = h1_rows.iloc[-1]["ts"] + BAR_DURATION

    h0_open = float(h0_rows.iloc[0]["open"])
    h0_close = float(h0_rows.iloc[-1]["close"])
    h0_high = float(h0_rows["high"].max())
    h0_low = float(h0_rows["low"].min())

    h1_open = float(h1_rows.iloc[0]["open"])
    h1_close = float(h1_rows.iloc[-1]["close"])
    h1_high = float(h1_rows["high"].max())
    h1_low = float(h1_rows["low"].min())

    h0_form = "阳" if h0_close > h0_open else ("阴" if h0_close < h0_open else "平")
    h1_form = "阳" if h1_close > h1_open else ("阴" if h1_close < h1_open else "平")

    print(f"\n检测窗口：{h0_start.strftime('%Y-%m-%d %H:%M')} ~ "
          f"{h1_end.strftime('%Y-%m-%d %H:%M')}（共23根5m）")
    print(f"\n【h0 · 第1~12根 · 12×5m】")
    print(f"  {h0_start.strftime('%m-%d %H:%M')} ~ {h0_end.strftime('%m-%d %H:%M')}")
    print(f"  开 {h0_open:,.2f} | 收 {h0_close:,.2f} | "
          f"高 {h0_high:,.2f} | 低 {h0_low:,.2f}")
    print(f"  形态 {h0_form}")
    print(f"\n【h1 · 第13~23根 · 11×5m】")
    print(f"  {h1_start.strftime('%m-%d %H:%M')} ~ {h1_end.strftime('%m-%d %H:%M')}")
    print(f"  开 {h1_open:,.2f} | 收 {h1_close:,.2f} | "
          f"高 {h1_high:,.2f} | 低 {h1_low:,.2f}")
    print(f"  形态 {h1_form}")

    check_hourly_latest(closed_df, symbol_name)

    print("\n========== 实时检测完成 ==========")


# ============================================================
# 参数
# ============================================================

def parse_args():
    parser = argparse.ArgumentParser(
        description="加密货币 5m 合并一小时 阴阳线信号策略（从整点开始取）",
        formatter_class=argparse.RawTextHelpFormatter
    )

    parser.add_argument(
        "symbol",
        help="交易对，例如 BTC / ETH / SOL"
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="实时模式：检测最新已收盘K线并推送Telegram"
    )
    parser.add_argument(
        "--date",
        type=str,
        default=None,
        help="模拟模式指定日期 YYYY-MM-DD"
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
    bar = BAR_INTERVAL

    print("=" * 60)
    print(f"{symbol} {bar} 合并阴阳策略（整点对齐）启动")
    print(f"交易对: {inst_id}")
    print(f"北京时间: {datetime.utcnow() + timedelta(hours=8)}")

    mode = "实时模式" if args.live else "模拟模式"
    print(f"运行模式: {mode}")

    if args.date:
        try:
            target_date = datetime.strptime(
                args.date, "%Y-%m-%d"
            ).date()
        except ValueError:
            print(f"--date 格式错误: {args.date}")
            sys.exit(1)
    else:
        target_date = (
            datetime.utcnow() + timedelta(hours=8)
        ).date()

    if not args.live:
        print(f"目标日期: {target_date}")

    chat_id = get_chat_id(symbol)
    if chat_id:
        print(f"Telegram Chat ID: {chat_id} ({symbol})")
    else:
        print(f"Telegram Chat ID: 未配置 ({symbol})")

    print("=" * 60)

    try:
        df = get_candles(inst_id, bar)

        if df.empty:
            print("没有获取到K线数据")
            return

        df = add_indicators(df)
        print(f"获取K线数量: {len(df)}")

        if args.live:
            run_live(df, symbol)
        else:
            scan_date(df, symbol, target_date)

    except Exception as e:
        print(f"运行出错: {e}")
        traceback.print_exc()


if __name__ == "__main__":
    # send_message("OKX 5m 合并阴阳策略（整点对齐）启动成功", "BTC")
    main()