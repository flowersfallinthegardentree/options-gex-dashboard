# -*- coding: utf-8 -*-
"""审计:线上 data.json 的计算过程是否与 gexbot classic 口径一致、是否可靠"""
import json
import math
import sys
import urllib.request

import numpy as np
from scipy.interpolate import CubicSpline

URL = "https://flowersfallinthegardentree.github.io/options-gex-dashboard/data_oi.json"
S = 0  # spot,由 payload 提供
F2M = 0  # F²×乘数

src = open("fetch_and_calc.py", encoding="utf-8").read()
part = src.split("# ---------------- 主流程")[0]
part = part.replace("from tqsdk import TqApi, TqAuth", "").replace(
    "ROOT = Path(__file__).resolve().parent", "ROOT = Path(\".\")")
g = {"__file__": "x.py", "Path": __import__("pathlib").Path, "__name__": "t"}
exec(part, g)
apv = g["american_price_vec"]
aiv = g["american_iv_vec"]
agm = g["american_gamma_vec"]

src_url = sys.argv[1] if len(sys.argv) > 1 else URL
if src_url.startswith("http"):
    with urllib.request.urlopen(src_url, timeout=60) as r:
        d = json.loads(r.read())
else:
    with open(src_url, encoding="utf-8") as f:
        d = json.load(f)

m = d["metrics"]
F = d["underlying"]["price"]
mult = m["multiplier"]
F2M = F * F * mult
strikes = [s["strike"] for s in d["strikes"]]
band_rows = [s for s in d["strikes"] if s["in_band"]]
ok, bad = 0, 0

def check(name, cond, detail=""):
    global ok, bad
    if cond:
        ok += 1
        print(f"  PASS  {name}{('  [' + detail + ']') if detail else ''}")
    else:
        bad += 1
        print(f"  FAIL  {name}{('  [' + detail + ']') if detail else ''}")

print(f"== 快照 {d['generated_at']}  price={F}  band={m['band']} ==")

# ---------- 1. 公式不变量:柱 = (γ_c·OI_c − γ_p·OI_p) × F² × 乘数 ----------
print("[1] GEX 柱公式重算对照(逐档)")
max_rel_oi, max_rel_vol = 0, 0
for s in d["strikes"]:
    r1 = (s["call_gamma"] * s["call_oi"] - s["put_gamma"] * s["put_oi"]) * F2M
    r2 = (s["call_gamma"] * s["call_volume"] - s["put_gamma"] * s["put_volume"]) * F2M
    if s["gex_oi"] != 0:
        max_rel_oi = max(max_rel_oi, abs(r1 - s["gex_oi"]) / abs(s["gex_oi"]))
    if s["gex_vol"] != 0:
        max_rel_vol = max(max_rel_vol, abs(r2 - s["gex_vol"]) / abs(s["gex_vol"]))
check("gex_oi 逐档一致", max_rel_oi < 1e-3, f"max相对误差={max_rel_oi:.2e}")
check("gex_vol 逐档一致", max_rel_vol < 1e-3, f"max相对误差={max_rel_vol:.2e}")
check("per_1pct = ×0.01", all(abs(s["gex_oi"] * 0.01 - s["gex_oi_per_1pct"]) <= 5e-4 and
                              abs(s["gex_vol"] * 0.01 - s["gex_vol_per_1pct"]) <= 5e-4 for s in d["strikes"]))
check("net_gex_oi = Σ带内柱", abs(sum(s["gex_oi"] for s in band_rows) - m["net_gex_oi"]) < 1)
check("net_gex_vol = Σ带内柱", abs(sum(s["gex_vol"] for s in band_rows) - m["net_gex_vol"]) < 1)

# ---------- 2. 截断带一致性 ----------
print("[2] 截断带")
lo, hi = F * (1 - m["gex_band_pct"]), F * (1 + m["gex_band_pct"])
check("band 与 spot 一致", abs(m["band"]["lower"] - round(lo, 1)) < 0.2 and abs(m["band"]["upper"] - round(hi, 1)) < 0.2)
check("in_band 标记正确", all((lo - 1e-6 <= s["strike"] <= hi + 1e-6) == s["in_band"] for s in d["strikes"]))
check("带内档数合理(≥6)", len(band_rows) >= 6, f"n={len(band_rows)}")

