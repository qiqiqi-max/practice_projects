import { expect, it } from "vitest";
import { workbook } from "./workbook";

it("exports typed values and keeps formula-like user input as text", () => {
    const [data, info] = workbook([{ 标签: "=A1", 数值: 2, 其他: null }], "=SUM(1)");
    expect(data[1][0]).toEqual({ type: String, value: "=A1" });
    expect(data[1][1]).toEqual({ type: Number, value: 2 });
    expect(data[1][2]).toBeNull();
    expect(info[1][1]).toEqual({ type: String, value: "=SUM(1)" });
});

it("includes full comparisons and indicates a truncated result", () => {
    const context = {
        metrics: [],
        date_filters: [],
        comparisons: [{ group: null, metric: "GMV", current: "100", previous: "0", rate: null }],
    };
    expect(workbook([], "", context)[2][1][4]).toBeNull();
    const partial = workbook([], "", context, true);
    expect(partial).toHaveLength(2);
    expect(partial[1][2][1]).toMatchObject({ value: "结果已截断" });
});
