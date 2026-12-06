# 宁波银行理财产品观察清单 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 按需拉取宁波银行官网在售理财产品（2199 只，含代销 17 家理财子公司）入 SQLite，三档（活钱/固收/进取）机械排序，暴露 `/api/wealth` 路由 + 网页 tab。

**Architecture:** 四层结构对齐仓库惯例——`data/wealth.py` 采集（requests 直调宁波银行公开接口，伪造网关头；净值公告 zip 解析）→ `wealth_product`/`wealth_nav` 两表 → `screener/wealth.py` 纯读库排序 → `api/server.py` 路由 + `web/index.html` tab。净值采集走后台 daemon 不阻塞请求。

**Tech Stack:** Python 3.12 + FastAPI + SQLite + pandas + requests（不走 akshare）。

**Spec:** `docs/superpowers/specs/2026-12-06-nbcb-wealth-design.md`（接口细节/字段映射表/排序设计/合规措辞全在 spec，实施前必读）。

## Global Constraints

- 所有数据响应经 `_wrap()`，本路由额外附 `cand_disclaimer`：`"理财产品机械排序观察清单，非推荐非保本承诺，业绩比较基准不代表实际收益和未来表现，理财有风险，盈亏自负"`。
- 只读官网公开披露接口，**零登录态零账户数据**；采集函数复用 `(df_or_rows, ok, err)` 约定，异常不抛崩。
- NaN→None 守卫：入库前所有数值列过 `_nan` 惯例（防 starlette `allow_nan=False` 500）。
- 单测必须 mock 网络不触网；测试须在仓库根目录跑；`ruff check api data screener backtest scripts tests` 全绿（E501 忽略=中文长注释行）。
- 提交信息：conventional-commit（scope 用 `wealth`），每笔配 `Co-Authored-By: Claude <noreply@anthropic.com>`；本 feature 结束配一条 `docs(CLAUDE.md):` 提交同步路由速查与检查清单。
- miniprogram **零改动**。

## Review Focus

1. **区间型业绩基准**（`yieId="2.15%-2.35%"`）→ `benchmark_low=0.0215/benchmark_high=0.0235`，单值型 low=high——Task 2 测试钉死。
2. **`rateSeven`/`rateThirty` 为 `"--"` 字符串**（封闭式产品）→ 必须 None，不得当字符串进排序——Task 2 测试钉死。
3. **分页中途一页失败** → 整批 `(rows=[], False, err)`，不把半量快照当全量写库（避免半量被排序成"全集"）——Task 2 测试钉死。
4. **网关非 `000000`/网络异常** → `ok=False` 不崩不写脏数据，调用方（refresh_all/route）降级继续——Task 2 测试钉死。
5. **净值空表/点数<20** → `real_annual=None` 诚实缺失，绝不伪造——Task 4 测试钉死。

---

### Task 1: 表定义（models.py）

**Files:**
- Modify: `data/models.py`（SCHEMA_SQL 末尾 + 两字段常量 + TABLE_FIELDS 注册）
- Test: `tests/test_wealth_models.py`

**Interfaces:**
- Produces: `WEALTH_PRODUCT_FIELDS = {set}`、`WEALTH_NAV_FIELDS = {set}`（列名见下）；`db.init_db()` 幂等建两张表；后续任务用 `db.upsert_rows("wealth_product", rows)` / `db.query_rows("wealth_nav", ...)` 直写直读（`upsert_rows` 走 TABLE_FIELDS 白名单 INSERT OR REPLACE，缺列置 None）。

`wealth_product` 列（PRIMARY KEY code）：`code, name, short_name, ta_code, issuer, risk_level, risk_name, product_class, type_name, benchmark_num, benchmark_show, benchmark_low, benchmark_high, deadline_days, deadline_show, min_amount, ipo_start, ipo_end, end_date, tot_limit, per_use_limit, rate_seven, rate_thirty, max_retract, labels, exp_msg, fetch_date`

`wealth_nav` 列（PRIMARY KEY (code, nav_date)）：`code, nav_date, unit_nav, cum_nav, seven_day_yield, issuer, source`

