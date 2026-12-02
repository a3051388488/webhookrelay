# Webhook Relay

[![CI](https://github.com/a3051388488/webhook-relay/actions/workflows/ci.yml/badge.svg)](https://github.com/a3051388488/webhook-relay/actions)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![License](https://img.shields.io/badge/license-MIT-green)

接收第三方 Webhook，完成 HMAC 签名校验、幂等去重、多目标扇出与可靠投递，并提供完整的投递审计、死信重投与运行指标。

适用于需要统一接入多个上游 Webhook、再转发到内部多个服务的场景。

---

## 特性

| 能力 | 说明 |
|---|---|
| 签名校验 | HMAC-SHA256 对原始字节签名，时间戳窗口防重放 |
| 幂等去重 | 业务幂等键 + 数据库唯一约束，并发下不重复扇出 |
| 异步投递 | 接收端只落库并立即返回 `202`，与下游彻底解耦 |
| 可靠重试 | 指数退避 + 抖动；区分可重试与不可重试错误 |
| 死信队列 | 重试耗尽进入死信，支持查询与手动重投 |
| 崩溃恢复 | 基于租约（lease）的僵死任务自动回收 |
| 投递审计 | 每次尝试的状态码、耗时、响应片段均可追溯 |
| 可观测性 | Prometheus 指标、JSON 结构化日志、存活/就绪探针 |
| 多租户隔离 | 每个 source 独立的签名密钥与转发目标列表 |

---

## 架构

```
上游平台                     API 进程
   │                          │
   │  POST /in/{slug}         │  1. 校验 HMAC 签名与时间戳
   ├─────────────────────────►│  2. 幂等键去重（唯一索引兜底）
   │  X-Webhook-Signature     │  3. 写入 events + deliveries
   │                          │  4. 立即返回 202，不等待下游
   │                          ▼
   │                     ┌─────────┐
   │                     │  数据库  │  充当任务队列
   │                     └────┬────┘
   │                          │
   │                     Worker 进程
   │                          │  5. 认领到期任务（行锁 / 条件更新）
   │                          │  6. 携带签名转发
   │                          │  7. 成功 / 退避重试 / 死信
   ▼                          ▼
下游 A / B / C  ◄────────────┘
```

核心设计：**接收与投递分离**。上游通常只等待 5–20 秒，超时即重推；若同步转发，下游故障会直接导致上游超时，进而放大流量形成雪崩。因此接收端仅做持久化并立刻返回，投递由 worker 异步完成。

投递状态机：

```
pending ──认领──► delivering ──2xx──► succeeded
   ▲                    │
   └──可重试，退避到期───┤
                        └──不可重试 / 次数耗尽──► dead ──replay──► pending
```

---

## 技术栈

| 组件 | 选型 |
|---|---|
| Web 框架 | FastAPI + Uvicorn |
| ORM / 迁移 | SQLAlchemy 2.0 + Alembic |
| 数据库 | PostgreSQL（生产）/ SQLite（开发） |
| HTTP 客户端 | httpx |
| 指标 | prometheus-client |
| 部署 | Docker Compose + Caddy（自动 HTTPS） |

---

## 快速开始

### 环境要求

- Python 3.11+
- 可选：Docker（用于生产部署或 PostgreSQL）

### 安装

```bash
python -m venv .venv
```

```powershell
# Windows
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

```bash
# macOS / Linux
./.venv/bin/python -m pip install -r requirements-dev.txt
```

> 若 Windows 上 `Activate.ps1` 被执行策略拦截，无需激活虚拟环境，
> 直接使用 `.\.venv\Scripts\python.exe` 调用即可。

### 启动

需要两个进程：

```powershell
# 终端 1：API
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload

# 终端 2：投递 worker
.\.venv\Scripts\python.exe -m app.worker
```

接口文档：<http://127.0.0.1:8000/docs>

### 验证

```powershell
# 1. 创建接收端，secret 仅在创建时返回一次
$body = @{ slug = "demo" } | ConvertTo-Json -Compress
$src = Invoke-RestMethod -Method Post http://127.0.0.1:8000/api/sources `
  -ContentType application/json -Body $body

# 2. 配置转发目标
$body = @{ url = "https://example.com/hook" } | ConvertTo-Json -Compress
Invoke-RestMethod -Method Post "http://127.0.0.1:8000/api/sources/demo/destinations" `
  -ContentType application/json -Body $body

# 3. 发送一条签名 Webhook
.\.venv\Scripts\python.exe scripts\send_signed_webhook.py --slug demo --secret $src.secret

# 4. 查看投递结果
Invoke-RestMethod http://127.0.0.1:8000/api/deliveries
```

### 本地联调：把下游指向本机

转发目标默认禁止 `127.0.0.1` 与内网地址（SSRF 防护）。本地联调时开启开关，
并使用内置接收器打印收到的请求：

```powershell
# 终端 0：本地接收器
.\.venv\Scripts\python.exe scripts\echo_server.py

# 终端 1：API（仅此项需要开关）
$env:ALLOW_PRIVATE_DESTINATIONS=1
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

此时转发目标可配置为 `http://127.0.0.1:9000/hook`。

> `ALLOW_PRIVATE_DESTINATIONS` 仅用于本地开发，生产环境必须关闭。

---

## 配置

全部通过环境变量配置，完整示例见 [`.env.example`](.env.example)。

| 变量 | 默认值 | 说明 |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./relay.db` | 数据库连接串 |
| `API_KEYS` | 空 | 管理接口密钥，逗号分隔；为空则不校验（仅开发） |
| `ENVIRONMENT` | `development` | `production` 时关闭 `/docs` |
| `AUTO_CREATE_SCHEMA` | `1` | 生产应设为 `0`，改用 Alembic |
| `ALLOW_PRIVATE_DESTINATIONS` | `0` | 允许转发到内网地址（仅开发） |
| `INGEST_RATE_LIMIT_PER_MINUTE` | `0` | 每个来源每分钟接收上限，0 为不限 |
| `MAX_BODY_BYTES` | `1048576` | 单条请求体大小上限 |
| `REPLAY_TOLERANCE_SECONDS` | `300` | 签名时间戳允许偏差 |
| `MAX_ATTEMPTS` | `8` | 单条投递最大尝试次数 |
| `BACKOFF_BASE_SECONDS` | `2` | 退避基数 |
| `BACKOFF_CAP_SECONDS` | `3600` | 退避上限 |
| `HTTP_TIMEOUT_SECONDS` | `10` | 调用下游超时 |
| `LEASE_SECONDS` | `300` | 任务认领租约，需明显大于 HTTP 超时 |
| `POLL_INTERVAL_SECONDS` | `1` | 空闲时轮询间隔 |
| `DEAD_LETTER_ALERT_THRESHOLD` | `10` | 死信数量告警阈值 |
| `LOG_JSON` | `0` | 输出 JSON 结构化日志 |
| `ENABLE_METRICS` | `1` | 是否暴露 `/metrics` |

---

## API

### 接收端

| 方法 | 路径 | 说明 |
|---|---|---|
| `POST` | `/in/{slug}` | 接收 Webhook |

响应码：

| 状态 | 含义 |
|---|---|
| `202` | 已接收，投递任务已创建 |
| `200` | 幂等命中，重复请求 |
| `401` | 签名校验失败 |
| `404` | 接收端不存在或已停用 |
| `413` | 请求体超限 |
| `429` | 触发限流，含 `Retry-After` |

### 管理接口

除 `/in/{slug}` 外均需 `X-API-Key` 请求头（配置 `API_KEYS` 时）。

| 方法 | 路径 | 说明 |
|---|---|---|
| `POST` | `/api/sources` | 创建接收端，返回 secret |
| `GET` | `/api/sources` | 接收端列表 |
| `POST` | `/api/sources/{slug}/rotate-secret` | 轮换签名密钥 |
| `POST` | `/api/sources/{slug}/destinations` | 添加转发目标 |
| `DELETE` | `/api/sources/{slug}/destinations/{id}` | 停用转发目标 |
| `GET` | `/api/events` | 事件列表 |
| `GET` | `/api/deliveries` | 投递列表，支持 `?status=` 过滤 |
| `GET` | `/api/deliveries/{id}` | 投递详情与全部尝试记录 |
| `POST` | `/api/deliveries/{id}/replay` | 死信重投 |
| `GET` | `/api/stats` | 聚合统计 |

### 运维接口

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/healthz` | 存活探针，不访问数据库 |
| `GET` | `/readyz` | 就绪探针，检查数据库连通性 |
| `GET` | `/metrics` | Prometheus 指标 |

### 签名格式

转发给下游时使用同一套签名规则，下游可独立校验：

```
signature = "sha256=" + HMAC_SHA256(secret, f"{timestamp}." + raw_body)
```

| 请求头 | 说明 |
|---|---|
| `X-Webhook-Signature` | 签名值 |
| `X-Webhook-Timestamp` | Unix 秒级时间戳 |
| `X-Event-Id` | 事件 ID，同一事件的所有投递共享 |
| `X-Delivery-Id` | 投递 ID，用于下游做幂等去重 |
| `X-Attempt` | 第几次尝试 |

---

## 测试

```bash
pytest -q
```

73 个用例，覆盖签名校验、幂等、重试策略、投递状态机、租约回收、鉴权、限流与指标。

---

## 压测

```powershell
# 前置：API 开启 ALLOW_PRIVATE_DESTINATIONS，worker 已启动
.\.venv\Scripts\python.exe scripts\load_test.py --events 1000 --concurrency 20
```

脚本自带计数接收器，按 `X-Delivery-Id` 核对下游实收次数，验证**零丢失、零重复**。

本机实测（Windows / Python 3.13 / SQLite / 2 workers）：

| 指标 | 数值 |
|---|---|
| 接收吞吐 | 238 req/s（p50 22.5 ms，p95 207 ms） |
| 正确性 | 4000 条事件，零丢失、零重复、零重试 |

完整的测试方法、优化前后对比与瓶颈分析见 [压测报告](docs/load-test-report.md)。

---

## 部署

生产部署使用 PostgreSQL + Alembic + Caddy：

```bash
cp .env.production.example .env   # 填写数据库密码与 API Key
docker compose -f docker-compose.prod.yml up -d --build
```

启动顺序由 compose 编排：`db` 就绪 → `migrate`（`alembic upgrade head`）→ `api` / `worker`。

完整的服务器配置、验证步骤与上线检查清单见 [deploy/README.md](deploy/README.md)。

---

## 设计取舍

| 决策 | 理由 |
|---|---|
| 接收端立即返回 202 | 上游超时会重推，同步转发会把下游故障放大为流量雪崩 |
| 幂等依赖唯一索引而非先查后插 | 先查后插在并发下存在写窗口，必然双写 |
| 4xx 不重试，5xx 与网络错误重试 | 客户端错误重试无意义，只会浪费资源 |
| 退避加入抖动 | 故障恢复瞬间避免所有任务同时冲击下游，形成二次雪崩 |
| 数据库作为队列 | 任务与事件同库，可在同一事务内保证原子性；量级足够时无需引入 MQ |
| 同步数据库操作放入线程池 | 阻塞事件循环会导致整个进程无响应，压测中吞吐相差 3.4 倍 |
| 认领使用行锁（Postgres）/ 条件更新（SQLite） | 保证多 worker 并发下同一条任务只被投递一次 |

---

## 已知限制

- **密钥明文存储**：HMAC 校验需要原始密钥，无法哈希；生产环境应改用 KMS 或外部密钥管理服务。
- **限流为进程内实现**：多副本部署时各自计数，精确限流需引入 Redis。
- **SQLite 存在写锁竞争**：数据量增长后吞吐明显下降，生产环境应使用 PostgreSQL。
- **请求体先读入内存再校验大小**：超大请求仍会占用内存。
- **无分布式追踪**：仅有 request_id 与结构化日志。
- **单机部署**：实例故障需依赖数据库备份恢复。

---

## 目录结构

```
webhook-relay/
├── app/
│   ├── main.py           # 应用工厂、中间件、运维接口
│   ├── api_ingest.py     # POST /in/{slug}
│   ├── api_admin.py      # 管理接口
│   ├── worker.py         # 认领、租约回收、投递
│   ├── delivery.py       # 单次 HTTP 投递
│   ├── retry.py          # 重试策略
│   ├── security.py       # HMAC 签名
│   ├── auth.py           # API Key 鉴权
│   ├── ratelimit.py      # 限流
│   ├── metrics.py        # Prometheus 指标
│   ├── logging_setup.py  # 结构化日志
│   ├── models.py         # 数据模型
│   ├── db.py             # 数据库连接与 SQLite 调优
│   └── config.py         # 环境变量配置
├── alembic/              # 数据库迁移
├── scripts/              # 签名发送、本地接收器、压测
├── tests/                # 73 个用例
├── deploy/               # 部署文档与 Caddy 配置
├── docs/                 # 压测报告、学习路线、面试清单
├── Dockerfile
├── docker-compose.yml         # 本地开发
├── docker-compose.prod.yml    # 生产环境
└── requirements.txt
```

---

## 相关文档

| 文档 | 内容 |
|---|---|
| [docs/load-test-report.md](docs/load-test-report.md) | 压测方法与瓶颈分析 |
| [deploy/README.md](deploy/README.md) | 部署步骤与上线清单 |


---

## License

[MIT](LICENSE)
