# -*- coding: utf-8 -*-
"""
PVC 期权 Gamma / GEX 分析(TQSDK v3)
抓取实时行情 → 反推 IV → 按 gexbot classic 口径计算 GEX 柱/墙/Zero Gamma
输出站点 JSON,并把摘要追加到 data/history.jsonl

用法:
    python fetch_and_calc.py [oi|vol|both]
        oi   → site/data_oi.json  (OI 口径,每日盘前更新一次;追加 history)
        vol  → site/data_vol.json (Vol 口径,盘中每 5 分钟更新;不追加 history)
        both → 两个文件都写(本地开发用)
环境变量:
    TQSDK_USER / TQSDK_PASS   快期账户(TQSDK v3 要求 auth)
    PRODUCT                   品种代码,默认 "v"(PVC)
    EXCHANGE                  交易所,默认 "DCE"
    RISK_FREE                 无风险利率,默认 0.02
    QUOTE_WAIT                行情等待秒数,默认 40
    GEX_BAND                  截断比例,默认 0.10
"""
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta

BJ_TZ = timezone(timedelta(hours=8))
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
# 标的类型:futures=商品期货期权 / index=股指期权
KIND = "futures"
INDEX_SYMBOL = ""   # 股指期权标的指数,如 SSE.000300
INDEX_MULT = 100.0  # 股指期权乘数(元/点)
SINA_INDEX = ""     # 新浪指数代码,如 s_sh000300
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
    """Leisen-Reimer 树参数(期货标的 b=0),返回 (u, d, p) 每期权数组;T 可为数组(全链不同到期日)"""
    sq = sigma * np.sqrt(T)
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


def american_price_vec(F, K, T, r, sigma, cp, N, method="lr", euro=None):
    """LR 树(平滑收敛)或 CRR 树定价;期货标的(漂移 0)。
    euro: 可选 bool 数组——True=欧式(不提前行权,等价 Black-76);None=全部按美式"""
    F = np.asarray(F, dtype=float)
    K = np.asarray(K, dtype=float)
    sigma = np.asarray(sigma, dtype=float)
    cp = np.asarray(cp, dtype=float)
    if np.ndim(T) == 0 and T <= 0:
        return np.maximum(cp * (F - K), 0.0)
    am = None
    if euro is not None:
        am = (~np.asarray(euro, dtype=bool))[:, None]  # 美式标志(广播到节点列)
    dt = np.asarray(T, dtype=float) / N
    if method == "crr":
        u = np.exp(sigma * np.sqrt(dt))
        d = 1.0 / u
        p = (1.0 - d) / (u - d)          # 期货标的:风险中性漂移为 0
    else:
        u, d, p = _lr_tree_params(F, K, T, r, sigma, cp, N)
    disc = np.exp(-r * dt)
    j = np.arange(N + 1)
    F_end = F[:, None] * (u[:, None] ** (N - j)) * (d[:, None] ** j)
    V = np.maximum(cp[:, None] * (F_end - K[:, None]), 0.0)
    for level in range(N - 1, -1, -1):
        jl = np.arange(level + 1)
        F_node = F[:, None] * (u[:, None] ** (level - jl)) * (d[:, None] ** jl)
        exercise = np.maximum(cp[:, None] * (F_node - K[:, None]), 0.0)
        hold = disc[:, None] * (p[:, None] * V[:, :-1] + (1.0 - p[:, None]) * V[:, 1:])
        if am is None:
            V = np.maximum(exercise, hold)
        else:
            V = np.where(am, np.maximum(exercise, hold), hold)  # 欧式合约不提前行权
    return V[:, 0]