- [ ] **Step 1: 写失败测试** `tests/test_wealth_models.py::test_wealth_tables_created`——临时库 `db.init_db()` 后 `query_rows("wealth_product")` 与 `query_rows("wealth_nav")` 返回 `[]` 不抛；断言 `models.TABLE_FIELDS` 含两个新键且列集与上面一致。
- [ ] **Step 2: 跑测试确认失败**（`no such table: wealth_product`）。
- [ ] **Step 3: models.py 实现**——SCHEMA_SQL 末尾追加两段 `CREATE TABLE IF NOT EXISTS`（新表无需进 `_BOARD_MIGRATIONS`，同 watchlist 先例）；仿 `ST_LIST_FIELDS` 的 set 格式加两个常量并注册进 TABLE_FIELDS。
- [ ] **Step 4: 跑测试通过**（注意：仓库根目录跑，per-test tmp 库切法参考现有测试的 `SCREENER_DB` 环境变量/mock 方式，抄 `tests/test_tracker_api.py` 的做法）。
- [ ] **Step 5: Commit** `feat(wealth): wealth_product/wealth_nav 两表定义与建表`

### Task 2: 产品列表采集（data/wealth.py）

**Files:**
- Create: `data/wealth.py`
- Create: `tests/fixtures/wealth_onsale_page.json`（真实响应一页样本，脱敏截取前 3 条）
- Test: `tests/test_wealth_collect.py`

**Interfaces:**
- Consumes: Task 1 两表；`db.upsert_rows/query_rows`；`requests`。
- Produces:
  - `_gw_headers() -> dict`（构造 `x_gw_app_id:"1101"`/`x-gw-nonce:uuid4`/`x-gw-time:毫秒`/`x-gw-time-offset:"0"`/`x-gw-data-encrypt-id:"110101"`/`x-gw-back-http-method:"GET"`/`x-requested-with:"XMLHttpRequest"`/origin+referer+UA，spec §3.1）
  - `fetch_onsale_products(page_size=500, max_pages=10) -> tuple[list[dict], bool, str]`——分页 POST `https://e.nbcb.com.cn/zhongtai/finance/prds/p-onsale-channel`，body `prdSaleState:"1"`（服务端筛在售）+ 分页参数；**全页收集完才返回，任一页失败整批失败**；解析走 `_parse_product`
  - `_parse_product(item: dict) -> dict`——spec §3.1 字段映射表；区间基准解析（`"2.15%-2.35%"`→low/high；`"2.20%"`→low=high）；`rateSeven/rateThirty` 的 `"--"`→None；`prdDeadlineSortInt`→deadline_days；数值列过 NaN→None
  - `collect_products() -> tuple[int, bool, str]`——入库 `wealth_product`（fetch_date=今日 ISO 日期），返回 (行数, ok, err)
- 实施备注：`pfirstAmt` 单位未定（样本 100000 与 1 两档）——原样存 `min_amount` 不换算，前端只展示；此决定已记入 spec §5。发行机构字典不单独做接口（前端 17 家名单写死，YAGNI）。

- [ ] **Step 1: 建 fixture**——把侦察时实录的响应样本（本 plan 附录/`_nb500.json` 首页 3 条）存 `tests/fixtures/wealth_onsale_page.json`。
- [ ] **Step 2: 写失败测试**（全部 mock `requests.post`，返回 fixture）：
  - `test_parse_product_single_benchmark`：`yieId="2.20%"` → `benchmark_low==benchmark_high==0.022`，`benchmark_num==0.022`
  - `test_parse_product_range_benchmark`：`yieId="2.15%-2.35%"` → low 0.0215/high 0.0235
  - `test_parse_product_dash_rates`：`rateSeven="--"` → None
  - `test_fetch_onsale_pages_fail_whole_batch`：第 2 页 mock 抛 `requests.ConnectionError` → 返回 `([], False, err含"第2页")`，且未调 `db.upsert_rows`（mock 断言）
  - `test_fetch_onsale_gateway_error`：`H_STATUS!="000000"` → `([], False, _)`
  - `test_collect_products_upserts`：tmp 库 mock 网络成功 → `query_rows("wealth_product")` 行数==fixture 条数且 `fetch_date==今日`
