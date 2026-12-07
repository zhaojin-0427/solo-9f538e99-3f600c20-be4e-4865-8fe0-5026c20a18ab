# 单次掩星 · 多站复核台（Flask + SQLite 演示）

一次掩星事件、多个观测站的复核与汇总页面。各站录入预测 UTC 时窗、按连续
录制段填写对时点、有效录像区间与星光消失/复现标记，也可声明未见消失；
系统按统一规则自动判定阳性 / 阴性 / 待核，全部报告（含作废原报）留存在
SQLite。

## 业务规则

1. **相机时刻只在同段相邻对时点之间线性换算**。每个连续录制段独立维护一组
   对时点（相机挂钟 ↔ UTC），换算严格内插，落在对时点覆盖范围之外一律拒绝，
   不做外推；不允许跨段借用对时。
2. **阳性报告**：消失、复现标记都能换算为 UTC，消失→复现全程有有效录像
   覆盖，且整个 `[消失, 复现]` 区间落在预测窗内。报告写明两个 UTC 时刻。
3. **阴性报告**：明确确认未见星光消失，且有效录像换算后的 UTC 区间完整
   覆盖预测窗。
4. **待核**：证据不足时不给结论，逐条列出原因，并对录像缺口给出具体 UTC
   区间与时长（缺帧、对时覆盖不到、越窗、缺标记、缺预测窗等）。
5. **更正对时点**：重新提交即停用该站当前报告（标记 `superseded`，记录
   作废原因与新提交号），新结论另起一行，原报物理保留、可追溯。
   - `mode=auto`：直接重判换发为生效报告；
   - `mode=manual`：新报先存 `draft`，人工复核通过后调用换发接口生效。
   - **一次更正一个入账事务**：预测窗更新、提交 payload 快照、旧报
     （active/draft）停用、新报插入四件事在同一 SQLite 事务内提交；
     任一步失败整体回滚，已入账资料（含预测窗）原样不动，接口返回 500。
   - **交错重报**：两次重报都成功时两份记录全部保留，按事务提交顺序
     串行入账，以最后入账的一次为准；站点详情的预测窗、最近提交、当前
     报告与历史状态取自同一快照事务（响应含 `snapshot` 入账点标记）。
   - **人工换发守卫**：`POST /api/reports/<id>/issue` 只接受本站**最新
     提交**对应的待复核草稿，并用条件更新 `WHERE report_state='draft'`
     做并发线性化；旧草稿/已作废草稿/非草稿一律 `409` 退回，提示汇总员
     按最新一次报送重新核对，已停用草稿绝不会被竞态复活。
6. **站间隔离**：作废只影响本站，其他站照常报送、查询。
7. 相机挂钟支持 `HH:MM:SS` 钟面写法（日期取本段首个对时点的 UTC 日期，
   自动处理跨午夜回绕）与完整无时区日期时间；UTC 必须带 `Z` 或 `+00:00`。

## 目录

```
app/
  timeutils.py      UTC/相机时钟解析、SegmentClock 线性内插（禁外推）
  judge.py          单站判定：阳性/阴性/待核、缺口计算、跨午夜归一化
  db.py             SQLite 表结构与留痕（报告只新增/作废，不删除不改写）
  web.py            框架无关路由与处理器（Flask 与冒烟服务共用）
  flask_app.py      Flask 薄适配层 + 静态页托管（容器正式入口）
  seed.py           演示三站：阳性 S1、待核 S2（缺帧+越对时范围）、阴性 S3
  static/index.html 单页界面（原生 JS，无外部依赖，离线可用）
tools/
  smoke_server.py   纯标准库 wsgiref 服务，无 Flask 环境复用同一套路由
  seed_cli.py       命令行灌演示数据
  selftest.py       端到端自测：缺帧降级、改时停用换发、站间隔离
tests/              58 个 unittest 用例（仅标准库；含事故回归
                    test_correction_atomicity.py：交错重报/写库回滚/换发守卫/HTTP 回放）
run_tests.py        隔离模式测试入口
Dockerfile / docker-compose.yml / requirements.txt
```

## Docker Compose 启动（演示）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

容器启动时自动建表并灌入演示三站（已存在则跳过），数据存于命名卷
`occult-data` 内的 `/data/occult.db`。想重灌干净数据：

```bash
docker compose down -v && docker compose up --build
```

## 无 Docker / 无网络环境下的本机运行

业务与持久层只用 Python 标准库。本机未安装 Flask 时可用 wsgiref 冒烟服务
跑通同一套 HTTP 路由与同一前端页面：

```bash
python -I tools/smoke_server.py 8000 /tmp/occult.db
python -I tools/seed_cli.py /tmp/occult.db        # 另开终端灌演示数据
# 打开 http://localhost:8000
```

装了 Flask 的环境也可直接：`pip install -r requirements.txt`
后 `python -m app.flask_app`。

## 测试与自测

```bash
python -I run_tests.py        # 58 个单元/路由/HTTP 冒烟/事故回归用例
python -I tools/selftest.py   # 端到端：缺帧、改时、manual 复核、站间隔离
```

事故回归（`tests/test_correction_atomicity.py`，13 例）覆盖：

