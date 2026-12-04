# -*- coding: utf-8 -*-
"""
PVC 期权 Gamma / GEX 分析(TQSDK v3)
抓取实时行情 → 反推 IV → 计算 OI、Put/Call Wall、Gamma Flip、Net GEX
输出 site/data.json,并把摘要追加到 data/history.jsonl

环境变量:
    TQSDK_USER / TQSDK_PASS   快期账户(TQSDK v3 要求 auth)
    PRODUCT                   品种代码,默认 "v"(PVC)
    EXCHANGE                  交易所,默认 "DCE"
    RISK_FREE                 无风险利率,默认 0.02
    QUOTE_WAIT                行情等待秒数,默认 40
"""
import json
import math
import os
import time
from datetime import datetime
from pathlib import Path

import numpy as np
from tqsdk import TqApi, TqAuth

ROOT = Path(__file__).resolve().parent
SITE = ROOT / "site"
DATA = ROOT / "data"
HISTORY = DATA / "history.jsonl"

PRODUCT = os.environ.get("PRODUCT", "v")
EXCHANGE = os.environ.get("EXCHANGE", "DCE").upper()
RISK_FREE = float(os.environ.get("RISK_FREE", "0.02"))
QUOTE_WAIT = float(os.environ.get("QUOTE_WAIT", "40"))
USER = os.environ.get("TQSDK_USER", "")
PASS = os.environ.get("TQSDK_PASS", "")
WALL_SIZE = 3


# ---------------- 工具 ----------------
def num(x, default=0.0):
    try:
        f = float(x)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def wait_for(api, check, budget):
    t0 = time.time()
    while time.time() - t0 < budget:
        api.wait_update(deadline=t0 + budget)
        if check():
            return True
    return check()


# ---------------- 美式期权定价(二叉树,期货标的) ----------------
# DCE 商品期权标的为期货(Black-76 框架:标的漂移为 0)+ 美式提前行权
# Leisen-Reimer 树:平滑二阶收敛,无 CRR 锯齿
AM_N_IV = 100   # IV 反推用树步数
AM_N_G = 200    # Gamma 用树步数


def _lr_tree_params(F, K, T, r, sigma, cp, N):
    """Leisen-Reimer 树参数(期货标的 b=0),返回 (u, d, p) 每期权数组"""
    sq = sigma * math.sqrt(T)
    d1 = np.log(F / K) / sq + 0.5 * sq
    d2 = d1 - sq
    eps = 1e-10
    p2 = np.clip(_peizer_pratt(d2, N), eps, 1 - eps)   # 下行概率 h(d2)
    p1 = np.clip(_peizer_pratt(d1, N), eps, 1 - eps)   # h(d1)
    u = p1 / p2                                        # b=0:u = p'/p
    d = (1.0 - p1) / (1.0 - p2)                        # d = (1-p')/(1-p)
    return u, d, p2


def _peizer_pratt(z, n):
    """Peizer-Pratt 反演(Leisen-Reimer 1996 用)"""
    a = (z / (n + 1.0 / 3.0)) ** 2 * (n + 1.0 / 6.0)
    return 0.5 + np.sign(z) * 0.5 * np.sqrt(1.0 - np.exp(-np.minimum(a, 700.0)))


def american_price_vec(F, K, T, r, sigma, cp, N, method="lr"):
    """向量化美式期权定价:LR 树(平滑收敛)或 CRR 树;期货标的(漂移 0)+ 提前行权"""
    F = np.asarray(F, dtype=float)
    K = np.asarray(K, dtype=float)
    sigma = np.asarray(sigma, dtype=float)
    cp = np.asarray(cp, dtype=float)
    if T <= 0:
        return np.maximum(cp * (F - K), 0.0)
    dt = T / N
    if method == "crr":
        u = np.exp(sigma * math.sqrt(dt))
        d = 1.0 / u
        p = (1.0 - d) / (u - d)          # 期货标的:风险中性漂移为 0
    else:
        u, d, p = _lr_tree_params(F, K, T, r, sigma, cp, N)
    disc = math.exp(-r * dt)
    j = np.arange(N + 1)
    F_end = F[:, None] * (u[:, None] ** (N - j)) * (d[:, None] ** j)
    V = np.maximum(cp[:, None] * (F_end - K[:, None]), 0.0)
    for level in range(N - 1, -1, -1):
        jl = np.arange(level + 1)
        F_node = F[:, None] * (u[:, None] ** (level - jl)) * (d[:, None] ** jl)
        exercise = np.maximum(cp[:, None] * (F_node - K[:, None]), 0.0)
        hold = disc * (p[:, None] * V[:, :-1] + (1.0 - p[:, None]) * V[:, 1:])
        V = np.maximum(exercise, hold)
    return V[:, 0]


