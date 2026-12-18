"""Prometheus MCP：单进程，给 Trae 等 MCP 客户端调用。

只暴露 4 个只读工具 + 硬限制：
  * prometheus_instant_query  —— /api/v1/query
  * prometheus_query_range    —— /api/v1/query_range
  * prometheus_get_targets    —— /api/v1/targets
  * prometheus_get_alerts     —— /api/v1/alerts

硬限制：PromQL 预解析、30 天时间窗、11000 采样点、指标黑名单、15s 超时、连续失败熔断。
只做只读查询和硬限制；可选 MCP_AUTH_TOKEN 配一个静态 Bearer token。

环境变量：
  PROMETHEUS_URL                 必填，如 http://172.16.11.250:9090
  PROMETHEUS_USERNAME / PASSWORD / BEARER_TOKEN  三选一
  PROMETHEUS_REQUEST_TIMEOUT     默认 15
  PROMETHEUS_MAX_RANGE_SECONDS   默认 2592000（30 天）
  PROMETHEUS_MAX_POINTS          默认 11000
  PROMETHEUS_METRIC_BLACKLIST    逗号分隔正则，默认 .*secret.*,.*password.*,.*token.*,.*private.*
  MCP_HOST / MCP_PORT            默认 0.0.0.0 / 8080
  MCP_METRICS_PORT               默认 9101
  MCP_AUTH_TOKEN                 可选，设置后要求 Authorization: Bearer <token>
  MCP_TRANSPORT                  默认 streamable-http（可填 stdio）
"""
from __future__ import annotations

import hmac
import json
import os
import re
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Mapping

import httpx
from mcp.server.fastmcp import Context, FastMCP
from prometheus_client import Counter, Histogram, start_http_server


# ---------------------------------------------------------------- 错误模型
class ErrorCode(str, Enum):
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    UNAUTHORIZED = "UNAUTHORIZED"
    PROMQL_SYNTAX = "PROMQL_SYNTAX"
    RANGE_TOO_LARGE = "RANGE_TOO_LARGE"
    TOO_MANY_POINTS = "TOO_MANY_POINTS"
    METRIC_FORBIDDEN = "METRIC_FORBIDDEN"
    UPSTREAM_ERROR = "UPSTREAM_ERROR"
    TIMEOUT = "TIMEOUT"
    CIRCUIT_OPEN = "CIRCUIT_OPEN"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    INTERNAL = "INTERNAL"


class AppError(Exception):
    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        hint: str = "",
        suggested_args: dict[str, Any] | None = None,
        detail: Any = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.suggested_args = suggested_args or {}
        self.detail = detail

    def to_dict(self, request_id: str | None = None) -> dict:
        err: dict[str, Any] = {"code": self.code.value, "message": self.message}
        if self.hint:
            err["hint"] = self.hint
        if self.suggested_args:
            err["suggested_args"] = self.suggested_args
        if self.detail is not None:
            err["detail"] = self.detail
        out: dict[str, Any] = {"ok": False, "error": err}
        if request_id:
            out["request_id"] = request_id
        return out


# ---------------------------------------------------------------- 配置
@dataclass
class Config:
    url: str
    username: str | None = None
    password: str | None = None
    bearer_token: str | None = None
    timeout_seconds: float = 15.0
    max_range_seconds: float = 30 * 86400
    max_points: int = 11000
    metric_blacklist: tuple[str, ...] = ()
    breaker_fail_threshold: int = 5
    breaker_reset_seconds: float = 30.0
    slow_query_seconds: float = 5.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Config":
        e = env or os.environ
        url = e.get("PROMETHEUS_URL", "").rstrip("/")
        if not url:
            raise RuntimeError("缺少环境变量 PROMETHEUS_URL")
        blacklist = tuple(
            p.strip() for p in e.get(
                "PROMETHEUS_METRIC_BLACKLIST",
                ".*secret.*,.*password.*,.*token.*,.*private.*",
            ).split(",") if p.strip()
        )
        return cls(
            url=url,
            username=e.get("PROMETHEUS_USERNAME"),
            password=e.get("PROMETHEUS_PASSWORD"),
            bearer_token=e.get("PROMETHEUS_BEARER_TOKEN"),
            timeout_seconds=float(e.get("PROMETHEUS_REQUEST_TIMEOUT", "15")),
            max_range_seconds=float(e.get("PROMETHEUS_MAX_RANGE_SECONDS", str(30 * 86400))),
            max_points=int(e.get("PROMETHEUS_MAX_POINTS", "11000")),
            metric_blacklist=blacklist,
            breaker_fail_threshold=int(e.get("PROMETHEUS_BREAKER_THRESHOLD", "5")),
            breaker_reset_seconds=float(e.get("PROMETHEUS_BREAKER_RESET_SECONDS", "30")),
            slow_query_seconds=float(e.get("PROMETHEUS_SLOW_QUERY_SECONDS", "5")),
        )


