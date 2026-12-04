# PVC 期权 GEX 看板 (Options GEX Dashboard)

基于 [TQSDK(天勤量化)](https://www.shinnytech.com/tqsdk) 免费实时行情,自动抓取**大商所 PVC 主力期货**及其全部期权数据,计算期权市场做市商(Dealer)视角的 Gamma 敞口指标,并通过 **GitHub Actions + GitHub Pages** 发布为静态看板,随时用浏览器查看。

> 个人研究用途 · 数据仅供学习参考,不构成任何投资建议。

## 指标说明

按 [gexbot classic 官方文档](https://docs.gexbot.com/classic/gexbotclassic/)口径计算:

| 指标 | 含义 |
| --- | --- |
| **GEX 柱** | 每档 `GEX = [Σ(Call γ×量) − Σ(Put γ×量)] × spot² × 乘数`,Call 记正、Put 记负;**Volume 为主口径,OI 为侧栏口径**(OI 每日盘前更新,盘中随 spot/IV 重算) |
| **Zero Gamma(Gamma Flip)** | GEX by Volume 样条的过零点,**取位于 Major Negative 与 Major Positive 之间的那个**;OI 口径另有 `zero_gamma_oi` |
| **Call Wall(Major Positive / Major Call)** | 样条**最高点**(正伽马池最大幅度)——主要阻力/减速带;Vol 与 OI 双口径 |
| **Put Wall(Major Negative / Major Put)** | 样条**最低点**(负伽马池最大幅度)——加速触发器/支撑边界;Vol 与 OI 双口径 |
| **Net GEX** | 截断带内 GEX 柱之和(Vol 与 OI 双口径) |
| **Put/Call 比** | OI 口径与 Volume 口径各一 |

计算口径:

- **截断**:只纳入现价 ±10% 范围内的行权价(官方:截断比例随标的而异;`GEX_BAND` 环境变量可调)。
- **两墙独立计算**:各自在正/负伽马池中取幅度最大者,同档也不要求等幅(官方:independent calculation of majors)。
- **样条**:对带内 GEX 柱做三次样条(scipy `CubicSpline`),峰/谷/过零点都在样条曲线上取值。
- **Gamma**:美式 Leisen-Reimer 二叉树(期货标的 Black-76 框架,支持提前行权)中心差分,200 步。
- **IV**:买一/卖一中价在同树上二分反推;无有效报价的档位用邻近行权价 IV 填充(`*_iv_fallback` 标记)。
- OI 堆积前三保留在 `metrics.top_call_oi` / `top_put_oi` 作信息参考。

## 在线看板

- 部署后访问:`https://<你的用户名>.github.io/<仓库名>/`
- **两个数据文件、两种更新节奏(北京时间)**:
  - `site/data_vol.json` — **Vol 口径**:交易时段**每 5 分钟**更新(GitHub Actions cron 的最小粒度;日盘 09:00–11:59、13:00–15:59,夜盘 21:00–23:59)
  - `site/data_oi.json` — **OI 口径**:**每日 08:45 盘前**更新一次(gexbot 同款设计:OI 每天只动一次)
- 看板布局:GEX 柱 **Vol 口径与 OI 口径各自独占一行、置于视图顶部**;下方依次为 OI 分布(每日)、累计 GEX + Zero Gamma、IV 微笑与明细表
- **PVC 现价实时标注**:页面每 5 秒从新浪行情(`nf_` 期货接口,免登录 JSONP)拉取主力合约现价,头部大字号显示并在两张 GEX 柱图与累计图上画白色虚线/三角标注;新浪接口失败时自动回退到最近一次数据快照价
- 页面每 5 分钟自动刷新数据;历史快照(JSONL)保存在 `data/history.jsonl`,由每日 OI 任务追加

## 一键部署(GitHub)

1. **Fork / 新建仓库**:把本仓库内容上传到你的 GitHub 仓库(需为 **Public** 仓库,才能使用免费 Pages)。
2. **配置 Secrets**:仓库 `Settings → Secrets and variables → Actions → New repository secret`:
   - `TQSDK_USER` = 你的快期账户名
   - `TQSDK_PASS` = 快期账户密码
   (快期账户可在 <https://www.shinnytech.com/register-intro/> 免费注册,免费账户即可获取期货与商品期权实时行情。)
3. **启用 Pages**:`Settings → Pages → Build and deployment → Source = GitHub Actions`。
4. **触发一次运行**:`Actions → update-data → Run workflow`。首次运行会抓数据、部署页面。
5. 之后两个 Actions 自动运行(**均为北京时间**):
   - `update-oi`:每日 08:45 盘前更新 OI 口径(并提交 data_oi.json 与 history 回仓库)
   - `update-vol`:交易日 09:00–11:59 / 13:00–15:59 / 21:00–23:59 每 5 分钟更新 Vol 口径并部署
   (节假日闭市时数据不变,历史不会重复追加;GitHub Actions 定时任务最小粒度 5 分钟,如需真·每分钟可部署自托管 runner 或本地常驻进程)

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