def american_iv_vec(price, F, K, T, r, cp, N=AM_N_IV, euro=None):
    """向量化二分反推 IV(美式/欧式按 euro 标志);无效项返回 NaN"""
    price = np.asarray(price, dtype=float)
    intrinsic = np.maximum(cp * (F - K), 0.0)
    lo = np.full(F.shape, 1e-4)
    hi = np.full(F.shape, 5.0)
    ok = np.isfinite(price) & (price > intrinsic + 1e-9)
    ok &= price < american_price_vec(F, K, T, r, hi, cp, N, euro=euro) - 1e-12  # σ=500% 也达不到 → 无解
    sigma = 0.5 * (lo + hi)
    for _ in range(45):
        pv = american_price_vec(F, K, T, r, sigma, cp, N, euro=euro)
        too_low = pv < price
        lo = np.where(too_low, sigma, lo)
        hi = np.where(too_low, hi, sigma)
        sigma = 0.5 * (lo + hi)
    pv = american_price_vec(F, K, T, r, sigma, cp, N, euro=euro)
    ok &= np.abs(pv - price) <= np.maximum(price * 1e-4, 1e-4)
    return np.where(ok, sigma, np.nan)


def american_gamma_vec(F, K, T, r, sigma, cp, N=AM_N_G, h_rel=0.005, euro=None):
    """树定价 + 中心差分求 Gamma:d²V/dF²(美式/欧式按 euro 标志)"""
    h = F * h_rel
    p_hi = american_price_vec(F + h, K, T, r, sigma, cp, N, euro=euro)
    p_lo = american_price_vec(F - h, K, T, r, sigma, cp, N, euro=euro)
    p0 = american_price_vec(F, K, T, r, sigma, cp, N, euro=euro)
    return (p_hi - 2.0 * p0 + p_lo) / (h * h)


def spline_levels(xs, ys):
    """gexbot classic 口径:沿 GEX 柱拟合样条 →
    Major Positive(样条最高点)/ Major Negative(样条最低点)/ Zero Gamma(过零点)
    峰/谷与零点用三次样条的解析根求解(导数根 + 样条根),退化时 0.5 网格兜底。
    Zero Gamma 取位于两墙之间的过零点;两墙各自独立取正/负池最大幅度。
    返回 (mpos, mneg, zero_gamma),无对应池时为 None"""
    if len(xs) < 2 or max(abs(v) for v in ys) <= 0:
        return None, None, None
    cs = CubicSpline(xs, ys) if len(xs) >= 4 else None
    # 峰/谷:极值点 = 端点 ∪ 导数根
    if cs is None:
        grid = np.arange(xs[0], xs[-1] + 0.25, 0.5)
        yg = np.interp(grid, xs, ys)
        pts = [float(x) for x in grid]
        vals = [float(v) for v in yg]
    else:
        crits = [float(c) for c in cs.derivative().roots() if xs[0] <= c <= xs[-1]]
        pts = [float(xs[0]), float(xs[-1])] + crits
        vals = [float(cs(p)) for p in pts]
    mpos = float(pts[int(np.argmax(vals))]) if max(vals) > 0 else None
    mneg = float(pts[int(np.argmin(vals))]) if min(vals) < 0 else None
    # 零点
    if cs is None:
        crossings = []
        for i in range(len(pts) - 1):
            if vals[i] * vals[i + 1] < 0:
                w1, w2 = abs(vals[i + 1]), abs(vals[i])
                crossings.append(float((pts[i] * w1 + pts[i + 1] * w2) / (w1 + w2)))
        roots = crossings
    else:
        roots = [float(r) for r in cs.roots() if xs[0] < r < xs[-1]]
    zg = None
    if roots:
        if mpos is not None and mneg is not None:
            lo, hi = sorted([mpos, mneg])
            between = [c for c in roots if lo < c < hi]
            if between:  # 官方:Zero Gamma 位于 Major Negative 与 Major Positive 之间
                zg = min(between, key=lambda x: abs(x - 0.5 * (lo + hi)))
        if zg is None:  # 兜底:取带内离中心最近的过零点
            zg = min(roots, key=lambda x: abs(x - 0.5 * (xs[0] + xs[-1])))
    return mpos, mneg, zg


def spline_val(xs, ys, x):
    """样条在 x 处的值(墙的幅度)"""
    cs = CubicSpline(xs, ys) if len(xs) >= 4 else None
    return float(cs(x)) if cs is not None else float(np.interp(x, xs, ys))