- [ ] **Step 3: 跑测试确认失败**（模块不存在 ImportError）。
- [ ] **Step 4: 实现 `data/wealth.py`**（模块 docstring 重申"公开披露数据机械采集，非投资建议"）。分页循环：`turnPageShowNum=page_size`，循环 `currPage` 直到 `retNum < page_size` 或达 `max_pages`；每页 `requests.post(url, params=查询串, json=body, headers=_gw_headers(), timeout=20)`。全页成功才解析合并。
- [ ] **Step 5: 跑测试通过**。
- [ ] **Step 6: 真网冒烟（一次性，人工）**——本机 `python -c "from data.wealth import fetch_onsale_products; r,ok,e=fetch_onsale_products(500); print(ok, len(r), e)"` 预期 `(True, 2199±, '')`；成功后把真实首页 3 条回填 fixture（若与侦察样本有出入）。失败则按 spec §5 风险表记录，不阻塞后续任务（mock 测试不受影响）。
- [ ] **Step 7: Commit** `feat(wealth): 宁波银行在售产品采集——网关头直调+区间基准解析+整批失败守卫`

### Task 3: 净值公告采集（data/wealth.py 续）

**Files:**
- Modify: `data/wealth.py`
- Create: `tests/fixtures/wealth_nav_sample.zip`（真实净值公告 zip 脱敏样本）
- Test: `tests/test_wealth_nav.py`

**Interfaces:**
- Produces: `collect_nav(max_links=10) -> tuple[int, bool, str]`——流程：GET 列表页 `https://www.nbcb.com.cn/individual_client/grlccp/xxpl/jzgg/`（UA 头）→ regex 提取 `jzgg/\d{6}/t\d+_\d+\.shtml` 链接去重取前 `max_links` → 每详情页提取 zip 附件 URL（`W\d+\.zip`）→ 下载内存解压 → zipfile 找首个 `.xlsx/.xls/.csv` → pandas 读表 → 列名别名映射 `_NAV_COL_ALIASES` → upsert `wealth_nav`（source="nbcb官网"）。任何一步失败→该链接跳过记 err，整体至少一链接成功即 ok=True。
- **实施第一步（人工探针，决定 `_NAV_COL_ALIASES`）**：用 Chrome DevTools 或 curl 下载一个真实净值 zip，解压人工看列名（预期含 产品代码/产品名称/净值日期/单位净值/累计净值，现金管理类另有七日年化），把真实列名写进 `_NAV_COL_ALIASES` 并把该 zip 存为 fixture。**若真实结构与预期完全不符**（如 zip 里是 PDF/加密），净值增强整体降级：`collect_nav` 恒返 `(0, False, "结构不符,净值增强降级")`，后续 Task 4/5 的净值列走 None 路径——此为 spec §5 预案，不算失败。

- [ ] **Step 1: 人工解一个真实 zip 确定列名**（上面的探针），建 fixture。
- [ ] **Step 2: 写失败测试**（mock requests.get 按顺序返列表页 HTML/详情页 HTML/zip 字节，zip 来自 fixture）：
  - `test_collect_nav_upserts`：tmp 库 → `query_rows("wealth_nav")` 条数与 fixture 表行数一致、`source=="nbcb官网"`
  - `test_collect_nav_zip_download_fails`：第 3 个请求抛超时 → 返回 err 含该链接，已成功入库的行保留，`ok` 反映是否至少一条成功
  - `test_collect_nav_idempotent`：跑两遍 → 行数不变（PK (code,nav_date) REPLACE）
- [ ] **Step 3: 跑测试确认失败**（`collect_nav` 未定义）。
- [ ] **Step 4: 实现 `collect_nav`**（requests + zipfile + io.BytesIO + pandas.read_excel/read_csv；regex 提取；日期列归一 `YYYY-MM-DD` 字符串，复用仓库 `_clean`/日期字符串惯例防 JSON 500）。
- [ ] **Step 5: 跑测试通过**。
- [ ] **Step 6: Commit** `feat(wealth): 宁银理财净值公告采集——静态列表页+zip解压入库,失败链接跳过`

### Task 4: 三档排序（screener/wealth.py）

**Files:**
- Create: `screener/wealth.py`
- Test: `tests/test_wealth_rank.py`

**Interfaces:**
- Consumes: `db.query_rows("wealth_product"/"wealth_nav")`；Task 2/3 入库结构。
- Produces: `wealth_rank(group="fixed", days_min=None, days_max=None, risk_max=None, issuer=None, keyword=None, limit=50) -> dict`——返回 `{"group", "items", "total", "data_coverage", "stale", "fetch_date", "note"}`；item 为库行 + 排序附列。
- 分档过滤：`live`→`product_class=="0"`；`fixed`→`product_class in ("1","3")` 且 `days_min/days_max`（默认 90/400）过滤 `deadline_days`；`aggressive`→`product_class=="2"`。共用：`per_use_limit` 为 None 或 >0 过滤、`risk_max` 过滤 `risk_level`、`issuer` 精确匹配、`keyword` 对 name/code 包含匹配（大小写不敏感）。
- 排序（pandas，缺失 NaN 保持不伪造，`na_position="last"`）：
  - live：`rate_seven` 降序，缺则 `benchmark_high` 降序（实现：合成排序键 `rate_seven.fillna(benchmark_high)`）
  - fixed：期限桶（≤180 / 181~400 / >400 天）内 `benchmark_high` rank-pct 降序
  - aggressive：`benchmark_high` rank-pct 降序