# ---------- 3. 墙/零点位置关系(gexbot: Zero Gamma 位于两墙之间) ----------
print("[3] Major 与 Zero Gamma 关系")
def rel(w):
    if w is None:
        return None
    return w["strike"]
calls, puts = {}, {}
for key, w in (("mpos_vol", m["mpos_vol"]), ("mneg_vol", m["mneg_vol"]),
               ("mpos_oi", m["mpos_oi"]), ("mneg_oi", m["mneg_oi"])):
    if w:
        calls[key] = w["strike"]
        check(f"{key} 在带内", lo - 0.6 <= w["strike"] <= hi + 0.6, f"strike={w['strike']}")
if m["zero_gamma"] and m["mpos_vol"] and m["mneg_vol"]:
    a, b = sorted([m["mpos_vol"]["strike"], m["mneg_vol"]["strike"]])
    check("Zero Gamma(Vol) 位于两墙之间", a <= m["zero_gamma"] <= b,
          f"{a} ≤ {m['zero_gamma']} ≤ {b}")
if m["zero_gamma_oi"] and m["mpos_oi"] and m["mneg_oi"]:
    a, b = sorted([m["mpos_oi"]["strike"], m["mneg_oi"]["strike"]])
    check("Zero Gamma(OI) 位于两墙之间", a <= m["zero_gamma_oi"] <= b,
          f"{a} ≤ {m['zero_gamma_oi']} ≤ {b}")

# ---------- 4. 样条取值精度:0.5 网格 vs 三次样条解析根 ----------
print("[4] 样条峰/谷/零点 网格取值 vs 解析根")
def exact_levels(xs, ys):
    cs = CubicSpline(xs, ys)
    crits = cs.derivative().roots()
    pts = list(xs) + [c for c in crits if xs[0] <= c <= xs[-1]]
    vals = [cs(p) for p in pts]
    i_max = int(np.argmax(vals))
    i_min = int(np.argmin(vals))
    mpos = float(pts[i_max]) if vals[i_max] > 0 else None
    mneg = float(pts[i_min]) if vals[i_min] < 0 else None
    roots = [r for r in cs.roots() if xs[0] <= r <= xs[-1]]
    zg = None
    if roots:
        if mpos is not None and mneg is not None:
            a, b = sorted([mpos, mneg])
            between = [r for r in roots if a < r < b]
            zg = float(min(between, key=lambda x: abs(x - 0.5 * (a + b)))) if between else None
        if zg is None:
            zg = float(min(roots, key=lambda x: abs(x - 0.5 * (xs[0] + xs[-1]))))
    return mpos, mneg, zg

for label, key, zgkey in (("Vol", "vol", "zero_gamma"), ("OI", "oi", "zero_gamma_oi")):
    ys = [s["gex_" + key] for s in band_rows]
    xs = [s["strike"] for s in band_rows]
    mp, mn, zg = exact_levels(xs, ys)
    wpos, wneg = m.get("mpos_" + key), m.get("mneg_" + key)
    if wpos and mp:
        check(f"mpos_{key} 网格误差 <0.5", abs(wpos["strike"] - mp) <= 0.5,
              f"网格={wpos['strike']} 解析={mp:.2f} 差={abs(wpos['strike']-mp):.3f}")
    if wneg and mn:
        check(f"mneg_{key} 网格误差 <0.5", abs(wneg["strike"] - mn) <= 0.5,
              f"网格={wneg['strike']} 解析={mn:.2f} 差={abs(wneg['strike']-mn):.3f}")
    z = m.get(zgkey)
    if z is not None and zg is not None:
        check(f"{zgkey} 网格误差 <0.5", abs(z - zg) <= 0.5,
              f"网格={z} 解析={zg:.2f} 差={abs(z-zg):.3f}")

# ---------- 5. Gamma 可靠性:与 Black-76 解析解对照 + 步长稳定性 ----------
print("[5] Gamma 数值可靠性")
T = m["dte_days"] / 365.0
r = m["risk_free"]

def b76_gamma(F0, K0, T0, r0, sig, c):
    if T0 <= 0 or sig <= 0:
        return 0.0
    d1 = (math.log(F0 / K0) + 0.5 * sig * sig * T0) / (sig * math.sqrt(T0))
    return math.exp(-r0 * T0) * math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi) / (F0 * sig * math.sqrt(T0))

