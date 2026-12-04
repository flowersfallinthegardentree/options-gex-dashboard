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
from scipy.interpolate import CubicSpline
from tqsdk import TqApi, TqAuth

ROOT = Path(__file__).resolve().parent
SITE = ROOT / "site"
DATA = ROOT / "data"
HISTORY = DATA / "history.jsonl"

PRODUCT = os.environ.get("PRODUCT", "v")
EXCHANGE = os.environ.get("EXCHANGE", "DCE").upper()
RISK_FREE = float(os.environ.get("RISK_FREE", "0.02"))
QUOTE_WAIT = float(os.environ.get("QUOTE_WAIT", "40"))
# GEX 截断比例(官方:只纳入现价一定百分比内的行权价,比例随标的而异)
GEX_BAND = float(os.environ.get("GEX_BAND", "0.10"))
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
            rows.append({"K": K, "cp": cp, "oi": oi, "vol": num(q["volume"]),
                         "bid": bid, "ask": ask, "last": last, "settle": settle,
                         "price": price})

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

        # 5) 美式 Gamma(同一 LR 树 + 中心差分)
        iv_all = np.array([r["iv"] for r in rows])
        gamma_arr = american_gamma_vec(F, K, T, RISK_FREE, iv_all, CP)
        for i, r in enumerate(rows):
            g = float(gamma_arr[i])
            if not math.isfinite(g) or g < 0:
                g = 0.0
            r["gamma"] = g

        # 6) 官方 GEX 柱(SpotGamma 口径):
        #    bar(K) = [Σ_call(γ×量) − Σ_put(γ×量)] × spot² × 乘数   (Put 记负)
        #    "量" 分别取 OI(持仓口径)与 Volume(成交量口径)
        F2M = S * S * mult
        by_strike = {}
        for r in rows:
            k = by_strike.setdefault(r["K"], {"call_oi": 0.0, "put_oi": 0.0,
                                              "call_vol": 0.0, "put_vol": 0.0,
                                              "call_g": 0.0, "put_g": 0.0,
                                              "call_iv": None, "put_iv": None,
                                              "call_fb": 0, "put_fb": 0})
            if r["cp"] > 0:
                k["call_oi"] = r["oi"]; k["call_vol"] = r["vol"]
                k["call_g"] = r["gamma"]; k["call_iv"] = r["iv"]
                k["call_fb"] = 1 if r["iv_fallback"] else 0
            else:
                k["put_oi"] = r["oi"]; k["put_vol"] = r["vol"]
                k["put_g"] = r["gamma"]; k["put_iv"] = r["iv"]
                k["put_fb"] = 1 if r["iv_fallback"] else 0

        strikes = sorted(by_strike)
        strike_rows = []
        for K_ in strikes:
            k = by_strike[K_]
            gex_oi = (k["call_g"] * k["call_oi"] - k["put_g"] * k["put_oi"]) * F2M
            gex_vol = (k["call_g"] * k["call_vol"] - k["put_g"] * k["put_vol"]) * F2M
            strike_rows.append({
                "strike": K_,
                "call_oi": int(k["call_oi"]), "put_oi": int(k["put_oi"]),
                "call_volume": int(k["call_vol"]), "put_volume": int(k["put_vol"]),
                "call_iv": round(k["call_iv"] or 0, 4), "put_iv": round(k["put_iv"] or 0, 4),
                "call_iv_fallback": bool(k["call_fb"]), "put_iv_fallback": bool(k["put_fb"]),
                "call_gamma": round(k["call_g"], 8), "put_gamma": round(k["put_g"], 8),
                "gex_oi": round(gex_oi, 4),
                "gex_vol": round(gex_vol, 4),
                "gex_oi_per_1pct": round(gex_oi * 0.01, 4),
                "gex_vol_per_1pct": round(gex_vol * 0.01, 4),
            })

        # 7) 截断:只纳入现价 ±GEX_BAND 内的行权价(截断比例随标的而异,可配置)
        band_lo, band_hi = S * (1.0 - GEX_BAND), S * (1.0 + GEX_BAND)
        for r in strike_rows:
            r["in_band"] = band_lo <= r["strike"] <= band_hi
        band_rows = [r for r in strike_rows if r["in_band"]]

        # 8) 沿 GEX 柱拟合样条(OI 口径)
        #    Call Wall = 样条最高点(正伽马主峰,主要阻力/减速带)
        #    Put Wall  = 样条最低点(负伽马主谷,加速触发器/支撑边界)——两墙独立计算
        #    Gamma Flip = 样条过零点(离现价最近)
        xs = [r["strike"] for r in band_rows]
        ys = [r["gex_oi"] for r in band_rows]
        call_wall = put_wall = None
        gamma_flip = None
        if len(xs) >= 2 and any(v != 0 for v in ys):
            cs = CubicSpline(xs, ys) if len(xs) >= 4 else None
            grid = np.arange(xs[0], xs[-1] + 0.25, 0.5)
            ygrid = cs(grid) if cs is not None else np.interp(grid, xs, ys)
            if float(ygrid.max()) > 0:
                i = int(np.argmax(ygrid))
                call_wall = {"strike": round(float(grid[i]), 2),
                             "gex_oi": round(float(ygrid[i]), 2),
                             "gex_oi_per_1pct": round(float(ygrid[i]) * 0.01, 2)}
            if float(ygrid.min()) < 0:
                i = int(np.argmin(ygrid))
                put_wall = {"strike": round(float(grid[i]), 2),
                            "gex_oi": round(float(ygrid[i]), 2),
                            "gex_oi_per_1pct": round(float(ygrid[i]) * 0.01, 2)}
            crossings = []
            for i in range(len(grid) - 1):
                if ygrid[i] * ygrid[i + 1] < 0:
                    w1, w2 = abs(ygrid[i + 1]), abs(ygrid[i])
                    crossings.append(float((grid[i] * w1 + grid[i + 1] * w2) / (w1 + w2)))
            if crossings:
                gamma_flip = min(crossings, key=lambda x: abs(x - S))

        net_gex_oi = sum(r["gex_oi"] for r in band_rows)
        net_gex_vol = sum(r["gex_vol"] for r in band_rows)
        total_call_oi = sum(r["call_oi"] for r in strike_rows)
        total_put_oi = sum(r["put_oi"] for r in strike_rows)
        # OI 堆积前三(信息参考,官方墙以样条峰/谷为准)
        top_call_oi = [{"strike": r["strike"], "oi": r["call_oi"]}
                       for r in sorted(strike_rows, key=lambda r: -r["call_oi"])[:WALL_SIZE]]
        top_put_oi = [{"strike": r["strike"], "oi": r["put_oi"]}
                      for r in sorted(strike_rows, key=lambda r: -r["put_oi"])[:WALL_SIZE]]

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
                "net_gex_oi": round(net_gex_oi, 2),
                "net_gex_oi_per_1pct": round(net_gex_oi * 0.01, 2),
                "net_gex_vol": round(net_gex_vol, 2),
                "net_gex_vol_per_1pct": round(net_gex_vol * 0.01, 2),
                "gex_sign": "positive" if net_gex_oi > 0 else "negative",
                "gamma_flip": round(gamma_flip, 2) if gamma_flip is not None else None,
                "gamma_flip_distance_pct": round((gamma_flip - S) / S * 100, 2) if gamma_flip else None,
                "call_wall": call_wall,
                "put_wall": put_wall,
                "top_call_oi": top_call_oi,
                "top_put_oi": top_put_oi,
                "total_call_oi": int(total_call_oi),
                "total_put_oi": int(total_put_oi),
                "put_call_oi_ratio": round(total_put_oi / total_call_oi, 3) if total_call_oi else None,
                "atm_iv": round(atm_iv, 4),
                "dte_days": max(round(T * 365), 0),
                "risk_free": RISK_FREE,
                "multiplier": mult,
                "gex_band_pct": GEX_BAND,
                "band": {"lower": round(band_lo, 1), "upper": round(band_hi, 1)},
            },
            "strikes": strike_rows,
            "notes": [
                "GEX 官方口径(SpotGamma):每档 GEX = [Σ(Call γ×量) − Σ(Put γ×量)] × spot² × 乘数,Call 记正、Put 记负;量取 OI(持仓口径)或 Volume(成交量口径)",
                "沿 GEX 柱拟合样条:Call Wall = 样条最高点(正伽马主峰,主要阻力/减速带),Put Wall = 样条最低点(负伽马主谷,加速触发器/支撑边界);两墙在各自正/负池中独立取幅度最大者",
                "Gamma Flip = 样条过零点(0 GEX 位);只纳入现价 ±" + f"{GEX_BAND:.0%}" + " 范围内的行权价(截断比例随标的而异,可用 GEX_BAND 环境变量调整)",
                "IV 由买一/卖一中价经美式 Leisen-Reimer 二叉树(期货标的 Black-76 框架,支持提前行权)二分反推;无有效报价的档位用邻近行权价 IV 填充",
                "数据来自 TQSDK 免费实时行情,仅供研究,不构成投资建议",
            ],
        }
        return payload
    finally:
        api.close()


