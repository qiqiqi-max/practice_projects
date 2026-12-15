# 双部门企业问数试点

试点支持 GMV 和订单数，按登录人获准的大区汇总。时间范围支持年份、季度和月份。示例「统计 2025 年第一季度各大区的 GMV 和订单数」。

## 接入企业身份提供方

已运行的实例可在 [系统配置的企业认证分组](admin-console.md#运行环境) 填写并保存同一组参数，直接启用或切换登录服务。首次启用前仍需登记回调、准备策略文件并完成数据库迁移。后台保存的认证配置优先于下面的环境变量。

1. 注册一个 OIDC Web 客户端，开启授权码流程和 S256 PKCE，回调地址填 `https://query.example.com/api/auth/callback`。项目使用 `openid` 范围和身份提供方签发的 ID Token。
2. 把 [策略示例](../conf/pilot_access.example.yaml) 复制到 `.local-data/pilot-access.yaml`。将示例键替换为该客户端实际收到的账号 `sub`，再配置角色、部门和数仓的 `region_id`。
3. 在部署环境中设置以下变量。客户端密钥和会话签名密钥通过环境变量注入，可用 `uv run python -c "import secrets; print(secrets.token_urlsafe(48))"` 生成签名密钥。

   ```dotenv
   SDQA_AUTH_MODE=oidc
   SDQA_AUTH_PUBLIC_ORIGIN=https://query.example.com
   SDQA_AUTH_ISSUER=https://identity.example.com/realms/company
   SDQA_AUTH_CLIENT_ID=your-client-id
   SDQA_AUTH_CLIENT_SECRET=your-client-secret
   SDQA_AUTH_SESSION_SECRET=your-random-signing-secret
   SDQA_AUTH_POLICY=.local-data/pilot-access.yaml
   ```

4. 运行 `uv sync --locked` 和 `uv run python -m app.scripts.migrate_meta`，构建前端，并从同一个 HTTPS 入口提供静态文件和 `/api` 代理。回环开发环境可把公开地址设置为 Vite 地址，例如 `http://127.0.0.1:5174`，并登记对应回调。企业环境的代理访问日志应省略 OIDC 回调 URL 的查询参数。可用 `uv run uvicorn main:app --host 127.0.0.1 --port 8001 --no-access-log` 启动单工作进程。
5. 确认知识库已发布 GMV 和订单数，分别用华北、华东试点账号登录并提交示例问题。教学数仓中，华北为 GMV 41,099.50、19 笔订单，华东为 GMV 107,373.00、44 笔订单。

## 授权和历史

- 登录成功后，角色和大区来自服务端策略。大区筛选以绑定参数交给 MySQL。两项指标从已发布定义生成，统计范围由问题中的日期确定。
- 列表、详情、删除、追问及浏览器导出使用当前会话的数据范围。历史以身份提供方和账号标识派生的拥有者、部门、数据范围绑定，授权范围变更后查询旧结果需要原有范围。
- 迁移命令为 `query_history` 补齐归属列和索引，企业后端启动时校验表结构。已有记录连同结果保留在管理台的未归属历史中，由授权管理员处理。
- 会话保存在单个后端进程。用原子替换更新应用策略文件；下次请求和 SSE 分片会检查新策略。移除成员、修改其角色或允许大区会让该用户的现有会话失效，需重新登录；策略缺失或无效时暂拒绝授权，不回退到旧策略。身份提供方自己的会话及账号禁用仍由其策略管理；需要即时断开业务访问时也须撤销应用策略中的授权。
- 支持对自己、同授权范围内的已完成查询调整明确统计期间（年、季度、月）。历史、澄清、续问、复制和 Excel／CSV 导出均重新校验权限；企业前台复制/导出先读取受保护的服务端记录，后台只能按当前管理员角色读取并使用未归属记录。不能撤回已经显示、复制或下载的历史信息。
- `SDQA_AUTH_MODE=local` 对应本机单用户运行，问数和管理接口限回环地址。企业历史由所属账号在企业模式下访问。

## 自动化验收

`uv run pytest -q tests/test_enterprise_pilot.py` 使用带签名 ID Token 的隔离测试身份提供方和教学数仓样本，覆盖登录回调、角色检查、CSRF、旧记录迁移和双部门问数。部署时使用企业身份提供方的真实账号进行同样的验收。


## 指标合同与发布门槛

- `regional-orders-v1`：GMV 累加 `fact_order.order_amount` 并保留两位小数；订单数按 `fact_order.order_id` 去重，单位为笔。查询按源数仓 `date_id` 和授权大区过滤，起始日含、结束日不含；不在应用侧转换时区，或额外过滤退款/状态。
- 金额币种、税运费、退款、有效状态与上游按何时区生成 `date_id` 均须业务负责人确认；试点指标不能当作财务净收入。每笔历史保存知识库版本，指标明细另附试点合同版本。
- 企业模式的候选构建和发布/回滚校验会用内存数据执行当前候选的公式和真实区域汇总查询，检查边界日期、两个部门、同金额不同订单、重复维度行和空期。未通过不能生效。此门槛不等于与真实业务对账。

## 预发、探针与恢复演练

1. 先记录提交号、现生效知识库版本和回滚版本；仅在隔离预发用单实例部署。以专用元数据库运行账号、受限只读数仓账号和单独迁移账号替代教学脚本账号；密钥、OIDC 客户端和用户策略不写入仓库。
2. 检查进程 `/healthz` 返回 200；`/readyz` 需策略有效、知识库未被维护标记拦截，且 Meta／DW 连接可以执行常量查询。这不是上游模型或 IdP 的在线巡检。可用反代内部健康检查访问；无须公开健康探针。
3. 离线运行 `uv run pytest -q tests/test_enterprise_pilot.py tests/test_pilot_metric_contract.py tests/test_knowledge_releases.py`。上线前仍须用两个真实授权账号和一个管理员在预发验证查询、拒绝、撤权后历史与导出、异常提示，使用获准样本与业务基准报表对账。
4. 在预发记录发布状态并备份 Meta MySQL、Qdrant 资源、字段值索引与 `.local-data/admin` 版本记录。使用临时副本模拟候选不可用，确认仍由旧版服务；从备份恢复后，通过后台回滚和两部门基准题核对，再打开流量。部署过程不要用生产数据做演练；每次记录实际恢复耗时。


### 可执行的离线演练

在仓库根目录（已安装项目及测试依赖）运行：

```bash
python -m app.scripts.pilot_preflight validate --policy conf/pilot_access.example.yaml
python -m app.scripts.pilot_preflight rehearse
python -m app.scripts.pilot_preflight rehearse --full
```

`validate` 只读解析指定策略；可选 `--catalog` 检查拟发布的本地 YAML。它输出配置结果和角色数量，不打印账号 ID 或密钥。验证不了身份服务、实际数据库授权或正式业务口径。

`rehearse` 在自动清理的临时目录中运行真实 FastAPI 查询、健康、发布和回滚路由，身份提供方由本地签名 MockTransport 代替，无需监听端口。它先发布两个指标版本，确认旧记录留存，使用 SQLite 备份 API 保存两个数据库，再模拟当前知识版本对应的索引文件缺失。进程存活仍为 200，就绪与查询关闭；管理员回滚后就绪恢复且上一版报表一致。最后从备份恢复进入独立目录，复核备份版本、历史和导出；以**当前**策略作为权威，确认备份中的旧策略不会恢复已撤销账号。模拟索引文件不是实际 Qdrant／Elasticsearch 备份；MySQL 的备份恢复、正式账号和灾备耗时仍需在获准的预发环境实测。`--full` 另运行权限、指标和发布回归。