sel = [s for s in d["strikes"] if s["in_band"]]
worst = 0.0
worst_desc = ""
wsum = 0.0
wden = 0.0
for s in sel:
    for side, iv, cpv, bar in (("C", s["call_iv"], 1.0, s["gex_oi"]),
                               ("P", s["put_iv"], -1.0, s["gex_oi"])):
        if iv <= 0.01:
            continue
        ref = b76_gamma(F, s["strike"], T, r, iv, cpv)
        if ref <= 1e-12:
            continue
        tree = float(agm(np.array([F]), np.array([s["strike"]]), T, r, np.array([iv]), np.array([cpv]),
                         N=200, h_rel=0.005)[0])
        dev = abs(tree - ref) / ref
        wsum += dev * abs(bar)
        wden += abs(bar)
        if dev > worst:
            worst, worst_desc = dev, f"K={s['strike']} {side} iv={iv:.4f} 树={tree:.6f} B76={ref:.6f}"
check("同σ下 树Gamma vs B76解析 偏差 <1.5%", worst < 0.015, f"最大偏差 {worst*100:.2f}% @ {worst_desc}")
check("Gamma 偏差按 |GEX柱| 加权影响 <1%", (wsum / wden) < 0.01 if wden else True,
      f"加权 {100*wsum/wden:.2f}%")

F_, K_ = np.array([F]), np.array([sel[len(sel)//2]["strike"]])
iv_ = np.array([sel[len(sel)//2]["call_iv"]])
hs = [0.0025, 0.005, 0.01]
gs = [float(agm(F_, K_, T, r, iv_, np.array([1.0]), N=200, h_rel=h)[0]) for h in hs]
spread = (max(gs) - min(gs)) / np.mean(gs)
check("Gamma 步长稳定性(h∈{0.25%,0.5%,1%})", spread < 0.02, f"spread={spread*100:.2f}%")

# ---------- 6. IV 反推往返精度 ----------
print("[6] IV 反推往返")
xs_np = np.array([s["strike"] for s in sel])
F_np = np.full(len(sel), F)
rnd = []
for s in sel:
    for cp, iv in ((1.0, s["call_iv"]), (-1.0, s["put_iv"])):
        if iv <= 0.01 or s.get("call_iv_fallback") or s.get("put_iv_fallback"):
            continue
        px = float(apv(np.array([F]), np.array([s["strike"]]), T, r, np.array([iv]), np.array([cp]), 150)[0])
        iv2 = float(aiv(np.array([px]), np.array([F]), np.array([s["strike"]]), T, r, np.array([cp]))[0])
        rnd.append(abs(iv2 - iv) / iv)
check("IV 往返误差 <0.5%", max(rnd) < 0.005, f"max={max(rnd)*100:.3f}% n={len(rnd)}")

# ---------- 7. 截断带敏感度 ----------
print("[7] 截断带敏感度(GEX_BAND ∈ {5%,10%,15%})")
def levels_for(band):
    br = [s for s in d["strikes"] if abs(s["strike"] - F) <= band * F]
    if len(br) < 4:
        return None
    xs2 = [s["strike"] for s in br]
    ys2 = [s["gex_oi"] for s in br]
    mp, mn, zg = exact_levels(xs2, ys2)
    return (round(mp, 1) if mp else None, round(mn, 1) if mn else None, round(zg, 1) if zg else None)
lvs = {b: levels_for(b) for b in (0.05, 0.10, 0.15)}
print("   band=5% :", lvs[0.05])
print("   band=10%:", lvs[0.10])
print("   band=15%:", lvs[0.15])
cur = (m["mpos_oi"]["strike"] if m["mpos_oi"] else None,
       m["mneg_oi"]["strike"] if m["mneg_oi"] else None,
       m["zero_gamma_oi"])
stable = lvs[0.05] and lvs[0.15] and all(
    (a is None and b is None) or (a is not None and b is not None and abs(a - b) <= 0.02 * F)
    for a, b in zip(cur, lvs[0.05]))
check("OI 口径三水平在 5%-15% 带内稳定(±2%×spot)", stable)

print(f"\n=== 结果: PASS {ok} / FAIL {bad} ===")
