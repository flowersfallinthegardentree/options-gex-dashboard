# -*- coding: utf-8 -*-
"""
Orderflow(gexbot 口径)每日统计:
逐笔期权成交 → 仅统计大单(单笔 > BIG_ORDER 手)→ Lee-Ready 分类 买入(+)/卖出(−)
每笔(用成交时刻标的价 F、该合约 IV、剩余时间):
    GEXᵢ       = dᵢ × γᵢ × Fᵢ² × 乘数
    Convexityᵢ = dᵢ × γᵢ × Fᵢ² × 乘数   (γ 对 Call/Put 恒为正)
当日净指标:
    净凸性 Net Convexity = Σ CVRᵢ                  (买+ 卖−,不看 C/P)
    净 GEX  Net GEX      = Σ_call GEXᵢ − Σ_put GEXᵢ (买C+ 卖C− 买P− 卖P+)
输出 site/data_of_<id>.json:逐档净凸性/净GEX + 历史(保留 28 天)
架构:每标的独立 TqApi 连接,避免订阅堆积
"""
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import numpy as np
from tqsdk import TqApi, TqAuth

ROOT = Path(__file__).resolve().parent
SITE = ROOT / "site"
sys.path.insert(0, str(ROOT))

from fetch_all import SPECS  # noqa: E402
import fetch_and_calc as fc  # noqa: E402

USER = os.environ["TQSDK_USER"]
PASS = os.environ["TQSDK_PASS"]
RISK_FREE = 0.02
N_G = 100           # orderflow 用树步数
MAX_TICKS = 2000    # 每合约最多取最近 N 笔
MIN_OI = 500        # 只统计 OI≥此值的档位
BIG_ORDER = 100     # 大单阈值(手)
HISTORY_DAYS = 28   # 历史保留天数
SYMBOL_BUDGET = 120  # 单标的处理时间上限(秒)
BJ = timezone(timedelta(hours=8))


def wait_for(api, check, budget):
    t0 = time.time()
    while time.time() - t0 < budget:
        api.wait_update(deadline=t0 + budget)
        if check():
            return True
    return check()


def parse_expire(iso):
    try:
        return datetime.fromisoformat(iso).timestamp()
    except Exception:
        return time.time() + 30 * 86400


def trading_window():
    """当前交易日窗口(北京时间):昨 21:00–23:59(夜盘,归属今日)+ 今 09:00–15:00"""
    today = datetime.now(BJ).date()
    def ts(d, h, m, s=0):
        return datetime(d.year, d.month, d.day, h, m, s, tzinfo=BJ).timestamp()
    yst = today - timedelta(days=1)
    return (ts(yst, 21, 0), ts(yst, 23, 59, 59), ts(today, 9, 0), ts(today, 15, 0))


def in_window(t, w):
    return (w[0] <= t <= w[1]) or (w[2] <= t <= w[3])


def strike_of(sym):
    m = re.search(r"[CP](\d+)$", sym.replace("-", ""))
    return float(m.group(1)) if m else None


def cp_of(sym):
    m = re.search(r"([CP])\d+$", sym.replace("-", ""))
    if not m:
        return None
    return 1.0 if m.group(1) == "C" else -1.0


