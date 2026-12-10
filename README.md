# 企业知识问答与费用核算 Agent 系统

面向企业内部制度查询与费用参考核算的全栈 AI Agent 系统，围绕**可运行、可评测、可观测、权限可控**的工程目标构建，解决传统 RAG 场景中常见的**无关条款误召回、引用伪造、越权信息泄露与大模型直接算账产生数值幻觉**等核心问题。

> **技术栈**：Python 3.13 · FastAPI · LangChain (`create_agent` + `Middleware` + `ToolStrategy`) · PostgreSQL 17 + `pgvector` + ParadeDB `pg_search` (BM25) · SQLAlchemy (Async) + Alembic · Vue 3 + TypeScript + Element Plus · Docker Compose + Nginx · Pytest (239 项) + Playwright E2E

---

## 核心架构与 Agent 执行链路

```mermaid
flowchart TD
    UI["Vue 3 工作台 (SSE 进度流 + 轮询回退 + 确认卡)"] -->|"/api/v1 + SSE (JWT + CSRF + 幂等键)"| API["FastAPI 路由层"]
    API -->|"入队 + PG NOTIFY"| DB[("PostgreSQL 17\npgvector + pg_search")]
    DB -->|"FOR UPDATE SKIP LOCKED"| WK["并发 Worker (Semaphore + 心跳 + 僵尸回收)"]

    WK --> MEM["分层记忆 (短期净化 + 权限绑定摘要 + 工作槽位 + 用户偏好)"]
    MEM --> RT{"两级意图路由\nL1 正则快路径 + L2 路由模型 (5s 超时降级)"}
    RT -->|"纯系统信息 / 本人资料"| SYS["服务端快照直出 (跳过初检)"]
    RT -->|"业务意图 + Query Rewrite"| RET["混合检索\nBM25 + pgvector → RRF → Rerank"]

    RET --> DYN["动态装配 (按意图绑定 Prompt 与工具集)"]
    DYN --> AGT["LangChain 受控 Agent 循环\n(MeteredMiddleware + ToolStrategy)"]
    AGT -->|"费用提议"| CARD["待确认条件卡 (Human-in-the-Loop)"]
    CARD -->|"用户确认 (revision 乐观锁)"| CALC["Decimal 确定性规则引擎"]
    AGT -->|"结构化 Answer (E1/E2 短编号)"| MAP["服务端原文映射与引用校验"]
    MAP --> VER["独立核验器 REVIEW_MODEL\n+ 最多 1 次定向自修正"]
    VER -->|"通过"| OUT["落库 + Span Trace + SSE 完结事件"]
    VER -->|"仍未通过"| REJ["拒答并给出明确原因"]
```

---

## 核心工程亮点

1. **模块化 Agent 编排与 Provider 抽象**
   - Agent 拆分为 `execution / middleware / orchestrator / registry / prompts / tools` 等独立模块；`providers/` 统一抽象 LLM / Rerank / Embedding，默认阿里云百炼 `qwen3.7-flash` + `gte-rerank-v2` + `text-embedding-v4`，并预留本地 OpenAI 兼容模型（Ollama / vLLM）与本地 HTTP Reranker。
   - 对话、路由、核验、摘要四个模型角色可在 `.env` 中独立切换；本地模型单价记 0，照常记录 Token 与耗时。

2. **两级意图路由与动态工具装配**
   - L1 正则快路径识别纯问候 / 系统信息（0 模型调用、0 检索）；L2 路由模型结构化输出意图并结合近两轮历史做指代消解与查询改写，5 秒超时或格式异常自动降级为安全的全量工具模式。
   - 系统信息始终由服务端生成，禁止模型自由发挥模型名称或权限说明；按意图仅绑定必要工具，缩小模型可调用面。

3. **BM25 + 向量混合检索与精排**
   - PostgreSQL 17 镜像注入 ParadeDB `pg_search`，标题路径与正文分字段建立 BM25 索引（标题 2.0 倍加权），配合 jieba + 停用词 + 企业业务词典分词。
   - BM25 与 `pgvector` 双路各召回 Top 20 → RRF 融合 Top 15 → Cross-Encoder 精排 Top 6；文档按段落 / 句子边界语义切分并保留父级上下文。
   - 两路召回均严格限定在当前授权、未删除、已就绪、有效期内且同一向量空间的片段。

