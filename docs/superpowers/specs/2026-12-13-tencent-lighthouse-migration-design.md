# B1' 云端轨道迁移清单——腾讯云轻量应用服务器

日期：2026-12-13
背景：微信云托管欠费停服（`INVALID_ENV`/404 为停服网关回退），B1' 云端轨道载体变更为腾讯云轻量；用户选定（微信云托管旧环境弃用，云端数据不抢救——云端仍跑 11-30 旧镜像无 B1'，样本主体在本地库，零损失）。
定位：**执行清单**。逐项完成即恢复 B1' 轨道。影响小程序上架节奏（callContainer 失去，见 §7），不影响 B1' 自用轨道。

---

## 0. 购买与初始化（约 30 分钟）

- [ ] 新用户购轻量应用服务器：**2C2G 60GB SSD / 上海地域**（离用户近；新用户首年 ¥30-60 档）。配置余量判断：服务镜像 ~1.5GB + SQLite 种子 60MB + 运行内存 <500MB，2C2G 富余。
- [ ] 应用镜像选 **Docker（预装）**（或 Ubuntu 22.04 系统镜像自装 Docker）。
- [ ] 控制台 → 防火墙：放行 **22 (SSH)** 与 **8000 (HTTP)**（轻量默认只开 22/80/443，需手动加 8000；月流量包 300GB 起对自用绰绰有余）。
- [ ] SSH 首登：重置密码或绑定密钥；**建议改密钥登录+禁密码**（§6 安全项）。

## 1. 代码上服务器（约 10 分钟）

GitHub 国内拉取不稳（历史记录 github.com:443 需重试），**推荐本地整包上传**而非服务器 clone：

- [ ] 本地打包（排除运行数据与噪声）：
  ```bash
  git -C /d/claude-info/stock-screener archive --format=tar.gz -o /tmp/screener-src.tar.gz HEAD
  ```
  （`git archive` 取已提交内容——**含 `seed/stock.db`（B1' 种子+最新历史），天然排除 untracked 噪声**）
- [ ] 上传：`scp /tmp/screener-src.tar.gz root@<轻量IP>:/opt/`
- [ ] 服务器解包：`mkdir -p /opt/screener && tar -xzf /opt/screener-src.tar.gz -C /opt/screener`

## 2. 部署（约 15 分钟，含构建）

- [ ] 服务器上（若未预装 Docker）：`curl -fsSL https://get.docker.com | sh`
- [ ] `cd /opt/screener && docker compose up --build -d`
  - 首启 entrypoint 自动：种子恢复到 `/app/var/stock.db` → 时区对齐 Asia/Shanghai → 写三行 crontab（16:10 refresh / 17:00 daily_track / 周日 21:00 周报）→ 起 uvicorn。
- [ ] 健康验证（按序，每项有明确预期）：
  ```bash
  curl -s http://localhost:8000/api/health           # 200, 各域三态
  docker exec a-screener crontab -l                   # 三行齐全
  docker exec a-screener date                         # CST 北京时间
  curl -s "http://localhost:8000/api/track/export?limit=1"   # 返回种子内 list_track 行
  ```

## 3. 出口 IP 数据源探针（**先探再信**，约 3 分钟）

腾讯云上海出口与家用/云托管出口池均不同，东财/THS 通断未知——CLAUDE.md 约定先探：

- [ ] `docker exec a-screener python -m scripts.cloud_source_probe`
  - 结果写容器 `data/cache/etf_source_probe.json`（`SCREENER_CACHE_DIR`）/app/var）；通道级 ok/err 看 stdout。
  - 判读：东财被封属预期（本地同况，降级链自愈）；**THS 资金流/tdx 7709 通** = refresh 采集主链路健康；tdx 不通再查安全组/出网。

## 4. B1' 轨道首跑验证（手动各一次）

- [ ] 手动触发 refresh：`curl -X POST http://localhost:8000/api/refresh`，之后 `/api/meta` 看 `update_time` 更新。
- [ ] 手动跑当日轨道：`docker exec a-screener python -m scripts.daily_track`
  - 预期 stdout 一行 JSON：非交易日 `"skipped": true`（诚实幂等）；交易日三模块 ok/skipped + fill ok。
  - 落库验证：`curl -s "http://localhost:8000/api/track/export?date_from=<今日>"` 行数 > 0。
- [ ] 周报验证（下个周日晚 21:00 后 `docker exec a-screener ls /app/var/diagnosis/`；或立即手动跑一次 `python -m scripts.weekly_diagnosis --out-dir /app/var/diagnosis` 看产出）。
- [ ] 周报回收（SSH 即可，无需新通道）：`scp root@<IP>:/app/var/diagnosis/*.md docs/diagnosis/`（可加进本地习惯或后续自动化）。

## 5. 本地侧配合

- [ ] 本地 Docker 保持现状不冲突（两库独立，本地机器不开即闲置；云端为 B1' 主轨道）。
- [ ] 发新版本流程沿用：改动提交 → `git archive` → scp → `docker compose up --build -d`（轻量无"版本回种子"陷阱——**/app/var 在容器 volume 里，重建容器不丢库**；`docker compose down -v` 才会，注意勿带 `-v`）。
- [ ] （可选，样本并轨）轻量库攒样本月余后，经 `/api/track/export` 拉回并入本地库诊断。

## 6. 安全项（必选其一，建议 a）

公网 8000 无鉴权暴露面：只读路由无害，但 `/api/refresh` 可被恶意刷（重采集耗流量包/触发源限流），`/api/portfolio` 等写路由可被篡改。

- [ ] **a.（推荐）轻量防火墙 8000 端口限源**：控制台防火墙规则把 8000 的源限为你常用网段（家宽 IP 变化时控制台改一条即可，1 分钟）；出门用手机热点/其他网段时临时调整，或走 SSH 隧道 `ssh -L 8000:localhost:8000`。
- [ ] b. Caddy/Nginx 反代 80 + Basic Auth（多一层维护，暂不推荐）。
- [ ] c. 全开裸奔（仅限你完全不在意时）。

## 7. 上架方案重估（不在本清单执行，仅记录影响）

- callContainer 为微信云托管独有：换轻量后小程序公开面需要 **HTTPS + 备案域名**（个人主体可备案，周期数周）才能提审——上架时间轴整体后移，待提审决心重启时再单独 brainstorm（涉及：域名购置/备案/HTTPS 证书/Caddy 反代/小程序 `config.js` 传输层第三模式 `remote`）。
- B1' 轨道（本清单）与上架解耦，先行不受影响。

## 8. 验收

- 轻量实例连续 5 个交易日 `daily_track` 落库（`/api/track/export?date_from=` 逐日有行）；
- 周日自动产出周报且 scp 回收成功一次；
- `docker compose down && docker compose up -d`（无 `-v`）后 `/app/var/stock.db` 数据仍在。

## 9. 版图 v2 联动（本文档生效时同步）

`2026-12-12-business-landscape-design.md` §5.1 云端轨道载体由"微信云托管"变更为"腾讯云轻量"（欠费停服触发）；小程序公开面时间轴标注"待重估"。