@dataclass
class ServerConfig:
    host: str = "0.0.0.0"
    port: int = 8080
    metrics_port: int = 9101
    auth_token: str = ""
    transport: str = "streamable-http"
    stateless: bool = True

    @classmethod
    def from_env(cls) -> "ServerConfig":
        e = os.environ
        return cls(
            host=e.get("MCP_HOST", "0.0.0.0"),
            port=int(e.get("MCP_PORT", "8080")),
            metrics_port=int(e.get("MCP_METRICS_PORT", "9101")),
            auth_token=e.get("MCP_AUTH_TOKEN", "").strip(),
            transport=e.get("MCP_TRANSPORT", "streamable-http"),
            stateless=e.get("MCP_STATELESS", "1") == "1",
        )


PROM_CFG = Config.from_env()
SRV_CFG = ServerConfig.from_env()


# ---------------------------------------------------------------- 熔断
class CircuitBreaker:
    def __init__(self, threshold: int = 5, reset_seconds: float = 30.0):
        self.threshold = threshold
        self.reset_seconds = reset_seconds
        self._failures = 0
        self._opened_at = 0.0
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            if self._opened_at == 0:
                return True
            if time.time() - self._opened_at >= self.reset_seconds:
                self._opened_at = 0.0
                self._failures = 0
                return True
            return False

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = 0.0

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self.threshold:
                self._opened_at = time.time()


# ---------------------------------------------------------------- 客户端
class PrometheusClient:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.breaker = CircuitBreaker(cfg.breaker_fail_threshold, cfg.breaker_reset_seconds)
        headers = {}
        auth = None
        if cfg.bearer_token:
            headers["Authorization"] = f"Bearer {cfg.bearer_token}"
        elif cfg.username is not None:
            auth = (cfg.username, cfg.password or "")
        self._client = httpx.Client(
            base_url=cfg.url,
            timeout=httpx.Timeout(cfg.timeout_seconds),
            headers=headers,
            auth=auth,
            follow_redirects=False,
        )

    def _request(self, path: str, params: Mapping[str, Any] | None = None) -> dict:
        if not self.breaker.allow():
            raise AppError(ErrorCode.CIRCUIT_OPEN, "Prometheus 连续失败，熔断中，请稍后重试")
        try:
            resp = self._client.get(path, params=params)
        except httpx.TimeoutException as exc:
            self.breaker.record_failure()
            raise AppError(ErrorCode.TIMEOUT, f"Prometheus 请求超时（>{self.cfg.timeout_seconds}s）") from exc
        except httpx.HTTPError as exc:
            self.breaker.record_failure()
            raise AppError(ErrorCode.UPSTREAM_ERROR, f"Prometheus 连接失败: {exc}") from exc

        if resp.status_code in (401, 403):
            raise AppError(ErrorCode.PERMISSION_DENIED, "Prometheus 鉴权失败（MCP 账号权限不足）")
        if resp.status_code >= 500:
            self.breaker.record_failure()
            raise AppError(ErrorCode.UPSTREAM_ERROR, f"Prometheus {resp.status_code}")
        if resp.status_code == 404:
            raise AppError(ErrorCode.UPSTREAM_ERROR, f"接口不存在: {path}", detail=404)

        try:
            body = resp.json()
        except Exception as exc:
            raise AppError(ErrorCode.UPSTREAM_ERROR, "Prometheus 返回非 JSON") from exc

        if body.get("status") != "success":
            etype = body.get("errorType", "")
            emsg = body.get("error", "unknown")
            if etype in ("bad_data", "invalid_parameter"):
                raise AppError(ErrorCode.PROMQL_SYNTAX, f"PromQL 非法: {emsg}")
            raise AppError(ErrorCode.UPSTREAM_ERROR, f"Prometheus 错误[{etype}]: {emsg}")

        self.breaker.record_success()
        return body.get("data", {})

    def instant_query(self, query: str, at: float | None = None) -> dict:
        params = {"query": query}
        if at is not None:
            params["time"] = str(at)
        return self._request("/api/v1/query", params)

    def query_range(self, query: str, start: float, end: float, step: float) -> dict:
        return self._request(
            "/api/v1/query_range",
            {"query": query, "start": str(start), "end": str(end), "step": str(step)},
        )

    def targets(self) -> dict:
        return self._request("/api/v1/targets")

    def alerts(self) -> dict:
        return self._request("/api/v1/alerts")

    def validate_promql(self, query: str) -> None:
        try:
            self._request("/api/v1/parse", {"query": query})
        except AppError as exc:
            # 老版本 Prometheus 没有 /api/v1/parse，降级跳过
            if exc.code == ErrorCode.UPSTREAM_ERROR and exc.detail == 404:
                return
            raise