# ---------------- 主流程 ----------------
def fetch():
    global PRODUCT, EXCHANGE, RISK_FREE, GEX_BAND, QUOTE_WAIT, KIND, INDEX_SYMBOL, INDEX_MULT, SINA_INDEX
    PRODUCT = os.environ.get("PRODUCT", PRODUCT)          # 保持大小写:CZCE 为大写代码
    EXCHANGE = os.environ.get("EXCHANGE", EXCHANGE).upper()
    KIND = os.environ.get("KIND", "futures")          # futures=商品期货期权 / index=股指期权
    INDEX_SYMBOL = os.environ.get("INDEX_SYMBOL", "")  # 股指期权标的指数,如 SSE.000300
    INDEX_MULT = float(os.environ.get("INDEX_MULT", "100"))
    SINA_INDEX = os.environ.get("SINA_INDEX", "")      # 新浪指数代码,如 s_sh000300
    RISK_FREE = float(os.environ.get("RISK_FREE", str(RISK_FREE)))
    GEX_BAND = float(os.environ.get("GEX_BAND", str(GEX_BAND)))
    QUOTE_WAIT = float(os.environ.get("QUOTE_WAIT", str(QUOTE_WAIT)))
    MONTH_SCOPE = os.environ.get("MONTH_SCOPE", "main")   # main=主力月 / all=全链(全部到期月)
    WITH_CLOSE = os.environ.get("WITH_CLOSE", "") == "1"  # 附带日线收盘价(供 28 天序列)
    if not USER or not PASS:
        raise RuntimeError("请先设置快期账户环境变量 TQSDK_USER / TQSDK_PASS")
    api = TqApi(auth=TqAuth(USER, PASS), disable_print=True)
    try:
        now = datetime.now().astimezone()
        now_ts = time.time()

        if KIND == "index":
            # ---- 股指期权分支:标的为指数,月份按期权 OI 选最活跃 ----
            iq = api.get_quote(INDEX_SYMBOL)
            wait_for(api, lambda: num(iq["last_price"]) > 0, budget=30)
            S = num(iq["last_price"]) or num(iq["settlement"]) or num(iq["pre_settlement"])
            mult = INDEX_MULT
            main = iq
            main_month = ""
            opts_all = api.query_options(INDEX_SYMBOL, expired=False)
            oq_all = api.get_quote_list(sorted(opts_all))
            wait_for(api, lambda: all(num(q["open_interest"]) >= 0 for q in oq_all), budget=QUOTE_WAIT)
            month_oi = {}
            for q in oq_all:
                mm = re.match(r"[A-Za-z]+(\d+)", q["instrument_id"].split(".")[-1])
                if mm:
                    month_oi[mm.group(1)] = month_oi.get(mm.group(1), 0.0) + num(q["open_interest"])
            opt_month = max(month_oi, key=month_oi.get) if month_oi else ""
            oq = []
            for q in oq_all:
                mm = re.match(r"[A-Za-z]+(\d+)", q["instrument_id"].split(".")[-1])
                if MONTH_SCOPE == "all" or (not opt_month) or (mm and mm.group(1) == opt_month):
                    oq.append(q)
            letters = re.match(r"[A-Za-z]+", oq[0]["instrument_id"].split(".")[-1]).group() if oq else ""
            main_code = (letters + opt_month) if letters else INDEX_SYMBOL
            print(f"股指期权: {INDEX_SYMBOL}  点位={S}  活跃月(按OI)={opt_month}  期权数={len(oq)}")
        else:
            # ---- 商品期货期权分支:主力月份 ----
            fut = api.query_quotes(ins_class="FUTURE", product_id=PRODUCT, expired=False)
            fq = api.get_quote_list(sorted(fut))
            wait_for(api, lambda: all(num(q["open_interest"]) >= 0 for q in fq), budget=30)
            main = max((q for q in fq if num(q["open_interest"]) > 0),
                       key=lambda q: num(q["open_interest"]))
            S = num(main["last_price"]) or num(main["settlement"]) or num(main["pre_settlement"])
            mult = num(main["volume_multiple"], 5.0)
            print(f"主力: {main['instrument_id']}  价格={S}  OI={int(num(main['open_interest']))}  乘数={mult}")

            # 期权链:绑定主力合约月份
            main_month = re.match(rf"^{PRODUCT.lower()}(\d+)", main["instrument_id"].split(".")[-1].lower()).group(1)
            underlying_sym = main["instrument_id"]
            opt_month = main_month
            print(f"期权链(主力月份): {underlying_sym}")
            opts = api.query_options(underlying_sym, expired=False)
            if MONTH_SCOPE == "all":
                # 全链:该品种全部期货月份的期权
                for f_sym in sorted(fut):
                    if f_sym != underlying_sym:
                        opts += api.query_options(f_sym, expired=False)
            opts = sorted(set(opts))
            print(f"期权数: {len(opts)}(口径={MONTH_SCOPE})")
            oq = api.get_quote_list(sorted(opts))
            wait_for(api, lambda: all(num(q["open_interest"]) >= 0 for q in oq), budget=QUOTE_WAIT)
            main_code = main["instrument_id"].split(".")[-1]

        # 3) 逐合约:OI / IV / Gamma(全链时每合约各自到期日 T)
        rows = []
        expire_ts = None
        expire_rest = None
        for q in oq:
            if num(q["strike_price"]) <= 0:  # 无行权价数据,跳过
                continue
            K = float(q["strike_price"])
            cp = 1.0 if str(q["option_class"]).upper() == "CALL" else -1.0
            euro = str(q["exercise_type"]).upper() == "E"  # A=美式 E=欧式
            oi = num(q["open_interest"])
            if num(q["expire_datetime"]) > 0:
                expire_ts = num(q["expire_datetime"])
            if num(q["expire_rest_days"]) >= 0:
                expire_rest = int(num(q["expire_rest_days"]))
            if num(q["expire_rest_days"]) > 0:
                T_row = max(num(q["expire_rest_days"]) / 365.0, 1e-4)
            elif num(q["expire_datetime"]) > 0:
                T_row = max((num(q["expire_datetime"]) - now_ts) / (365.0 * 86400.0), 1e-4)
            else:
                T_row = 30.0 / 365.0
            mm = re.match(r"[A-Za-z]+(\d+)", q["instrument_id"].split(".")[-1])
            month = mm.group(1) if mm else ""
            bid, ask = num(q["bid_price1"]), num(q["ask_price1"])
            mid = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else None
            last = num(q["last_price"]) or None
            settle = num(q["settlement"]) or num(q["pre_settlement"]) or None
            price = mid if mid is not None else (last or settle)
            rows.append({"K": K, "cp": cp, "euro": euro, "oi": oi, "vol": num(q["volume"]),
                         "bid": bid, "ask": ask, "last": last, "settle": settle,
                         "price": price, "T": T_row, "month": month})

        if not rows:
            raise RuntimeError("未取到任何期权行情")
        T = max((expire_ts - now_ts) / (365.0 * 86400.0), 1e-4) if expire_ts else 30 / 365.0
        print(f"到期: {datetime.fromtimestamp(expire_ts).date() if expire_ts else '?'}  T={T:.4f}年  "
              f"合约数={len(rows)} 月份={sorted({r['month'] for r in rows})}")

        # 4) 美式/欧式 IV 反推(向量化,按 exercise_type 逐档选模型,各合约用各自 T)+ 兜底填充
        F = np.full(len(rows), S)
        K = np.array([r["K"] for r in rows])
        CP = np.array([r["cp"] for r in rows])
        EU = np.array([r["euro"] for r in rows], dtype=bool)
        TARR = np.array([r["T"] for r in rows])
        PX = np.array([r["price"] if r["price"] else np.nan for r in rows])
        iv_arr = american_iv_vec(PX, F, K, TARR, RISK_FREE, CP, euro=EU)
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
        if MONTH_SCOPE == "all":
            # 全链口径:ATM IV 取最近到期月的平值档
            nearest_T = min(r["T"] for r in rows)
            cand = [r for r in rows if abs(r["T"] - nearest_T) < 1e-6]
            atm = min(cand, key=lambda r: abs(r["K"] - S))
        atm_iv = atm["iv"]

        # 5) 美式/欧式 Gamma(同一 LR 树 + 中心差分,按 exercise_type 选模型,各合约用各自 T)
        iv_all = np.array([r["iv"] for r in rows])
        gamma_arr = american_gamma_vec(F, K, TARR, RISK_FREE, iv_all, CP, euro=EU)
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
            gex_oi = round((k["call_g"] * k["call_oi"] - k["put_g"] * k["put_oi"]) * F2M, 4)
            gex_vol = round((k["call_g"] * k["call_vol"] - k["put_g"] * k["put_vol"]) * F2M, 4)
            strike_rows.append({
                "strike": K_,
                "call_oi": int(k["call_oi"]), "put_oi": int(k["put_oi"]),
                "call_volume": int(k["call_vol"]), "put_volume": int(k["put_vol"]),
                "call_iv": round(k["call_iv"] or 0, 4), "put_iv": round(k["put_iv"] or 0, 4),
                "call_iv_fallback": bool(k["call_fb"]), "put_iv_fallback": bool(k["put_fb"]),
                "call_gamma": round(k["call_g"], 8), "put_gamma": round(k["put_g"], 8),
                "gex_oi": gex_oi,
                "gex_vol": gex_vol,
                "gex_oi_per_1pct": round(gex_oi * 0.01, 4),
                "gex_vol_per_1pct": round(gex_vol * 0.01, 4),
            })

        # 7) 截断:只纳入现价 ±GEX_BAND 内的行权价(截断比例随标的而异,可配置)
        band_lo, band_hi = S * (1.0 - GEX_BAND), S * (1.0 + GEX_BAND)
        for r in strike_rows:
            r["in_band"] = band_lo <= r["strike"] <= band_hi
        band_rows = [r for r in strike_rows if r["in_band"]]

        # 8) 沿 GEX 柱拟合样条(gexbot classic 口径)
        #    主口径 = Volume:Zero Gamma(两墙之间的过零点)、Major Positive(Call Wall)、
        #    Major Negative(Put Wall);OI 口径为侧栏指标。两墙独立计算。
        xs = [r["strike"] for r in band_rows]
        ys_vol = [r["gex_vol"] for r in band_rows]
        ys_oi = [r["gex_oi"] for r in band_rows]

        mpos_vol, mneg_vol, zero_gamma = spline_levels(xs, ys_vol)
        mpos_oi, mneg_oi, zero_gamma_oi = spline_levels(xs, ys_oi)

        def wall(pkg, strike, ys, key):
            if strike is None:
                return None
            v = spline_val(xs, ys, strike)
            return {"strike": round(strike, 2), key: round(v, 2),
                    key + "_per_1pct": round(v * 0.01, 2)}

        call_wall = wall("mpos", mpos_vol, ys_vol, "gex_vol")       # Major Call(Vol)
        put_wall = wall("mneg", mneg_vol, ys_vol, "gex_vol")        # Major Put(Vol)
        call_wall_oi = wall("mpos", mpos_oi, ys_oi, "gex_oi")       # Major Call(OI)
        put_wall_oi = wall("mneg", mneg_oi, ys_oi, "gex_oi")        # Major Put(OI)

        net_gex_oi = sum(r["gex_oi"] for r in band_rows)
        net_gex_vol = sum(r["gex_vol"] for r in band_rows)
        total_call_oi = sum(r["call_oi"] for r in strike_rows)
        total_put_oi = sum(r["put_oi"] for r in strike_rows)
        total_call_vol = sum(r["call_volume"] for r in strike_rows)
        total_put_vol = sum(r["put_volume"] for r in strike_rows)

        # 收盘价(日线 15:00 收盘;23:55 运行时排除正在形成的夜盘 bar)
        close_price = S
        if WITH_CLOSE:
            try:
                kl = api.get_kline_serial(main["instrument_id"], 86400, data_length=5)
                wait_for(api, lambda: len(kl) > 0, budget=20)
                if len(kl) > 0:
                    close_price = num(kl.iloc[-1]["close"]) or S
                    if len(kl) >= 2:
                        last_dt = datetime.fromtimestamp(kl.iloc[-1]["datetime"] / 1e9, BJ_TZ)
                        if last_dt.date() == datetime.now(BJ_TZ).date() and last_dt.hour >= 21:
                            close_price = num(kl.iloc[-2]["close"]) or S
            except Exception:
                pass
        # OI 堆积前三(信息参考,官方墙以样条峰/谷为准)
        top_call_oi = [{"strike": r["strike"], "oi": r["call_oi"]}
                       for r in sorted(strike_rows, key=lambda r: -r["call_oi"])[:WALL_SIZE]]
        top_put_oi = [{"strike": r["strike"], "oi": r["put_oi"]}
                      for r in sorted(strike_rows, key=lambda r: -r["put_oi"])[:WALL_SIZE]]

        payload = {
            "generated_at": now.isoformat(timespec="seconds"),
            "product": PRODUCT.upper(),
            "exchange": EXCHANGE,
            "kind": KIND,
            "underlying": {
                "symbol": main["instrument_id"],
                "code": main_code,
                "month": opt_month,
                "option_month": opt_month,
                "scope": MONTH_SCOPE,
                "months": sorted({r["month"] for r in rows}),
                "price": round(S, 2),
                "close": round(close_price, 2),
                "open_interest": int(sum(num(q["open_interest"]) for q in oq)) if KIND == "index"
                                 else int(num(main["open_interest"])),
                "volume": int(sum(num(q["volume"]) for q in oq)) if KIND == "index"
                          else int(num(main["volume"])),
                "settlement": num(main["settlement"]),
                "expire": datetime.fromtimestamp(expire_ts).isoformat(timespec="seconds") if expire_ts else None,
                "expire_rest_days": expire_rest,
                "index_symbol": INDEX_SYMBOL if KIND == "index" else None,
                "sina": SINA_INDEX if KIND == "index" else None,
            },
            "metrics": {
                # gexbot classic 字段名
                "zero_gamma": round(zero_gamma, 2) if zero_gamma is not None else None,   # 由 GEX by Volume 样条
                "zero_gamma_oi": round(zero_gamma_oi, 2) if zero_gamma_oi is not None else None,
                "mpos_vol": call_wall,
                "mneg_vol": put_wall,
                "mpos_oi": call_wall_oi,
                "mneg_oi": put_wall_oi,
                "net_gex_vol": round(net_gex_vol, 2),
                "net_gex_vol_per_1pct": round(net_gex_vol * 0.01, 2),
                "net_gex_oi": round(net_gex_oi, 2),
                "net_gex_oi_per_1pct": round(net_gex_oi * 0.01, 2),
                "gex_sign": "positive" if net_gex_vol > 0 else "negative",
                # 兼容旧字段(别名)
                "gamma_flip": round(zero_gamma, 2) if zero_gamma is not None else None,
                "gamma_flip_distance_pct": round((zero_gamma - S) / S * 100, 2) if zero_gamma else None,
                "call_wall": call_wall,
                "put_wall": put_wall,
                "top_call_oi": top_call_oi,
                "top_put_oi": top_put_oi,
                "total_call_oi": int(total_call_oi),
                "total_put_oi": int(total_put_oi),
                "put_call_oi_ratio": round(total_put_oi / total_call_oi, 3) if total_call_oi else None,
                "put_call_vol_ratio": round(total_put_vol / total_call_vol, 3) if total_call_vol else None,
                "atm_iv": round(atm_iv, 4),
                "dte_days": max(round(T * 365), 0),
                "nearest_dte_days": max(round(min(r["T"] for r in rows) * 365), 0),
                "risk_free": RISK_FREE,
                "multiplier": mult,
                "gex_band_pct": GEX_BAND,
                "band": {"lower": round(band_lo, 1), "upper": round(band_hi, 1)},
            },
            "strikes": strike_rows,
            "notes": [
                "GEX 口径(gexbot classic):每档 GEX = [Σ(Call γ×量) − Σ(Put γ×量)] × spot² × 乘数,Call 记正、Put 记负",
                "Vol 口径 = 交易所当日累计成交量(交易日口径:夜盘计入下一交易日,每个交易日初清零);OI 口径每日盘前更新一次",
                "Zero Gamma(Gamma Flip)= GEX by Volume 样条的过零点,取位于 Major Negative 与 Major Positive 之间的那个;OI 口径另有 zero_gamma_oi",
                "Major Positive(Call Wall)= 样条最高点(主要阻力/减速带);Major Negative(Put Wall)= 样条最低点(加速触发器/支撑边界);两墙在各自正/负池中独立取幅度最大者,Vol/OI 双口径",
                "只纳入现价 ±" + f"{GEX_BAND:.0%}" + " 范围内的行权价(截断比例随标的而异,可用 GEX_BAND 环境变量调整)",
                "IV 由买一/卖一中价反推,并按交易所行权方式自动选择模型:美式(A)=LR 树含提前行权,欧式(E)=同树不含提前行权(等价 Black-76);无有效报价的档位用邻近行权价 IV 填充",
                "口径:主力月=主力合约月份期权链;全链=全部到期月期权链(各合约按各自到期日与行权方式定价,全链 ATM IV 取最近到期月平值档)",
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
        "net_gex_vol_per_1pct": m["net_gex_vol_per_1pct"],
        "net_gex_oi_per_1pct": m["net_gex_oi_per_1pct"],
        "zero_gamma": m["zero_gamma"],
        "mpos_vol": m["mpos_vol"]["strike"] if m["mpos_vol"] else None,
        "mneg_vol": m["mneg_vol"]["strike"] if m["mneg_vol"] else None,
        "mpos_oi": m["mpos_oi"]["strike"] if m["mpos_oi"] else None,
        "mneg_oi": m["mneg_oi"]["strike"] if m["mneg_oi"] else None,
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
                           ("symbol", "price", "net_gex_vol_per_1pct", "zero_gamma",
                            "mpos_vol", "mneg_vol", "mpos_oi", "mneg_oi"))
                if same:
                    print("history: 与上一条一致,跳过追加")
                    return
        except Exception:
            pass
    with HISTORY.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def main():
    mode = sys.argv[1].lower() if len(sys.argv) > 1 else "both"
    if mode not in ("oi", "vol", "both"):
        raise SystemExit("用法: python fetch_and_calc.py [oi|vol|both]")
    payload = fetch()
    SITE.mkdir(exist_ok=True)
    outs = {"oi": SITE / "data_oi.json", "vol": SITE / "data_vol.json"}
    if mode in ("oi", "both"):
        _write(outs["oi"], payload)
    if mode in ("vol", "both"):
        _write(outs["vol"], payload)
    if mode != "vol":
        append_history(payload)
    m = payload["metrics"]
    print(json.dumps({
        "mode": mode,
        "underlying": payload["underlying"]["code"],
        "price": payload["underlying"]["price"],
        "zero_gamma": m["zero_gamma"],
        "zero_gamma_oi": m["zero_gamma_oi"],
        "mpos_vol": m["mpos_vol"],
        "mneg_vol": m["mneg_vol"],
        "mpos_oi": m["mpos_oi"],
        "mneg_oi": m["mneg_oi"],
        "net_gex_vol_per_1pct": m["net_gex_vol_per_1pct"],
        "net_gex_oi_per_1pct": m["net_gex_oi_per_1pct"],
        "pcr_oi": m["put_call_oi_ratio"],
        "pcr_vol": m["put_call_vol_ratio"],
        "atm_iv": m["atm_iv"],
    }, ensure_ascii=False, indent=1))
    print(f"written -> {[str(o) for o in outs.values() if o.exists()]}")


def _write(path, payload):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


if __name__ == "__main__":
    main()