- 附列：`ipo_closing=True`（ipo_end − today ≤ 3 天）；宁银产品（ta_code=="NY"）join `wealth_nav` 按 code 聚合，**净值点 ≥20** 才算 `real_annual`（`unit_nav` 末/首 − 1 按持有天数年化）与 `nav_vol`（unit_nav 日变化率 std），不足 20 点 None；`data_coverage={"nav_covered": x, "nav_total": y}`；`fetch_date != 今日` → `stale=True`。

- [ ] **Step 1: 写失败测试**（合成 wealth_product/wealth_nav 行入 tmp 库，不触网）：
  - `test_live_group_sorts_by_rate_seven`：3 行现金类（rate_seven 2.1/2.5/None+基准 0.02）→ 断言排序顺序 [2.5, 2.1, 0.02 基准行]
  - `test_fixed_group_bucket_rank`：同桶内高基准排前；跨桶不直接比绝对值（短桶 90 天 2.0% vs 长桶 1092 天 2.6%——断言输出含 bucket 列且桶内 rank 正确）
  - `test_fixed_days_filter`：deadline_days=75 被 days_min=90 过滤
  - `test_real_annual_needs_20_points`：19 个净值点 → `real_annual is None`；20+ 点 → 非 None 且量级合理（合成净值 1.000→1.05/365 天 → ≈0.05 容差 1e-3）
  - `test_stale_flag`：fetch_date=昨天 → `stale==True`
  - `test_ipo_closing`：ipo_end=明天 → 该行 `ipo_closing==True`
  - `test_empty_db_returns_empty`：无数据 → items==[] 不崩
- [ ] **Step 2: 跑测试确认失败**。
- [ ] **Step 3: 实现 `screener/wealth.py`**（模块 docstring：机械排序观察清单非推荐；纯读库零触网；NaN→None 守卫复用 `_nan` 风格）。
- [ ] **Step 4: 跑测试通过**。
- [ ] **Step 5: Commit** `feat(wealth): 三档机械排序——活钱/固收/进取+宁银净值增强+诚实缺失守卫`

### Task 5: 路由 + 采集接线（api/server.py）

**Files:**
- Modify: `api/server.py`
- Modify: `data/collector.py`（refresh_all 末尾接 collect_products）
- Test: `tests/test_wealth_api.py`

**Interfaces:**
- Consumes: `screener/wealth.wealth_rank`、`data/wealth.collect_products/collect_nav`。
- Produces: `GET /api/wealth`，Query 参数 `group`(默认"fixed")/`days_min`(默认 90)/`days_max`(默认 400)/`risk_max`/`issuer`/`keyword`/`limit`(默认 50)/`refresh`(默认 false)；响应 `_wrap(rank结果, {"cand_disclaimer": ...})`。`refresh=true` 时先同步 `collect_products()`（~10s）再排序；异常 catch 后走 DB 排序不 500。
- daemon 接线：`_startup_warm` 加 `_warm_wealth_nav_background()`（daemon 线程调 `collect_nav()`，锁防叠加，失败仅日志——复用 `_warm_quality_cache_background` 范式）；`refresh_all` 末尾追加 `data.wealth.collect_products()`（轻量 5 请求，失败进 report["errors"] 不影响整体 ok 判定的主结构——仿其他通道写法）。

- [ ] **Step 1: 写失败测试**（TestClient + mock `screener/wealth.wealth_rank` 与 `data/wealth.collect_products`）：
  - `test_wealth_route_wraps_disclaimer`：GET `/api/wealth` → 200，顶层 `cand_disclaimer` 存在且措辞=Global Constraints 原文
  - `test_wealth_route_refresh_triggers_collect`：`refresh=true` → `collect_products` mock 被调 1 次；`refresh` 缺省 → 不被调
  - `test_wealth_route_collect_fail_degrades`：`collect_products` mock 返 `(0, False, "x")` → 仍 200 返回 DB 排序结果（wealth_rank mock 正常返回）
