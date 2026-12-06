# 宁波银行理财产品观察清单——设计文档

> 日期：2026-12-06 | 状态：待用户批准
> 需求来源：用户（宁波银行客户）想在宁波银行在售理财产品池里机械排序挑出头部产品，即时读取。
> 本文档自包含：接口细节均为 2026-12-06 Chrome DevTools 实录 + curl 直调验证过的真实结果，非猜测。

## 1. 意图与为什么

用户是宁波银行客户，App 里的理财产品列表（2199 只在售，含代销 16 家外部理财子公司产品）没有排序/比较能力，人工翻 367 页挑产品不现实。目标：按需即时拉取全量在售产品，用机械因子分档排序，产"观察清单"快速定位头部产品。

**这是数据筛选研究工具，不是投资咨询**——沿用仓库既有合规边界（不推荐买卖、业绩比较基准≠收益承诺、挂 disclaimer 管道）。纯个人自用（用户已定调自用放松措辞，但 disclaimer 管道不拆）。

## 2. 目标 / 非目标 / 反目标

**目标**

- 即时读取：触发后 ~10s 内拉全量 2199 只在售产品（分页 500/页 × 5 页，已验证），当日缓存。
- 三档机械排序（用户风险偏好未定，做三档并列不押注）：
  - **活钱档**（现金类 R1~R2 低风险）：七日年化 / 近一月年化排序；
  - **固收档**（固收类+结构性）：同期限桶内业绩比较基准 rank-pct 排序 + 期限区间过滤 + 募集期临近截止标注；
  - **进取档**（混合及权益）：基准 + maxRetract（有则用）。
- 宁银理财自家产品净值增强：官网每日净值公告 zip → 历史净值序列 → 实际年化/波动列（覆盖宁银产品；代销他家净值**诚实缺失 None**）。
- 集成现有架构：新模块 + 路由 + 网页 tab；**不做小程序页面**（理财产品排行进"蓬蒿者"有审核风险）。

**非目标**

- 不碰宁波银行 App 私有接口、不登录、不采集任何账户/持仓数据（只用官网公开披露渠道）。
- 不抓代销他家子公司的产品净值（宁银官网公告只披露宁银产品；全行业净值在中国理财网，SPA 反爬未验证，首期不做）。
- 不做产品说明书 PDF 解析（接口已实录备查，见 §3.4，首期不用）。
- **不做净值历史回填**（公告列表页 JS 分页翻存档是非平凡子项目）：净值从首用日起逐日积累，前期窗口短 → `real_annual` 按最少点数门槛诚实 None。

**反目标（做了即失败）**

- 任何登录态/账户数据的触碰；
- 措辞滑向"推荐买入/保本"；
- 因净值缺失伪造数据（必须 None + data_coverage 标注）。

## 3. 数据源（全部已实录验证）

### 3.1 在售产品列表（核心源，已验证 curl 直调成功）

```
POST https://e.nbcb.com.cn/zhongtai/finance/prds/p-onsale-channel
    ?turnPageBeginPos=1&turnPageShowNum=500&prdNameOrCode=&offSet=1&currPage=1
Content-Type: application/json;charset=UTF-8
```

- **网关头伪造即可，无 cookie 依赖、无签名校验**（实测：`x_gw_app_id: 1101`、`x-gw-nonce: <随机UUID>`、`x-gw-time: <毫秒时间戳>`、`x-gw-time-offset: 0`、`x-gw-data-encrypt-id: 110101`、`x-gw-back-http-method: GET`、`x-requested-with: XMLHttpRequest`、origin/referer `https://e.nbcb.com.cn/nebank/?start=EXTWB01&extWealth=1`、普通 Chrome UA）。
- body：`{"turnPageBeginPos":1,"turnPageShowNum":"500","prdNameOrCode":"","offSet":1,"currPage":1}`。
- 响应**明文 JSON**：`head.H_STATUS=="000000"` 为成功；`body.turnPageTotalNum` 总数、`body.retNum` 本页条数、`body.list[]` 产品数组。
- 分页 500/页实测返回 500 条，全量 2199 条 = 5 次请求。
- **服务端筛选参数必须放 query string**（实测：body 里的被服务端忽略，四值同返全量；prdSaleState 甚至 query 也无效）——采集按无筛选全量拉回，分档在排序层按响应字段本地过滤。响应 `product_class` 实测值域 **0现金/1固收/2混合及权益/3结构性/5固收+（100 只，标签含权益仓位中枢）**。

