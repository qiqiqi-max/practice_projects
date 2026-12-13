"""Compare the complete query API with the teaching warehouse reference answers."""

import argparse
import json
import math
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CASE_FILE = Path(__file__).with_name("query_evaluation_cases.json")
TERMINAL_TYPES = {"assessment", "result", "error"}
METRICS_MARKER = " - query_metrics "


def load_cases() -> list[dict]:
    return json.loads(CASE_FILE.read_text(encoding="utf-8"))


def percentiles(samples: list[float]) -> dict:
    values = sorted(samples)
    if not values:
        return {"p50": None, "p95": None, "samples": 0}
    return {
        "p50": values[math.ceil(len(values) * 0.50) - 1],
        "p95": values[math.ceil(len(values) * 0.95) - 1],
        "samples": len(values),
    }


def load_phase_metrics(path: Path, request_ids: set[str]) -> dict[str, dict]:
    matched = {}
    with path.open(encoding="utf-8", errors="replace") as source:
        for line in source:
            _, marker, payload = line.partition(METRICS_MARKER)
            if not marker:
                continue
            try:
                report = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if not isinstance(report, dict):
                continue
            identifier = report.get("request_id")
            if isinstance(identifier, str) and identifier in request_ids:
                matched[identifier] = report
    return matched


def _same_value(expected, actual) -> bool:
    if isinstance(expected, (int, float)):
        if isinstance(actual, bool):
            return False
        try:
            return math.isclose(expected, float(actual), rel_tol=0, abs_tol=0.001)
        except TypeError, ValueError, OverflowError:
            return False
    return expected == actual


def _same_row(expected: list, actual: list) -> bool:
    return len(expected) == len(actual) and all(
        _same_value(left, right) for left, right in zip(expected, actual)
    )


def compare_event(case: dict, event: dict) -> str | None:
    actual_type = (
        event.get("status") if event["type"] == "assessment" else event["type"]
    )
    if actual_type != case["type"]:
        return f"预期 {case['type']}，实际 {actual_type}"
    if actual_type != "result":
        if event.get("reason") != case["reason"]:
            return f"预期原因 {case['reason']}，实际 {event.get('reason')}"
        key = "questions" if actual_type == "clarify" else "missing_information"
        items = event.get(key)
        if not isinstance(items, list) or not any(
            isinstance(item, str) and item.strip() for item in items
        ):
            return f"回复缺少 {key}"
        return None

    data = event.get("data")
    if event.get("truncated") or not isinstance(data, list):
        return "结果已截断或不是行列表"
    if not all(isinstance(row, dict) for row in data):
        return "结果行格式有误"
    expected = case["rows"]
    rows = [list(row.values()) for row in data]
    if len(rows) != len(expected):
        return f"预期 {len(expected)} 行，实际 {len(rows)} 行"
    for index, row in enumerate(expected):
        candidates = rows[:1] if case.get("ordered") else rows
        match = next(
            (i for i, value in enumerate(candidates) if _same_row(row, value)), None
        )
        if match is None:
            return f"标准结果第 {index + 1} 行的值或列顺序不匹配"
        rows.pop(match)
    return None


def evaluate_case(client: httpx.Client, base_url: str, case: dict) -> dict:
    started = time.perf_counter()
    event = None
    issue = None
    request_id = None
    try:
        with client.stream(
            "POST",
            f"{base_url.rstrip('/')}/api/query",
            json={"query": case["question"]},
        ) as response:
            request_id = response.headers.get("X-Request-ID")
            response.raise_for_status()
            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                chunk = json.loads(line.removeprefix("data:").strip())
                if chunk.get("type") in TERMINAL_TYPES:
                    if event is not None:
                        issue = "接口返回了多个终态事件"
                        break
                    event = chunk
        if issue is None:
            issue = compare_event(case, event) if event else "接口未返回终态事件"
    except httpx.HTTPStatusError as exc:
        issue = f"接口返回 HTTP {exc.response.status_code}"
    except (httpx.HTTPError, ValueError, TypeError, AttributeError) as exc:
        issue = f"读取接口失败 ({type(exc).__name__})"
    actual = (event.get("status") or event["type"]) if event else None
    return {
        "id": case["id"],
        "expected": case["type"],
        "actual": actual,
        "elapsed_ms": round((time.perf_counter() - started) * 1000),
        "issue": issue,
        "request_id": request_id,
    }


