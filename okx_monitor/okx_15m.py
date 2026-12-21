#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
加密货币 15分钟 成交量激增 + MA55 穿透 + 振幅波动 信号

使用方法：

实时模式：
    python okx_15m.py BTC --live

盘中模式（提前检测当前正在形成的K线）：
    python okx_15m.py BTC --intrabar

模拟模式：
    python okx_15m.py BTC --date 2026-12-13

模拟 + 振幅诊断：
    python okx_15m.py BTC --date 2026-12-13 --debug-amplitude

自定义阈值：
    python okx_15m.py BTC --live --surge-ratio 4.0 --amp-threshold 0.66 --amp-change-min 0.6 --ma55-ratio 2.5

信号：
    1. 成交量激增：K0 >= K1 × surge_ratio（默认 4.0）
    2. MA55 穿透：
        穿透：K0 实体横跨 MA55（min(open,close) < MA55 < max(open,close)）
        上方实体 = max(open,close) - MA55
        下方实体 = MA55 - min(open,close)
        看空：K0 阴线，下方实体 >= 上方实体 × ratio（默认 3）
        看多：K0 阳线，上方实体 >= 下方实体 × ratio
    3. 振幅波动（★ 双条件）：
        振幅 = (high - low) / prev_close × 100% >= amp_threshold
        且涨跌幅满足：
            涨幅 > amp_change_min   → 反弹看空
            跌幅 < -amp_change_min  → 反弹看多
        （|涨跌幅| <= amp_change_min 不报警）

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
MA55_LOOKBACK = 55
MA55_PIERCE_RATIO = 3.0 
AMPLITUDE_THRESHOLD = 0.66   # 震幅过滤阈值（%）
AMPLITUDE_CHANGE_MIN = 0.26   # 涨跌幅过滤阈值（%）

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
    "XANT": "-4850300375",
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
    "XAU":   "XAU-USDT-SWAP",
    "XQQQ":  "XQQQ-USDT-SWAP",
    "XSNDK": "XSNDK-USDT-SWAP",
    "XSOXL": "XSOXL-USDT-SWAP",
    "XNVDA": "XNVDA-USDT-SWAP",
    "XANT":  "XANT-USDT-SWAP",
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
        "_15m_amplitude_signal.txt",
        "_15m_volume_signal.txt",
        "_15m_body_break_signal.txt",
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
    df["prev_close"] = df["close"].shift(1)
    df["amplitude_pct"] = (
        (df["high"] - df["low"]) / df["prev_close"] * 100
    )
    return df


# ============================================================
# 数据范围检查 + 诊断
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


def debug_amplitude(
    df, target_date, symbol_name="BTC",
    threshold=AMPLITUDE_THRESHOLD,
    change_min=AMPLITUDE_CHANGE_MIN,
):
    target_start = pd.Timestamp(target_date)
    target_end = target_start + pd.Timedelta(days=1)

    print(
        f"\n=== {symbol_name} {target_date} 振幅诊断"
        f"（振幅 >= {threshold:.2f}% 且 |涨跌幅| > {change_min:.2f}%）==="
    )
    print(
        f"{'时间':<18}{'振幅%':>10}{'涨跌幅%':>12}"
        f"{'方向':>10}{'满足?':>10}"
    )
    print("-" * 62)

    count = 0
    hit = 0
    max_amp = 0.0

    for i in range(1, len(df)):
        k0 = df.iloc[i]
        if not (target_start <= k0["ts"] < target_end):
            continue

        prev_close = df.iloc[i - 1]["close"]
        if pd.isna(prev_close) or prev_close <= 0:
            continue

        amp = (k0["high"] - k0["low"]) / prev_close * 100
        chg = k0["change_pct"]

        if chg > change_min:
            direction = "反弹看空"
            direction_ok = True
        elif chg < -change_min:
            direction = "反弹看多"
            direction_ok = True
        else:
            direction = "过滤"
            direction_ok = False

        ok = "是" if amp >= threshold and direction_ok else "否"
        if ok == "是":
            hit += 1
        if amp > max_amp:
            max_amp = amp

        count += 1
        ts = k0["ts"].strftime("%m-%d %H:%M")
        print(
            f"{ts:<18}{amp:>10.3f}{chg:>12.3f}"
            f"{direction:>10}{ok:>10}"
        )

    if count == 0:
        print("⚠️ 目标日期没有任何 K 线数据！")
    else:
        print(
            f"\n共 {count} 根 K 线，最大振幅 {max_amp:.3f}%，"
            f"双条件同时满足的有 {hit} 根"
        )
        if hit == 0:
            print(
                f"👉 振幅 >= {threshold:.2f}% 且 "
                f"|涨跌幅| > {change_min:.2f}% 一根都没有命中，"
                f"可以尝试调低 --amp-threshold 或 --amp-change-min"
            )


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
# 信号 3：振幅波动（★ 双条件）
# ============================================================

