# PVC 期权 GEX 看板 (Options GEX Dashboard)

基于 [TQSDK(天勤量化)](https://www.shinnytech.com/tqsdk) 免费实时行情,自动抓取**大商所 PVC 主力期货**及其全部期权数据,计算期权市场做市商(Dealer)视角的 Gamma 敞口指标,并通过 **GitHub Actions + GitHub Pages** 发布为静态看板,随时用浏览器查看。

> 个人研究用途 · 数据仅供学习参考,不构成任何投资建议。

## 指标说明

| 指标 | 含义 |
| --- | --- |
| **Open Interest (OI)** | 未平仓合约量,按行权价统计 |
| **Call Wall** | Call OI 最大的行权价 → 上方阻力"墙" |
| **Put Wall** | Put OI 最大的行权价 → 下方支撑"墙" |
| **Net GEX** | 全市场做市商净 Gamma 敞口(Σ OI × Gamma × 乘数 × 方向),以"标的价格波动 1% 需要的对冲金额(元)"表示 |
| **Gamma Flip** | 累计 GEX 由正转负的价位;价格在该位上方正伽马抑制波动,下方负伽马放大波动 |

计算假设与口径:

- **做市商视角**:市场 Call OI 视为做市商净卖出 Call(负 Gamma),Put OI 视为净卖出 Put(正 Gamma)。
- **IV 反推**:用买一/卖一中价在**美式 Leisen-Reimer 二叉树**上二分反推各档隐含波动率——标的为期货(Black-76 框架,漂移为 0),支持提前行权,消除欧式近似的实值偏差与 CRR 锯齿;无有效报价的档位用邻近行权价 IV 填充(数据中 `*_iv_fallback` 标记)。
- **Gamma**:同一 LR 树上做中心差分求 d²V/dF²(200 步,收敛误差 <0.2%)。
- **合约乘数**:5 吨/手(直接读取合约 `volume_multiple`,不写死)。
- **Gamma Flip**:累计 GEX 过零价位(相邻两档按 |GEX| 加权插值)。

## 在线看板

- 部署后访问:`https://<你的用户名>.github.io/<仓库名>/`
- 看板包含:OI 分布图、每档净 GEX、累计 GEX + Flip 点位、IV 微笑,以及逐档明细表;页面每 5 分钟自动刷新。
- 历史快照(JSONL)保存在 `data/history.jsonl`,随 Actions 每次运行追加。

## 一键部署(GitHub)

1. **Fork / 新建仓库**:把本仓库内容上传到你的 GitHub 仓库(需为 **Public** 仓库,才能使用免费 Pages)。
2. **配置 Secrets**:仓库 `Settings → Secrets and variables → Actions → New repository secret`:
   - `TQSDK_USER` = 你的快期账户名
   - `TQSDK_PASS` = 快期账户密码
   (快期账户可在 <https://www.shinnytech.com/register-intro/> 免费注册,免费账户即可获取期货与商品期权实时行情。)
3. **启用 Pages**:`Settings → Pages → Build and deployment → Source = GitHub Actions`。
4. **触发一次运行**:`Actions → update-data → Run workflow`。首次运行会抓数据、部署页面。
5. 之后 **Actions 每个交易日每 10 分钟自动更新**(北京时间 09:00–15:59 与 21:00–23:59;节假日闭市时数据不变,历史不会重复追加)。

## 本地运行

```bash
pip install -r requirements.txt      # Python ≥ 3.13;或 3.12 环境见下方说明
set TQSDK_USER=你的快期账户
set TQSDK_PASS=你的密码
python fetch_and_calc.py             # 生成 site/data.json,追加 data/history.jsonl
python -m http.server -d site        # 本地预览 http://localhost:8000
```

> Windows + Python 3.12 注意:tqsdk 3.10.x 按 Python 3.13+ 的 logging API 输出结构化日志,3.12 需打补丁。本仓库开发时采用 `vendor/sitecustomize.py` 方案(未入库,见 `.gitignore`),或在 3.13+ 环境直接运行。

环境变量:`PRODUCT`(品种,默认 `v`)、`EXCHANGE`(默认 `DCE`)、`RISK_FREE`(默认 `0.02`)、`QUOTE_WAIT`(行情等待秒数,默认 `40`)。换成其他有商品期权的品种(如 `m` 豆粕、`c` 玉米)即可复用。

## 目录结构

```
├── fetch_and_calc.py        # 抓取 + IV 反推 + GEX/Flip/Wall 计算
├── site/
│   ├── index.html           # GitHub Pages 看板(纯静态,Chart.js)
│   └── data.json            # 每次运行覆盖的指标快照
├── data/history.jsonl       # 历史摘要,由 Actions 自动追加
├── requirements.txt
└── .github/workflows/update.yml
```

## 已知局限

- 无法获知每笔交易方向,OI → 做市商头寸是行业通行假设,属**估计值**;
- 深实值/低流动性档位买卖价差大,中价反推的 IV 噪声较大(这些档 Gamma 小,对 GEX 影响有限);
- 免费行情在非交易时段为收盘快照;
- 个股/ETF 类标的不适用(本仓库面向商品期权)。

## License

[MIT](LICENSE) · 数据版权归交易所与天勤科技所有,请遵守其使用条款。