CLIENT = PrometheusClient(PROM_CFG)


# ---------------------------------------------------------------- 入参校验
_DUR_RE = re.compile(r"^(\d+)(ms|s|m|h|d|w)$")
_UNIT = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_duration_seconds(value: str) -> float:
    value = str(value).strip()
    if re.fullmatch(r"\d+", value):
        return float(value)
    m = _DUR_RE.match(value)
    if not m:
        raise AppError(ErrorCode.INVALID_ARGUMENT, f"非法时长: {value}，示例: 15s / 1m / 5m")
    return int(m.group(1)) * _UNIT[m.group(2)]


def parse_time(value: str | float | int) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return float(s)
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception as exc:
        raise AppError(
            ErrorCode.INVALID_ARGUMENT,
            f"非法时间: {value}，用 unix 秒或 RFC3339（2026-12-11T08:00:00Z）",
        ) from exc


_RESERVED = {
    "by", "without", "on", "ignoring", "group_left", "group_right", "offset", "bool",
    "and", "or", "unless", "inf", "nan", "start", "end", "sum", "min", "max", "avg",
    "count", "stddev", "stdvar", "topk", "bottomk", "quantile", "group", "rate",
    "irate", "increase", "delta", "idelta", "deriv", "predict_linear", "histogram_quantile",
    "label_replace", "label_join", "abs", "ceil", "floor", "round", "clamp_max",
    "clamp_min", "vector", "scalar", "time", "timestamp", "absent", "absent_over_time",
    "avg_over_time", "sum_over_time", "count_over_time", "min_over_time", "max_over_time",
    "quantile_over_time", "stddev_over_time", "changes", "resets", "sort", "sort_desc",
    "count_values", "day_of_week", "hour", "minute", "month", "year",
}
_IDENT_RE = re.compile(r"[A-Za-z_:][A-Za-z0-9_:]*")


def extract_metric_names(expr: str) -> list[str]:
    names: list[str] = []
    for m in re.finditer(r'__name__\s*=\s*"([^"]+)"', expr):
        names.append(m.group(1))
    stripped = re.sub(r"\{[^}]*\}", " ", expr)
    for tok in _IDENT_RE.findall(stripped):
        if tok.lower() in _RESERVED or tok.startswith("__"):
            continue
        names.append(tok)
    seen, out = set(), []
    for n in names:
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


def assert_metrics_allowed(expr: str) -> None:
    for name in extract_metric_names(expr):
        for pat in PROM_CFG.metric_blacklist:
            if re.search(pat, name):
                raise AppError(
                    ErrorCode.METRIC_FORBIDDEN,
                    f"指标 {name} 命中黑名单规则 {pat}，禁止查询",
                )


def assert_range_ok(start: float, end: float, step: float) -> int:
    if end <= start:
        raise AppError(
            ErrorCode.INVALID_ARGUMENT, "end 必须大于 start",
            hint="把 end 调到 start 之后，或把 start 往前移",
        )
    span = end - start
    if span > PROM_CFG.max_range_seconds:
        raise AppError(
            ErrorCode.RANGE_TOO_LARGE,
            f"查询时间窗 {span:.0f}s 超过上限 {PROM_CFG.max_range_seconds:.0f}s",
            hint=f"把时间窗缩小到 {PROM_CFG.max_range_seconds / 86400:.0f} 天以内",
        )
    if step <= 0:
        raise AppError(ErrorCode.INVALID_ARGUMENT, "step 必须大于 0")
    points = int(span / step) + 1
    if points > PROM_CFG.max_points:
        suggest = max(1, int(span / max(1, PROM_CFG.max_points)) + 1)
        raise AppError(
            ErrorCode.TOO_MANY_POINTS,
            f"预计返回 {points} 个采样点，超过上限 {PROM_CFG.max_points}；"
            f"请把 step 放大到 {suggest}s 以上",
            hint="增大 step 降低采样点数；原样重试不会成功",
            suggested_args={"step": f"{suggest}s"},
        )
    return points


