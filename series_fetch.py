# -*- coding: utf-8 -*-
"""
28 天每日序列(每标的):
  date: 日期
  close: 日线收盘价(15:00 收盘)
  call_wall / put_wall: OI 样条峰/谷行权价
  zero_gamma: OI 口径零伽马
  net_gex: 当日 Net GEX(OI 口径,元)
每晚 23:55(北京时间)运行,追加本日数据,保留 28 天。
"""
import json
import os
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SITE = ROOT / "site"
sys.path.insert(0, str(ROOT))

from fetch_all import SPECS  # noqa: E402
import fetch_and_calc as fc  # noqa: E402

HISTORY_DAYS = 28
BJ = timezone(timedelta(hours=8))


def main():
    SITE.mkdir(exist_ok=True)
    today = datetime.now(BJ).strftime("%Y-%m-%d")
    for spec in SPECS:
        env = {
            "PRODUCT": spec["id"] if spec["kind"] == "futures" else "io",
            "EXCHANGE": spec.get("exchange", "DCE"),
            "KIND": spec["kind"],
            "INDEX_SYMBOL": spec.get("index", ""),
            "INDEX_MULT": "100",
            "SINA_INDEX": spec.get("sina", ""),
            "MONTH_SCOPE": "main",
            "WITH_CLOSE": "1",
            "TQSDK_USER": os.environ["TQSDK_USER"],
            "TQSDK_PASS": os.environ["TQSDK_PASS"],
        }
        os.environ.clear()
        os.environ.update(env)
        try:
            p = fc.fetch()
        except Exception as e:
            print(f"[FAIL] {spec['id']} {spec['label']}: {type(e).__name__} {e}")
            continue
        m = p["metrics"]
        u = p["underlying"]
        entry = {
            "date": today,
            "close": round(u.get("close") or u["price"], 2),
            "call_wall": round(m["mpos_oi"]["strike"], 2) if m.get("mpos_oi") else None,
            "put_wall": round(m["mneg_oi"]["strike"], 2) if m.get("mneg_oi") else None,
            "zero_gamma": round(m["zero_gamma_oi"], 2) if m.get("zero_gamma_oi") is not None else None,
            "net_gex": round(m["net_gex_oi"], 2),
        }
        out = SITE / f"series_{spec['id']}.json"
        data = {"id": spec["id"], "label": spec["label"], "days": []}
        try:
            data = json.loads(out.read_text(encoding="utf-8"))
        except Exception:
            pass
        days = [d for d in data.get("days", []) if d.get("date") != today]
        days.append(entry)
        data["days"] = sorted(days, key=lambda d: d["date"])[-HISTORY_DAYS:]
        tmp = out.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(out)
        print(f"[OK] {spec['id']} {spec['label']}: {today} close={entry['close']} "
              f"CW={entry['call_wall']} PW={entry['put_wall']} ZG={entry['zero_gamma']} "
              f"NetGEX={entry['net_gex']/1e6:+.1f}M 天数={len(data['days'])}")


if __name__ == "__main__":
    main()
