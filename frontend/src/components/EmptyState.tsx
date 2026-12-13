import { ArrowUpRight } from "lucide-react";

type EmptyStateProps = {
  examples?: string[];
  onUseExample: (example: string) => void;
};

const EXAMPLE_QUERIES = [
  { label: "交易与 GMV", text: "统计 2025 年第一季度各大区的 GMV，并按 GMV 从高到低排序" },
  { label: "品类与商品", text: "统计 2025 年 3 月各商品品类的销量和销售额" },
  { label: "用户与会员", text: "按会员等级统计 2025 年第一季度的订单数和销售额" },
  { label: "区域销售", text: "查询华东地区 2025 年第一季度销售额最高的前 5 个商品" },
];

export function EmptyState({ examples, onUseExample }: EmptyStateProps) {
  const items = examples?.map(text => ({ label: "", text })) ?? EXAMPLE_QUERIES;

  return (
    <section className="workbench-frame mx-auto w-full px-4 pb-8 sm:px-8" aria-labelledby="query-examples">
      <h2 id="query-examples" className="examples-heading">示例查询</h2>
      <ul className="example-list">
        {items.map(({ label, text }, index) => (
          <li key={text}>
            <button type="button" onClick={() => onUseExample(text)} className="example-row">
              {label && <ExampleArt index={index} />}
              {label && <span className="example-category">{label}</span>}
              <span className="example-question">{text}</span>
              <ArrowUpRight className="example-insert" aria-hidden="true" />
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}

const illustrations = [
  <g>
    {[30, 50, 72].map((height, i) => (
      <rect key={height} x={14 + i * 26} y={82 - height} width="21" height={height} rx="6" opacity={0.64 + i * 0.18} />
    ))}
    <path d="M17 46 40 24l10 4L68 10m-13 0h13v13" fill="none" stroke="currentColor" strokeWidth="5" strokeLinecap="round" strokeLinejoin="round" />
  </g>,
  <g stroke="white" strokeWidth="2" strokeLinejoin="round">
    <path d="M50 6 91 26 50 47 9 26Z" opacity=".65" />
    <path d="M9 26 50 47V91L9 69Z" opacity=".84" />
    <path d="M91 26 50 47V91L91 69Z" />
    <path d="M29 16 70 37v17" strokeWidth="7" fill="none" opacity=".78" />
  </g>,
  <g>
    <g opacity=".52"><circle cx="70" cy="31" r="15"/><path d="M46 72a24 24 0 0 1 48 0q0 6-6 6H46Z"/></g>
    <circle cx="37" cy="30" r="19"/>
    <path d="M5 79a32 27 0 0 1 64 0q0 6-7 6H12q-7 0-7-6" stroke="white" strokeWidth="2"/>
  </g>,
  <g>
    <ellipse cx="50" cy="81" rx="39" ry="10" opacity=".24" />
    <path fillRule="evenodd" d="M50 84S18 55 18 37a32 32 0 1 1 64 0c0 18-32 47-32 47Zm0-60a13 13 0 1 0 0 26 13 13 0 1 0 0-26Z"/>
  </g>,
];

function ExampleArt({ index }: { index: number }) {
  const id = 'example-tint-' + index;
  return (
    <svg className="example-art" viewBox="0 0 100 100" aria-hidden="true" fill={`url(#${id})`}>
      <defs>
        <linearGradient id={id} x2="70%" y2="100%">
          <stop stopColor="currentColor" stopOpacity=".35" />
          <stop offset="1" stopColor="currentColor" />
        </linearGradient>
      </defs>
      {illustrations[index]}
    </svg>
  );
}