def american_iv_vec(price, F, K, T, r, cp, N=AM_N_IV):
    """向量化二分反推美式 IV;无效项返回 NaN"""
    price = np.asarray(price, dtype=float)
    intrinsic = np.maximum(cp * (F - K), 0.0)
    lo = np.full(F.shape, 1e-4)
    hi = np.full(F.shape, 5.0)
    ok = np.isfinite(price) & (price > intrinsic + 1e-9)
    ok &= price < american_price_vec(F, K, T, r, hi, cp, N) - 1e-12  # σ=500% 也达不到 → 无解
    sigma = 0.5 * (lo + hi)
    for _ in range(45):
        pv = american_price_vec(F, K, T, r, sigma, cp, N)
        too_low = pv < price
        lo = np.where(too_low, sigma, lo)
        hi = np.where(too_low, hi, sigma)
        sigma = 0.5 * (lo + hi)
    pv = american_price_vec(F, K, T, r, sigma, cp, N)
    ok &= np.abs(pv - price) <= np.maximum(price * 1e-4, 1e-4)
    return np.where(ok, sigma, np.nan)


def american_gamma_vec(F, K, T, r, sigma, cp, N=AM_N_G, h_rel=0.005):
    """LR 树定价 + 中心差分求 Gamma:d²V/dF²"""
    h = F * h_rel
    p_hi = american_price_vec(F + h, K, T, r, sigma, cp, N)
    p_lo = american_price_vec(F - h, K, T, r, sigma, cp, N)
    p0 = american_price_vec(F, K, T, r, sigma, cp, N)
    return (p_hi - 2.0 * p0 + p_lo) / (h * h)


