# 航标巡检调度中心

接收巡检任务请求，分配可过期的航道巡检租约并核对完成回执与设备状态上报。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 航标登记 | `beacon` | 航标 | 航标编号、航标类型、安装位置 |
| 航段划分 | `waterway` | 航段 | 航段名称、起点坐标、终点坐标 |
| 巡检路线 | `route` | 巡检路线 | 路线名称、包含航段、巡检周期 |
| 巡检排期 | `schedule` | 巡检排期 | 计划日期、巡检路线、船员班组 |
| 船员档案 | `crew` | 船员 | 船员姓名、技术等级、证书编号 |
| 巡检报告 | `inspection` | 巡检报告 | 报告日期、巡检路线、巡检结果 |
| 维修记录 | `maintenance` | 维修记录 | 维修日期、维修内容、更换部件 |
| 故障上报 | `fault` | 故障上报 | 故障时间、故障现象、影响范围 |
| 备件管理 | `sparepart` | 备件 | 备件名称、规格型号、现有数量 |
| 气象记录 | `weather` | 气象记录 | 记录日期、风速风向、浪高等级 |
| 船舶轨迹 | `vessel` | 船舶轨迹 | 船舶名称、轨迹时间、途经航段 |
| 航行通告 | `notice` | 航行通告 | 通告编号、发布单位、发布时间 |
| 灯光检测 | `light` | 灯光检测 | 检测日期、光强读数、闪烁频率 |
| 电源状态 | `power` | 电源状态 | 航标编号、电池电压、太阳能板功率 |
| 信号测试 | `signal` | 信号测试 | 测试时间、信号频率、信号强度 |
| 浮标定位 | `position` | 浮标定位 | 浮标编号、当前经度、当前纬度 |
| 塔台巡检 | `tower` | 塔台巡检 | 塔台编号、结构评估、防腐状态 |
| 电池日志 | `battery` | 电池日志 | 电池编号、安装日期、预期寿命 |
| 太阳能板 | `panel` | 太阳能板 | 板体编号、额定功率、清洁日期 |
| 通信检查 | `commcheck` | 通信检查 | 检查时间、通信设备、信号质量 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 航行通告：新旧交接格式迁移与航次签收（H41 / X2 / V71 专项）

`notice` 模块在通用台账之上增加了一条完整的交接签收链路，领域逻辑集中在
`backend/app/services/notice_flow.py`，路由在 `backend/app/routers/notice_flow.py`，
前端入口是航行通告页内的 `frontend/src/views/NoticeFlowPanel.vue`
（路由 `/notice`，带 `data-testid="notice-flow-panel"`）。

核心规则：

1. **固定列 CSV 分批导入**：旧列格式没有「辖段」「签发依据」两列，导入后范围一律为
   `未知`，旧文件里不存在的航段/依据绝不会被当成真实适用范围；新格式按表头识别
   辖段与签发依据。同一原编号重复交付（重传旧档）幂等，只追加重传历史，不新建
   版本/回执、不重发签收。
2. **原编号与发布历史可追溯**：档案以 `通告原编号`（如 H41）为主键，版本链与
   append-only 历史永久保留，补录更正只新增版本。
3. **交接档案回执与受理闸门**：每次交付/迁移生成回执（`RCV-xxxx`），回执经
   `受理` 后，含真实辖段（如 `X2`）的新版 H41 才成为签收依据。
4. **航次签收闸门**：`V71` 签收 H41 必须同时满足：新版 H41 限制 `X2` 且回执
   `已受理`、V71 船舶轨迹途经 `X2`（凭回执确认范围，证据字段
   `scope.evidence_receipt_no`）。
5. **待核预约先占时段**：旧档缺航段而船员同时提签时，只发一张 `APT-xxxx`
   待核预约并自动安排补核时段（默认取通告时段内首个 30 分钟槽，H41 的
   `08:00-10:00` → `08:00-08:30`），排班结论 `decision=occupy_slot_first`、
   `can_schedule_first=true`；预约先占时段不等于放行签收，签收仍等受理。
6. **迁移去重与待办同步**：迁移历史签收时，同一（通告原编号, 船次）已有
   `已签收` 记录的重复提交只保留原签收；批次内重复同样去重；结果写入
   船次待办（`SIGN-/VERIFY-/MIG-` 前缀待办）。
7. **旧入口可回溯**：`GET /api/notice-flow/old-entry/H41` 同时返回原档
   （含原始 CSV 行与 08:00–10:00 时段）、签收时快照的「当时采用版本」和
   「已经受理的回执」。

主要接口（均返回 JSON，写操作响应含 `ok/message`）：

| 方法与路径 | 用途 |
| --- | --- |
| `POST /api/notice/import-csv`（或 `/api/notice-flow/import-csv`） | 导入 CSV：`{csv, format:auto|old-fixed-csv|new-scope-basis, workstation, migrate}`；也接受 `text/csv` 原始报文与 `POST /api/notice-flow/import-file` multipart 上传 |
| `GET /api/notice-flow/archives/{H41}` | 原档、版本链、回执、签收、预约、范围状态 |
| `GET /api/notice-flow/old-entry/{H41}` | 旧入口视图：原档 + 当时采用版本 + 已受理回执 |
| `POST /api/notice-flow/corrections` | 新格式补录/更正（`{original_no, segments:["X2"], basis, correction_target}`），生成回执 |
| `POST /api/notice-flow/receipts/{RCV}/accept` | 受理交接回执（受理后才开放签收） |
| `POST /api/notice-flow/voyages` / `GET /api/notice-flow/voyages/{V71}` | 登记船次轨迹途经航段 |
| `GET /api/notice-flow/signability?original_no=H41&voyage_no=V71` | 签收资格与逐项闸门 |
| `POST /api/notice-flow/concurrent-submit` | 「补录 X2 + 船员提签」原子组合提交，返回唯一待核预约与排班结论 |
| `GET /api/notice-flow/scheduling-check?...` | 查询待核能否先排班 |
| `POST /api/notice-flow/signoffs` / `POST /api/notice-flow/signoffs/{SIGN}/confirm` | 船员提签 / 受理后确认签收（重复提交幂等） |
| `POST /api/notice-flow/appointments` | 值班员安排/调整补核时段 |
| `GET /api/notice-flow/todos?voyage_no=V71` | 船次待办 |
| `POST /api/notice-flow/migrate` | 迁移历史签收记录（重复已确认船次保留原签收，同步待办） |
| `POST /api/notice-flow/migrate-notices` | 迁移旧通告档案到新格式容器（缺失辖段/依据保持为空） |
| `POST /api/notice-flow/demo/scenario` | 服务端一键跑通 H41/X2/V71 全剧本并返回逐步 trace |

不启动服务也可以用 CLI 验收同一领域引擎：

```bash
cd backend
.venv/bin/python scripts/notice_flow_cli.py scenario
.venv/bin/python scripts/notice_flow_cli.py import /path/to/old_h41.csv
.venv/bin/python scripts/notice_flow_cli.py old-entry H41
```

独立 HTTP 剧本验收脚本（57 项断言，覆盖上述全部规则）位于仓外验收目录
`/tmp/notice_verify/verify_http.py`，启动后端后执行
`python3 /tmp/notice_verify/verify_http.py http://127.0.0.1:8000`。

