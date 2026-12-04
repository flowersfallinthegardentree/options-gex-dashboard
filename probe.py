# -*- coding: utf-8 -*-
"""Probe TQSDK v3: PVC 主力期货、期权列表、Quote 字段"""
import json
import os
import time
from datetime import date

from tqsdk import TqApi, TqAuth

USER = os.environ.get("TQSDK_USER", "wangjiajia5")
PASS = os.environ.get("TQSDK_PASS", "wangjiajia5")


def wait_for(api, check, budget=25.0):
    """在时间预算内等待 check() 为真"""
    t0 = time.time()
    while time.time() - t0 < budget:
        api.wait_update(deadline=t0 + budget)
        if check():
            return True
    return check()


def main():
    api = TqApi(auth=TqAuth(USER, PASS), disable_print=True)
    try:
        cal = api.get_trading_calendar(date(2026, 1, 1), date(2027, 3, 31))
        print("CALENDAR SHAPE:", cal.shape)

        fut = api.query_quotes(ins_class="FUTURE", product_id="v", expired=False)
        print("V FUTURES:", sorted(fut))
        cont = api.query_quotes(ins_class="CONT", product_id="v", expired=False)
        print("V CONT:", cont)

        fq = api.get_quote_list(sorted(fut))
        ok = wait_for(api, lambda: all(q["open_interest"] == q["open_interest"] for q in fq))
        print("fut data ready:", ok)
        main = max(fq, key=lambda q: q["open_interest"])
        print("MAIN:", main["instrument_id"], "OI=", main["open_interest"],
              "last=", main["last_price"], "settle=", main["settlement"],
              "mult=", main["volume_multiple"])
        main_month = main["instrument_id"].lower().replace("v", "", 1)

        opts = api.query_options(main["instrument_id"], expired=False)
        print("OPTION COUNT:", len(opts), "sample:", sorted(opts)[:5], "...", sorted(opts)[-3:])

        oq = api.get_quote_list(sorted(opts))
        ok2 = wait_for(api, lambda: all(q["open_interest"] == q["open_interest"] for q in oq), budget=40.0)
        print("opt data ready:", ok2,
              "filled:", sum(1 for q in oq if q["open_interest"] == q["open_interest"]), "/", len(oq))
        q0 = oq[0]
        keys = sorted(q0.keys())
        print("QUOTE KEYS:", keys)
        print("SAMPLE OPTION:", json.dumps({k: q0[k] for k in keys if not isinstance(q0[k], (list, dict))},
                                           ensure_ascii=False, default=str))
        for q in oq[:6]:
            print(q["instrument_id"], "K=", q["strike_price"], q["option_class"],
                  "OI=", q["open_interest"], "bid=", q["bid_price1"], "ask=", q["ask_price1"],
                  "last=", q["last_price"], "expire=", q["expire_datetime"], "mult=", q["volume_multiple"])
    finally:
        api.close()


if __name__ == "__main__":
    main()
