# 业务版图 v2（架构图 + 文档落库）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 发布 2026-12-12 业务版图 v2 的两个交付物：私有 HTML 架构图 + spec/plan 文档与 CLAUDE.md 指针落库。

**Architecture:** 零运行时代码改动。Task 1 用 Artifact 工具发布一张私有可视化版图（HTML，仓库外，一次性快照）；Task 2 更新 CLAUDE.md 指针与 spec/plan 计数并按仓库 docs 提交惯例落两笔提交。

**Tech Stack:** HTML（artifact-design 规范）、git conventional commits。

**Spec:** `docs/superpowers/specs/2026-12-12-business-landscape-design.md`（版图结构、各域方向、三层准入、时间轴——图与提交内容的唯一权威来源）

## Global Constraints

- 图受众=仅用户本人，私有，全保真；绝不外发（spec §8）。
- 图与文档全部中文；公开面 tab 名只用降敏口径（资金流向/因子评分/动量统计），不得出现"主力动向/优质/强势"（CLAUDE.md 上架降敏约定）。
- v1 spec（`2026-11-24-architecture-optimization-design.md`）不改动（spec §8）。
- 不改任何运行时代码（api/data/screener/backtest/web/miniprogram 零触碰）。
- 提交信息：conventional-commit 风格，`docs(spec):`/`docs(CLAUDE.md):`，中文主题，结尾 trailer `Co-Authored-By: Claude <noreply@anthropic.com>`（CLAUDE.md 提交约定）。
- 仓库现有 untracked 噪声（`cloudrun-deploy.zip`、`docs/diagnosis/2026-W48.md`、`mpci/`）**不得**随本次提交入库——git add 必须显式列文件，禁用 `git add -A`。

## Review Focus

- 图与 spec §2 不同构（域缺失、措辞漂移）→ Task 1 Step 3 逐项核对清单。
- CLAUDE.md 计数更新漏项（specs 31→32 且 plans 34→35，两处都在同一句里）→ Task 2 Step 1。
- 噪声文件误提交 → Task 2 Step 3 提交前 `git status` 检查。
- 图中出现未降敏 tab 名（合规暴露）→ Task 1 Step 1 内容规范。
- git 提交缺 trailer 或 type 错 → Task 2 Step 3。

---

### Task 1: 私有 HTML 业务架构图（artifact）

**Files:**
- Create: `<scratchpad>/business-landscape-2026-12-12.html`（仓库外，不入 git）

**Interfaces:**
- Consumes: spec §2（版图结构）、§3（各域卡片内容）、§4（三层表）、§6（时间轴）。
- Produces: 一个已发布的私有 artifact URL（交用户在浏览器验收）。

- [ ] **Step 1: 写 HTML 架构图**

先 invoke `artifact-design` 技能再写页面（发布 artifact 前必须加载）。页面内容与结构（全部中文，对应 spec）：

1. 顶部标题 + 一句话定位（"权益观察 + 固收/现金管理 双域个人金融观察台 · 业务版图 v2 · 2026-12-12"）。
2. **三层泳道**：公开面（小程序三清单，降敏 tab 名：资金流向/因子评分/动量统计，标注"提审前"）；自用面（web 7 tab）；冰柜（观察名单：席位胜率/板块联动/共振雷达/筹码分布，标注"冻结不迭代，周报信号判定"）。
3. **自用面域卡片**：权益研究域（五层链条：数据→因子→清单→验证(标"闭环饿肚子")→研究，标注"公开面核心卖点"）；固收财富域（★第二增长曲线·横向扩：三银行理财三档/存款横比/净值，标注"自用面·类目墙"）；组合跟踪域（横跨）。
4. **公共基建底座**：降级链/tdx/SQLite/日历/合规管道/部署。
5. **双域对比表**（spec §2 表格五行照搬）。
6. **时间轴三段**（现在→提审→上架后），各段挂 B1'/B2'/B4/B3/T 系列标注（spec §6 图）。
7. 页脚一行："本图为内部规划快照（私有），非投资建议；公开面措辞遵循降敏口径。"

- [ ] **Step 2: 用 Artifact 工具发布（默认私有，不加 capabilities）**

- [ ] **Step 3: 同构核对**

对照 spec §2/§3/§4/§6 逐项检查图中：四域齐、三清单降敏名、固收域"★第二增长曲线"与"类目墙"标注、冰柜四候选、时间轴三段与 B 项归属、双域对比五维度。发现偏差修图后重新 publish。把 artifact 链接交给用户在浏览器里验收。

### Task 2: CLAUDE.md 指针 + 文档落库提交

**Files:**
- Modify: `CLAUDE.md`（改动检查清单开头的设计文档段落，"31 份 spec/34 份 plan"处）

**Interfaces:**
- Consumes: spec 文件（Task 0 已存在）、本 plan 文件。
- Produces: 两笔 git 提交；CLAUDE.md 中业务方向权威指针。

- [ ] **Step 1: 更新 CLAUDE.md**

在"改动检查清单"的"设计文档"段落做两处改动：

1. 计数：`31 份设计 spec`→`32 份`、`34 份实施 plan`→`35 份`（同一句，两处都要）。
2. 追加一行指针：`业务方向（版图/分层/各域优先级）以 2026-12-12-business-landscape-design.md 为准（业务版图 v2，取代 2026-11-24 方案的业务篇；技术篇仍有效）`。

- [ ] **Step 2: 确认无运行时影响**

Run: `git status --short`
Expected: 仅新增 `docs/superpowers/specs/2026-12-12-business-landscape-design.md`、`docs/superpowers/plans/2026-12-12-business-landscape.md`、修改 `CLAUDE.md`；噪声文件（cloudrun-deploy.zip/docs/diagnosis/2026-W48.md/mpci/）保持 untracked 不动。无需跑 pytest/ruff（零代码改动）。

- [ ] **Step 3: 两笔提交（显式列文件）**

```bash
git add docs/superpowers/specs/2026-12-12-business-landscape-design.md docs/superpowers/plans/2026-12-12-business-landscape.md
git commit -m "docs(spec): 业务版图 v2——固收域入自用面重画四域三层,闭环救活升P0,冻结范围收窄"

git add CLAUDE.md
git commit -m "docs(CLAUDE.md): 指向业务版图v2为业务方向权威,spec/plan计数同步"
```

两笔提交信息结尾均加空行 + `Co-Authored-By: Claude <noreply@anthropic.com>`。提交后 `git log --oneline -2` 核对。

- [ ] **Step 4: 交付汇总**

向用户汇报：artifact 链接、两笔提交 hash、CLAUDE.md 指针位置；提醒 spec §5 各 B 项（B1' 本机轨道、B4 扩源目标）为后续独立 brainstorm 的入口。