def detect_amplitude_signal(
    df,
    threshold=AMPLITUDE_THRESHOLD,
    min_change_pct=AMPLITUDE_CHANGE_MIN,
):
    """
    振幅波动信号（双条件）：

    条件 1：振幅 = (high - low) / prev_close × 100% >= threshold
    条件 2：涨跌幅满足：
        涨幅 > min_change_pct    → 反弹看空
        跌幅 < -min_change_pct   → 反弹看多
        |涨跌幅| <= min_change_pct → 不报警
    """
    if len(df) < 2:
        return None

    k0 = df.iloc[-1]
    k1 = df.iloc[-2]
    prev_close = k1["close"]
    if pd.isna(prev_close) or prev_close <= 0:
        return None

    amplitude_pct = (k0["high"] - k0["low"]) / prev_close * 100
    if amplitude_pct < threshold:
        return None

    change_pct = k0["change_pct"]
    if pd.isna(change_pct):
        return None

    # ★ 新增涨跌幅过滤
    if change_pct > min_change_pct:
        direction = "short"
        direction_cn = "反弹看空"
    elif change_pct < -min_change_pct:
        direction = "long"
        direction_cn = "反弹看多"
    else:
        return None

    return {
        "k0": k0, "k1": k1,
        "amplitude_pct": amplitude_pct,
        "change_pct": change_pct,
        "direction": direction,
        "direction_cn": direction_cn,
        "threshold": threshold,
        "min_change_pct": min_change_pct,
        "ts": k0["ts"],
    }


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


def format_amplitude_signal(k, result):
    ts1 = k["ts"].strftime("%m-%d %H:%M")
    ts2 = (k["ts"] + BAR_DURATION).strftime("%m-%d %H:%M")
    text = (
        f"{ts1} ~ {ts2} | "
        f"{k['close']:,.2f} | "
        f"{k['vol']:,.2f} | "
        f"{k['change_pct']:+,.2f}%\n"
    )
    text += (
        f" - 振幅波动信号（{result['direction_cn']}）: "
        f"振幅 {result['amplitude_pct']:.2f}% "
        f"(>= {result['threshold']:.2f}%) 且 "
        f"涨跌幅 {result['change_pct']:+.2f}% "
        f"(|x| > {result['min_change_pct']:.2f}%)\n"
    )
    return text


# ============================================================
# 模拟模式扫描
# ============================================================

