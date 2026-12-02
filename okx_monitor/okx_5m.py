#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
加密货币 5分钟 布林信号策略 + 成交量激增信号 + 实体突破信号 + MA55趋势信号

使用方法：

模拟模式：
    python okx_5m.py BTC

指定日期：
    python okx_5m.py BTC --date 2026-11-04

实时模式（单次检测，适合定时任务）：
    python okx_5m.py BTC --live

开启详细诊断：
    python okx_5m.py BTC --debug

自定义成交量激增阈值：
    python okx_5m.py BTC --live --surge-ratio 4.0

环境变量：
    TELEGRAM_BOT_TOKEN              必填，bot token
    TELEGRAM_5m_CHAT_ID_{SYMBOL}   每个交易对独立 Chat ID（优先）
    TELEGRAM_5m_CHAT_ID            通用 Chat ID（回退）

策略：
    布林：20周期，2倍标准差
    成交量激增：K0 >= K1 × surge_ratio
    实体突破：K0 实体 > 前20根每一根实体，且 |涨跌幅| >= 0.6%
    MA55 趋势：
        看空：K4 开/收在 MA55 上方，K3/K2/K1 开收均在 MA55 下方
        看多：K4 开/收在 MA55 下方，K3/K2/K1 开收均在 MA55 上方

日志：
    自动清理，只保留最近 LOG_RETENTION_DAYS 天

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

# 单根K线时长（用于起止时间格式化）
BAR_DURATION = timedelta(minutes=15)

VOLUME_COOLDOWN = timedelta(minutes=15)

AMPLITUDE_COOLDOWN = timedelta(minutes=15)

# MA55 冷却
MA55_COOLDOWN = timedelta(minutes=15)

# 成交量激增倍数阈值：K0 >= K1 × 阈值
VOLUME_SURGE_RATIO = 3.5

# 实体突破信号：K0 实体 > 前20根每一根的实体
BODY_BREAK_LOOKBACK = 20

# 实体信号最小涨跌幅过滤（%），避免小实体噪音
BODY_MIN_CHANGE_PCT = 0.6

# MA55 周期
MA55_LOOKBACK = 55

# 日志保留天数
LOG_RETENTION_DAYS = 3

# 状态文件：跨进程记录已经推送的信号
STATE_FILE = "okx_5m_state.json"

# Telegram 配置从环境变量读取
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

BASE_URL = (
    f"https://api.telegram.org/bot{TOKEN}"
    if TOKEN else ""
)


CHAT_ID_MAP = {
    "BTC":  "-5068436114",
    "ETH":  "-5068436114",
    "XKORU":  "-5068436114",  # 3 35

    "XSOXL": "-4850300375",
    "XSNDK": "-4850300375",
    "XNVDA": "-4850300375",  # 2 5
    "XSHKYNIX": "-4850300375",
    "XMU": "-4850300375",
}


def get_chat_id(symbol):
    return CHAT_ID_MAP.get((symbol or "").upper(), "")


# ============================================================
# 交易对映射
# ============================================================

SYMBOL_MAP = {
    "BTC": "BTC-USDT",
    "ETH": "ETH-USDT",
    "SOL": "SOL-USDT",
    "ZEC": "ZEC-USDT",
    "HYPE": "HYPE-USDT",
    "XAU": "XAU-USDT",
    "XQQQ": "XQQQ-USDT",
    "XSNDK": "XSNDK-USDT",
    "XSOXL": "XSOXL-USDT",
    "XNVDA": "XNVDA-USDT",
}


# ============================================================
# 状态管理
# ============================================================

def load_state():
    """读取历史推送状态"""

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
    """保存历史推送状态"""

    temp_file = STATE_FILE + ".tmp"

    try:
        with open(temp_file, "w", encoding="utf-8") as f:
            json.dump(
                state,
                f,
                ensure_ascii=False,
                indent=4
            )

        os.replace(temp_file, STATE_FILE)

    except Exception as e:
        print(f"保存状态文件失败: {e}")


