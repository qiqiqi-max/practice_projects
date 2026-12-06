# 双部门企业问数试点

试点支持 GMV 和订单数，按登录人获准的大区汇总。时间范围支持年份、季度和月份。示例「统计 2025 年第一季度各大区的 GMV 和订单数」。

## 接入企业身份提供方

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
- 策略在后端启动时加载，会话保存在单个后端进程中。更新策略时重启后端并重新登录。应用退出会撤销当前应用会话，企业身份提供方自身的登录会话按其策略管理。
- `SDQA_AUTH_MODE=local` 对应本机单用户运行，问数和管理接口限回环地址。企业历史由所属账号在企业模式下访问。

## 自动化验收

`uv run pytest -q tests/test_enterprise_pilot.py` 使用带签名 ID Token 的隔离测试身份提供方和教学数仓样本，覆盖登录回调、角色检查、CSRF、旧记录迁移和双部门问数。部署时使用企业身份提供方的真实账号进行同样的验收。
