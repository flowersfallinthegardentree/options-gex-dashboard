# -*- coding: utf-8 -*-
"""
Orderflow 净凸性统计(按标的):
逐笔期权成交 → Lee-Ready 分为 买入(+)/卖出(−) →
每笔凸性 = 方向 × 成交量 × |γ| × 乘数(γ 用该合约当日 IV、标的当时价格、剩余时间)
输出 site/data_of_<id>.json:逐行权价净凸性 + 买卖量 + 汇总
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
N_G = 100          # orderflow 用树步数(速度优先)
MAX_TICKS = 4000   # 每合约最多取最近 N 笔
MIN_OI = 500       # 只统计 OI≥此值的档位(跳过尘埃档)
SYMBOL_BUDGET = 90  # 每个标的的处理时间上限(秒)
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


def strike_of(sym):
    m = re.search(r"[CP](\d+)$", sym.replace("-", ""))
    return float(m.group(1)) if m else None


def cp_of(sym):
    m = re.search(r"([CP])\d+$", sym.replace("-", ""))
    if not m:
        return None
    return 1.0 if m.group(1) == "C" else -1.0


def main():
    SITE.mkdir(exist_ok=True)
    api = TqApi(auth=TqAuth(USER, PASS), disable_print=True)
    try:
        now_ts = time.time()
        for spec in SPECS:
            sid = spec["id"]
            try:
                oi = json.loads((SITE / f"data_oi_{sid}.json").read_text(encoding="utf-8"))
            except Exception:
                print(f"[skip] {sid}: 无 data_oi 文件")
                continue
            und = oi["underlying"]
            kind = oi.get("kind") or spec.get("kind")
            mult = oi["metrics"]["multiplier"]
            euro = kind == "index"
            und_sym = und["index_symbol"] if kind == "index" else und["symbol"]
            expire_ts = parse_expire(und.get("expire"))
            # 目标行权价(仅 OI≥MIN_OI 的档位)
            targets = {}
            for s in oi["strikes"]:
                if s["call_oi"] >= MIN_OI:
                    targets[s["strike"]] = {"c_iv": s.get("call_iv") or 0.2}
                if s["put_oi"] >= MIN_OI:
                    targets.setdefault(s["strike"], {})["p_iv"] = s.get("put_iv") or 0.2
            if not targets:
                continue
            # 期权合约符号(按交易所实际格式)
            all_opt = api.query_options(und_sym, expired=False)
            opt_syms = [s for s in all_opt if strike_of(s) in targets]
            if not opt_syms:
                print(f"[skip] {sid}: 无期权合约")
                continue
            # 标的 tick + 期权 tick
            t_sym = time.time()
            u_ser = api.get_tick_serial(und_sym, 5000)
            sers = {s: api.get_tick_serial(s, MAX_TICKS) for s in opt_syms}
            wait_for(api, lambda: len(u_ser) >= 2, min(12, SYMBOL_BUDGET))
            time.sleep(1)
            if len(u_ser) < 2 and not any(len(sers[s]) >= 2 for s in sers):
                print(f"[skip] {sid}: 今日无成交 tick")
                continue
            # 只保留北京时间"今日"的 tick(避免周末/跨日回补污染)
            today_bj = datetime.now(BJ).date()
            ut_raw = u_ser["datetime"].values.astype(np.float64)
            keep = np.array([datetime.fromtimestamp(t / 1e9, BJ).date() == today_bj for t in ut_raw])
            if keep.sum() >= 2:
                ut = ut_raw[keep] / 1e9
                up = u_ser["last_price"].values.astype(np.float64)[keep]
            else:
                up = np.array([und["price"]])
                ut = np.array([now_ts])
            if time.time() - t_sym > SYMBOL_BUDGET:
                print(f"[skip] {sid}: 超过单标的处理时限")
                continue

            strike_rows = {}
            tot = {"convex": 0.0, "buy": 0.0, "sell": 0.0, "unk": 0.0, "trades": 0}
            for sym, ser in sers.items():
                if len(ser) < 2:
                    continue
                K = strike_of(sym)
                cp = cp_of(sym)
                iv = (targets[K].get("c_iv") if cp > 0 else targets[K].get("p_iv")) or 0.2
                df = ser.tail(MAX_TICKS)
                dts_raw = df["datetime"].values.astype(np.float64)
                mask = np.array([datetime.fromtimestamp(t / 1e9, BJ).date() == today_bj for t in dts_raw])
                if mask.sum() < 2:
                    continue
                df = df.iloc[np.where(mask)[0]]
                dts = df["datetime"].values.astype(np.float64) / 1e9
                lasts = df["last_price"].values.astype(np.float64)
                vols = df["volume"].values.astype(np.float64)
                bids = df["bid_price1"].values.astype(np.float64)
                asks = df["ask_price1"].values.astype(np.float64)
                dvol = np.diff(vols)
                if np.sum(dvol) <= 0:
                    continue
                l1, b1, a1 = lasts[1:], bids[1:], asks[1:]
                dirs = np.where((l1 >= a1) & (a1 > 0), 1.0,
                                np.where((l1 <= b1) & (b1 > 0), -1.0, 0.0))
                idx = np.clip(np.searchsorted(ut, dts[1:], side="right") - 1, 0, len(ut) - 1)
                F = up[idx]
                T = max((expire_ts - now_ts) / (365.0 * 86400.0), 1e-5)  # 标量 T(日内衰减可忽略)
                n = len(F)
                if n == 0:
                    continue
                gm = fc.american_gamma_vec(F, np.full(n, K), T, RISK_FREE,
                                           np.full(n, iv), np.full(n, cp),
                                           N=N_G, euro=np.full(n, euro))
                gm = np.where(np.isfinite(gm), gm, 0.0)
                convex = dirs * dvol * gm * mult
                r = strike_rows.setdefault(K, {"strike": K, "convex": 0.0, "buy": 0.0, "sell": 0.0, "unk": 0.0})
                r["convex"] += float(np.sum(convex))
                r["buy"] += float(np.sum(dvol[dirs > 0]))
                r["sell"] += float(np.sum(dvol[dirs < 0]))
                r["unk"] += float(np.sum(dvol[dirs == 0]))
                tot["convex"] += float(np.sum(convex))
                tot["buy"] += float(np.sum(dvol[dirs > 0]))
                tot["sell"] += float(np.sum(dvol[dirs < 0]))
                tot["unk"] += float(np.sum(dvol[dirs == 0]))
                tot["trades"] += int(np.sum(dvol > 0))
            out = {
                "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "id": sid,
                "underlying": {"code": und["code"], "price": float(up[-1]), "symbol": und_sym},
                "metrics": {
                    "net_convexity": round(tot["convex"], 2),
                    "buy_volume": round(tot["buy"], 1),
                    "sell_volume": round(tot["sell"], 1),
                    "unclassified_volume": round(tot["unk"], 1),
                    "trades": tot["trades"],
                    "multiplier": mult,
                },
                "strikes": [{"strike": r["strike"], "convexity": round(r["convex"], 2),
                             "buy_volume": round(r["buy"], 1), "sell_volume": round(r["sell"], 1),
                             "unclassified_volume": round(r["unk"], 1)}
                            for r in sorted(strike_rows.values(), key=lambda x: x["strike"])],
            }
            tmp = SITE / f"data_of_{sid}.json.tmp"
            tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(SITE / f"data_of_{sid}.json")
            print(f"[OK] {sid} {und['code']}: 净凸性={tot['convex']:+,.0f} 买量={tot['buy']:.0f} "
                  f"卖量={tot['sell']:.0f} 未分类={tot['unk']:.0f} 笔数={tot['trades']}")
    finally:
        api.close()


if __name__ == "__main__":
    main()