def scan_date(
    df, symbol_name, target_date,
    surge_ratio=VOLUME_SURGE_RATIO,
    amp_threshold=AMPLITUDE_THRESHOLD,
    amp_change_min=AMPLITUDE_CHANGE_MIN,
    ma55_ratio=MA55_PIERCE_RATIO,
    debug_amplitude_flag=False,
):
    print(f"开始模拟扫描 {symbol_name} 日期 {target_date}...")

    df = df[df["confirm"] == "1"].copy().reset_index(drop=True)

    if not check_data_range(df, target_date):
        print("❌ 无法扫描：目标日期不在 OKX 返回的数据范围内")
        return

    if debug_amplitude_flag:
        debug_amplitude(
            df, target_date, symbol_name, amp_threshold, amp_change_min
        )

    target_start = pd.Timestamp(target_date)
    target_end = target_start + pd.Timedelta(days=1)

    log_file = (
        f"{symbol_name}_"
        f"{target_date.strftime('%Y%m%d')}_signal_15m.txt"
    )

    total_volume_surge = 0
    total_ma55 = 0
    total_amplitude = 0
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

    # 振幅波动（★ 双条件）
    for i in range(1, len(df)):
        k0 = df.iloc[i]
        if not (target_start <= k0["ts"] < target_end):
            continue
        sub = df.iloc[:i + 1]
        result = detect_amplitude_signal(
            sub,
            threshold=amp_threshold,
            min_change_pct=amp_change_min,
        )
        if result:
            out_lines.append(
                format_amplitude_signal(k0, result) + "-" * 30 + "\n"
            )
            total_amplitude += 1

    with open(log_file, "w", encoding="utf-8") as f:
        f.write(f"成交量激增阈值: {surge_ratio:.2f}x\n")
        f.write(f"MA55 穿透倍数阈值: {ma55_ratio:.2f}x\n")
        f.write(f"振幅波动阈值: {amp_threshold:.2f}%\n")
        f.write(f"涨跌幅过滤阈值: |x| > {amp_change_min:.2f}%\n")
        f.write(f"成交量激增信号数量: {total_volume_surge}\n")
        f.write(f"MA55 穿透信号数量: {total_ma55}\n")
        f.write(f"振幅波动信号数量: {total_amplitude}\n\n")
        for line in out_lines:
            f.write(line)

    print("\n========== 模拟扫描结果 ==========")
    print(f"交易对: {symbol_name}")
    print(f"日期: {target_date}")
    print(f"成交量激增阈值: {surge_ratio:.2f}x")
    print(f"MA55 穿透倍数阈值: {ma55_ratio:.2f}x")
    print(f"振幅波动阈值: {amp_threshold:.2f}%")
    print(f"涨跌幅过滤阈值: |x| > {amp_change_min:.2f}%")
    print(f"成交量激增信号: {total_volume_surge}")
    print(f"MA55 穿透信号: {total_ma55}")
    print(f"振幅波动信号: {total_amplitude}")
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
# 实时：振幅波动（★ 双条件）
# ============================================================

def check_amplitude_latest(
    df, symbol_name="BTC",
    amp_threshold=AMPLITUDE_THRESHOLD,
    amp_change_min=AMPLITUDE_CHANGE_MIN,
    intrabar_ctx=None,
):
    result = detect_amplitude_signal(
        df, threshold=amp_threshold, min_change_pct=amp_change_min
    )
    if not result:
        print(f"{symbol_name} 最新K线无振幅波动信号")
        return

    k0 = result["k0"]
    now_ts = result["ts"]
    emoji = "🟢" if result["direction"] == "long" else "🔴"

    print(
        f"{symbol_name} 检测到振幅波动信号（{result['direction_cn']}，"
        f"振幅 {result['amplitude_pct']:.2f}%，"
        f"涨跌幅 {result['change_pct']:+.2f}%）"
    )

    if not allow_signal("amplitude", symbol_name, now_ts, SIGNAL_COOLDOWN):
        print(f"{symbol_name} 振幅波动信号已发送或冷却中")
        return

    ts1 = k0["ts"].strftime("%Y-%m-%d %H:%M")
    ts2 = (k0["ts"] + BAR_DURATION).strftime("%Y-%m-%d %H:%M")

    tag = "（盘中预估）" if intrabar_ctx else ""
    msg = f"{emoji} {symbol_name} 15m 振幅波动信号（{result['direction_cn']}）{tag}\n"
    msg += f"⏰ 时间: {ts1} ~ {ts2}\n"
    msg += f"💰 价格: {k0['close']:,.2f}\n"
    msg += f"📉 涨跌幅: {result['change_pct']:+,.2f}%\n"
    msg += f"📊 振幅: {result['amplitude_pct']:.2f}% "
    msg += f"(阈值 {amp_threshold:.2f}%)\n"
    msg += (
        f"📐 计算: (high {k0['high']:,.2f} - low {k0['low']:,.2f}) "
        f"/ prev_close {result['k1']['close']:,.2f}\n"
    )

    if intrabar_ctx:
        msg += f"⏳ 盘中进度: {intrabar_ctx['progress']*100:.0f}%\n"

    msg += "\n"
    if result["direction"] == "long":
        msg += (
            f"🟢 条件: 振幅 >= {amp_threshold:.2f}% 且 "
            f"跌幅 < -{amp_change_min:.2f}% → 反弹看多"
        )
    else:
        msg += (
            f"🔴 条件: 振幅 >= {amp_threshold:.2f}% 且 "
            f"涨幅 > +{amp_change_min:.2f}% → 反弹看空"
        )

    if send_message(msg, symbol_name):
        mark_signal_sent("amplitude", symbol_name, now_ts)
        with open(
            f"{symbol_name}_15m_amplitude_signal.txt",
            "a", encoding="utf-8",
        ) as f:
            f.write(msg + "\n\n")
        print(f"已发送 {symbol_name} 振幅波动信号（{result['direction_cn']}）")


