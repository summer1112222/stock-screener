# 蓬蒿者小程序正式上架实施计划（方案A）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把"蓬蒿者"小程序正式上架微信平台：后端部署微信云托管、小程序走 `wx.cloud.callContainer` 免备案直连、措辞降敏后以个人主体提审（B 兜底=主体变更）。

**Architecture:** 现有 FastAPI Docker 镜像原样上云托管（CFS 挂 `/app/var` 持久化 SQLite + 容器内 cron 定时采集）；小程序 `config.js` 加 `MODE: local|cloud` 单点开关，`utils/api.js` 双传输（local=wx.request 拼 BASE_URL / cloud=callContainer 拼 path）；降敏只改前端入口措辞不动后端 disclaimer 管道。

**Tech Stack:** FastAPI/uvicorn、Docker、微信云托管（callContainer 基础库 ≥2.23.0）、原生小程序 CommonJS、node --test、pytest。

**Spec:** `docs/superpowers/specs/2026-11-21-miniprogram-publish-design.md`

## Global Constraints

- 合规措辞禁令（CLAUDE.md 最高优先级）：降敏方向只收紧不放松；不出现"推荐/买入/卖出/收益承诺"；后端 disclaimer 管道不动。
- 小程序必须 CommonJS 非 ESM；纯函数测试文件名**连字符** `test-*.js`（下划线被 node --test 静默跳过）；页面 JS 保持薄壳。
- pytest 必须在仓库根目录跑；node 测试跑 `node --test tests/miniprogram/`。
- 提交约定：conventional-commit，type 仅 `feat/fix/docs/perf`，scope 用 `miniprogram`/`scripts`/`api`/`CLAUDE.md`，主题中文一句话，trailer `Co-Authored-By: Claude Code <noreply@anthropic.com>`。
- `SCREENER_DB`/`SCREENER_CACHE_DIR` 环境变量控制持久化路径（`data/db.py:19`），云端统一指 `/app/var`。
- 每笔行为改动配套 `docs(CLAUDE.md):` 提交（运行时驱动文档欠账约定）。

## Review Focus

1. **cloud 模式网络失败/HTTP≥400 必须统一 reject `Error('后端不可达…')`**，不能把 callContainer 的原始错误对象漏给页面 → Task 1 测试。
2. **MODE 值缺省/拼错必须回落 local 行为**（wx.request+BASE_URL），不能崩或走错分支 → Task 1 测试。
3. **降敏后 tab/标题层不得残留旧三清单名**（主力动向/优质筛选/次日强势）→ Task 2 grep 验证步骤。
4. **探针脚本单通道挂/全挂不抛崩**，诚实写 err 进 JSON（云上跑一次的东西，崩了就白跑）→ Task 3 测试。
5. **种子准备脚本对缺表/空库幂等不崩**（旧库可能没有 list_track）→ Task 5 测试。

---

### Task 1: 传输层双模 + app.js 云初始化

**Files:**
- Modify: `miniprogram/config.js`
- Modify: `miniprogram/utils/api.js`
- Modify: `miniprogram/app.js`
- Test: `tests/miniprogram/test-api-cloud.js`（新建，连字符命名）

**Interfaces:**
- Produces: `config.js` 导出 `{ MODE: 'local'|'cloud', ENV_ID: string, BASE_URL: string }`；`api.js` 导出 `{ request, setTransport, setMode }`，`setMode(mode)` 供测试/运行时切换；cloud 模式下 `request({path, method, data, header, timeout, retry})` 传给传输层的 options 形如 `{path, method, data, header, timeout}`（无 url 字段），local 模式形如 `{url: BASE_URL+path, method, timeout}`。
- Consumes: 现有 `setTransport` 注入缝（`api.js:25`）原样复用，`_attempt` 状态码校验逻辑不动。

- [ ] **Step 1: 写失败测试**

