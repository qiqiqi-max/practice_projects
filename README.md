# Smart Data Querying Agent

这是我**独立设计并开发**的电商智能问数工作台。运营人员可以用中文查询订单数据、比较各大区的销售表现，并在同一次分析中补充时间、调整指标或更换地区。

我设计了教学数仓和指标口径，用 LangGraph 编排混合检索、SQL 生成、校验与纠错流程，并完成了 FastAPI 后端、React 前端和自动化评测。工作台同时展示指标公式、日期范围和实际执行的 SQL，方便用户核对每个数字的计算依据。

<div align="center">

![Python](https://img.shields.io/badge/Python-3.14-3776AB.svg?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-005571.svg?logo=fastapi&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-Agentic%20Workflow-1C3C3C.svg)
![React](https://img.shields.io/badge/React-61DAFB.svg?logo=react&logoColor=000)
![MySQL](https://img.shields.io/badge/MySQL-4479A1.svg?logo=mysql&logoColor=white)
![Qdrant](https://img.shields.io/badge/Qdrant-FF6F61.svg)
![Elasticsearch](https://img.shields.io/badge/Elasticsearch-005571.svg?logo=elasticsearch&logoColor=white)

</div>

## 界面预览

### 桌面端

输入“统计 2025 年第一季度各大区的 GMV，按 GMV 从高到低排序”，工作台会显示各大区的销售额。点击「数据报表」可核对每行数据，切换到「执行 SQL」可查看查询语句。

![桌面端查询结果，华东以 107,373 元位列第一，华南、华北、西南和华中依次排列](docs/images/workbench-region-gmv.png)

<details>
<summary>查看同一查询的数据报表和导出入口</summary>

![数据报表展示五个大区的 GMV，支持筛选、排序、复制及导出 Excel 和 CSV](docs/images/workbench-region-report.png)

</details>

### 移动端

可以从示例开始提问，也可以直接输入“最近华东销售情况如何”。工作台会保留地区，并提供时间和指标选项。选好后仍可编辑，再提交补充。

<p align="center">
  <img src="docs/images/workbench-mobile-examples.png" alt="移动端首页，提供交易、品类、会员和区域销售四类示例" width="42%">
  <img src="docs/images/workbench-mobile-clarification.png" alt="移动端追问，已保留华东，用户选中上个月和销售额，等待提交" width="42%">
</p>

以上截图来自当前前端的离线演示。查询结果与追问由项目工作流基于[教学数据](sql/dw.sql)生成，历史列表和请求耗时仅用于界面展示。

## 从一句模糊的问题开始

同一个问题也可以直接用文字补充，并在回答时修改之前的条件。

| 对话 | 系统如何处理 |
| --- | --- |
| 「最近华东销售情况如何」 | 保留华东，追问时间段和销售指标。 |
| 「2025 年第一季度销售额，地区改成华北」 | 将地区更新为华北，按第一季度汇总销售额，得到 **41,099.50 元**。 |

收到销售追问时，可以点选常用时间和指标，也可以直接输入条件。选项会填入输入框，确认后再提交。若先补充时间，系统下一轮只追问缺少的指标。参见[信息检查与追问](docs/query-answerability.md)。

## 查询如何执行

FastAPI 接收问题，LangGraph 先核对指标目录和数仓字段，再根据问题选择处理方式。

- **信息不足**时，系统请用户补充条件或确认公式。若数据源缺少必要字段，系统说明缺口并停止查询。
- **明确的订单问题**优先使用指标模板，按已发布的公式生成 SQL。支持销售额（GMV）、订单数、销量和客单价（AOV），可按大区、省份、品牌或品类分析。
- **需要模型理解的复杂问题**会在确认可查后进入检索流程。系统并行检索字段、取值和指标，筛选上下文后由模型生成 SQL。字段与指标通过 Qdrant 检索，取值默认使用本地索引，也可接入 Elasticsearch。

执行前，系统通过 `sqlglot` 检查单条只读查询、字段、指标公式和表关联，并使用 MySQL `EXPLAIN` 检查执行计划。模型生成的 SQL 校验失败后默认最多修正两次，每次重新校验。模板校验失败则直接停止。详见[系统架构图](docs/images/smart-data-querying-agent-system-architecture.svg)。

## 工作台与管理台

- [订单分析](docs/order-analysis.md)支持同比、环比和多指标排序。可从左侧历史打开结果继续分析，查看指标公式与日期范围，或将结果加入收藏看板。
- 工作台通过 SSE 展示查询进度，支持停止查询。报表可筛选、排序、分页和导出，结果截断时会提示。窄屏下使用单栏布局。
- 默认连接 MySQL 数仓，也可选择只读 SQLite 订单快照。快照仅支持明确的订单模板查询。
- [后台管理台](docs/admin-console.md)位于 `/#/admin`，可配置数据源、维护指标、审核 SQL 示例和查看查询耗时及操作审计。知识库支持[候选构建、发布和回滚](docs/knowledge-release.md)。
- [企业问数试点](docs/enterprise-pilot.md)支持 OIDC 登录，按账号和部门授权的大区查询 GMV 与订单数。

## 如何验证查询结果

安装后端依赖后，在仓库根目录执行以下命令。两组评测均使用教学数据，以下命令不会调用模型。

| 评测 | 命令 | 检查内容 |
| --- | --- | --- |
| 订单模板 | `uv run --no-sync python -m app.scripts.metric_benchmark` | 196 道题覆盖 7 个时间段、4 个指标和 7 种范围组合，逐题与参考 SQL 的结果对照。 |
| 问题澄清 | `uv run --no-sync python -m app.scripts.clarification_benchmark --offline` | 40 个场景覆盖口语表达、时间、指标、计算口径、缺失数据和多轮补充。需要模型的场景单列为跳过。 |

跳过的场景不计入通过数。另有 24 道基础题用于完整 API 评测，运行方式和耗时统计见[问数评测与耗时](docs/query-evaluation.md)。

## 技术栈

| 模块 | 技术 | 作用 |
| --- | --- | --- |
| 智能体编排 | `LangGraph` | 组织多阶段问数流程 |
| 后端接口 | `FastAPI` | 提供问数 API 和生命周期管理 |
| 流式协议 | `SSE` | 推送执行进度和结果 |
| 元数据存储 | `MySQL` / `SQLAlchemy` | 保存表、字段、指标等结构化信息 |
| 查询历史 | `MySQL` | 保存问题、状态、摘要、结果和错误信息 |
| SQL 安全 | `sqlglot` + `EXPLAIN` | 限制只读查询并在执行前校验 |
| 向量检索 | `Qdrant` | 本地模式使用嵌入式存储，外部模式连接 Qdrant 服务 |
| 字段值检索 | 本地索引 / `Elasticsearch` | 本地模式无需额外服务，外部模式支持 Elasticsearch |
| 本地 Embedding | `PyTorch` / `Transformers` | 加载 BGE 模型生成 1024 维向量 |
| 前端 | `React` / `Vite` / `Tailwind CSS` | 提供两栏工作台、移动端抽屉和结果展示 |
| 依赖管理 | `uv` / `pnpm` | 管理后端和前端依赖 |

## 项目结构

```text
smart-data-querying-agent/
├── app/                  # 后端业务代码、智能体、接口、服务和仓储
├── conf/                 # app_config.yaml、meta_config.yaml
├── docs/                 # 项目截图和架构图
├── frontend/             # React + Vite + Tailwind CSS 前端
├── prompts/              # SQL 生成、修正和过滤模板
├── sql/                  # meta 和 dw 数据库初始化脚本
├── models/               # 本地 BGE 模型目录（不提交到仓库）
├── main.py               # FastAPI 应用入口
└── pyproject.toml        # Python 依赖和工具配置
```

## 本地运行

项目默认使用完整 API 模式和本地原生模式，所有组件都直接运行在本机，不依赖容器环境。真实数据来自本地 MySQL，字段和指标向量写入本地嵌入式 Qdrant，字段取值写入本地索引文件，Embedding 直接加载本地 BGE 模型，大模型使用兼容 OpenAI 的 API。`SMART_DATA_QUERYING_AGENT_DEMO_MODE` 默认保持关闭；只有显式设置为 `true` 才会进入演示链路。

### API 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/query` | 提交自然语言问题，返回 SSE 流 |
| `GET` | `/api/query/history` | 获取最近查询摘要，不包含 `result` 和 `sql` |
| `GET` | `/api/query/history/{history_id}` | 按需获取结果和 SQL；记录不存在时返回 404 |
| `DELETE` | `/api/query/history/{history_id}` | 删除单条查询历史 |

完整模式下，外部服务或本地索引缺失会返回明确错误，不会静默生成演示结果。

### 1. 准备环境

- Python `>= 3.14`
- `uv`
- Node.js
- `pnpm`
- 本地 BGE 模型文件（默认路径为 `models/bge-large-zh-v1.5`）

### 2. 克隆项目

```bash
git clone https://github.com/qiqiqi-max/smart-data-querying-agent.git
cd smart-data-querying-agent
```

### 3. 安装后端依赖

```bash
uv sync
```

### 4. 准备本地数据库

先把 [sql/meta.sql](sql/meta.sql) 和 [sql/dw.sql](sql/dw.sql) 导入本地 MySQL。脚本会创建 `meta`、`dw` 两个库和项目专属账号。示例凭据仅用于本机教学环境，请使用有建库和授权权限的账号执行以下命令。

```bash
mysql -u root -p < sql/meta.sql
mysql -u root -p < sql/dw.sql
```

也可以在 Navicat 中连接本机 MySQL 后依次运行这两个 SQL 文件。

复制 `.env.example` 为 `.env`，确认以下配置保持为本地完整模式：

```env
SMART_DATA_QUERYING_AGENT_DEMO_MODE=false
SMART_DATA_QUERYING_AGENT_LOCAL_MODE=true
EMBEDDING_MODEL_PATH=models/bge-large-zh-v1.5
```

项目仓库不会提交体积较大的模型文件。可以从 [BAAI/bge-large-zh-v1.5](https://huggingface.co/BAAI/bge-large-zh-v1.5) 下载后放到 `EMBEDDING_MODEL_PATH` 指定的目录。

### 5. 构建本地知识库

```bash
uv run python -m app.scripts.build_meta_knowledge -c conf/meta_config.yaml
```

这一步从 `dw` 读取真实表结构和字段值，初始化 `meta`、`.local-data/qdrant` 和 `.local-data/value_index.json`。首次备好后端前使用此脚本，后续日常发布在后台创建候选版本。

### 6. 启动后端

```bash
uv run fastapi dev main.py --port 8001
```

### 7. 启动前端

```bash
cd frontend
pnpm install
pnpm dev
```

默认前端通过 `/api` 代理到 `http://127.0.0.1:8001`。需要改本机代理地址时，调整 `frontend/.env` 里的 `VITE_DEV_PROXY_TARGET`。本机模式的问数和管理接口限回环地址；企业试点使用同源入口和 OIDC，详见 [部署说明](docs/enterprise-pilot.md)。

如果需要连接独立的 Qdrant、Elasticsearch 和 Embedding 服务，将 `SMART_DATA_QUERYING_AGENT_LOCAL_MODE` 设置为 `false`，并按 `conf/app_config.yaml` 配置对应地址。

## 数据库说明

当前配置使用本地 MySQL。

- 元数据库: `meta`
- 教学数仓: `dw`
- 查询历史表: `meta.query_history`
- 账号: `smart-data-querying-agent`
- 连接配置见 [环境变量示例](.env.example)，实际凭据请保存在本地。

Navicat 里直接连本机 `3306` 就能看到这两个库。

## 项目现状

当前版本支持订单指标快查和同比环比分析，查询工作台提供历史、图表、报表、SQL、Excel 与 CSV 导出。完整模式依赖缺失时会在启动阶段明确报错，不会自动降级到演示链路。

从侧栏可进入后台管理台。模型和数据源配置保存后立即用于新查询，进行中的查询继续使用原配置。[系统配置](docs/admin-console.md#系统配置) 支持在线调整查询与 SQL 限制、模型调用与单价、连接池和日志，还能切换运行模式、迁移本地数据、更新企业认证和检索服务。切换运行环境时会暂停接收新查询，校验通过后自动生效，无需重启后端。元数据通过候选构建和发布生效。部署使用单个后端工作进程。

验证命令为 `uv run pytest -q`、`uv run ruff check .`、`uv run ruff format --check .`。前端在 `frontend` 目录执行 `pnpm lint`、`pnpm test` 和 `pnpm build`。企业试点验收见 [双部门问数试点](docs/enterprise-pilot.md)。