# ---------------------------------------------------------------- 日志与指标
_SECRET_RE = re.compile(r"(sk-[A-Za-z0-9]{8,}|(?i:bearer)\s+[A-Za-z0-9._-]{8,})")
_KV_SECRET_RE = re.compile(r"(?i)(password|passwd|token|secret|authorization)\s*[=:]\s*\S+")

REQUESTS = Counter("prom_mcp_requests_total", "MCP tool requests", ["tool", "status"])
DURATION = Histogram(
    "prom_mcp_request_duration_seconds", "MCP tool latency", ["tool"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 15, 30),
)
REJECTED = Counter("prom_mcp_rejected_total", "Rejected before hitting Prometheus", ["reason"])
SLOW = Counter("prom_mcp_slow_queries_total", "Queries slower than threshold")
AUTH_FAIL = Counter("prom_mcp_auth_failures_total", "Auth failures")


def redact(text: str) -> str:
    text = _SECRET_RE.sub("***", str(text))
    return _KV_SECRET_RE.sub(r"\1=***", text)


def log_json(event: str, **fields: Any) -> None:
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event}
    for k, v in fields.items():
        rec[k] = redact(v) if isinstance(v, str) else v
    print(json.dumps(rec, ensure_ascii=False), flush=True)


def _count_rows(data: Any) -> int:
    if isinstance(data, dict):
        for key in ("result", "activeTargets", "alerts"):
            if isinstance(data.get(key), list):
                return len(data[key])
    return 1


# ---------------------------------------------------------------- 鉴权（可选静态 token）
def _bearer(ctx: Context | None) -> str:
    if ctx is not None:
        try:
            request = ctx.request_context.request
        except Exception:
            request = None
        if request is not None:
            try:
                auth = request.headers.get("authorization", "")
            except Exception:
                auth = ""
            if auth.lower().startswith("bearer "):
                return auth[7:].strip()
    return os.environ.get("MCP_STDIO_TOKEN", "").strip()


def _authorized(ctx: Context | None) -> bool:
    if not SRV_CFG.auth_token:
        return True
    token = _bearer(ctx)
    return bool(token) and hmac.compare_digest(token, SRV_CFG.auth_token)


# ---------------------------------------------------------------- MCP 应用
INSTRUCTIONS = """Prometheus 只读查询工具（4 个）。

使用约定：
1. 不确定有哪些实例时，先调用 prometheus_get_targets，再按 instance 过滤。
2. prometheus_query_range 的 start/end 用 unix 秒或 RFC3339，step 必须带单位（15s/1m/5m）。
3. 时间窗先小后大：先查 1h，确认有数据再扩大；单次点数不要超过上限。
4. 时间窗上限 30 天，点数硬上限见报错里的 suggested_args。
5. 查询被拒绝时按 error.code 判断：带 suggested_args 的按建议参数重试一次；
   RANGE_TOO_LARGE / TOO_MANY_POINTS 必须改参数，原样重试不会成功。
"""

mcp = FastMCP(
    "prometheus-mcp",
    instructions=INSTRUCTIONS,
    host=SRV_CFG.host,
    port=SRV_CFG.port,
    streamable_http_path="/mcp",
    stateless_http=SRV_CFG.stateless,
)