```js
// tests/miniprogram/test-api-cloud.js
const test = require('node:test');
const assert = require('node:assert');
const api = require('../../miniprogram/utils/api.js');

function capture() { let captured; api.setTransport((opts) => { captured = opts;
  return Promise.resolve({ statusCode: 200, data: { ok: 1 } }); });
  return () => captured; }

test('cloud 模式传 path 不拼 BASE_URL', async () => {
  api.setMode('cloud');
  const get = capture();
  await api.request({ path: '/api/health' });
  assert.strictEqual(get().path, '/api/health');
  assert.strictEqual(get().url, undefined);
});

test('local 模式拼 BASE_URL', async () => {
  api.setMode('local');
  const get = capture();
  await api.request({ path: '/api/health' });
  assert.ok(get().url.startsWith('http://192.168.1.6:8000/api/health'));
  assert.strictEqual(get().path, undefined);
});

test('未知 mode 回落 local', async () => {
  api.setMode('bogus');
  const get = capture();
  await api.request({ path: '/api/health' });
  assert.ok(get().url !== undefined);
});

test('statusCode>=400 统一后端不可达', async () => {
  api.setMode('cloud');
  api.setTransport(() => Promise.resolve({ statusCode: 502, data: {} }));
  await assert.rejects(api.request({ path: '/api/x' }), /后端不可达/);
});

test('retry=true 失败重发一次', async () => {
  api.setMode('cloud');
  let n = 0;
  api.setTransport(() => { n += 1;
    return n === 1 ? Promise.reject(new Error('net')) 
                  : Promise.resolve({ statusCode: 200, data: {} }); });
  await api.request({ path: '/api/x', retry: true });
  assert.strictEqual(n, 2);
});
```

- [ ] **Step 2: 跑测试确认失败**

Run: `node --test tests/miniprogram/`
Expected: FAIL —— `setMode is not a function`（api.js 还没有 setMode/双模）。

- [ ] **Step 3: 实现 `config.js` 三键 + `api.js` 双传输**

`config.js` 改为导出三键（BASE_URL 行保持原值原注释）：
```js
module.exports = {
  MODE: 'local',   // 'local'=开发(局域网 wx.request) | 'cloud'=正式(云托管 callContainer)
  ENV_ID: '',      // 微信云托管环境 ID，cloud 模式必填
  BASE_URL: 'http://192.168.1.6:8000'
};
```
`api.js`：模块级 `let _mode = MODE;` + `setMode(m)`；`defaultTransport` 分支——`_mode==='cloud'` 时 `wx.cloud.callContainer({ path: options.path, method: options.method || 'GET', data: options.data, header: options.header, config: { env: ENV_ID }, timeout: options.timeout, success: resolve, fail: reject })`，否则原 `wx.request` 分支不变；`request(opts)` 按 `_mode` 构造上面 Interfaces 块的两种 options 形状（cloud 多带 `data: opts.data, header: opts.header` 透传）。`_attempt`/retry 逻辑零改动。

- [ ] **Step 4: 跑测试确认通过**

Run: `node --test tests/miniprogram/`
Expected: 全 PASS（含既有 test-*.js 旧用例不破）。

- [ ] **Step 5: app.js onLaunch 云初始化（无单测，守卫式）**

`app.js` onLaunch 内：`if (MODE === 'cloud' && ENV_ID) { try { wx.cloud.init({ env: ENV_ID }); } catch (e) {} }`——init 失败不阻断启动，后续 callContainer 失败走统一 ERR_MSG。

- [ ] **Step 6: 提交**

```bash
git add miniprogram/config.js miniprogram/utils/api.js miniprogram/app.js tests/miniprogram/test-api-cloud.js
git commit -m "feat(miniprogram): 传输层双模 local/cloud,云托管走 callContainer 免备案直连"
```

### Task 2: 入口措辞降敏

**Files:**
- Modify: `miniprogram/app.json:20-22`（tabBar 三行）
- Modify: `miniprogram/pages/smart/smart.json`、`miniprogram/pages/quality/quality.json`、`miniprogram/pages/nextday/nextday.json`（navigationBarTitleText）
- Modify: `miniprogram/pages/smart/smart.wxml:90`（空态文案）及页内小节标题中旧三清单名

**Interfaces:**
- Consumes: 设计文档 Phase 3 措辞映射表。
- Produces: 面向审核的入口词汇；**不动** `smart.js:16`/`nextday.js:13` 的 `FALLBACK_DISCLAIMER`（照后端 cand_disclaimer 口径的兜底，后端不改它就不改）。

- [ ] **Step 1: 替换文案（精确映射）**

tab 名（app.json）：`主力动向→资金流向`、`优质筛选→因子评分`、`次日强势→动量统计`。
页面标题（各 page json）：`资金流向观察`、`多因子评分排序`、`动量与量价统计`。
页内空态/小节标题中的旧名同映射（如 smart.wxml:90 `无当日主力动向…`→`无当日资金流向数据(先在云端定时采集)`）。

- [ ] **Step 2: grep 验证降敏完成**