def _positive(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("参数需大于 0")
    return parsed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True, help="教学数仓的完整模式 API 地址")
    parser.add_argument("--extended", action="store_true", help="增加 196 道订单指标题")
    parser.add_argument("--case", action="append", help="指定样本 ID，可重复")
    parser.add_argument(
        "--concurrency", type=_positive, default=1, help="最大并行请求数"
    )
    parser.add_argument(
        "--repeat", type=_positive, default=1, help="每道样本的运行次数"
    )
    parser.add_argument(
        "--metrics-log", type=Path, help="目标后端日志文件，按请求 ID 汇总阶段耗时"
    )
    args = parser.parse_args()
    if args.metrics_log and not args.metrics_log.is_file():
        parser.error("阶段耗时日志文件不存在")
    cases = load_cases()
    if args.extended:
        from app.scripts.metric_benchmark import extended_cases

        cases.extend(extended_cases())
    if args.case:
        unknown = set(args.case) - {case["id"] for case in cases}
        if unknown:
            parser.error("未知样本 ID：" + ", ".join(sorted(unknown)))
        cases = [case for case in cases if case["id"] in args.case]

    cases *= args.repeat
    started = time.perf_counter()
    runs = []
    with httpx.Client(timeout=httpx.Timeout(130, connect=5), trust_env=False) as client:

        def run_case(case):
            return evaluate_case(client, args.base_url, case)

        if args.concurrency == 1:
            for case in cases:
                run = run_case(case)
                runs.append(run)
                print(json.dumps(run, ensure_ascii=False), flush=True)
        else:
            with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
                for run in pool.map(run_case, cases):
                    runs.append(run)
                    print(json.dumps(run, ensure_ascii=False), flush=True)
    wall = time.perf_counter() - started
    for category in ("result", "clarify", "unsupported"):
        group = [run for run in runs if run["expected"] == category]
        if group:
            passed = sum(run["issue"] is None for run in group)
            print(f"{category}: {passed}/{len(group)}")
    summary = {
        "requests": len(runs),
        "passed": sum(run["issue"] is None for run in runs),
        "concurrency": args.concurrency,
        "e2e_ms": percentiles([run["elapsed_ms"] for run in runs]),
        "throughput_rps": round(len(runs) / wall, 3),
    }
    incomplete_profile = False
    if args.metrics_log:
        reports = load_phase_metrics(
            args.metrics_log, {run["request_id"] for run in runs if run["request_id"]}
        )
        samples = defaultdict(list)
        for report in reports.values():
            for phase, values in report["phase_ms"].items():
                samples[phase].extend(values)
        summary["phase_ms"] = {
            phase: percentiles(values) for phase, values in sorted(samples.items())
        }
        summary["profiled_requests"] = len(reports)
        summary["model_calls"] = sum(
            report["model_calls"] for report in reports.values()
        )
        from app.core.operations import Operations

        dashboard = Operations(capacity=len(reports))
        for report in reports.values():
            if report.get("elapsed_ms") is not None:
                dashboard.record(report)
        summary["operations"] = dashboard.snapshot()
        incomplete_profile = len(reports) != len(runs)
    print(json.dumps(summary, ensure_ascii=False))
    return int(
        incomplete_profile
        or len(runs) != len(cases)
        or any(run["issue"] for run in runs)
    )


if __name__ == "__main__":
    raise SystemExit(main())