- 北岭 11:56 / 12:05 两次重报的两种入账次序与真线程并发：两份记录保留、
  最后入账为准，详情窗/最近提交/当前报告始终同一入账点；
- 更正途中写库失败（注入 `insert_report` 异常）：接口 500，预测窗、提交、
  报告、旧报停用全部回滚，旧报仍生效，失败后重试成功；
- 旧草稿在更新重报后换发返回 409 且提示“最新提交/重新核对”，绝不复活；
  最新草稿可换发、重复换发 409、缺报告 404；
- 换发与重报真线程竞争下旧草稿终态不为 active、全站仅一份生效；
- 缺帧待核以 active pending 照常入账可查；邻站不受影响；
- 重复代号 409 等错误后共享连接立即回滚、不遗留写锁，其它连接可立即写入；
- wsgiref 真实 socket 回放完整事故链。

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET  | `/api/health` | 健康检查 |
| GET/POST | `/api/stations` | 站点列表（含生效报告摘要）/ 新建站点 |
| GET  | `/api/stations/<id>` | 站点详情、最近一次上报快照、全部报告留痕 |
| POST | `/api/stations/<id>/submissions` | 上报并判定，body：`{"mode":"auto|manual","data":{...}}` |
| GET  | `/api/reports?station_id=` | 全量/单站报告（含作废、草稿） |
| GET  | `/api/reports/<id>` | 单份报告 |
| POST | `/api/reports/<id>/issue` | 人工复核通过，草稿换发生效；仅接受本站最新提交的 draft，否则 409（提示重新核对） |
| POST | `/api/seed` | 灌演示三站 |

## 已实现

- 同段相邻对时点线性换算、禁外推、对时点单调性/重复校验，跨午夜钟面归一化；
- 阳性（全程录像+窗内，双 UTC 时刻）、阴性（未见消失+全窗覆盖）、待核
  （带原因与精确缺口区间）三类判定；
- 多录制段各自独立对时、UTC 区间合并求缺口；
- SQLite 原报留存：重新上报只作废旧报并新增，提交 payload 整体快照；
- auto 直接换发 / manual 草稿人工复核两条更正路径；
- 站间隔离、全量报告查询、作废原因留痕；
- 单页前端（站点看板、分段录入、报告留痕、草稿换发按钮）；
- Docker Compose（gunicorn + Flask）与无 Flask 标准库冒烟双入口。

## 已验证

- `python -I run_tests.py`：**58/58 通过**（时间换算、判定矩阵、SQLite
  留痕、路由校验、wsgiref 真实 socket HTTP 冒烟、北岭事故回归）；连跑
  5 轮无抖动；
- `python -I tools/selftest.py`：缺帧使阳性降级待核并报出 49 秒缺口；
  改对时点后旧报 `superseded`、auto 新报直接生效、manual 草稿复核后
  换发；邻站报告不受影响；历史报告全部可查；
- 事故脚本确定性复现旧缺陷后复测修复：交错重报终态四要素同点
  （旧代码复现“窗口 12:05 / 生效报告按 11:56 判定”）、写库失败窗口
  不再泄漏、换发竞争不再复活已停用草稿；
- 以与容器相同的依赖（Flask 3.0.3、gunicorn 22.0.0）按 Dockerfile
  CMD 原样启动 `gunicorn --workers 2 'app.flask_app:create_app()'`：
  种子三站正常，HTTP 事故回放 18 项断言全过；10 轮“重复代号 409 +
  并发两报交错”加 6 路同站突发压测全部 201/一致，gunicorn 访问日志
  无 5xx、错误日志无 locked/traceback（已启用 WAL + busy_timeout +
  写单元锁重试 + 错误请求统一 rollback）；
- 标准库冒烟服务实跑：seed 三站结论为 positive / pending / negative，
  首页与 API 经 HTTP 调用全部正常；本机 8000 端口已用
  `python -I tools/smoke_server.py 8000` 起同一复核页（无 Docker
  守护进程环境下的等价运行方式）。

## 待补 / 已知限制

- 交付沙箱内没有 Docker 二进制与守护进程（非特权容器、无 docker.sock、
  无 root），`docker compose up --build` 未能在本机实际构建；已用
  锁定版本的 Flask/gunicorn 在宿主侧按 Dockerfile CMD 完整验证运行时
  行为，`docker-compose.yml` 与 Dockerfile 已做结构校验。请在有 Docker
  的环境执行 `docker compose up --build` 做一次最终构建确认
  （预期 http://localhost:8000）。
- 无认证鉴权与多用户写冲突控制，定位为单事件演示；并发正确性依赖
  SQLite 事务/WAL/条件更新与进程内路由串行锁，未加业务级乐观锁版本号
  （提交体可携带 `base_submission_id` 之类的冲突令牌作为后续增强；
  当前策略为“两份记录都保留、最后入账为准”，旧草稿换发冲突已退回并
  提示重新核对）。
- 时间输入为文本框，未做前端日期控件与输入提示增强；错误信息以后端
  返回为准。
- 预测窗按单次掩星固定，未建模多事件/多目标星。
- SQLite 已对新连接启用 `journal_mode=WAL`，数据卷中会出现
  `occult.db-wal`/`occult.db-shm` 附属文件，备份时需一并包含或先
  正常停服 checkpoint。