Run: `grep -rnE "主力动向|优质筛选|次日强势" miniprogram --include="*.json"`
Expected: 0 hits。（js/wxml 中 FALLBACK_DISCLAIMER 的后端口径文案允许保留。）

- [ ] **Step 3: 提交**

```bash
git add miniprogram/app.json miniprogram/pages
git commit -m "feat(miniprogram): 上架降敏措辞,tab 与页面标题中性化,disclaimer 管道不动"
```

### Task 3: 云上数据源探针脚本

**Files:**
- Create: `scripts/cloud_source_probe.py`
- Test: `tests/test_cloud_source_probe.py`

**Interfaces:**
- Produces: `python -m scripts.cloud_source_probe` 逐通道探活，结果写 `data/cache/cloud_source_probe.json`（目录优先 `SCREENER_CACHE_DIR` 环境变量），stdout 打印各通道 ok/err/耗时；`PROBES: list[tuple[str, Callable[[], Any]]]`，每项调用一个代表性轻量请求。
- Consumes: `data/pytdx_client.get_quote`（tdx 通道）、`data/board_stocks.fetch_constituents`（THS 板块降级链）、akshare `stock_board_industry_name_em`（东财板块名，验证被封面）、`data/smart_money.collect_northbound` 的 `_nb_market_total`（akshare 北向）。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_cloud_source_probe.py（合成 mock，不触网）
def test_probe_all_failures_no_crash(tmp_path, monkeypatch):
    from scripts import cloud_source_probe as p
    monkeypatch.setattr(p, "PROBES", [("dead", lambda: (_ for _ in ()).throw(RuntimeError("blocked")))])
    out = tmp_path / "probe.json"
    p.run_probes(out)
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["dead"]["ok"] is False and "blocked" in data["dead"]["err"]

def test_probe_ok_records_latency(tmp_path, monkeypatch):
    ...  # PROBES=[("alive", lambda: 1)] → ok True, ms>=0, err 为 None
```

- [ ] **Step 2: 跑测试确认失败**

Run: `python -m pytest tests/test_cloud_source_probe.py -q`
Expected: FAIL —— `ModuleNotFoundError: No module named 'scripts.cloud_source_probe'`。

- [ ] **Step 3: 实现 `run_probes(out_path) -> dict`**

每通道 `try/except` 包裹 + `time.perf_counter` 计时，单通道失败记 `{ok: False, err: str(e), ms}` 继续下一通道；`json.dump` 落盘 + print 摘要。主函数入口 `if __name__ == "__main__":` 解析输出路径（默认 `data/cache/cloud_source_probe.json`，`SCREENER_CACHE_DIR` 优先）。探针集合控制在 5 个轻量调用、总预算 <3 分钟（不跑全量 refresh 类重采集）。

- [ ] **Step 4: 跑测试确认通过**

Run: `python -m pytest tests/test_cloud_source_probe.py -q`
Expected: 2 passed。

- [ ] **Step 5: 提交**

```bash
git add scripts/cloud_source_probe.py tests/test_cloud_source_probe.py
git commit -m "feat(scripts): 云上数据源出口 IP 探针,通道级 ok/err/耗时落 JSON"
```

### Task 4: Docker 镜像云托管化（cron + TZ + entrypoint）

**Files:**
- Modify: `Dockerfile`
- Create: `docker-entrypoint.sh`（仓库根，与 Dockerfile 同级）

**Interfaces:**
- Produces: 镜像内 `cron`（`REFRESH_CRON` 环境变量可覆盖，默认 `10 16 * * * curl -s -X POST http://localhost:8000/api/refresh >/dev/null 2>&1`）+ `TZ=Asia/Shanghai` + entrypoint 先起 cron 再 exec uvicorn。本地 `docker compose up` 行为不变。
- Consumes: 现有 `Dockerfile`（`SCREENER_DB=/app/var/stock.db` 已就位，`/app/var` 已 mkdir）。

- [ ] **Step 1: 改 Dockerfile + 写 entrypoint**

Dockerfile 追加：`apt-get update && apt-get install -y --no-install-recommends cron curl tzdata && rm -rf /var/lib/apt/lists/*`（放 pip 层之后、`COPY . .` 之前）；`ENV TZ=Asia/Shanghai`（tzdata 装上后 `data/calendar.py` 的 ZoneInfo 判盘中不再走 naive 回退）。`docker-entrypoint.sh`：写 crontab（`REFRESH_CRON` 缺省用默认行）→ `cron` 后台 → `exec uvicorn api.server:app --host 0.0.0.0 --port 8000`。Dockerfile 末尾 `COPY docker-entrypoint.sh .` + `ENTRYPOINT ["sh", "docker-entrypoint.sh"]`（替代原 CMD 行）。

