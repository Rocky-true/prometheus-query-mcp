# prometheus-query-mcp

只读的 Prometheus MCP Server，给 Trae / Claude Desktop 这类 Agent 用，问一句就能查指标、看告警、列抓取实例。

只做了 4 个查询工具，没有增删改，不写 Prometheus。适合 AIOps 演示，或者团队内部当个只读查询入口。

下面按「一台 Linux 服务器 + Docker Compose」写，照着做能跑起来。整套只起 1 个容器，Trae 本机什么都不用装，配个 URL 就行。

## 架构

![prometheus-query-mcp 架构图](docs/architecture.svg)

对外就一个 `/mcp` 接口，请求可选带 Bearer Token 鉴权。内部只有 4 个只读查询，没有任何写操作。

请求进来直接进 `prometheus_instant_query` / `prometheus_query_range` / `prometheus_get_targets` / `prometheus_get_alerts` 四个工具，先做 PromQL 预解析、指标黑名单、时间窗和点数硬限制，再通过 `PrometheusClient` 用 HTTP 请求 Prometheus，内置 15 秒超时和连续失败熔断，防止把 Prometheus 打挂。

核心文件就一个：

- `server.py`：MCP 入口，4 个工具、硬限制、可选静态 Bearer 校验、日志和 metrics

其他：

- `Dockerfile` / `docker-compose.yaml`：镜像构建和单容器部署
- `.env.example`：配置示例
- `mcp.json`：Trae 客户端配置示例
- `docs/architecture.svg`：架构图

## 部署前准备

- 一台能装 Docker 的 Linux 服务器（ECS / 虚拟机都行）
- 一个能访问的 Prometheus，比如 `http://172.17.0.1:9090`
- Prometheus 的账号密码或 Bearer token（没有鉴权就留空）
- Trae / Claude Desktop 或其他支持 Streamable HTTP 的 MCP 客户端

> 踩坑：`PROMETHEUS_URL` 是容器里访问的地址，不要填 `127.0.0.1:9090`，容器里的 127.0.0.1 是它自己。Prometheus 在宿主机上就填 Docker 网桥网关 `http://172.17.0.1:9090`，或者给 compose 加 `extra_hosts: ["host.docker.internal:host-gateway"]` 后填 `http://host.docker.internal:9090`。

## 部署流程

### 装 Docker

```bash
docker --version
docker compose version
```

没有的话：

```bash
curl -fsSL https://get.docker.com | sh
systemctl enable --now docker
docker --version
```

### 拉代码

```bash
git clone https://github.com/Rocky-true/prometheus-query-mcp.git
cd prometheus-query-mcp
```

后面更新代码也是在这个目录：

```bash
git pull
docker compose up -d --build
```

### 配 .env 起服务

```bash
cp .env.example .env
vi .env
```

至少改这几项：

```ini
PROMETHEUS_URL=http://172.17.0.1:9090
PROMETHEUS_USERNAME=admin
PROMETHEUS_PASSWORD=change-me
# 想加一层静态校验就填，Trae 那边带 Authorization: Bearer <token>
MCP_AUTH_TOKEN=
```

起服务：

```bash
docker compose up -d --build
docker ps --filter name=prom-mcp
docker logs -f prom-mcp
```

看到 `mcp.start`、`listen=0.0.0.0:8080` 就说明起来了。确认一下：

```bash
curl -s http://127.0.0.1:9101/metrics | head
```

手动启动也是上面这几步，compose 会自己 build 镜像，不需要额外装 Python。

### 开端口

要检查三个地方：

- **安全组入方向**：放行 TCP `8080`，来源填办公网 / 出口 IP
- **9101 不要放**：metrics 只绑 `127.0.0.1`，给本机健康检查和采集用
- **Prometheus 网络**：`9090` 是 Prometheus 自己监听的端口，不是这个服务开的；Prometheus 在别的机器或容器的话，确认服务器能访问到

### 接到 Trae / Claude Desktop

把下面配置加到 MCP 设置，替换 `<服务器IP>`；如果 `.env` 里设了 `MCP_AUTH_TOKEN`，再补上 `headers`：

```json
{
  "mcpServers": {
    "prometheus": {
      "type": "http",
      "url": "http://<服务器IP>:8080/mcp"
    }
  }
}
```

带 token 的写法：

```json
{
  "mcpServers": {
    "prometheus": {
      "type": "http",
      "url": "http://<服务器IP>:8080/mcp",
      "headers": {
        "Authorization": "Bearer <MCP_AUTH_TOKEN>"
      }
    }
  }
}
```

保存后重启客户端，工具列表里出现 `prometheus_instant_query` 等 4 个工具就接上了。

### 试一下

在对话框里问：

```
看看现在有哪些告警在 firing
```

或者：

```
查一下 up 指标，看哪些实例掉了
```

正常会先调 `prometheus_get_alerts` 或 `prometheus_instant_query`，需要范围数据再调 `prometheus_query_range`。

## 工具

- `prometheus_instant_query`：瞬时查询，参数 `query`、`time_str`（unix 秒或 RFC3339，留空当前时刻）
- `prometheus_query_range`：区间查询，参数 `query`、`start`、`end`、`step`（如 `15s` / `1m` / `5m`）
- `prometheus_get_targets`：抓取目标列表，参数 `state`（`active` / `down` / `any`）
- `prometheus_get_alerts`：当前 pending / firing 告警

硬限制：

- PromQL 预解析：调 `/api/v1/parse`，老版本 Prometheus 没有这个接口会自动跳过
- 时间窗上限 30 天（`PROMETHEUS_MAX_RANGE_SECONDS`）
- 单次最多 11000 个采样点（`PROMETHEUS_MAX_POINTS`）
- 指标黑名单，默认 `.*secret.*,.*password.*,.*token.*,.*private.*`
- 单次请求超时 15 秒
- 连续失败 5 次打开熔断，30 秒后放一个请求试探