# ---------------- 主流程 ----------------
def fetch():
    if not USER or not PASS:
        raise RuntimeError("请先设置快期账户环境变量 TQSDK_USER / TQSDK_PASS")
    api = TqApi(auth=TqAuth(USER, PASS), disable_print=True)
    try:
        now = datetime.now().astimezone()
        now_ts = time.time()

        # 1) PVC 全部在挂期货 → 主力 = 持仓量最大
        fut = api.query_quotes(ins_class="FUTURE", product_id=PRODUCT, expired=False)
        fq = api.get_quote_list(sorted(fut))
        wait_for(api, lambda: all(num(q["open_interest"]) >= 0 for q in fq), budget=30)
        main = max((q for q in fq if num(q["open_interest"]) > 0),
                   key=lambda q: num(q["open_interest"]))
        S = num(main["last_price"]) or num(main["settlement"]) or num(main["pre_settlement"])
        mult = num(main["volume_multiple"], 5.0)
        print(f"主力: {main['instrument_id']}  价格={S}  OI={int(num(main['open_interest']))}  乘数={mult}")

        # 2) 该标的全部未下市期权
        opts = api.query_options(main["instrument_id"], expired=False)
        print(f"期权数: {len(opts)}")
        oq = api.get_quote_list(sorted(opts))
        wait_for(api, lambda: all(num(q["open_interest"]) >= 0 for q in oq), budget=QUOTE_WAIT)

        # 3) 逐合约:OI / IV / Gamma
        rows = []
        expire_ts = None
        expire_rest = None
        for q in oq:
            if num(q["strike_price"]) <= 0:  # 无行权价数据,跳过
                continue
            K = float(q["strike_price"])
            cp = 1.0 if str(q["option_class"]).upper() == "CALL" else -1.0
            oi = num(q["open_interest"])
            if num(q["expire_datetime"]) > 0:
                expire_ts = num(q["expire_datetime"])
            if num(q["expire_rest_days"]) >= 0:
                expire_rest = int(num(q["expire_rest_days"]))
            bid, ask = num(q["bid_price1"]), num(q["ask_price1"])
            mid = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else None
            last = num(q["last_price"]) or None
            settle = num(q["settlement"]) or num(q["pre_settlement"]) or None
            price = mid if mid is not None else (last or settle)
            rows.append({"K": K, "cp": cp, "oi": oi, "bid": bid, "ask": ask,
                         "last": last, "settle": settle, "price": price})

        if not rows:
            raise RuntimeError("未取到任何期权行情")
        T = max((expire_ts - now_ts) / (365.0 * 86400.0), 1e-4) if expire_ts else 30 / 365.0
        print(f"到期: {datetime.fromtimestamp(expire_ts).date() if expire_ts else '?'}  T={T:.4f}年")

        # 4) 美式 IV 反推(向量化)+ 兜底填充
        F = np.full(len(rows), S)
        K = np.array([r["K"] for r in rows])
        CP = np.array([r["cp"] for r in rows])
        PX = np.array([r["price"] if r["price"] else np.nan for r in rows])
        iv_arr = american_iv_vec(PX, F, K, T, RISK_FREE, CP)
        valid_idx = [i for i in range(len(rows)) if math.isfinite(float(iv_arr[i]))]
        for i, r in enumerate(rows):
            iv = float(iv_arr[i])
            if not math.isfinite(iv):
                if valid_idx:
                    j = min(valid_idx, key=lambda j: abs(rows[j]["K"] - r["K"]))
                    iv = float(iv_arr[j])
                else:
                    iv = 0.20
                r["iv_fallback"] = True
            else:
                r["iv_fallback"] = False
            r["iv"] = iv
        atm = min(rows, key=lambda r: abs(r["K"] - S))
        atm_iv = atm["iv"]

        # 5) 美式 Gamma 与 GEX(做市商视角:卖 Call → 负 Gamma,卖 Put → 正 Gamma)
        iv_all = np.array([r["iv"] for r in rows])
        gamma_arr = american_gamma_vec(F, K, T, RISK_FREE, iv_all, CP)
        for i, r in enumerate(rows):
            g = float(gamma_arr[i])
            if not math.isfinite(g) or g < 0:
                g = 0.0
            r["gamma"] = g
            r["gex"] = r["oi"] * g * mult * (-1.0 if r["cp"] > 0 else 1.0)

        # 6) 按行权价聚合
        by_strike = {}
        for r in rows:
            k = by_strike.setdefault(r["K"], {"call_oi": 0.0, "put_oi": 0.0,
                                              "call_g": 0.0, "put_g": 0.0,
                                              "call_iv": None, "put_iv": None,
                                              "call_fb": 0, "put_fb": 0})
            if r["cp"] > 0:
                k["call_oi"] = r["oi"]; k["call_g"] = r["gamma"]
                k["call_iv"] = r["iv"]; k["call_fb"] = 1 if r["iv_fallback"] else 0
            else:
                k["put_oi"] = r["oi"]; k["put_g"] = r["gamma"]
                k["put_iv"] = r["iv"]; k["put_fb"] = 1 if r["iv_fallback"] else 0

        strikes = sorted(by_strike)
        strike_rows = []
        for K in strikes:
            k = by_strike[K]
            net_gex = k["put_oi"] * k["put_g"] * mult - k["call_oi"] * k["call_g"] * mult
            strike_rows.append({
                "strike": K,
                "call_oi": int(k["call_oi"]), "put_oi": int(k["put_oi"]),
                "call_iv": round(k["call_iv"] or 0, 4), "put_iv": round(k["put_iv"] or 0, 4),
                "call_iv_fallback": bool(k["call_fb"]), "put_iv_fallback": bool(k["put_fb"]),
                "call_gamma": round(k["call_g"], 8), "put_gamma": round(k["put_g"], 8),
                "net_gex": round(net_gex, 6),
                "gex_per_1pct": round(net_gex * S * 0.01, 6),
            })

        net_gex_point = sum(r["net_gex"] for r in strike_rows)
        net_gex_1pct = net_gex_point * S * 0.01

        # 7) Gamma Flip:累计 GEX 过零,取离现价最近的交叉
        cum, prev_k, prev_cum = 0.0, None, None
        crossings = []
        for r in strike_rows:
            cum += r["net_gex"]
            if prev_cum is not None and prev_cum * cum < 0:
                w1, w2 = abs(cum), abs(prev_cum)
                crossings.append((prev_k * w1 + r["strike"] * w2) / (w1 + w2))
            prev_k, prev_cum = r["strike"], cum
        gamma_flip = min(crossings, key=lambda x: abs(x - S)) if crossings else None

        # 8) Walls
        call_wall = [{"strike": r["strike"], "oi": r["call_oi"], "gex_per_1pct": r["gex_per_1pct"]}
                     for r in sorted(strike_rows, key=lambda r: -r["call_oi"])[:WALL_SIZE]]
        put_wall = [{"strike": r["strike"], "oi": r["put_oi"], "gex_per_1pct": r["gex_per_1pct"]}
                    for r in sorted(strike_rows, key=lambda r: -r["put_oi"])[:WALL_SIZE]]
        total_call_oi = sum(r["call_oi"] for r in strike_rows)
        total_put_oi = sum(r["put_oi"] for r in strike_rows)

        payload = {
            "generated_at": now.isoformat(timespec="seconds"),
            "product": PRODUCT.upper(),
            "exchange": EXCHANGE,
            "underlying": {
                "symbol": main["instrument_id"],
                "code": main["instrument_id"].split(".")[-1],
                "month": main["instrument_id"].split(".")[-1].replace(PRODUCT.lower(), "", 1),
                "price": round(S, 2),
                "open_interest": int(num(main["open_interest"])),
                "volume": int(num(main["volume"])),
                "settlement": num(main["settlement"]),
                "expire": datetime.fromtimestamp(expire_ts).isoformat(timespec="seconds") if expire_ts else None,
                "expire_rest_days": expire_rest,
            },
            "metrics": {
                "net_gex_per_point": round(net_gex_point, 4),
                "net_gex_per_1pct": round(net_gex_1pct, 4),
                "gex_sign": "positive" if net_gex_point > 0 else "negative",
                "gamma_flip": round(gamma_flip, 2) if gamma_flip is not None else None,
                "gamma_flip_distance_pct": round((gamma_flip - S) / S * 100, 2) if gamma_flip else None,
                "call_wall": call_wall,
                "put_wall": put_wall,
                "total_call_oi": int(total_call_oi),
                "total_put_oi": int(total_put_oi),
                "put_call_oi_ratio": round(total_put_oi / total_call_oi, 3) if total_call_oi else None,
                "atm_iv": round(atm_iv, 4),
                "dte_days": max(round(T * 365), 0),
                "risk_free": RISK_FREE,
                "multiplier": mult,
            },
            "strikes": strike_rows,
            "notes": [
                "做市商视角假设:市场 Call OI 视为做市商净卖 Call(负 Gamma),Put OI 视为净卖 Put(正 Gamma)",
                "IV 由买一/卖一中价经美式 Leisen-Reimer 二叉树(期货标的 Black-76 框架,支持提前行权)二分反推;无有效报价的档位用邻近行权价 IV 填充",
                "Gamma Flip = 累计 GEX 过零的价位;正 GEX 抑制波动,负 GEX 放大波动",
                "数据来自 TQSDK 免费实时行情,仅供研究,不构成投资建议",
            ],
        }
        return payload
    finally:
        api.close()