- [ ] **Step 2: 本地构建并验证**

Run: `docker build -t screener-cloud . && docker run -d -p 8000:8000 screener-cloud && sleep 8 && curl -s http://localhost:8000/api/health`
Expected: health 返回 JSON（红黄绿态任意，路由活着即过）；`docker exec <id> crontab -l` 输出含 refresh 行。

- [ ] **Step 3: 静态检查 + 提交**

Run: `python -m compileall api data screener backtest scripts tests`
Expected: 无错误。

```bash
git add Dockerfile docker-entrypoint.sh
git commit -m "feat(api): Docker 镜像加 cron 定时采集/TZ/entrypoint,支撑云托管常驻部署"
```

### Task 5: 云端 DB 种子准备脚本

**Files:**
- Create: `scripts/prepare_cloud_db.py`
- Test: `tests/test_prepare_cloud_db.py`

**Interfaces:**
- Produces: `python -m scripts.prepare_cloud_db <db_path>` —— ① `VACUUM` ② 删 `list_track` 中 `date <` 近 60 个自然日的行 ③ 打印前后体积（MB）。幂等、缺表不崩（`list_track` 不存在则跳过删减）。
- Consumes: SQLite `SCREENER_DB`（参数缺省取该 env，再缺省 `data/stock.db`）。

- [ ] **Step 1: 写失败测试**

```python
# 合成 tmp db：建 list_track 插 1 行 2026-09-01（旧）+ 1 行近期，prepare 后旧行没了新行在；
# 空 db（无任何表）不抛异常；重复跑第二遍结果一致（幂等）。
```

- [ ] **Step 2: 跑测试确认失败**

Run: `python -m pytest tests/test_prepare_cloud_db.py -q`
Expected: FAIL —— 模块不存在。

- [ ] **Step 3: 实现**

`sqlite3.connect` + `VACUUM`；删减前 `list_track` 表存在性探测（`sqlite_master`）；`date` 为 TEXT 列按字符串比较（表内日期统一 `YYYY-MM-DD`）。

- [ ] **Step 4: 跑测试确认通过 + 提交**

Run: `python -m pytest tests/test_prepare_cloud_db.py -q` → 3 passed 左右。

```bash
git add scripts/prepare_cloud_db.py tests/test_prepare_cloud_db.py
git commit -m "feat(scripts): 云端 DB 种子准备,VACUUM 瘦身+list_track 老样本裁剪"
```

### Task 6: Gate 0 开通 + 部署 + 云上探针执行（用户控制台操作单）

**Files:** 无代码改动；操作产物 `data/cache/cloud_source_probe.json`（云上跑的那份拉回本地留档）。

**Interfaces:**
- Consumes: Task 3 探针脚本、Task 4 镜像、Task 5 种子 db。
- Produces: 云托管环境 ID（填给 `config.js` ENV_ID）、探针结论（决定采集层是否需调整）、`/api/health` 绿的证据。

- [ ] **Step 1: 用户开通云托管（Gate 0，一分钟）**