# ============================================================
# 实时模式入口
# ============================================================

def run_live(
    df, symbol_name,
    surge_ratio=VOLUME_SURGE_RATIO,
    amp_threshold=AMPLITUDE_THRESHOLD,
    amp_change_min=AMPLITUDE_CHANGE_MIN,
    ma55_ratio=MA55_PIERCE_RATIO,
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
    print(f"振幅波动阈值: {amp_threshold:.2f}%")
    print(f"涨跌幅过滤阈值: |x| > {amp_change_min:.2f}%")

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
            check_amplitude_latest(
                df, symbol_name, amp_threshold, amp_change_min, ctx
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
    min_len = max(MA55_LOOKBACK, 2)
    if len(closed_df) < min_len:
        print(f"已收盘K线不足 {min_len} 根，无法检测")
        return

    print(f"已收盘K线数量: {len(closed_df)}")
    latest = closed_df.iloc[-1]
    print(f"最新已收盘K线: {latest['ts']}")
    print(f"最新收盘价格: {latest['close']:,.2f}")
    print(f"最新成交量: {latest['vol']:,.2f}")
    print(f"最新涨跌幅: {latest['change_pct']:+.2f}%")
    amp_val = latest["amplitude_pct"]
    print(
        f"最新振幅: {amp_val:.2f}%"
        if not pd.isna(amp_val)
        else "最新振幅: N/A"
    )
    ma_val = latest["ma55"]
    print(
        f"最新 MA55: {ma_val:,.2f}"
        if not pd.isna(ma_val)
        else "最新 MA55: N/A"
    )

    check_ma55_latest(closed_df, symbol_name, ma55_ratio)
    check_volume_surge_latest(closed_df, symbol_name, surge_ratio)
    check_amplitude_latest(
        closed_df, symbol_name, amp_threshold, amp_change_min
    )

    print("\n========== 实时检测完成 ==========")


# ============================================================
# 参数
# ============================================================

def parse_args():
    parser = argparse.ArgumentParser(
        description="加密货币 15m 成交量激增 + MA55 穿透 + 振幅波动",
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
        "--amp-threshold", type=float, default=AMPLITUDE_THRESHOLD,
        help=(
            "振幅阈值（%%）：振幅 = (high - low) / prev_close × 100%%\n"
            f"默认 {AMPLITUDE_THRESHOLD:.2f}%%"
        ),
    )
    parser.add_argument(
        "--amp-change-min", type=float, default=AMPLITUDE_CHANGE_MIN,
        help=(
            "振幅信号的涨跌幅过滤阈值（%%）：\n"
            "  涨幅 > 阈值    → 反弹看空\n"
            "  跌幅 < -阈值   → 反弹看多\n"
            f"默认 {AMPLITUDE_CHANGE_MIN:.2f}%%"
        ),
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
        "--debug-amplitude", action="store_true",
        help="模拟模式：打印目标日每根 K 线的振幅 + 涨跌幅，用于诊断",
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
    amp_threshold = args.amp_threshold
    amp_change_min = args.amp_change_min
    ma55_ratio = args.ma55_ratio

    if surge_ratio <= 0:
        print("--surge-ratio 必须大于 0")
        sys.exit(1)
    if amp_threshold <= 0:
        print("--amp-threshold 必须大于 0")
        sys.exit(1)
    if amp_change_min < 0:
        print("--amp-change-min 不能为负")
        sys.exit(1)
    if ma55_ratio <= 0:
        print("--ma55-ratio 必须大于 0")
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
    print(f"振幅波动阈值: {amp_threshold:.2f}%")
    print(f"涨跌幅过滤阈值: |x| > {amp_change_min:.2f}%")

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
                amp_threshold, amp_change_min, ma55_ratio,
                intrabar=intrabar,
            )
        else:
            scan_date(
                df, symbol, target_date,
                surge_ratio=surge_ratio,
                amp_threshold=amp_threshold,
                amp_change_min=amp_change_min,
                ma55_ratio=ma55_ratio,
                debug_amplitude_flag=args.debug_amplitude,
            )

    except Exception as e:
        print(f"运行出错: {e}")
        traceback.print_exc()


if __name__ == "__main__":
    main()