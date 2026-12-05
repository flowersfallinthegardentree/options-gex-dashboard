# -*- coding: utf-8 -*-
"""多标的批量抓取:每个标的生成 site/data_oi_<id>.json,并写 site/catalog.json 可选清单"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SITE = ROOT / "site"
sys.path.insert(0, str(ROOT))

import fetch_and_calc as fc  # noqa: E402

# 可选标的列表(商品期权 + 股指期权)
SPECS = [
    {"id": "v",   "kind": "futures", "label": "PVC 聚氯乙烯"},
    {"id": "m",   "kind": "futures", "label": "豆粕"},
    {"id": "c",   "kind": "futures", "label": "玉米"},
    {"id": "SR",  "kind": "futures", "label": "白糖",  "exchange": "CZCE"},
    {"id": "MA",  "kind": "futures", "label": "甲醇",  "exchange": "CZCE"},
    {"id": "TA",  "kind": "futures", "label": "PTA",   "exchange": "CZCE"},
    {"id": "SA",  "kind": "futures", "label": "纯碱",  "exchange": "CZCE"},
    {"id": "RM",  "kind": "futures", "label": "菜粕",  "exchange": "CZCE"},
    {"id": "rb",  "kind": "futures", "label": "螺纹钢", "exchange": "SHFE"},
    {"id": "i",   "kind": "futures", "label": "铁矿石"},
    {"id": "p",   "kind": "futures", "label": "棕榈油"},
    {"id": "jd",  "kind": "futures", "label": "鸡蛋"},
    {"id": "IO",  "kind": "index", "label": "沪深300股指", "index": "SSE.000300", "sina": "s_sh000300"},
    {"id": "HO",  "kind": "index", "label": "上证50股指",  "index": "SSE.000016", "sina": "s_sh000016"},
    {"id": "MO",  "kind": "index", "label": "中证1000股指", "index": "SSE.000852", "sina": "s_sh000852"},
]


def main():
    SITE.mkdir(exist_ok=True)
    catalog = {"symbols": []}
    for spec in SPECS:
        env = dict(os.environ)
        env.update({
            "PRODUCT": spec["id"] if spec["kind"] == "futures" else "io",
            "EXCHANGE": spec.get("exchange", "DCE"),
            "KIND": spec["kind"],
            "INDEX_SYMBOL": spec.get("index", ""),
            "SINA_INDEX": spec.get("sina", ""),
        })
        os.environ.clear()
        os.environ.update(env)
        try:
            payload = fc.fetch()
        except Exception as e:
            print(f"[FAIL] {spec['id']} {spec['label']}: {type(e).__name__} {e}")
            continue
        out = SITE / f"data_oi_{spec['id']}.json"
        tmp = out.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(out)
        m = payload["metrics"]
        print(f"[OK] {spec['id']} {spec['label']}: {payload['underlying']['code']} "
              f"价={payload['underlying']['price']} 零伽马(OI)={m['zero_gamma_oi']} "
              f"NetGEX/1%={m['net_gex_oi_per_1pct']:.0f}")
        if spec["id"] == "v":
            (SITE / "data_oi.json").write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                                               encoding="utf-8")
            fc.append_history(payload)
        catalog["symbols"].append({
            "id": spec["id"], "label": spec["label"], "kind": spec["kind"],
            "code": payload["underlying"]["code"],
        })
    (SITE / "catalog.json").write_text(json.dumps(catalog, ensure_ascii=False, indent=1),
                                       encoding="utf-8")
    print("catalog:", len(catalog["symbols"]), "个标的")


if __name__ == "__main__":
    main()
