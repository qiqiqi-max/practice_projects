"""Run against pnpm build artifacts with intercepted, offline API responses."""

import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from openpyxl import load_workbook
from playwright.sync_api import expect, sync_playwright

DIST = Path(__file__).resolve().parent / "dist"


def smoke(browser, width):
    page = browser.new_page(
        viewport={"width": width, "height": 820}, reduced_motion="reduce"
    )
    page.set_default_timeout(5000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    requests = []
    votes = []
    runtime = {
        "revision": "start",
        "mode": "local",
        "local_mode": True,
        "local_data_dir": ".local-data",
        "storage_root": "/data",
        "auth": {
            "enabled": False,
            "issuer": "",
            "client_id": "",
            "public_origin": "",
            "policy_path": "",
            "client_secret_set": False,
            "session_secret_set": False,
        },
        "retrieval": {
            "model_path": "models/example",
            "dimension": 1024,
            "embedding_host": "localhost",
            "embedding_port": 8081,
            "qdrant_host": "localhost",
            "qdrant_port": 6333,
            "es_host": "localhost",
            "es_port": 9200,
        },
    }
    system = {
        "revision": "first",
        "settings": {
            "query_timeout": 120,
            "sql_timeout": 30,
            "max_rows": 1000,
            "sql_corrections": 2,
            "model_concurrency": 5,
            "model_timeout": 120,
            "model_retries": 2,
            "retry_wait": 10,
            "input_price": None,
            "output_price": None,
            "pools": {
                "meta_size": 10,
                "dw_size": 10,
                "max_overflow": 10,
                "wait_seconds": 30,
            },
            "logs": {
                "console_enabled": True,
                "console_level": "INFO",
                "file_enabled": True,
                "file_level": "INFO",
                "directory": "logs",
                "rotation": "10 MB",
                "retention": "7 days",
            },
        },
    }
    item = {
        "id": "4b640237-7726-4310-a925-70bb4c614c7a",
        "query": "统计2025年3月各品牌的GMV",
        "result": [{"品牌": f"品牌{i}", "GMV": i, "销售额": i + 1} for i in range(31)],
        "result_context": {
            "metrics": [],
            "date_filters": [],
            "analysis": {"dimension": "品牌"},
            "insights": ["品牌30 的 GMV 最高。"],
            "source": "快照",
            "knowledge_version": "v1",
        },
        "status": "done",
        "sql": "SELECT 1",
        "row_count": 31,
        "summary": "查询完成",
        "created_at": "2025-04-01T00:00:00",
        "updated_at": "2025-04-01T00:00:00",
    }

    def route(handler):
        request = handler.request
        path = urlsplit(request.url).path
        if path == "/api/auth/session":
            handler.fulfill(json={"mode": "local", "user": None})
        elif path == "/api/admin/overview":
            handler.fulfill(
                json={
                    "services": [],
                    "maintenance": {"active_queries": 0},
                    "counts": {"tables": 2, "columns": 6, "metrics": 2, "queries": 1},
                    "query_status": {"done": 1},
                    "knowledge": {
                        "revision": "v1",
                        "built_revision": "v1",
                        "active_version": "v1",
                    },
                    "operations": {
                        "p50": 10,
                        "p95": 15,
                        "samples": 1,
                        "outcomes": {"result": 1},
                        "paths": {"template": 1},
                        "model_calls": 1,
                        "model_errors": 0,
                        "attempts": 1,
                        "retries": 0,
                        "usage_calls": 1,
                        "tokens": {"input_tokens": 100, "output_tokens": 120},
                        "cost_cny": 0.001,
                        "examples": 0,
                        "validated": 1,
                        "first_pass": 1,
                        "recovered": 0,
                        "corrected": 0,
                    },
                }
            )
        elif path == "/api/admin/runtime-settings":
            if request.method == "PUT":
                body = request.post_data_json
                assert body["revision"] == runtime["revision"]
                assert "client_secret_set" not in body["auth"]
                runtime.update(body)
                runtime.update(revision="updated", local_mode=False)
            handler.fulfill(json=runtime)
        elif path == "/api/admin/runtime-settings/progress":
            handler.fulfill(json={"stage": "正在校验"})
        elif path == "/api/admin/system-settings":
            if request.method == "PUT":
                assert request.post_data_json["revision"] == system["revision"]
                system.update(
                    settings=request.post_data_json["settings"], revision="second"
                )
            handler.fulfill(json=system)
        elif path == "/api/admin/queries":
            handler.fulfill(
                json={"items": [item], "total": 1, "page": 1, "page_size": 20}
            )
        elif path.endswith("/approval"):
            item["result_context"]["approved"] = "approved=true" in request.url
            handler.fulfill(json={"approved": item["result_context"]["approved"]})
        elif path == "/api/query/sources":
            handler.fulfill(json=["default", "快照"])
        elif path == "/api/query/history":
            handler.fulfill(json=[item] if requests else [])
        elif path.endswith("/feedback"):
            votes.append(request.url)
            handler.fulfill(json={"helpful": True})
        elif path.endswith(item["id"]):
            handler.fulfill(json=item)
        elif path == "/api/query":
            requests.append(request.post_data_json)
            if len(requests) > 1:
                item["result_context"]["comparisons"] = [
                    dict(
                        group="华东",
                        metric="GMV",
                        current="112.50",
                        previous="100",
                        rate=12.5,
                    )
                ]
                item["result_context"]["analysis"]["comparison"] = "环比"
            result = {
                "type": "result",
                "history_id": item["id"],
                "data": item["result"],
                "result_context": item["result_context"],
                "sql": item["sql"],
            }
            if requests[-1]["query"] == "最近销售怎么样":
                result = {
                    "type": "assessment",
                    "history_id": item["id"],
                    "status": "clarify",
                    "reason": "ambiguous_query",
                    "message": "请确认统计时间和销售指标。",
                    "questions": ["想看哪个时间段？", "想看哪个指标？"],
                    "missing_information": [],
                    "choices": {
                        "时间": ["本月", "上个月", "本季度", "上季度", "今年", "去年"],
                        "指标": ["销售额", "订单数", "销量", "客单价"],
                    },
                }
            handler.fulfill(
                body="data: " + json.dumps(result) + "\n\n",
                content_type="text/event-stream",
            )
        elif path == "/" or path.startswith("/assets/"):
            handler.fulfill(path=DIST / (path.lstrip("/") or "index.html"))
        else:
            handler.fulfill(status=404)

    page.route("**/*", route)
    if width >= 1024:
        page.add_init_script(
            """
            (() => {
              const originalFetch = window.fetch.bind(window);
              let held = false;
              window.fetch = async (input, init) => {
                const rawUrl =
                  typeof input === "string" ? input : input?.url || String(input);
                const url = new URL(rawUrl, location.href);
                const method = (init?.method || input?.method || "GET").toUpperCase();
                if (
                  held ||
                  method !== "GET" ||
                  url.pathname !== "/api/query/history" ||
                  url.searchParams.get("limit") !== "6"
                ) {
                  return originalFetch(input, init);
                }
                const response = await originalFetch(input, init);
                if (!response.ok) return response;
                const data = await response.json();
                if (!held && Array.isArray(data) && data.length === 0) {
                  held = true;
                  await new Promise((resolve) => {
                    window.releaseOldHistory = () => resolve();
                  });
                }
                return Response.json(data);
              };
            })();
            """
        )
    page.goto("http://localhost/")
    if width >= 1024:
        page.wait_for_function("() => typeof window.releaseOldHistory === 'function'")
    screenshot_dir = os.environ.get("SDQA_SCREENSHOT_DIR")

    def capture(state):
        if screenshot_dir:
            directory = Path(screenshot_dir)
            directory.mkdir(parents=True, exist_ok=True)
            page.screenshot(
                path=directory / f"{state}-{width}.png", animations="disabled"
            )

    expect(page.get_by_role("heading", name="数据查询")).to_be_visible()
    textbox = page.locator("#query-input")

    def check_bottom_composer():
        composer = page.locator(".query-composer").bounding_box()
        content = page.locator(".workbench-scroll").bounding_box()
        assert content["y"] + content["height"] <= composer["y"]
        assert (
            0 <= page.viewport_size["height"] - composer["y"] - composer["height"] <= 24
        )

    expect(page.get_by_role("heading", name="示例查询")).to_be_visible()
    check_bottom_composer()
    capture("home")
    example = page.get_by_role("button", name=re.compile(r"GMV.*GMV"))
    expect(example).to_be_visible()
    example.press("Enter")
    expect(page.locator("#query-input")).to_be_focused()
    expect(page.locator("#query-input")).to_have_value(re.compile("GMV"))
    if width < 640:
        menu = page.locator("header [aria-haspopup='dialog']").first
        assert menu.bounding_box()["height"] >= 44
        menu.click()
        expect(page.get_by_role("dialog")).to_be_visible()
        page.keyboard.press("Escape")
        expect(page.get_by_role("dialog")).not_to_be_visible()
        expect(menu).to_be_focused()

    def button(name):
        return page.get_by_role("button", name=name, exact=True).first

    page.get_by_label("数据源").select_option("快照")
    textbox.fill(item["query"])
    textbox.press("Enter")
    expect(page.get_by_text("品牌30 的 GMV 最高。")).to_be_visible()
    if width >= 1024:
        page.wait_for_function(
            """
            (queryId) => {
              const runs = JSON.parse(
                localStorage.getItem("smart-data-querying-agent.recent-runs") || "[]"
              );
              return runs.some((run) => run && run.id === queryId);
            }
            """,
            arg=item["id"],
        )
        page.evaluate("window.releaseOldHistory()")
        page.evaluate(
            "() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
        )
        expect(page.locator("aside").get_by_text(item["query"]).first).to_be_visible()
    button("按数值排名").click()
    page.get_by_label("选择指标").select_option("")
    expect(page.get_by_text(re.compile("堆叠总长"))).to_be_visible()
    page.get_by_role("tab", selected=True).scroll_into_view_if_needed()
    check_bottom_composer()
    capture("chart")
    chart = page.get_by_role("tab", selected=True)
    chart.focus()
    page.keyboard.press("End")
    sql = page.get_by_role("tab", name="执行 SQL", selected=True)
    expect(sql).to_be_focused()
    assert (
        sql.evaluate("(element) => getComputedStyle(element).outlineStyle") == "solid"
    )
    page.keyboard.press("ArrowLeft")
    expect(page.get_by_role("tab", name="数据报表", selected=True)).to_be_focused()
    expect(page.get_by_role("tabpanel", name="数据报表")).to_be_visible()
    assert button("导出 Excel").bounding_box()["height"] >= 44
    button("下一页").click()
    expect(page.locator("tbody tr")).to_have_count(6)
    page.get_by_label("筛选结果").fill("品牌30")
    expect(page.locator("tbody tr")).to_have_count(1)
    page.get_by_label("筛选结果").fill("")
    page.get_by_role("button", name=re.compile("^GMV")).first.click()
    page.get_by_role("button", name=re.compile("^GMV")).first.click()
    expect(page.locator("tbody tr").first).to_contain_text("品牌30")
    button("导出 Excel").scroll_into_view_if_needed()
    capture("table")
    with page.expect_download() as download:
        button("导出 Excel").click()
    with download.value.path().open("rb") as data:
        book = load_workbook(data)
        assert book.sheetnames == ["查询结果", "分析口径"]
        assert (
            book.worksheets[0].max_row == 32 and book.worksheets[0]["B32"].value == 30
        )
        book.close()
    button("有帮助").click()
    expect(button("有帮助")).to_have_attribute("aria-pressed", "true")
    assert "helpful=true" in votes[0]
    button("收藏到看板").click()
    button("看板 1").click()
    expect(page.get_by_role("dialog").get_by_text(item["query"])).to_be_visible()
    button("关闭").click()
    button("环比").click()
    expect(textbox).to_have_value("环比")
    textbox.press("Enter")
    expect(page.get_by_text("品牌30 的 GMV 最高。")).to_have_count(2)
    assert requests[-1]["analysis_history_id"] == item["id"]
    assert requests[-1]["source"] == "快照"
    expect(page.get_by_text("+12.50%", exact=True)).to_be_visible()
    with page.expect_download() as second:
        page.get_by_role("button", name="导出 Excel").last.click()
    with second.value.path().open("rb") as data:
        book = load_workbook(data)
        assert book["期间对比"]["E2"].value == 12.5
        book.close()
    page.get_by_label("数据源").select_option("default")
    textbox.fill("最近销售怎么样")
    textbox.press("Enter")
    button("上个月").click()
    button("订单数").click()
    button("销售额").click()
    expect(textbox).to_have_value("上个月，销售额")
    expect(button("销售额")).to_have_attribute("aria-pressed", "true")
    assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
    check_bottom_composer()
    button("提交补充").click()
    expect(page.get_by_text("品牌30 的 GMV 最高。")).to_be_visible()
    assert requests[-1]["parent_history_id"] == item["id"]
    assert requests[-1]["query"] == "上个月，销售额"
    expect(button("上个月")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
    if width > 1000:
        item["result_context"].update(source="default", helpful=True)
        page.goto("http://localhost/#/admin")
        expect(page.get_by_text("¥ 0.001000")).to_be_visible()
        capture("admin")
        page.get_by_text("查询与审计", exact=True).first.click()
        page.get_by_label("用户反馈与示例").select_option("positive")
        button("查看查询 " + item["query"]).click()
        button("审核通过，加入 SQL 示例").click()
        expect(button("撤回 SQL 示例")).to_be_visible()
        button("撤回 SQL 示例").click()
        expect(button("审核通过，加入 SQL 示例")).to_be_visible()
        page.keyboard.press("Escape")
    else:
        page.goto("http://localhost/#/admin")
    if width < 850:
        button("打开导航").click()
    button("系统配置").click()
    expect(page.get_by_label("问数总超时", exact=True)).to_have_value("120")
    capture("system")
    page.get_by_label("最大返回行数", exact=True).fill("800")
    button("模型与费用").click()
    page.get_by_label("输入单价", exact=True).fill("0.25")
    button("连接池").click()
    page.get_by_label("业务数仓连接池大小", exact=True).fill("12")
    button("日志").click()
    page.get_by_role("switch", name="控制台日志").click()
    page.get_by_label("文件日志级别", exact=True).select_option("WARNING")
    button("保存配置").click()
    expect(page.get_by_text("系统配置已保存并生效。")).to_be_in_viewport()
    assert system["settings"]["input_price"] == 0.25
    assert system["settings"]["pools"]["dw_size"] == 12
    assert system["settings"]["logs"]["console_enabled"] is False
    assert system["settings"]["logs"]["file_level"] == "WARNING"
    button("查询与 SQL").click()
    expect(page.get_by_label("最大返回行数", exact=True)).to_have_value("800")
    button("运行模式").click()
    expect(button("本地模式")).to_have_attribute("aria-pressed", "true")
    page.locator(".adm-main").evaluate("el => el.scrollTo(0,0)")
    capture("runtime")
    button("外部服务模式").click()
    button("存储管理").click()
    page.get_by_label("数据目录", exact=True).fill("workspace-02")
    button("企业认证").click()
    toggle = page.get_by_role("switch", name="启用企业登录")
    toggle.click()
    expect(page.get_by_label("客户端密钥", exact=True)).to_have_attribute(
        "type", "password"
    )
    toggle.click()
    button("检索服务").click()
    page.get_by_label("Qdrant 端口", exact=True).fill("6450")
    button("保存运行环境").click()
    expect(page.get_by_text("运行环境已更新并生效。")).to_be_in_viewport()
    assert runtime["retrieval"]["qdrant_port"] == 6450
    assert runtime["local_data_dir"] == "workspace-02"
    assert runtime["mode"] == "external"
    assert page.locator(".adm-main").evaluate(
        "(el) => el.scrollWidth <= el.clientWidth"
    )
    assert not errors, errors
    page.close()
    print(f"Passed {width}px")


def pilot_smoke(browser, width):
    page = browser.new_page(
        viewport={"width": width, "height": 820}, reduced_motion="reduce"
    )
    page.set_default_timeout(5000)
    exports = []
    requests = []
    history_id = "ea332135-8604-4d7b-9ca6-f05cb971325f"
    question = "统计2025年第一季度各大区的GMV"
    token = "offline-fixture-csrf"
    result_context = {
        "metrics": [
            {
                "name": "GMV",
                "definition": "试点成交金额",
                "contract_version": "regional-orders-v1",
            }
        ],
        "date_filters": ["20250101 ≤ 日期 < 20250401"],
        "knowledge_version": "fixture-v1",
        "source": "default",
    }
    row = {"大区": "华北", "GMV": 12}
    item = {
        "id": history_id,
        "query": question,
        "result": [row],
        "result_context": result_context,
        "status": "done",
        "sql": "SELECT 1",
        "row_count": 1,
        "summary": "查询完成",
        "created_at": "2025-04-01T00:00:00",
        "updated_at": "2025-04-01T00:00:00",
    }

    def route(handler):
        request = handler.request
        path = urlsplit(request.url).path
        if path == "/api/auth/session":
            handler.fulfill(
                json={
                    "mode": "oidc",
                    "csrf_token": token,
                    "session_marker": "fixture",
                    "expires_in": 720,
                    "user": {
                        "id": "fixture",
                        "name": "模拟用户",
                        "department": "华北运营",
                        "role": "analyst",
                    },
                }
            )
        elif path == "/api/query/sources":
            handler.fulfill(json=["default"])
        elif path == "/api/query/history":
            handler.fulfill(json=[item] if requests else [])
        elif path == f"/api/query/history/{history_id}/export":
            exports.append((request.method, request.headers.get("x-csrf-token")))
            if len(exports) == 1:
                handler.fulfill(status=404)
            else:
                handler.fulfill(json={**item, "result": [{**row, "GMV": 42}]})
        elif path == "/api/query":
            requests.append(request.post_data_json)
            handler.fulfill(
                body="data: "
                + json.dumps(
                    {
                        "type": "result",
                        "history_id": history_id,
                        "data": [row],
                        "result_context": result_context,
                        "sql": item["sql"],
                    }
                )
                + "\n\n",
                content_type="text/event-stream",
            )
        elif path == "/" or path.startswith("/assets/"):
            handler.fulfill(path=DIST / (path.lstrip("/") or "index.html"))
        else:
            handler.fulfill(status=404)

    page.route("**/*", route)
    page.goto("http://localhost/")
    textbox = page.locator("#query-input")
    textbox.fill(question)
    textbox.press("Enter")
    export = page.get_by_role("button", name="导出 Excel")
    export.click()
    expect(page.get_by_role("alert", name="")).to_contain_text("无法复制或导出")
    with page.expect_download() as download:
        export.click()
    with download.value.path().open("rb") as data:
        book = load_workbook(data)
        assert book.worksheets[0]["B2"].value == 42  # Not the value already on screen.
        assert ("GMV · 试点口径版本", "regional-orders-v1") in [
            tuple(row) for row in book.worksheets[1].values
        ]
        book.close()
    assert exports == [("POST", token), ("POST", token)]
    page.get_by_role("button", name="调整统计期间").click()
    expect(textbox).to_be_focused()
    textbox.fill("2025年1月")
    textbox.press("Enter")
    expect(export).to_have_count(2)
    assert requests[-1]["analysis_history_id"] == history_id
    assert requests[-1]["query"] == "2025年1月"
    page.close()
    print(f"Passed enterprise authorization and export {width}px")


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for width in (1440, 390):
            smoke(browser, width)
            pilot_smoke(browser, width)
        browser.close()