def _run(tool: str, fn, ctx: Context | None, **log_fields: Any) -> dict:
    req_id = uuid.uuid4().hex[:16]
    started = time.perf_counter()
    if not _authorized(ctx):
        AUTH_FAIL.inc()
        log_json("mcp.auth_failed", request_id=req_id, tool=tool)
        return {
            "ok": False,
            "error": {
                "code": ErrorCode.UNAUTHORIZED.value,
                "message": "缺少或错误的 Bearer token",
            },
            "request_id": req_id,
        }
    try:
        data = fn()
        rows = _count_rows(data)
        elapsed = time.perf_counter() - started
        if elapsed >= PROM_CFG.slow_query_seconds:
            SLOW.inc()
            log_json("mcp.slow_query", request_id=req_id, tool=tool, duration_ms=round(elapsed * 1000))
        REQUESTS.labels(tool=tool, status="ok").inc()
        DURATION.labels(tool=tool).observe(elapsed)
        log_json(
            "mcp.request", request_id=req_id, tool=tool, status="ok",
            duration_ms=round(elapsed * 1000), rows=rows, **log_fields,
        )
        return {
            "ok": True,
            "data": data,
            "meta": {
                "request_id": req_id, "tool": tool,
                "rows": rows, "duration_ms": round(elapsed * 1000, 2),
            },
        }
    except AppError as exc:
        elapsed = time.perf_counter() - started
        REQUESTS.labels(tool=tool, status=exc.code.value).inc()
        if exc.code in (
            ErrorCode.PROMQL_SYNTAX, ErrorCode.RANGE_TOO_LARGE,
            ErrorCode.TOO_MANY_POINTS, ErrorCode.METRIC_FORBIDDEN,
        ):
            REJECTED.labels(reason=exc.code.value).inc()
        log_json(
            "mcp.request", request_id=req_id, tool=tool, status=exc.code.value,
            duration_ms=round(elapsed * 1000), error=exc.message, **log_fields,
        )
        return exc.to_dict(req_id)
    except Exception as exc:
        elapsed = time.perf_counter() - started
        REQUESTS.labels(tool=tool, status="internal").inc()
        log_json(
            "mcp.request", request_id=req_id, tool=tool, status="internal",
            duration_ms=round(elapsed * 1000), error=str(exc),
        )
        return AppError(ErrorCode.INTERNAL, f"内部错误: {exc}").to_dict(req_id)


# ---------------------------------------------------------------- 工具定义
@mcp.tool()
def prometheus_instant_query(query: str, time_str: str = "", ctx: Context = None) -> dict:
    """执行 PromQL 瞬时查询。

    Args:
        query: PromQL 表达式，例如 up 或 rate(node_cpu_seconds_total[5m])
        time_str: 评估时间点，unix 秒或 RFC3339；留空表示当前时刻
    """
    def _fn():
        CLIENT.validate_promql(query)
        assert_metrics_allowed(query)
        at = parse_time(time_str) if time_str else None
        return CLIENT.instant_query(query, at)

    return _run("instant_query", _fn, ctx, query=query, time=time_str)


@mcp.tool()
def prometheus_query_range(query: str, start: str, end: str, step: str = "60s",
                           ctx: Context = None) -> dict:
    """执行 PromQL 区间查询。

    Args:
        query: PromQL 表达式
        start: 起始时间，unix 秒或 RFC3339
        end: 结束时间，格式同 start，必须大于 start
        step: 采样步长，带单位，如 15s / 1m / 5m
    """
    def _fn():
        CLIENT.validate_promql(query)
        assert_metrics_allowed(query)
        s = parse_time(start)
        e = parse_time(end)
        st = parse_duration_seconds(step)
        assert_range_ok(s, e, st)
        return CLIENT.query_range(query, s, e, st)

    return _run("query_range", _fn, ctx, query=query, start=start, end=end, step=step)


@mcp.tool()
def prometheus_get_targets(state: str = "", ctx: Context = None) -> dict:
    """列出 Prometheus 抓取目标。state 可填 active / down / any 过滤。"""
    def _fn():
        data = CLIENT.targets()
        if state and state != "any":
            active = data.get("activeTargets", [])
            if state == "active":
                data["activeTargets"] = [t for t in active if t.get("health") != "down"]
            elif state == "down":
                data["activeTargets"] = [t for t in active if t.get("health") == "down"]
        return data

    return _run("get_targets", _fn, ctx, state=state)


@mcp.tool()
def prometheus_get_alerts(ctx: Context = None) -> dict:
    """列出当前处于 pending / firing 的告警。"""
    return _run("get_alerts", lambda: CLIENT.alerts(), ctx)


def main() -> None:
    try:
        start_http_server(SRV_CFG.metrics_port)
    except Exception as exc:
        log_json("mcp.metrics_disabled", error=str(exc))

    transport = SRV_CFG.transport
    for arg in sys.argv[1:]:
        if arg.startswith("--transport="):
            transport = arg.split("=", 1)[1]
    log_json(
        "mcp.start",
        transport=transport,
        listen=f"{SRV_CFG.host}:{SRV_CFG.port}",
        metrics_port=SRV_CFG.metrics_port,
        prometheus=PROM_CFG.url,
        auth="static-token" if SRV_CFG.auth_token else "none",
        max_range=PROM_CFG.max_range_seconds,
        max_points=PROM_CFG.max_points,
    )
    mcp.run(transport=transport)


if __name__ == "__main__":
    main()