4. **分层记忆与历史一致性**
   - 短期窗口自动跳过失败 / 取消 / 纯系统轮次；滚动摘要持久化 `dependent_version_ids` 与 `profile_revision`，**撤权、删文档或员工职级变更后摘要自动失效**。
   - 差旅与费用工作槽位统一注入；用户偏好（默认城市、回答风格）由用户自主管理，服务端拒绝写入任何制度、职级、费率或金额。

5. **人机确认 + 确定性计算 & 二阶段幻觉治理**
   - 覆盖差旅住宿 / 补贴及办公采购、培训报销、业务招待四类费用；服务端正则反查用户原文，阻断模型擅自补数，用户确认条件卡后由 `Decimal` 规则引擎结合数据库有效规则精确计算。
   - 模型仅选择本轮证据短编号（`E1/E2`），由服务端映射真实片段并回填原文；文档类结论须经独立核验器校验，未通过时最多一次定向自修正，仍不通过则拒答。

6. **并发调度、流式体验与可观测性**
   - Worker 采用 `FOR UPDATE SKIP LOCKED` 认领 + `asyncio.Semaphore` 有界并发 + `LISTEN/NOTIFY` 唤醒 + 心跳超时僵尸任务回收，支持多副本横向扩展。
   - `GET /api/v1/runs/{run_id}/events/stream` 推送阶段进度，支持 `Last-Event-ID` 断点续传；前端以 `fetch` + `ReadableStream` 携带内存令牌消费 SSE，断线自动回退轮询。
   - 所有 LLM / Rerank 调用（含路由、核验、摘要）接入 `UsageRecord` 预留结算账本与 `RunEvent` Span Trace，支持预算告警与自动暂停。

---

## 评测与回归验证结果

| 评测集 | 模型 / 环境 | 任务完成率 | 工具调用准确性 | 时延 P50 / P95 | 总估算成本 (CNY) |
| --- | --- | --- | --- | --- | --- |
| 固定知识问答（20 题） | `qwen3.7-flash` + `text-embedding-v4` | **20/20 (100.0%)** | **20/20 (100.0%)** | 4.381s / 9.341s | ¥0.028186（均值 ¥0.001409/题） |
| 综合费用与多条款引用（5 题） | `qwen3.7-flash` | **5/5 (100.0%)** | **5/5 (100.0%)** | 5.480s / 9.036s | ¥0.014413（均值 ¥0.002883/题） |
| 证据核验器对抗拦截（2 题） | 独立二阶段核验器 | **2/2 (100.0%)** | 100.0%（`EvidenceReview`） | — | 已纳入隔离账本 |
| 模型选型对照（10 题） | `qwen3.7-flash` vs `qwen3.7-plus` | 均 **10/10 (100%)** | — | 3.071s vs 4.280s (P50) | **Flash 降本 87.0%** |
| 后端全量自动化回归 | 隔离 PG17 + 真实 LangChain 图 + 离线假模型 | **239/239 (100.0%)** | 覆盖路由降级 / BM25 / 记忆失效 / 并发认领 / SSE | 零外网费用 | ¥0.00 |

> 真实模型评测数据基于 M6 基线；M7 新增能力已由离线回归覆盖，真机复测可通过下方 `--live` 命令执行。

---

## 界面展示

### 1. 条件确认卡与程序确定性预算核算
![预算核算与待确认卡](docs/assets/demo-budget.png)

### 2. 原文位置锚点与引用核对抽屉
![引用原文抽屉](docs/assets/demo-source.png)

---

## 快速开始（Docker Compose 一键部署）

### 1. 准备环境变量

```bash
# 首次运行生成随机数据库密码与 JWT 密钥（写入本地 .env）
python scripts/bootstrap_m0.py
```

参考 [.env.example](.env.example) 在 `.env` 中填入阿里云百炼 API Key 及模型配置（未填写的模型项使用代码内置默认值）：

```env
DASHSCOPE_API_KEY=your-api-key
DASHSCOPE_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1

# 角色化模型（默认全部 qwen3.7-flash，可独立切换）
CHAT_MODEL=qwen3.7-flash
ROUTER_MODEL=qwen3.7-flash
REVIEW_MODEL=qwen3.7-flash
SUMMARY_MODEL=qwen3.7-flash

# 精排（设为 false 则跳过云端精排）
RERANK_ENABLED=true
RERANK_MODEL=gte-rerank-v2

# 并发 Worker
MAX_CONCURRENT_RUNS=4
```