def append_history(payload):
    rec = {
        "time": payload["generated_at"],
        "symbol": payload["underlying"]["code"],
        "price": payload["underlying"]["price"],
        "net_gex_per_1pct": payload["metrics"]["net_gex_per_1pct"],
        "net_gex_per_point": payload["metrics"]["net_gex_per_point"],
        "gamma_flip": payload["metrics"]["gamma_flip"],
        "call_wall_top": payload["metrics"]["call_wall"][0]["strike"] if payload["metrics"]["call_wall"] else None,
        "put_wall_top": payload["metrics"]["put_wall"][0]["strike"] if payload["metrics"]["put_wall"] else None,
        "total_call_oi": payload["metrics"]["total_call_oi"],
        "total_put_oi": payload["metrics"]["total_put_oi"],
        "atm_iv": payload["metrics"]["atm_iv"],
    }
    DATA.mkdir(exist_ok=True)
    # 去重:与上一行数据完全一致(如节假日闭市)则跳过
    if HISTORY.exists():
        try:
            with HISTORY.open("r", encoding="utf-8") as f:
                lines = f.read().strip().splitlines()
            if lines:
                last = json.loads(lines[-1])
                same = all(last.get(k) == rec[k] for k in
                           ("symbol", "price", "net_gex_per_1pct", "gamma_flip",
                            "call_wall_top", "put_wall_top", "total_call_oi", "total_put_oi"))
                if same:
                    print("history: 与上一条一致,跳过追加")
                    return
        except Exception:
            pass
    with HISTORY.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def main():
    payload = fetch()
    SITE.mkdir(exist_ok=True)
    out = SITE / "data.json"
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(out)
    append_history(payload)
    m = payload["metrics"]
    print(json.dumps({
        "underlying": payload["underlying"]["code"],
        "price": payload["underlying"]["price"],
        "net_gex_per_point": m["net_gex_per_point"],
        "net_gex_per_1pct": m["net_gex_per_1pct"],
        "gamma_flip": m["gamma_flip"],
        "call_wall": [w["strike"] for w in m["call_wall"]],
        "put_wall": [w["strike"] for w in m["put_wall"]],
        "pcr": m["put_call_oi_ratio"],
        "atm_iv": m["atm_iv"],
    }, ensure_ascii=False, indent=1))
    print(f"written -> {out}")


if __name__ == "__main__":
    main()