def append_history(payload):
    m = payload["metrics"]
    rec = {
        "time": payload["generated_at"],
        "symbol": payload["underlying"]["code"],
        "price": payload["underlying"]["price"],
        "net_gex_oi_per_1pct": m["net_gex_oi_per_1pct"],
        "net_gex_vol_per_1pct": m["net_gex_vol_per_1pct"],
        "gamma_flip": m["gamma_flip"],
        "call_wall": m["call_wall"]["strike"] if m["call_wall"] else None,
        "put_wall": m["put_wall"]["strike"] if m["put_wall"] else None,
        "total_call_oi": m["total_call_oi"],
        "total_put_oi": m["total_put_oi"],
        "atm_iv": m["atm_iv"],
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
                           ("symbol", "price", "net_gex_oi_per_1pct", "gamma_flip",
                            "call_wall", "put_wall", "total_call_oi", "total_put_oi"))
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
        "net_gex_oi": m["net_gex_oi"],
        "net_gex_oi_per_1pct": m["net_gex_oi_per_1pct"],
        "net_gex_vol_per_1pct": m["net_gex_vol_per_1pct"],
        "gamma_flip": m["gamma_flip"],
        "call_wall": m["call_wall"],
        "put_wall": m["put_wall"],
        "pcr": m["put_call_oi_ratio"],
        "atm_iv": m["atm_iv"],
    }, ensure_ascii=False, indent=1))
    print(f"written -> {out}")


if __name__ == "__main__":
    main()