## 返回格式

成功：

```json
{
  "ok": true,
  "data": {"resultType": "vector", "result": [ ... ]},
  "meta": {"request_id": "a1b2c3d4e5f6a7b8", "tool": "instant_query", "rows": 1, "duration_ms": 42.1}
}
```

失败：

```json
{
  "ok": false,
  "error": {
    "code": "TOO_MANY_POINTS",
    "message": "预计返回 2592001 个采样点，超过上限 11000；请把 step 放大到 236s 以上",
    "hint": "增大 step 降低采样点数；原样重试不会成功",
    "suggested_args": {"step": "236s"}
  },
  "request_id": "a1b2c3d4e5f6a7b8"
}
```

常见错误码：

- `INVALID_ARGUMENT`：参数不对，比如时间格式错、`end <= start`、`step` 没带单位
- `UNAUTHORIZED`：配了 `MCP_AUTH_TOKEN` 但请求没带或带错 Bearer token
- `PROMQL_SYNTAX`：PromQL 语法错误
- `RANGE_TOO_LARGE` / `TOO_MANY_POINTS`：时间窗或点数超硬上限，按 `suggested_args` 改 `step`
- `METRIC_FORBIDDEN`：指标命中黑名单
- `TIMEOUT`：请求 Prometheus 超时
- `CIRCUIT_OPEN`：熔断中，等 30 秒再试
- `PERMISSION_DENIED`：Prometheus 返回 401/403，账号密码或 token 不对
- `UPSTREAM_ERROR`：Prometheus 5xx 或连不上
- `INTERNAL`：没预料到的异常，兜底用

## 配置项

- `PROMETHEUS_URL`：Prometheus 地址，必填
- `PROMETHEUS_USERNAME` / `PROMETHEUS_PASSWORD` / `PROMETHEUS_BEARER_TOKEN`：鉴权三选一，Bearer 优先
- `PROMETHEUS_REQUEST_TIMEOUT`：单次请求超时秒数，默认 `15`
- `PROMETHEUS_MAX_RANGE_SECONDS`：时间窗硬上限，默认 `2592000`（30 天）
- `PROMETHEUS_MAX_POINTS`：采样点硬上限，默认 `11000`
- `PROMETHEUS_METRIC_BLACKLIST`：逗号分隔正则，默认 `.*secret.*,.*password.*,.*token.*,.*private.*`
- `PROMETHEUS_BREAKER_THRESHOLD`：连续失败多少次打开熔断，默认 `5`
- `PROMETHEUS_BREAKER_RESET_SECONDS`：熔断冷却时间，默认 `30`
- `PROMETHEUS_SLOW_QUERY_SECONDS`：慢查询日志阈值，默认 `5`
- `MCP_HOST` / `MCP_PORT`：HTTP 监听地址，默认 `0.0.0.0` / `8080`
- `MCP_METRICS_PORT`：metrics 端口，默认 `9101`
- `MCP_AUTH_TOKEN`：可选静态 Bearer token，不填就不校验
- `MCP_TRANSPORT`：默认 `streamable-http`，本地调试可填 `stdio`

## 注意事项

- 8080 是 MCP 端口，9101 是它自己的 metrics 端口；Prometheus 自己是 9090，别搞混。
- 鉴权在工具调用时校验：没带 token 也能完成 MCP 握手和 `tools/list`，但真正调工具会返回 `UNAUTHORIZED`，不是 HTTP 401。
- 默认不设 `MCP_AUTH_TOKEN` 时谁连上 8080 都能查，至少用安全组限制来源 IP，或者把 token 配上。
- 鉴权用的是静态 Bearer Token，当前 token 全局共享，区分不了访问人。需要按人做环境隔离、审批、审计的话，得在入口前面再加网关。
- 没有独立审计库，只有 stderr 的结构化日志，依赖日志收集。
- 指标黑名单是正则匹配指标名，不是敏感数据脱敏；查询结果里带敏感 label 的，自己注意别把结果贴到外面。
- 容器内是明文 HTTP，跨机器访问尽量放内网，或者前面挂 Nginx 终结 TLS。
- 9101 的 metrics 没鉴权，不要对外暴露。
- 容器本身加固过：非 root（uid 65532）、只读根文件系统、`cap_drop: ALL`、内存/CPU 限制、日志轮转。
- 日志里的 token / password / secret 字段会自动打码。
- `.env` 不要提交到 Git（`.gitignore` 已经排除了）。

## 常见问题

- `docker: command not found`：Docker 没装，回到「装 Docker」那步
- `docker compose up` 报 `env file ... not found`：`.env` 没复制，`cp .env.example .env`
- 查询报 `UPSTREAM_ERROR: Prometheus 连接失败`：`PROMETHEUS_URL` 填错，或者容器到 Prometheus 网络不通；容器里不能用 `127.0.0.1`
- 报 `PERMISSION_DENIED`：Prometheus 账号密码或 token 不对
- 报 `CIRCUIT_OPEN`：连续失败触发熔断，等 30 秒再试，先看 `docker logs prom-mcp` 里的真实错误
- 报 `TOO_MANY_POINTS`：把 `step` 调大，或者把时间窗缩小；返回里的 `suggested_args.step` 可以直接用
- 报 `UNAUTHORIZED`：`.env` 里的 `MCP_AUTH_TOKEN` 和 Trae header 里的 token 不一致，或者 Trae 没配 header
- Trae 连不上：先看安全组有没有放行 `8080`，再确认 URL 后面带 `/mcp`
- 改完代码没生效：镜像里是打包进去的代码，重新 `docker compose up -d --build`

## License

MIT
