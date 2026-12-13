import { ArrowUpLeft } from "lucide-react";

type EmptyStateProps = {
  examples: string[];
  enterprise?: boolean;
  onUseExample: (example: string) => void;
};

const EXAMPLE_QUERIES = [
  { label: "交易与 GMV", text: "统计 2025 年第一季度各大区的 GMV，并按 GMV 从高到低排序" },
  { label: "品类与商品", text: "统计 2025 年 3 月各商品品类的销量和销售额" },
  { label: "用户与会员", text: "按会员等级统计 2025 年第一季度的订单数和销售额" },
  { label: "区域销售", text: "查询华东地区 2025 年第一季度销售额最高的前 5 个商品" },
];

export function EmptyState({ examples, enterprise = false, onUseExample }: EmptyStateProps) {
  const items = enterprise ? examples.map((text) => ({ label: "", text })) : EXAMPLE_QUERIES;

  return (
    <section className="workbench-frame mx-auto w-full px-3 py-4 sm:px-6 sm:py-5" aria-labelledby="query-examples">
      <h2 id="query-examples" className="examples-heading">示例查询</h2>
      <ul className="example-list">
        {items.map(({ label, text }) => (
          <li key={text}>
            <button type="button" onClick={() => onUseExample(text)} className="example-row">
              {label && <span className="example-category">{label}</span>}
              <span className="example-question">{text}</span>
              <ArrowUpLeft className="example-insert" aria-hidden="true" />
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}