**关键字段映射（响应 → 入库列）**：

| 响应字段 | 含义 | 入库列 |
|---|---|---|
| prdCode | 产品代码（唯一） | code |
| prdName / prdShortName / prdNameNew | 名称（全/短/带代销标注） | name / short_name |
| taCode / taName | 发行机构代码/名（NY=宁银理财、66=浦银理财 等） | ta_code / issuer |
| riskLevel / riskName | 风险等级 1~5 / 中文名 | risk_level / risk_name |
| prdClassify | 产品类型 0现金/1固收/2混合权益/3结构 | product_class |
| yieldNum | 基准数值（区间型为上限，如 "2.15%-2.35%"→0.0235） | benchmark_num |
| yieId / expectedRateShow / bmkMsg | 基准展示串（"2.20%" 或 "2.15%-2.35%"） | benchmark_show |
| expMsg | 业绩基准全文说明（含免责声明原文） | exp_msg |
| prdDeadlineSortInt / prdDeadlineShow | 期限天数 / 展示串（"397天"） | deadline_days / deadline_show |
| pfirstAmt | 起购金额（分？样本 100000=10万、1=1 元——**单位待实施时核**，按 100000→10 元×1000 猜测是元*1000 或分*10，用两档样本交叉验证） | min_amount |
| ipoStartDate / ipoEndDate / endDate | 募集起/止、到期日 | ipo_start / ipo_end / end_date |
| totLimit / perUseLimit | 总额度 / 可售额度 | tot_limit / per_use_limit |
| rateSeven / rateThirty | 七日年化 / 近一月年化（封闭式样本为 "--"；**现金类产品可能直接有值**——采集时保留两列，活钱档优先用） | rate_seven / rate_thirty |
| maxRetract | 最大回撤（样本 null；开放式或有值） | max_retract |
| prdLabel | 标签（"非标加持"/"权益仓位上限5%" 多值 \|\| 分隔） | labels |
| typeName | 收益类型（非保本浮动收益类 等） | type_name |

### 3.2 发行机构字典

```
POST https://e.nbcb.com.cn/zhongtai/finance/prds-ta-info?offSet=0&queryNum=100
```
同套网关头。返回 `body.list[]`：`taCode`/`taName`，共 17 家理财子公司（宁银/浦银/光大/工银/广银/建信/农银/民生/平安/中邮/兴银/中银/华夏/交银/信银/招银 等）。

### 3.3 宁银理财净值公告（自家产品净值源）

- 列表页：`https://www.nbcb.com.cn/individual_client/grlccp/xxpl/jzgg/` —— **静态 shtml**，每日 5 类公告（私募/公募现金管理类/公募客户周期/公募封闭式/公募定期开放），每条链接形如 `.../jzgg/202612/t20261204_1238667.shtml`。
- 详情页：**净值明细不在 HTML 里**，只有一个 zip 附件（路径形如 `W020261204423943129078.zip`）。程序化路径：解析列表页链接 → 详情页提取 zip URL → 下载解压 → pandas 读表。
- **两个未验证点（实施首日先做）**：① zip 内文件格式与列名（xlsx/csv、产品代码/单位净值/累计净值/七日年化的实际列名）——手工解一个验证后再写解析；② 列表页翻页是 `javascript:;`（JS 分页），URL 规律未知——兜底：只取首页最新 20 条（净值日更，首页覆盖最近 4~5 个自然日足够增量）。
- 明细页 URL 含序号无规律，不可按日期构造，必须从列表页爬链接。

### 3.4 产品说明书 PDF（备查，首期不用）

`POST finance/website/mapping/{prdCode}/{vmenu动态配置}` → `body.docPubUrl`（PDF 下载地址）。vmenu 值来自 `getDynamicConfig("vmenu_personFinance")`，实施时从页面全局配置取。首期仅保留接口记录，不做 PDF 解析。

## 4. 架构（对齐仓库四层结构）

### 4.1 采集层 `data/wealth.py`

