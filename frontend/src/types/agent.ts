/**
 * 智能体类型定义
 * 定义问数智能体前端使用的 SSE 事件、流程步骤和聊天消息类型
 */
export type ProgressStatus = "running" | "success" | "error";

export type ProgressEvent = {
  type: "progress";
  step: string;
  status: ProgressStatus;
};

export type ResultEvent = {
  type: "result";
  history_id?: string;
  data: unknown;
  // 结果超过后端行数上限被截断时为 true，旧版后端不返回该字段
  truncated?: boolean;
  // 实际执行的 SQL
  sql?: string;
  result_context?: ResultContext;
};

export type ResultContext = {
  analysis?: { metrics: string[]; start: number; end: number; dimension?: string; comparison?: string; region?: string };
  insights?: string[];
  comparisons?: Array<{ group: string | null; metric: string; current: string | null; previous: string | null; rate: number | null }>;
  source?: string;
  helpful?: boolean;
  approved?: boolean;
  estimated_rows?: number;
  metrics: Array<{ name: string; definition: string; formula?: string; grain?: string; contract_version?: string; governance?: Record<string, string> }>;
  date_filters: string[];
  department?: string;
  knowledge_version?: string;
};

export type ErrorEvent = {
  type: "error";
  code?: string;
  message: string;
  // SQL 校验多次失败时带上最后一次的 SQL
  sql?: string | null;
};

export type QueryResponse = {
  status: "clarify" | "unsupported";
  reason: "ambiguous_query" | "missing_data" | "undefined_metric" | "inconsistent_metric";
  message: string;
  questions: string[];
  missing_information: string[];
  choices?: Record<string, string[]>;
};

export type AssessmentEvent = QueryResponse & {
  type: "assessment";
  history_id: string;
};

export type AgentEvent = ProgressEvent | ResultEvent | ErrorEvent | AssessmentEvent;

export type StepState = {
  step: string;
  status: ProgressStatus;
  // 第一次收到该步骤事件的时间，和 updatedAt 一起算出步骤耗时
  startedAt: number;
  updatedAt: number;
};

export type ChatMessage = {
  historyId?: string;
  id: string;
  role: "user" | "assistant";
  content: string;
  createdAt: number;
  // 回答结束的时间，用来计算执行耗时；历史记录打开时没有该值
  finishedAt?: number;
  status?: "streaming" | "done" | "error" | "stopped" | "clarify" | "unsupported";
  response?: QueryResponse;
  steps?: StepState[];
  result?: unknown;
  resultContext?: ResultContext;
  truncated?: boolean;
  sql?: string;
  // 回答对应的用户问题，用于导出文件名
  query?: string;
  error?: string;
};

export type RunStatus = "running" | "done" | "error" | "stopped" | "clarify" | "unsupported";

export type RunSummary = {
  id: string;
  query: string;
  status: RunStatus;
  summary: string;
  createdAt: number;
  updatedAt: number;
  rows?: number;
  activeStep?: string;
  error?: string;
  result?: unknown;
  resultContext?: ResultContext;
  sql?: string;
};

export type QueryHistorySummary = {
  id: string;
  query: string;
  status: RunStatus;
  summary: string | null;
  row_count: number;
  error: string | null;
  created_at: string;
  updated_at: string;
};

export type QueryHistoryItem = QueryHistorySummary & {
  result: unknown;
  // 旧记录没有保存 SQL，值为 null
  sql: string | null;
  response?: QueryResponse | null;
  result_context?: ResultContext | null;
};