- [ ] **Step 2: 跑测试确认失败**（404）。
- [ ] **Step 3: 实现路由 + 接线**。
- [ ] **Step 4: 跑测试通过 + 手工冒烟**：`uvicorn api.server:app` 起本地服务，`curl "http://localhost:8000/api/wealth?refresh=true"` 预期返回 items（真网）。
- [ ] **Step 5: Commit** `feat(wealth): /api/wealth 路由+refresh接线+净值后台daemon`

### Task 6: 前端 tab（web/index.html）

**Files:**
- Modify: `web/index.html`

**Interfaces:**
- Consumes: `/api/wealth` 响应结构（Task 5）。
- Produces: 新 tab "理财观察"：tab 按钮（data-tab="wealth"）+ panel（三档切换 活钱/固收/进取 + 期限区间 input + 发行机构下拉[写死 17 家名单，从 `fetch_ta_dict` 实测值抄] + 表格列：代码/名称/风险/基准(benchmark_show)/期限/起购/募集截止(ipo_closing 高亮)/实际年化[宁银,缺显'—']）+ `wLoad()` fetch 渲染 + stale 时顶部提示条 + "刷新"按钮（带 loading 态调 refresh=true）+ 行点击展开 exp_msg 全文。行值缺失显 `'—'` 不渲染 NaN/undefined（仓库前端惯例）。

- [ ] **Step 1: 实现 tab**（仿现有 tab 显隐/抽屉模式：`.tab-panel[data-tab="wealth"]`，复用 `switchTab`）。
- [ ] **Step 2: 手工验证**：浏览器开 `http://localhost:8000/web/index.html` 切理财 tab，三档各点一遍，检查缺值列显 '—'、刷新按钮 loading 态、stale 提示条（可临时改 fetch_date 造 stale 验证）。
- [ ] **Step 3: Commit** `feat(wealth): 网页理财观察tab——三档切换+期限过滤+宁银净值列`

### Task 7: 收尾——全量校验 + 文档同步

**Files:**
- Modify: `CLAUDE.md`（路由速查加 `/api/wealth`；架构 data/ 加 `wealth.py` 一条；改动检查清单加"新增理财采集/排序"条目）
- Modify: `docs/superpowers/specs/2026-12-06-nbcb-wealth-design.md`（若有实施期决策变更，回写）

- [ ] **Step 1: 全量校验**：`python -m pytest tests/ -q` 全绿 + `node --test tests/miniprogram/` 全绿（确认零波及）+ `ruff check api data screener backtest scripts tests` 全绿 + `python -m compileall api data screener backtest scripts tests`。
- [ ] **Step 2: CLAUDE.md 同步**（措辞与既有条目风格一致：非显而易见决策——网关头伪造细节、整批失败守卫、净值 daemon 不阻塞、20 点门槛、pfirstAmt 单位未定）。
- [ ] **Step 3: Commit** `docs(CLAUDE.md): 理财观察模块路由速查/架构/检查清单同步` + `docs(spec): 理财设计文档随实施决策回写`（spec 有变更时）。

---

## 附录：真实接口样本（Task 2 fixture 用，2026-12-06 实录）

单条产品 JSON（字段截取，完整结构见 spec §3.1 映射表）：
```json
{"riskName":"中低风险","riskLevel":2,"taCode":"NY","taName":"宁银理财",
 "prdCode":"ZJN2610267A","prdName":"宁银理财 | 晶耀固定收益类封闭式人民币理财267号-A",
 "prdShortName":"晶耀封闭式267号-A","prdClassify":"2","typeName":"非保本浮动收益类",
 "yieId":"2.20%","yieldNum":"0.0220","expectedRateShow":"2.20%",
 "prdDeadlineSortInt":397,"prdDeadlineShow":"397天","pfirstAmt":100000,
 "ipoStartDate":"2026-12-03","ipoEndDate":"2026-12-09","endDate":"2028-01-11",
 "totLimit":900000000,"perUseLimit":105926115,"rateSeven":"--","rateThirty":"--",
 "maxRetract":null,"prdLabel":"非标加持","expMsg":"本理财产品业绩比较基准为..."}
```
区间型样本：`"yieId":"2.15%-2.35%","yieldNum":"0.0235"`（taCode="66" 浦银理财 季季鑫封闭式680号）。