- `collect_products() -> (rows, ok, err)`：分页 500×5 拉全量 → 解析入库 `wealth_product`（spot 型快照表，全量替换式 upsert，`fetch_date` 记采集日）。复用 `(df, ok, err)` 约定 + 异常不抛崩 + NaN→None（`_to_records` 惯例）。
- `collect_nav() -> (rows, ok, err)`：净值公告列表页 → 详情页 zip → 解压读表 → upsert `wealth_nav`（PK (code, nav_date)，幂等）。按需调用（不进 refresh 全量——zip 下载较重，5 个/日）。
- `_gw_headers()`：构造 §3.1 网关头（uuid4 nonce + 当前毫秒 time）。
- 接入：`collect_products` 进 refresh_all（轻，5 请求；`/api/wealth` 的 `refresh=1` 参数可同步强制拉，~10s）；`collect_nav` **走后台 daemon**（服务启动 + refresh 后触发，复用 `_startup_warm`/`_warm_quality_cache_background` 先例：非阻塞、锁防叠加、失败不影响 refresh/启动，净值 zip 下载较重放后台正合适）——**绝不阻塞 `/api/wealth` 请求**，请求只读 `wealth_nav` 表，表空/覆盖不足时 `real_annual=None` 诚实缺失（死网络下请求仍秒级返回，不走 quality 尾段 120s AbortError 老路）。

### 4.2 表 schema（`models.SCHEMA_SQL` + `TABLE_FIELDS`）

```sql
CREATE TABLE IF NOT EXISTS wealth_product (
  code TEXT NOT NULL, name TEXT, short_name TEXT, ta_code TEXT, issuer TEXT,
  risk_level INTEGER, risk_name TEXT, product_class TEXT, type_name TEXT,
  benchmark_num REAL, benchmark_show TEXT, benchmark_low REAL, benchmark_high REAL,
  deadline_days INTEGER, deadline_show TEXT, min_amount REAL,
  ipo_start TEXT, ipo_end TEXT, end_date TEXT,
  tot_limit REAL, per_use_limit REAL, rate_seven REAL, rate_thirty REAL,
  max_retract REAL, labels TEXT, exp_msg TEXT, fetch_date TEXT,
  PRIMARY KEY (code)
);
CREATE TABLE IF NOT EXISTS wealth_nav (
  code TEXT NOT NULL, nav_date TEXT NOT NULL, unit_nav REAL, cum_nav REAL,
  seven_day_yield REAL, issuer TEXT, source TEXT, PRIMARY KEY (code, nav_date)
);
```

- 新表 `CREATE TABLE IF NOT EXISTS` 进 SCHEMA_SQL 即可，**无需进 `_BOARD_MIGRATIONS`**（同 watchlist 先例）。
- `benchmark_low/high`：区间型基准解析出下/上限（"2.15%-2.35%"）；单值型两者相等。
- 排序一律用 `benchmark_high`（保守取低、展示取 show——**排序键取 benchmark_high 还是 benchmark_low 由实施定，倾向 low 保守**）。

### 4.3 排序层 `screener/wealth.py`

`wealth_rank(group, days_min, days_max, risk_max, issuer, keyword, limit) -> dict`，纯读库：

- **活钱档** `group=live`：过滤 `product_class=="0"`（现金类，实测 723 只）为准（`risk_level` 另作可选过滤参数）；实施首日统计现金类 vs risk_level≤2 两规则的集合差异，若现金类桶过窄再评估加宽（结论记入 plan）；排序键 = `rate_seven`（列表直给）降序，缺则 `benchmark_num`；附 `rate_thirty`、起购、可售额度。
- **固收档**（实测 1326+25 只）：过滤 `product_class in ("1","3")`（修正：实施期实测响应含值域 "5"，归进取档）
- **固收档** `group=fixed`：过滤固收+结构；参数 `days_min/days_max` 期限区间过滤（默认 90~400 天）；排序键 = **同期限桶内 benchmark rank-pct**（期限桶：≤180 / 181~400 / >400 天三桶，桶内横截面分位，避免拿 3 年期限的产品和 180 天的比基准）+ 募集期截止临近（ipo_end − today ≤ 3 天）标注 `ipo_closing=True`；宁银产品 join `wealth_nav`，**净值点 ≥20 才附 `real_annual`（实际年化，按可用窗口）与 `nav_vol`（净值波动）**，不足 20 点诚实 None（净值从首用日积累，见非目标）。
- **进取档** `group=aggressive`：过滤 `product_class in ("2","5")`（修正：实测 "5"=固收+/策略增强 100 只含权益仓位标签，归进取共 125 只）；排序键 = benchmark rank-pct（有 maxRetract 的附上）。
- 三档共用：issuer 过滤、keyword 过滤、缺失列诚实 None；响应附每档 `data_coverage`（宁银净值覆盖数/总数）；`fetch_date` 非 today 时 **DB 秒回 + `stale=True` 标注（不自动触网，防死网络挂起）**，前端给"刷新"按钮。