def allow_signal(signal_type, symbol, ts, cooldown):
    """
    判断是否允许发送信号。

    同时检查：
    1. 是否已经发送过当前K线
    2. 是否处于冷却时间
    """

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
    """发送成功后记录信号"""

    state = load_state()

    key = f"{symbol}_{signal_type}"

    state[key] = pd.Timestamp(ts).isoformat()

    save_state(state)


# ============================================================
# 日志清理：只保留最近 N 天
# ============================================================

def cleanup_old_logs(retention_days=LOG_RETENTION_DAYS):
    """
    清理日志，只保留最近 retention_days 天。

    处理两类文件：
    1. 按日期命名的扫描日志：
       {symbol}_YYYYMMDD_signal_5m.txt
       -> 文件名日期早于 cutoff 的直接删除

    2. 持续追加的实时日志：
       {symbol}_5m_volume_surge_signal.txt
       {symbol}_5m_body_break_signal.txt
       {symbol}_5m_ma55_signal.txt
       -> 按记录中的时间戳（YYYY-MM-DD HH:MM）过滤，只保留最近 N 天
    """

    if retention_days <= 0:
        return

    now = datetime.utcnow() + timedelta(hours=TIMEZONE_OFFSET)
    cutoff = now - timedelta(days=retention_days)
    cutoff_day = cutoff.replace(
        hour=0, minute=0, second=0, microsecond=0
    )

    removed_files = 0
    trimmed_files = 0

    # ---------- 1. 按日期命名的扫描日志 ----------
    date_pattern = re.compile(r"_(\d{8})_signal_5m\.txt$")

    for name in os.listdir("."):
        if not name.endswith("_signal_5m.txt"):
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

    # ---------- 2. 持续追加的实时日志 ----------
    append_suffixes = (
        "_5m_volume_surge_signal.txt",
        "_5m_body_break_signal.txt",
        "_5m_ma55_signal.txt",
    )

    # 匹配 "⏰ 时间: 2026-11-04 14:00 ~ 2026-11-04 14:15"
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
                # 无法识别时间的块，保守保留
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
    """发送 Telegram 消息"""

    chat_id = get_chat_id(symbol)

    if not TOKEN or not chat_id:
        print("Telegram 配置缺失")
        print("需要环境变量: TELEGRAM_BOT_TOKEN")
        if symbol:
            print(
                f"以及: TELEGRAM_5m_CHAT_ID_{symbol.upper()} "
                f"或 TELEGRAM_5m_CHAT_ID"
            )
        else:
            print("以及: TELEGRAM_5m_CHAT_ID")
        return False

    try:
        response = requests.post(
            f"{BASE_URL}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": msg
            },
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
        params={
            "instId": inst_id,
            "bar": bar,
            "limit": 300
        },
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
            "ts",
            "open",
            "high",
            "low",
            "close",
            "vol",
            "volCcy",
            "volCcyQuote",
            "confirm"
        ]
    )

    # 时间戳转换为北京时间
    df["ts"] = (
        pd.to_datetime(
            df["ts"].astype("int64"),
            unit="ms"
        )
        + pd.Timedelta(hours=TIMEZONE_OFFSET)
    )

    for col in ["open", "high", "low", "close", "vol"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df["confirm"] = df["confirm"].astype(str)

    df = df.dropna(
        subset=["open", "high", "low", "close", "vol"]
    )

    df = (
        df.sort_values("ts")
        .drop_duplicates(subset=["ts"], keep="last")
        .reset_index(drop=True)
    )

    return df[
        ["ts", "open", "high", "low", "close", "vol", "confirm"]
    ]


# ============================================================
# 布林指标 + MA55
# ============================================================

def add_indicators(df):

    df = df.copy()

    df["mid"] = df["close"].rolling(20).mean()
    df["std"] = df["close"].rolling(20).std()
    df["upper"] = df["mid"] + 2 * df["std"]
    df["lower"] = df["mid"] - 2 * df["std"]

    df["is_bull"] = df["close"] > df["open"]
    df["is_bear"] = df["close"] < df["open"]

    df["mid_price"] = (df["close"] + df["open"]) / 2

    # 涨跌幅
    df["change_pct"] = (
        (df["close"] - df["open"])
        / df["open"]
        * 100
    )

    # BBQ
    df["bbq"] = (df["mid_price"] - df["mid"]).abs()
    df["bbq_min"] = df["bbq"].rolling(7).min()

    # EMA
    df["ema5"] = df["close"].ewm(span=5, adjust=False).mean()

    # 振幅
    df["amplitude"] = df["high"] - df["low"]

    # K线实体
    df["body"] = (df["close"] - df["open"]).abs()

    # 前 N 根最大实体（shift(1) 排除当前K）
    df["body_max_prev20"] = (
        df["body"].shift(1).rolling(BODY_BREAK_LOOKBACK).max()
    )

    # MA55
    df["ma55"] = df["close"].rolling(MA55_LOOKBACK).mean()

    return df


# ============================================================
# 涨跌幅信号
# ============================================================

def detect_amplitude_signal(df):
    """
    条件：

    1. 当前K0振幅 >= 前5根K线平均振幅 * 2
    2. 当前K0涨跌幅绝对值 >= 0.6%
    """

    if len(df) < 6:
        return None

    k0 = df.iloc[-1]
    prev = df.iloc[-6:-1]

    avg_amplitude = prev["amplitude"].mean()

    if avg_amplitude <= 0:
        return None

    k0_amplitude = k0["amplitude"]
    ratio = k0_amplitude / avg_amplitude
    abs_change = abs(k0["change_pct"])

    if ratio >= 2.0 and abs_change >= 0.6:

        return {
            "k0": k0,
            "ts": k0["ts"],
            "k0_amplitude": k0_amplitude,
            "avg_amplitude": avg_amplitude,
            "ratio": ratio,
            "change_pct": k0["change_pct"]
        }

    return None


# ============================================================
# 成交量激增信号（K0 >= K1 * ratio）
# ============================================================

def detect_volume_surge_signal(df, surge_ratio=VOLUME_SURGE_RATIO):
    """
    成交量激增信号：

    K0 >= K1 × surge_ratio

    surge_ratio 默认 3.5

    K0：当前检测K线
    K1：前1根
    """

    if len(df) < 2:
        return None

    k0 = df.iloc[-1]
    k1 = df.iloc[-2]

    if k1["vol"] <= 0:
        return None

    ratio = k0["vol"] / k1["vol"]

    if ratio >= surge_ratio:

        return {
            "k0": k0,
            "k1": k1,
            "k0_vol": k0["vol"],
            "k1_vol": k1["vol"],
            "ratio": ratio,
            "surge_ratio": surge_ratio,
            "ts": k0["ts"]
        }

    return None


# ============================================================
# 实体突破信号（K0 实体 > 前20根每一根实体）
# ============================================================

def detect_body_break_signal(
    df,
    lookback=BODY_BREAK_LOOKBACK,
    min_change_pct=BODY_MIN_CHANGE_PCT
):
    """
    实体突破信号：

    K0 实体 > 前 lookback 根中每一根的实体（即 > 前N根最大实体）
    且 |K0 涨跌幅| >= min_change_pct

    K0 实体 = |close - open|
    前N根最大实体不含 K0 本身（shift(1)）
    """

    if len(df) < lookback + 2:
        return None

    k0 = df.iloc[-1]

    body = k0["body"]
    body_max_prev = k0["body_max_prev20"]

    if pd.isna(body) or pd.isna(body_max_prev) or body_max_prev <= 0:
        return None

    abs_change = abs(k0["change_pct"])

    # 严格大于前20根中每一根
    if body > body_max_prev and abs_change >= min_change_pct:

        return {
            "k0": k0,
            "ts": k0["ts"],
            "body": body,
            "body_max_prev": body_max_prev,
            "ratio": body / body_max_prev,
            "change_pct": k0["change_pct"],
        }

    return None


# ============================================================
# MA55 趋势信号
# ============================================================

def detect_ma55_signal(df):
    """
    MA55 趋势信号：

    看空：
        K4 的 open 或 close 在 MA55 上方
        且 K3 / K2 / K1 的 open 和 close 全部在 MA55 下方

    看多：
        K4 的 open 或 close 在 MA55 下方
        且 K3 / K2 / K1 的 open 和 close 全部在 MA55 上方

    K1：前1根，K2：前2根，K3：前3根，K4：前4根
    """

    if len(df) < MA55_LOOKBACK + 5:
        return None

    k1 = df.iloc[-2]
    k2 = df.iloc[-3]
    k3 = df.iloc[-4]
    k4 = df.iloc[-5]

    ma55 = k4["ma55"]
    if pd.isna(ma55):
        return None

    # K4 的 open 或 close 在 MA55 上方
    k4_above = (k4["open"] > ma55) or (k4["close"] > ma55)
    # K4 的 open 或 close 在 MA55 下方
    k4_below = (k4["open"] < ma55) or (k4["close"] < ma55)

    # K3/K2/K1 的 open 和 close 全部在 MA55 下方
    k123_all_below = all(
        (k["open"] < k["ma55"]) and (k["close"] < k["ma55"])
        for k in (k1, k2, k3)
    )

    # K3/K2/K1 的 open 和 close 全部在 MA55 上方
    k123_all_above = all(
        (k["open"] > k["ma55"]) and (k["close"] > k["ma55"])
        for k in (k1, k2, k3)
    )

    if k4_above and k123_all_below:
        return {
            "direction": "short",
            "k1": k1,
            "k2": k2,
            "k3": k3,
            "k4": k4,
            "ma55": ma55,
            "ts": k1["ts"],  # 用 K1 时间作为信号时间
        }

    if k4_below and k123_all_above:
        return {
            "direction": "long",
            "k1": k1,
            "k2": k2,
            "k3": k3,
            "k4": k4,
            "ma55": ma55,
            "ts": k1["ts"],
        }

    return None


# ============================================================
# 信号格式化
# ============================================================

def format_volume_surge_signal(k, result):

    ts1 = (k["ts"] - BAR_DURATION).strftime("%m-%d %H:%M")
    ts2 = k["ts"].strftime("%m-%d %H:%M")

    text = (
        f"{ts1} ~ {ts2} | "
        f"{k['close']:,.2f} | "
        f"{k['vol']:,.2f} | "
        f"{k['change_pct']:,.2f}%\n"
    )

    text += (
        f" - 成交量激增信号: "
        f"({result['ratio']:.2f}倍, "
        f"K0 {result['k0_vol']:,.2f} / "
        f"K1 {result['k1_vol']:,.2f})\n"
    )

    return text


def format_amplitude_signal(k, result):

    ts1 = (k["ts"] - BAR_DURATION).strftime("%m-%d %H:%M")
    ts2 = k["ts"].strftime("%m-%d %H:%M")

    text = (
        f"{ts1} ~ {ts2} | "
        f"{k['close']:,.2f} | "
        f"{k['vol']:,.2f} | "
        f"{k['change_pct']:,.2f}%\n"
    )

    text += (
        f" - 涨跌幅信号: "
        f"振幅 {result['k0_amplitude']:,.2f} / "
        f"均值 {result['avg_amplitude']:,.2f} = "
        f"{result['ratio']:.2f}倍, "
        f"涨跌幅 {result['change_pct']:.2f}%\n"
    )

    return text


def format_body_break_signal(k, result):

    ts1 = (k["ts"] - BAR_DURATION).strftime("%m-%d %H:%M")
    ts2 = k["ts"].strftime("%m-%d %H:%M")

    text = (
        f"{ts1} ~ {ts2} | "
        f"{k['close']:,.2f} | "
        f"{k['vol']:,.2f} | "
        f"{k['change_pct']:,.2f}%\n"
    )

    text += (
        f" - 实体突破信号: "
        f"实体 {result['body']:,.2f} > "
        f"前20最大 {result['body_max_prev']:,.2f} "
        f"({result['ratio']:.2f}倍), "
        f"涨跌幅 {result['change_pct']:.2f}%\n"
    )

    return text


def format_ma55_signal(k, result):

    ts1 = (k["ts"] - BAR_DURATION).strftime("%m-%d %H:%M")
    ts2 = k["ts"].strftime("%m-%d %H:%M")

    direction = "看多" if result["direction"] == "long" else "看空"

    text = (
        f"{ts1} ~ {ts2} | "
        f"{k['close']:,.2f} | "
        f"{k['vol']:,.2f} | "
        f"{k['change_pct']:,.2f}%\n"
    )

    text += (
        f" - MA55 趋势信号: {direction}, "
        f"MA55 {result['ma55']:,.2f}\n"
    )

    return text


# ============================================================
# 模拟模式：扫描指定日期
# ============================================================

def scan_date(
    df,
    symbol_name,
    target_date,
    debug=False,
    surge_ratio=VOLUME_SURGE_RATIO,
):

    print(
        f"开始模拟扫描 {symbol_name} 日期 {target_date}..."
    )

    # 历史模拟同样只使用已收盘K线
    df = df[df["confirm"] == "1"].copy().reset_index(drop=True)

    target_start = pd.Timestamp(target_date)
    target_end = target_start + pd.Timedelta(days=1)

    log_file = (
        f"{symbol_name}_"
        f"{target_date.strftime('%Y%m%d')}_signal_5m.txt"
    )

    total_volume_surge = 0

    out_lines = []

    # ------------------------------
    # 成交量激增信号扫描（K0 >= K1*ratio）
    # ------------------------------
    for i in range(1, len(df)):

        k0 = df.iloc[i]

        if not (target_start <= k0["ts"] < target_end):
            continue

        sub = df.iloc[:i + 1]

        result = detect_volume_surge_signal(sub, surge_ratio=surge_ratio)

        if result:

            text = format_volume_surge_signal(k0, result)
            out_lines.append(text + "-" * 30 + "\n")
            total_volume_surge += 1

    # ------------------------------
    # 实体突破信号扫描
    # ------------------------------
    total_body_break = 0

    for i in range(BODY_BREAK_LOOKBACK + 1, len(df)):

        k0 = df.iloc[i]

        if not (target_start <= k0["ts"] < target_end):
            continue

        sub = df.iloc[:i + 1]

        result = detect_body_break_signal(sub)

        if result:
            text = format_body_break_signal(k0, result)
            out_lines.append(text + "-" * 30 + "\n")
            total_body_break += 1

    # ------------------------------
    # MA55 趋势信号扫描
    # ------------------------------
    total_ma55 = 0

    for i in range(MA55_LOOKBACK + 4, len(df)):

        k1 = df.iloc[i]

        if not (target_start <= k1["ts"] < target_end):
            continue

        sub = df.iloc[:i + 1]

        result = detect_ma55_signal(sub)

        if result:
            text = format_ma55_signal(k1, result)
            out_lines.append(text + "-" * 30 + "\n")
            total_ma55 += 1

    # ------------------------------
    # 输出文件
    # ------------------------------
    with open(log_file, "w", encoding="utf-8") as f:

        f.write(f"成交量激增阈值: {surge_ratio:.2f}x\n")
        f.write(f"成交量激增信号数量: {total_volume_surge}\n\n")
        f.write(f"实体突破信号数量: {total_body_break}\n")
        f.write(f"MA55 趋势信号数量: {total_ma55}\n")

        for line in out_lines:
            f.write(line)

    print("\n========== 模拟扫描结果 ==========")
    print(f"交易对: {symbol_name}")
    print(f"日期: {target_date}")
    print(f"成交量激增阈值: {surge_ratio:.2f}x")
    print(f"成交量激增信号: {total_volume_surge}")
    print(f"实体突破信号: {total_body_break}")
    print(f"MA55 趋势信号: {total_ma55}")
    print(f"结果文件: {log_file}")

    if out_lines:
        print(f"\n=== {symbol_name} {target_date} 信号明细 ===")
        for line in out_lines:
            print(line)


# ============================================================
# 实时成交量激增信号（K0 >= K1 × ratio）
# ============================================================

def check_volume_surge_latest(
    df,
    symbol_name="BTC",
    surge_ratio=VOLUME_SURGE_RATIO
):

    result = detect_volume_surge_signal(df, surge_ratio=surge_ratio)

    if not result:
        print(f"{symbol_name} 最新已收盘K线无成交量激增信号")
        return

    k0 = result["k0"]
    now_ts = result["ts"]

    print(
        f"{symbol_name} 检测到成交量激增信号 "
        f"{result['ratio']:.2f}倍（阈值 {surge_ratio:.2f}x）"
    )

    if not allow_signal(
        "volume_surge",
        symbol_name,
        now_ts,
        VOLUME_COOLDOWN
    ):
        print(f"{symbol_name} 成交量激增信号已经发送或处于冷却中")
        return

    ts1 = (k0["ts"] - BAR_DURATION).strftime("%Y-%m-%d %H:%M")
    ts2 = k0["ts"].strftime("%Y-%m-%d %H:%M")

    msg = f"🚨 {symbol_name} 5m 成交量激增信号\n"
    msg += f"⏰ 时间: {ts1} ~ {ts2}\n"
    msg += f"💰 价格: {k0['close']:,.2f}\n"
    msg += f"📉 涨跌幅: {k0['change_pct']:,.2f}%\n\n"
    msg += f"🔥 当前成交量: {result['k0_vol']:,.2f}\n"
    msg += f"📊 前1根成交量: {result['k1_vol']:,.2f}\n"
    msg += f"⚡ 激增倍数: {result['ratio']:.2f}x\n\n"
    msg += f"🔴 条件: K0 >= K1 × {surge_ratio:.2f}"

    if send_message(msg, symbol_name):

        mark_signal_sent("volume_surge", symbol_name, now_ts)

        log_file = f"{symbol_name}_5m_volume_surge_signal.txt"

        with open(log_file, "a", encoding="utf-8") as f:
            f.write(msg + "\n\n")

        print(f"已发送 {symbol_name} 实时成交量激增信号")


# ============================================================
# 实时实体突破信号
# ============================================================

def check_body_break_latest(
    df,
    symbol_name="BTC",
    min_change_pct=BODY_MIN_CHANGE_PCT
):

    result = detect_body_break_signal(
        df,
        lookback=BODY_BREAK_LOOKBACK,
        min_change_pct=min_change_pct
    )

    if not result:
        print(f"{symbol_name} 最新已收盘K线无实体突破信号")
        return

    k0 = result["k0"]
    now_ts = result["ts"]

    print(
        f"{symbol_name} 检测到实体突破信号 "
        f"({result['ratio']:.2f}倍前20最大)"
    )

    if not allow_signal(
        "body_break",
        symbol_name,
        now_ts,
        VOLUME_COOLDOWN
    ):
        print(f"{symbol_name} 实体突破信号已经发送或处于冷却中")
        return

    ts1 = (k0["ts"] - BAR_DURATION).strftime("%Y-%m-%d %H:%M")
    ts2 = k0["ts"].strftime("%Y-%m-%d %H:%M")

    msg = f"💥 {symbol_name} 5m 实体突破信号\n"
    msg += f"⏰ 时间: {ts1} ~ {ts2}\n"
    msg += f"💰 价格: {k0['close']:,.2f}\n"
    msg += f"📉 涨跌幅: {k0['change_pct']:+,.2f}%\n\n"
    msg += f"📏 当前实体: {result['body']:,.2f}\n"
    msg += f"📊 前20最大实体: {result['body_max_prev']:,.2f}\n"
    msg += f"⚡ 突破倍数: {result['ratio']:.2f}x\n\n"
    msg += (
        f"🔴 条件: 实体 > 前20根每一根实体"
        f" 且 |涨跌幅| >= {min_change_pct:.1f}%"
    )

    if send_message(msg, symbol_name):

        mark_signal_sent("body_break", symbol_name, now_ts)

        log_file = f"{symbol_name}_5m_body_break_signal.txt"

        with open(log_file, "a", encoding="utf-8") as f:
            f.write(msg + "\n\n")

        print(f"已发送 {symbol_name} 实时实体突破信号")


# ============================================================
# 实时 MA55 趋势信号
# ============================================================

def check_ma55_latest(df, symbol_name="BTC"):

    result = detect_ma55_signal(df)

    if not result:
        print(f"{symbol_name} 最新已收盘K线无 MA55 趋势信号")
        return

    k1 = result["k1"]
    now_ts = result["ts"]
    direction = result["direction"]

    signal_type = f"ma55_{direction}"
    direction_cn = "看多" if direction == "long" else "看空"

    print(
        f"{symbol_name} 检测到 MA55 趋势信号: {direction_cn}"
    )

    if not allow_signal(
        signal_type,
        symbol_name,
        now_ts,
        MA55_COOLDOWN
    ):
        print(f"{symbol_name} MA55 趋势信号已经发送或处于冷却中")
        return

    ts1 = (k1["ts"] - BAR_DURATION).strftime("%Y-%m-%d %H:%M")
    ts2 = k1["ts"].strftime("%Y-%m-%d %H:%M")

    emoji = "📈" if direction == "long" else "📉"

    msg = f"{emoji} {symbol_name} 5m MA55 趋势信号 ({direction_cn})\n"
    msg += f"⏰ 时间: {ts1} ~ {ts2}\n"
    msg += f"💰 价格: {k1['close']:,.2f}\n"
    msg += f"📉 涨跌幅: {k1['change_pct']:+,.2f}%\n"
    msg += f"📏 MA55: {result['ma55']:,.2f}\n\n"
    if direction == "short":
        msg += "🔴 条件: K4 开/收在 MA55 上方，K3/K2/K1 开收均在 MA55 下方"
    else:
        msg += "🟢 条件: K4 开/收在 MA55 下方，K3/K2/K1 开收均在 MA55 上方"

    if send_message(msg, symbol_name):

        mark_signal_sent(signal_type, symbol_name, now_ts)

        log_file = f"{symbol_name}_5m_ma55_signal.txt"

        with open(log_file, "a", encoding="utf-8") as f:
            f.write(msg + "\n\n")

        print(f"已发送 {symbol_name} 实时 MA55 趋势信号")


# ============================================================
# 实时模式
# ============================================================

def run_live(
    df,
    symbol_name,
    surge_ratio=VOLUME_SURGE_RATIO,
):

    print("\n========== 实时监控 ==========")
    print(f"交易对: {symbol_name}")
    print(f"成交量激增阈值: {surge_ratio:.2f}x")
    print(f"原始K线数量: {len(df)}")

    unclosed = df[df["confirm"] != "1"]
    print(f"未收盘K线数量: {len(unclosed)}")

    closed_df = df[df["confirm"] == "1"].copy()
    closed_df = closed_df.sort_values("ts").reset_index(drop=True)

    if len(closed_df) < 6:
        print("已收盘K线不足6根，无法检测")
        return

    print(f"已收盘K线数量: {len(closed_df)}")

    latest = closed_df.iloc[-1]
    print(f"最新已收盘K线: {latest['ts']}")
    print(f"最新收盘价格: {latest['close']:,.2f}")
    print(f"最新成交量: {latest['vol']:,.2f}")
    print(f"最新涨跌幅: {latest['change_pct']:+.2f}%")

    # 检测成交量激增信号
    check_volume_surge_latest(closed_df, symbol_name, surge_ratio)

    # 检测实体突破信号
    check_body_break_latest(closed_df, symbol_name)

    # 检测 MA55 趋势信号
    check_ma55_latest(closed_df, symbol_name)

    print("\n========== 实时检测完成 ==========")


# ============================================================
# 参数
# ============================================================

def parse_args():

    parser = argparse.ArgumentParser(
        description=(
            "加密货币 5m 布林 + 成交量激增 + 实体突破 + MA55 信号策略"
        ),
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

    parser.add_argument(
        "--debug",
        action="store_true",
        help="显示历史诊断"
    )

    parser.add_argument(
        "--surge-ratio",
        type=float,
        default=VOLUME_SURGE_RATIO,
        help=(
            "成交量激增信号阈值：K0 >= K1 × 阈值\n"
            f"默认 {VOLUME_SURGE_RATIO:.1f}"
        )
    )

    parser.add_argument(
        "--body-change-min",
        type=float,
        default=BODY_MIN_CHANGE_PCT,
        help=(
            "实体突破信号最小涨跌幅过滤（%%）\n"
            f"默认 {BODY_MIN_CHANGE_PCT:.1f}"
        )
    )

    return parser.parse_args()


# ============================================================
# 主程序
# ============================================================

def main():

    args = parse_args()

    # 每次运行前清理超过 LOG_RETENTION_DAYS 天的日志
    cleanup_old_logs(LOG_RETENTION_DAYS)

    symbol = args.symbol.upper()

    if symbol not in SYMBOL_MAP:
        print(f"不支持的交易对: {symbol}")
        print(
            f"支持的交易对: {', '.join(SYMBOL_MAP.keys())}"
        )
        sys.exit(1)

    inst_id = SYMBOL_MAP[symbol]
    bar = BAR_INTERVAL

    surge_ratio = args.surge_ratio

    if surge_ratio <= 0:
        print("--surge-ratio 必须大于 0")
        sys.exit(1)

    print("=" * 60)
    print(f"{symbol} {bar} 策略启动")
    print(f"交易对: {inst_id}")
    print(
        f"北京时间: {datetime.utcnow() + timedelta(hours=8)}"
    )

    mode = "实时模式" if args.live else "模拟模式"
    print(f"运行模式: {mode}")

    # 日期处理
    if args.date:
        try:
            target_date = datetime.strptime(
                args.date,
                "%Y-%m-%d"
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

    print(f"成交量激增阈值: {surge_ratio:.2f}x")

    # 显示当前交易对使用的 Chat ID
    chat_id = get_chat_id(symbol)
    if chat_id:
        print(f"Telegram Chat ID: {chat_id} ({symbol})")
    else:
        print(f"Telegram Chat ID: 未配置 ({symbol})")

    print("=" * 60)

    try:
        # 获取K线
        df = get_candles(inst_id, bar)

        if df.empty:
            print("没有获取到K线数据")
            return

        # 指标计算
        df = add_indicators(df)

        print(f"获取K线数量: {len(df)}")

        # 实时模式
        if args.live:
            run_live(df, symbol, surge_ratio)

        # 模拟模式
        else:
            scan_date(
                df,
                symbol,
                target_date,
                debug=args.debug,
                surge_ratio=surge_ratio,
            )

    except Exception as e:
        print(f"运行出错: {e}")
        traceback.print_exc()


if __name__ == "__main__":
    main()