def process_symbol(spec, today_str):
    sid = spec["id"]
    try:
        oi = json.loads((SITE / f"data_oi_{sid}.json").read_text(encoding="utf-8"))
    except Exception:
        print(f"[skip] {sid}: 无 data_oi 文件")
        return None
    und = oi["underlying"]
    kind = oi.get("kind") or spec.get("kind")
    mult = oi["metrics"]["multiplier"]
    euro = kind == "index"
    und_sym = und["index_symbol"] if kind == "index" else und["symbol"]
    expire_ts = parse_expire(und.get("expire"))
    targets = {}
    for s in oi["strikes"]:
        if s["call_oi"] >= MIN_OI:
            targets[s["strike"]] = {"c_iv": s.get("call_iv") or 0.2}
        if s["put_oi"] >= MIN_OI:
            targets.setdefault(s["strike"], {})["p_iv"] = s.get("put_iv") or 0.2
    if not targets:
        return None

    api = TqApi(auth=TqAuth(USER, PASS), disable_print=True)
    try:
        now_ts = time.time()
        t0 = time.time()
        opt_syms = [s for s in api.query_options(und_sym, expired=False) if strike_of(s) in targets]
        if not opt_syms:
            return None
        u_ser = api.get_tick_serial(und_sym, 3000)
        sers = {s: api.get_tick_serial(s, MAX_TICKS) for s in opt_syms}
        wait_for(api, lambda: len(u_ser) >= 2, min(15, SYMBOL_BUDGET))
        if time.time() - t0 > SYMBOL_BUDGET:
            print(f"[skip] {sid}: 超时")
            return None
        if len(u_ser) < 2 and not any(len(sers[s]) >= 2 for s in sers):
            print(f"[skip] {sid}: 今日无成交 tick")
            return None
        today_bj = datetime.now(BJ).date()
        twin = trading_window()
        ut_raw = u_ser["datetime"].values.astype(np.float64)
        keep = np.array([in_window(t / 1e9, twin) for t in ut_raw])
        if keep.sum() >= 2:
            ut = ut_raw[keep] / 1e9
            up = u_ser["last_price"].values.astype(np.float64)[keep]
        else:
            up = np.array([und["price"]])
            ut = np.array([now_ts])

        strike_rows = {}
        flow = []  # (秒时间戳, 单笔凸性, 单笔GEX)
        tot = {"cvr": 0.0, "gex": 0.0, "call_imb": 0.0, "put_imb": 0.0,
               "buy": 0.0, "sell": 0.0, "unk": 0.0, "big": 0}
        for sym, ser in sers.items():
            if len(ser) < 2:
                continue
            K = strike_of(sym)
            cp = cp_of(sym)
            iv = (targets[K].get("c_iv") if cp > 0 else targets[K].get("p_iv")) or 0.2
            df = ser.tail(MAX_TICKS)
            dts_raw = df["datetime"].values.astype(np.float64)
            mask = np.array([in_window(t / 1e9, twin) for t in dts_raw])
            if mask.sum() < 2:
                continue
            df = df.iloc[np.where(mask)[0]]
            dts = df["datetime"].values.astype(np.float64) / 1e9
            lasts = df["last_price"].values.astype(np.float64)
            vols = df["volume"].values.astype(np.float64)
            bids = df["bid_price1"].values.astype(np.float64)
            asks = df["ask_price1"].values.astype(np.float64)
            dvol = np.diff(vols)
            big = dvol > BIG_ORDER
            if big.sum() == 0:
                continue
            l1, b1, a1 = lasts[1:][big], bids[1:][big], asks[1:][big]
            dv = dvol[big]
            dirs = np.where((l1 >= a1) & (a1 > 0), 1.0,
                            np.where((l1 <= b1) & (b1 > 0), -1.0, 0.0))
            idx = np.clip(np.searchsorted(ut, dts[1:][big], side="right") - 1, 0, len(ut) - 1)
            F = up[idx]
            T = max((expire_ts - now_ts) / (365.0 * 86400.0), 1e-5)
            n = len(F)
            gm = fc.american_gamma_vec(F, np.full(n, K), T, RISK_FREE,
                                       np.full(n, iv), np.full(n, cp),
                                       N=N_G, euro=np.full(n, euro))
            gm = np.where(np.isfinite(gm), gm, 0.0)
            gex_i = dirs * dv * gm * F * F * mult      # 单笔 GEX(元)
            cvr = dirs * dv * gm * F * F * mult        # 单笔凸性(元),γ 恒正
            for k in range(n):
                flow.append((dts[1:][big][k], float(cvr[k]), float(gex_i[k])))
            r = strike_rows.setdefault(K, {"strike": K, "convexity": 0.0, "gex": 0.0,
                                           "buy": 0.0, "sell": 0.0, "unk": 0.0})
            r["convexity"] += float(np.sum(cvr))
            r["gex"] += float(np.sum(gex_i)) * cp      # put 档在净 GEX 中记负
            r["buy"] += float(np.sum(dv[dirs > 0]))
            r["sell"] += float(np.sum(dv[dirs < 0]))
            r["unk"] += float(np.sum(dv[dirs == 0]))
            tot["cvr"] += float(np.sum(cvr))
            if cp > 0:
                tot["call_imb"] += float(np.sum(gex_i))
            else:
                tot["put_imb"] += float(np.sum(gex_i))
            tot["buy"] += float(np.sum(dv[dirs > 0]))
            tot["sell"] += float(np.sum(dv[dirs < 0]))
            tot["unk"] += float(np.sum(dv[dirs == 0]))
            tot["big"] += int(big.sum())
        tot["gex"] = tot["call_imb"] - tot["put_imb"]   # Net GEX = Call 失衡 − Put 失衡

        # 日内 5 分钟分桶序列(gexbot 式时间轴):每桶 Δ凸性/ΔGEX + 日内累计
        series = []
        if flow:
            flow.sort(key=lambda x: x[0])
            t0b = math.floor(flow[0][0] / 300) * 300
            t1b = math.ceil(flow[-1][0] / 300) * 300
            buckets = {}
            for t, c, g in flow:
                b = math.floor(t / 300) * 300
                bk = buckets.setdefault(b, {"cvr": 0.0, "gex": 0.0, "trades": 0})
                bk["cvr"] += c
                bk["gex"] += g
                bk["trades"] += 1
            cum_c, cum_g = 0.0, 0.0
            for b in range(int(t0b), int(t1b) + 300, 300):
                bk = buckets.get(b)
                dc, dg = bk["cvr"] if bk else 0.0, bk["gex"] if bk else 0.0
                cum_c += dc
                cum_g += dg
                label = datetime.fromtimestamp(b, BJ).strftime("%H:%M")
                series.append({"t": label, "cvr": round(dc, 2), "gex": round(dg, 2),
                               "cum_cvr": round(cum_c, 2), "cum_gex": round(cum_g, 2),
                               "trades": bk["trades"] if bk else 0})

        # 历史(保留 28 天)
        out_path = SITE / f"data_of_{sid}.json"
        history = []
        try:
            history = json.loads(out_path.read_text(encoding="utf-8")).get("history", [])
        except Exception:
            pass
        history = [h for h in history if h.get("date") != today_str]
        history.append({"date": today_str,
                        "net_convexity": round(tot["cvr"], 2),
                        "net_gex": round(tot["gex"], 2),
                        "big_trades": tot["big"]})
        history = history[-HISTORY_DAYS:]
        out = {
            "generated_at": datetime.now(BJ).isoformat(timespec="seconds"),
            "id": sid,
            "underlying": {"code": und["code"], "price": float(up[-1]), "symbol": und_sym},
            "metrics": {
                "net_convexity": round(tot["cvr"], 2),
                "net_gex": round(tot["gex"], 2),
                "call_gex_imbalance": round(tot["call_imb"], 2),
                "put_gex_imbalance": round(tot["put_imb"], 2),
                "buy_volume": round(tot["buy"], 1),
                "sell_volume": round(tot["sell"], 1),
                "unclassified_volume": round(tot["unk"], 1),
                "big_trades": tot["big"],
                "multiplier": mult,
                "big_order_lots": BIG_ORDER,
            },
            "strikes": [{"strike": r["strike"], "convexity": round(r["convexity"], 2),
                         "gex": round(r["gex"], 2),
                         "buy_volume": round(r["buy"], 1), "sell_volume": round(r["sell"], 1),
                         "unclassified_volume": round(r["unk"], 1)}
                        for r in sorted(strike_rows.values(), key=lambda x: x["strike"])],
            "series": series,
            "history": history,
        }
        tmp = out_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(out_path)
        print(f"[OK] {sid} {und['code']}: 净凸性={tot['cvr']/1e6:+,.1f}M 净GEX={tot['gex']/1e6:+,.1f}M "
              f"(Call失衡 {tot['call_imb']/1e6:+.1f}M / Put失衡 {tot['put_imb']/1e6:+.1f}M) "
              f"大单={tot['big']}笔 买{tot['buy']:.0f}/卖{tot['sell']:.0f}")
        return out
    finally:
        api.close()


def main():
    SITE.mkdir(exist_ok=True)
    today_str = datetime.now(BJ).strftime("%Y-%m-%d")
    for spec in SPECS:
        try:
            process_symbol(spec, today_str)
        except Exception as e:
            print(f"[FAIL] {spec['id']}: {type(e).__name__} {e}")


if __name__ == "__main__":
    main()