### 4.4 API `/api/wealth`

GET 参数 `group`(live|fixed|aggressive, 默认 fixed)/`days_min`/`days_max`/`risk_max`/`issuer`/`keyword`/`limit`(默认 50)/`refresh`(bool：true 时同步拉 `collect_products` ~10s，默认 false 走 DB)。`_wrap()` + `cand_disclaimer`："理财产品机械排序观察清单，非推荐非保本承诺，业绩比较基准不代表实际收益和未来表现，理财有风险，盈亏自负"。

### 4.5 前端 `web/index.html`

新 tab "理财观察"：三档切换（活钱/固收/进取）+ 期限区间输入（固收档）+ 发行机构下拉（17 家）+ 表格（代码/名称/风险/基准/期限/起购/募集截止/实际年化[宁银]）+ 行点击展示 exp_msg 全文。复用既有 tab 显隐模式。

## 5. 风险与坑位

| 风险 | 应对 |
|---|---|
| 网关未来加签名/封出口 IP | 本机已验证可直调；云上部署前跑 `cloud_source_probe` 加宁波银行通道；接口失败诚实 `ok=False` 不崩，前端显示"待刷新" |
| pfirstAmt 单位不明（100000 vs 1） | 实施时用多档样本交叉验证（10 万起购 vs 1 元起购的真实产品比对 App 截图），验证前前端只展示不换算 |
| 净值 zip 内表结构未知 | 实施第一步手工解压验证列名，再写解析；结构不符则净值增强整体降级为"仅有列表基准"不阻塞主功能 |
| 公告列表页 JS 分页 | 兜底只取首页 20 条（净值日更，够增量） |
| yieldNum 区间型语义 | 存 low/high 双列，排序用保守端 |
| rateSeven 现金类是否有值 | 采集时保留；活钱档缺则降级 benchmark |
| 2199 条中大量私募/已售罄 | prdSaleState 过滤在售 + per_use_limit>0 过滤可售 |

## 6. 测试计划

`tests/test_wealth.py`：接口 JSON fixture（真实响应样本）mock requests → 解析/字段映射/区间基准解析；三档排序纯函数（合成行→排序断言）；`collect_nav` 用本地 zip fixture（实施时从真实 zip 抓一个脱敏进 `tests/fixtures/`）；路由经 TestClient mock 采集层。命名对齐 `test_wealth.py` → `screener/wealth.py` + `data/wealth.py`。

## 7. 实施顺序（写 plan 时展开）

1. 手工验证净值 zip 结构 + pfirstAmt 单位（两处实施前必做的小探针）；
2. `data/wealth.py` 采集 + 表 + 单测（mock）；
3. `screener/wealth.py` 三档排序 + 单测；
4. 路由 + 前端 tab；
5. 真机联调（本机跑一次真实采集入库验证全链路）；
6. `ruff` + `compileall` + 全量 pytest 绿 + CLAUDE.md 检查清单同步 + `docs(CLAUDE.md)` 提交。

## 8. 方案选择记录（已与用户确认）

- **方案A：实录接口直调**（本设计）——已验证可行。方案B（无头浏览器渲染）备而不用；方案C（人工导入）兜底不用。
- 数据范围：仅宁波银行渠道在售产品池（含代销），非全市场横截面。
- 三档并列（用户未定风险偏好，不押注单档）。
- 实施决策（builder check 后由作者定，用户可推翻）：净值采集走后台 daemon 不阻塞请求；快照过期 DB 秒回+stale 标注、refresh 参数 opt-in 同步拉；活钱档以 product_class=现金类为准；`real_annual` 最少 20 个净值点；净值历史回填不做（积累式）。