如需使用本地模型，将对应 `*_PROVIDER` 改为 `local_openai`（LLM）或 `local_http`（Rerank），并配置 `LOCAL_LLM_BASE_URL` / `LOCAL_RERANK_URL`。

### 2. 一键构建并启动全栈服务

```bash
docker compose --env-file .env -f infra/compose.yaml up -d --build --wait
```

启动完成后会自动依次拉起：
- `db`：PostgreSQL 17 + `pgvector` + `pg_search`（基于 `infra/db.Dockerfile` 构建）
- `init`：自动执行 `prepare-db` → `alembic upgrade head`（`0008_m7_upgrade`）→ 初始化演示账号与知识库
- `backend`：FastAPI + 文档解析 / 并发 Agent Worker（`http://127.0.0.1:8000`）
- `frontend`：Vue 3 生产构建 + Nginx 反向代理（`http://127.0.0.1:5173`）

### 3. 访问入口

- **Web 工作台**：`http://127.0.0.1:5173`
- **API 交互文档 (Swagger)**：`http://127.0.0.1:8000/docs`
- **健康检查**：`http://127.0.0.1:5173/health`
- **初始演示账号**：`admin`、`employee_li`（公共制度，S1）、`employee_wang`（公共+研发资料，S2），随机密码位于本机 `data/runtime/demo-credentials.json`（已忽略提交）。

停止容器（保留数据库数据卷）：

```bash
docker compose --env-file .env -f infra/compose.yaml down
```

---

## 本地开发、测试与评测复现

如仅启动数据库容器进行本地开发与测试：

```bash
docker compose --env-file .env -f infra/compose.yaml up -d --build --wait db
cd backend && uv run python -m app.cli prepare-db && uv run python -m app.cli migrate
```

### 代码检查与零费用自动化回归（239 项）

```bash
# 后端代码规范检查
cd backend
uv run ruff check app migrations tests

# 后端全量测试（随机隔离测试库 + 离线假模型，真实执行 LangChain 图，不产生 API 费用）
uv run pytest tests -q

# 前端类型检查与生产构建
cd ../frontend
npm ci
npm run build
```

### 真实模型评测（会产生少量百炼费用）

```bash
# 隔离库真实模型评测，自动在预算账本中预留并结算
python scripts/m6_evaluate.py --live --suite m6
python scripts/m6_evaluate.py --live --suite expenses

# 汇总四维指标报告
python scripts/eval_report.py
```

---

## 目录结构

```text
.
├── backend/
│   ├── Dockerfile                 # Python 3.13 + uv 生产镜像
│   ├── app/
│   │   ├── api/                   # REST + SSE 接口（认证/偏好/文档/会话/Trace/费用/审计）
│   │   ├── core/                  # 配置、数据库、安全、结构化日志/Telemetry、评测引擎
│   │   ├── services/
│   │   │   ├── agent/             # Agent 执行状态、计量中间件、编排、动态装配、Prompt、工具
│   │   │   ├── providers/         # LLM / Rerank / Embedding 抽象（DashScope + 本地模型）
│   │   │   ├── routing/           # 两级意图路由与查询改写
│   │   │   ├── retrieval/         # BM25 分词、混合检索与精排
│   │   │   ├── memory/            # 分层记忆、权限绑定摘要、用户偏好
│   │   │   ├── worker/            # SKIP LOCKED 并发 Worker
│   │   │   └── ...                # 文档解析、证据核验、确定性费用计算等
│   │   └── models.py              # SQLAlchemy ORM 模型
│   ├── migrations/versions/       # Alembic 迁移（0001_m1 ~ 0008_m7_upgrade）
│   └── tests/                     # 239 项后端自动化测试与显式真实评测套件
├── frontend/
│   ├── Dockerfile                 # Node 构建 + Nginx 多阶段镜像
│   ├── nginx.conf                 # /api 反向代理与 SPA 路由配置
│   ├── src/                       # Vue 3 + Pinia + Element Plus 工作台与管理后台
│   └── e2e/                       # Playwright 端到端浏览器自动化测试
├── infra/
│   ├── compose.yaml               # db + init + backend + frontend 全栈编排
│   ├── db.Dockerfile              # PG17 + pgvector + pg_search 数据库镜像
│   └── init/                      # 数据库扩展初始化 SQL
├── scripts/                       # 初始化、演示数据、真实模型评测与报告汇总脚本
├── data/                          # 虚构演示制度文档与固定评测用例集
└── output/knowledge_documents/    # 可直接上传体验的演示知识库文档
```