用户浏览器开 [cloud.weixin.qq.com](https://cloud.weixin.qq.com/)，用"蓬蒿者"小程序账号扫码 → 开通云托管、选按量计费/个人套餐、创建环境（记下 **ENV_ID**）。**若控制台以个人主体为由拒绝开通 → 停止本计划，回到设计阶段转 CVM+备案域名路线。**

- [ ] **Step 2: 推镜像 + 挂 CFS + 环境变量**

本地 `docker build` → `docker tag` → push 到云托管镜像仓库（控制台给的推送地址）；控制台创建服务：最小实例数 1、挂载 CFS 到 `/app/var`（**检查点：若所选地域/规格不能挂 CFS，持久化降级为"DB 文件对象存储同步"方案，回计划调整**）；环境变量 `SCREENER_DB=/app/var/stock.db`、`SCREENER_CACHE_DIR=/app/var/cache`、`TZ=Asia/Shanghai`。

- [ ] **Step 3: 种子导入**

本机先 `python -m scripts.prepare_cloud_db <本地库路径>`；把瘦身后 db 上传到 CFS 挂载路径（云托管控制台文件管理/临时终端均可）。验证：`/api/meta` 返回非空 `update_time`（历史数据在）。

- [ ] **Step 4: 健康检查 + 云上跑探针**

控制台服务详情确认实例 Running；云托管终端里 `python -m scripts.cloud_source_probe`，把 `cloud_source_probe.json` 内容拉回本地。**决策点：若 spot/东财系全挂且降级链兜不住（tdx/THS 亦挂）→ 回设计阶段走"家里采集推快照"备选架构；部分挂→按各通道降级链接受。**

- [ ] **Step 5: 首次定时采集验证**

手动 `curl -X POST <服务内>/api/refresh`（或等 16:10 cron），确认 `smart_money_action`/`stock_spot` 有当日行（经 `/api/smart-money/today` 返回非空核对）。

### Task 7: 切 cloud 模式 + 真机体验版验证

**Files:**
- Modify: `miniprogram/config.js`（`MODE: 'cloud'`、`ENV_ID: '<Task 6 拿到的>'`）

**Interfaces:**
- Consumes: Task 1 双模传输、Task 6 云环境。
- Produces: 走 callContainer 的体验版（**不开调试模式**即可用——callContainer 免域名校验，这正是上架后的真实运行路径）。

- [ ] **Step 1: 切换 MODE 并上传体验版**

`config.js` 改 `MODE: 'cloud'` + 填 `ENV_ID`；`node --test tests/miniprogram/` 回归；走 `mpci/upload.js` 上传新体验版（沿用现有密钥/代理 7897 流程）。

- [ ] **Step 2: 真机三页烟囱测试（不开调试模式）**

真机打开体验版（胶囊"…"里**不开**调试），依次开三页，核对：列表渲染非空、页脚 disclaimer 照后端口径、`update_time` 显示、缺数据字段显示 '—' 而非 NaN。**检查点：quality 冷算若因 callContainer 超时上限（实测记录该上限）超 170s 拿不到 → 回计划补"计算中占位+轮询"降级任务。**

- [ ] **Step 3: 提交**

```bash
git add miniprogram/config.js
git commit -m "feat(miniprogram): 切换 cloud 模式接入云托管环境,体验版免调试直连验证"
```

### Task 8: 提审材料与提交审核（用户后台操作）

**Files:** 无代码改动；素材=降敏后三页截图 + 版本描述文案。

**Interfaces:**
- Consumes: Task 2 降敏措辞、Task 7 验证过的体验版。
- Produces: 提审记录；被拒时的拒审原因原文（触发 B 的依据）。

- [ ] **Step 1: mp 后台材料**

类目：工具 > 信息查询（以提审时个人主体实际可选为准，挑最贴近项）；用户隐私保护指引：选"不收集任何用户信息"（事实：无登录无埋点）；版本描述（给审核员）：`股票数据筛选统计工具。全部内容为公开数据的机械统计与排序，页面附免责声明；不提供投资建议、不构成买卖依据，不涉及收费。`

- [ ] **Step 2: 提交审核**

`mpci/upload.js` 上传正式版本号 → mp 后台"提交审核"，附三页降敏标题截图。**只提三清单页，无其他入口。**

- [ ] **Step 3: 结果处理**

过审 → 全量发布，监控云托管费用一周（超预算调缩容）；被拒 → **抄录拒审原因原文** → 若为类目/金融内容 → 启动 B（个体工商户注册 + 小程序主体变更流程，AppID/云环境/数据全保留，见 spec Phase 4）→ 变更后换 IT 科技/商业服务类目重提。

### Task 9: CLAUDE.md 与记忆同步

**Files:**
- Modify: `CLAUDE.md`（miniprogram 段落：撤"勿提审"定论、补云托管/callContainer/MODE 坑位）

**Interfaces:**
- Consumes: Task 1-8 全部落地结果（ENV_ID、探针结论、提审结果）。

- [ ] **Step 1: 更新 CLAUDE.md**

miniprogram 段：`config.js` 说明改为"MODE/ENV_ID/BASE_URL 三键单点"；补坑位——callContainer 免域名免备案（必须走该 API）、TZ=Asia/Shanghai 防盘中误判、CFS 挂 `/app/var`、cron `REFRESH_CRON` 可覆盖、"勿提审"条目改写为上架流程现状（A/B 路线、拒审原因记录约定）。检查清单"新增/修改小程序页面"条目补"双模传输经 `setMode` 注入测试、提交前 `node --test tests/miniprogram/` 回归"。

- [ ] **Step 2: 提交**

```bash
git add CLAUDE.md
git commit -m "docs(CLAUDE.md): 同步小程序上架方案与云托管 callContainer 部署坑位"
```
