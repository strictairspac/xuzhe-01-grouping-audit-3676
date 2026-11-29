# 澄文博运·展品护箱费用核销

基础设施 / 数据库 · 多维 SQL 分组集与账单勾稽 · 小型纯后端服务

澄文博运的 8 人展运结算组负责馆际借展和撤展。上游交付出库护箱单与承运账单，结算组核对基础箱费和保全附加费，下游财务据差异单冻结或放行结算。原先靠多张透视表，容易把未标注保全类别当作汇总、漏掉只有账单的项目，以及在逐线路和逐类别对账时重复算合计。

## 模块

1. 出库护箱清册
2. 承运账单录入
3. 线路与分类核销
4. 差异交付单

## 分卷接收与自动核销（dossier）

护箱清册与承运账单按卷分送、各自从第 1 卷编号、允许乱序到达。子系统位于
`backend/src/dossier/`，状态写入独立 SQLite（路径由环境变量 `DOSSIER_DB_PATH`
指定，默认 `/tmp/dossier_reconciliation.sqlite3`），与主 PostgreSQL 解耦。

规则与对应实现：

| 规则 | 落地方式 |
|---|---|
| 开批时两边各报应到卷数与记录总数 | `POST /api/dossier/batches`，申报存 `dossier_batches.declared` |
| 缺卷、条数对不上、同边跨卷重号则整批不核销 | `domain.run_gate`，仅在两边卷数齐全时触发，失败置 `rejected` 且无差异单 |
| 每卷收下即给回执 | 卷与回执在同一事务落库，回执含 `accepted/duplicate/rejected` 结局 |
| 同卷重试不新增 | 规范化 SHA-256 内容哈希相同则回原回执，不写新行 |
| 同边同卷号换内容拒收 | 哈希不同即拒收并留拒收回执，原卷内容不动；库内唯一索引兜底并发 |
| 齐全且核对无误自动核销 | 末卷事务内重放 `finalize_if_ready`，全外连接勾稽 |
| 中断恢复不重送、只出一份差异单 | 状态全部落库；`POST .../recover` 重放即可，报告以 `batch_id` 为主键 |
| 差异单可回溯原卷 | 每条差异带两边来源卷号，报告附 `used_volumes`（卷号、回执、哈希、条数） |

差异条目分四类：`matched`、`amount_mismatch`、`manifest_only`、`carrier_only`，
金额为整数分，附净额差与分类计数。

接口（沿用 viewer/operator/admin 鉴权，写操作需 operator 以上）：

- `POST /api/dossier/batches` 开批
- `POST /api/dossier/batches/{id}/volumes` 送卷（乱序、可重试）
- `GET  /api/dossier/batches/{id}` 批次状态与拒收原因
- `GET  /api/dossier/batches/{id}/receipts` 回执历史
- `POST /api/dossier/batches/{id}/recover` 中断恢复
- `GET  /api/dossier/batches/{id}/report` 唯一差异单

无需数据库服务即可跑测试与演示：

```bash
cd backend
python -m unittest discover -s tests -v
python -m scripts.dossier_demo   # 含跨进程崩溃恢复与各类拒收场景
```

## 核心机制

PostgreSQL 用 GROUPING SETS 一次计算明细、线路、类别和全批金额，用 GROUPING 位掩码区分真实空类别与汇总层。Python 核对整数分差额、单边记录及待补类。

金额为人民币分，按箱计基本费，保全费按每箱每满或不足 30 分钟进位，不含税。类别未知时暂计基本费且标记待补。

## 启动

```bash
cp .env.example .env
docker compose up --build -d --wait
docker compose exec -T backend python -m scripts.seed_demo
```

API 网关 `http://127.0.0.1:18470`。直接后端端口为 `19470`，数据库端口为 `17970`。
查看 `/health`、`/api/profile` 和 `/openapi.json`。各端口默认仅监听本地回环地址。

| 服务 | 职责 |
|---|---|
| gateway | NGINX API 反向代理 |
| backend | Python 3.11、FastAPI、Pydantic、SQLAlchemy |
| worker | SQL 持久队列、业务执行和运行证据 |
| db | PostgreSQL 16 / 输入、任务、证据和审计 |
| redis | Worker 心跳与依赖健康 |

## 演示权限

三个账户共用本地演示密码 `Xuzhe-lab-2026`。关闭 `SEED_DEMO` 后启动时跳过演示种子。
如需接入其他客户端，使用实际配置覆盖示例签名密钥及数据库口令。

| 账户 | 能力 |
|---|---|
| `viewer@demo.local` | 读取输入、任务和下载已完成证据 |
| `operator@demo.local` | 读取并提交输入和执行任务 |
| `admin@demo.local` | 以上权限及读取审计记录 |

## 业务交班剧本

1. 访问 `http://127.0.0.1:18470/health`，确认数据库与 worker 就绪。
2. POST `/api/auth/login` 取得操作员 JWT。随后的鉴权请求使用 `Authorization: Bearer <access_token>`。
3. GET `/api/batches` 获取交班样本 ID，再 GET `/api/batches/{id}` 读取输入和校验和。
4. POST `/api/batches` 保存这次交班快照，请求示例如下。
5. POST `/api/runs` 携带 `{"input_id":"<新批次 ID>"}` 创建后台执行。
6. GET `/api/runs/{id}` 直到状态为 `succeeded`，检查证据。
7. GET `/api/runs/{id}/export` 下载 JSON。管理员可以从 `/api/audit` 查到创建、排队和完成记录。

```json
{
  "label": "交班验证",
  "data": {
    "packages": [
      {
        "package_id": "BOX-GLASS-13",
        "route": "EAST",
        "care": "humidity",
        "crates": 2,
        "base_cents_per_crate": 1300,
        "controlled_minutes": 31
      },
      {
        "package_id": "BOX-INK-27",
        "route": "EAST",
        "care": "humidity",
        "crates": 1,
        "base_cents_per_crate": 600,
        "controlled_minutes": 30
      },
      {
        "package_id": "BOX-COIN-04",
        "route": "EAST",
        "care": null,
        "crates": 1,
        "base_cents_per_crate": 900,
        "controlled_minutes": 0
      },
      {
        "package_id": "BOX-BRONZE-11",
        "route": "WEST",
        "care": "shock",
        "crates": 1,
        "base_cents_per_crate": 1500,
        "controlled_minutes": 60
      }
    ],
    "invoice_lines": [
      {
        "line_id": "INV-041",
        "route": "EAST",
        "care": "humidity",
        "billed_cents": 4600
      },
      {
        "line_id": "INV-042",
        "route": "EAST",
        "care": null,
        "billed_cents": 900
      },
      {
        "line_id": "INV-043",
        "route": "SOUTH",
        "care": "dry",
        "billed_cents": 700
      }
    ]
  }
}
```

## 目录与配置

- `backend/src/domain/` 包含业务规格、输入、样本和机制实现。
- `backend/src/routes/`、`services/`、`repositories/` 对应接口、执行和存取。
- `backend/src/models.py` 定义用户、批次、任务、运行证据与审计表。
- `backend/src/constants.py` 和 OpenAPI 定义角色与运行状态。任务状态依次为 queued、running、succeeded 或 failed。
- `.env.example` 包含回环端口、数据库驱动、Redis 地址、JWT 与 seed 配置。
- 开发时可以用 `docker compose up -d --build backend worker` 单独迭代 Python 服务。BI 或其他下游可读取导出的 JSON。
- 停止并清除本次演示数据使用 `docker compose down -v --remove-orphans`。

## 许可证

本批项目使用 MIT License，见 LICENSE。
