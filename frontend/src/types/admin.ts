import type { QueryHistorySummary } from "./agent";

export type DatabaseSettings = { host: string; port: number; user: string; database: string; password_set: boolean };
export type ModelSettings = { model_name: string; base_url: string; api_key_set: boolean };
export type Settings = { db_meta: DatabaseSettings; db_dw: DatabaseSettings; llm: ModelSettings };
export type SettingsResponse = { revision: string; restart_required: boolean; effective: Settings; saved: Settings };
export type DatabaseInput = Omit<DatabaseSettings, "password_set"> & { password?: string };
export type ModelInput = Omit<ModelSettings, "api_key_set"> & { api_key?: string };
export type SettingsInput = { revision: string; db_meta: DatabaseInput; db_dw: DatabaseInput; llm: ModelInput };
export type ConnectionResult = { ok: boolean; message: string; latency_ms: number };
export type SchemaColumn = { name: string; type: string; nullable: boolean; primary_key: boolean; comment: string };
export type SchemaTable = { name: string; columns: SchemaColumn[] };
export type MetadataColumn = { name: string; role: "primary_key" | "foreign_key" | "measure" | "dimension"; description: string; alias: string[]; sync: boolean };
export type MetadataTable = { name: string; role: "fact" | "dim"; description: string; columns: MetadataColumn[] };
export type MetricCalculation = {
  operation: "sum" | "count_distinct" | "sum_per_distinct";
  grain: string;
  decimal_places?: number | null;
};

export type MetadataMetric = {
  name: string;
  description: string;
  relevant_columns: string[];
  alias: string[];
  calculation?: MetricCalculation | null;
};
export type Metadata = { revision: string; built_revision: string | null; active_version: string; dirty: boolean; tables: MetadataTable[]; metrics: MetadataMetric[] };
export type MetadataInput = Pick<Metadata, "revision" | "tables" | "metrics">;
export type Build = { id: string; status: "queued" | "running" | "done" | "error" | "interrupted"; stage: string; completed_stages: number; total_stages: number; created_at: string; updated_at: string; error: string | null; revision: string };
export type KnowledgeRelease = {
  id: string;
  revision: string;
  ready_at: string;
  counts: { tables: number; columns: number; metrics: number; column_vectors: number; metric_vectors: number; values: number };
};
export type ReleaseStatus = {
  active_version: string;
  previous_version: string | null;
  legacy_available: boolean;
  epoch: number;
  available: boolean;
  versions: KnowledgeRelease[];
};
export type Operations = {
  samples:number; p50:number|null; p95:number|null; paths:Record<string,number>; outcomes:Record<string,number>;
  model_calls:number; model_errors:number; attempts:number; retries:number; usage_calls:number;
  tokens:{input_tokens:number;output_tokens:number};cost_cny:number|null;examples:number;validated:number;
  first_pass:number; recovered:number; corrected:number;
};
export type Overview = { operations?: Operations; mode: "local" | "external"; demo_mode: boolean; maintenance: { building: boolean; blocked: boolean; active_queries: number }; counts: { tables: number; columns: number; metrics: number; queries: number }; query_status: Record<string, number>; services: { name: string; status: "ready" | "error" | "unconfigured"; message: string }[]; knowledge: Pick<Metadata, "revision" | "built_revision" | "active_version" | "dirty">; restart_required: boolean };
export type QueryPage = { items: QueryHistorySummary[]; total: number; page: number; page_size: number };
export type AuditEntry = { id: string; at: string; action: string; status: string; message: string };

export type SystemSettings = {
  query_timeout: number;
  sql_timeout: number;
  max_rows: number;
  sql_corrections: number;
  model_concurrency: number;
  model_timeout: number;
  model_retries: number;
  retry_wait: number;
  input_price: number | null;
  output_price: number | null;
  pools: { meta_size: number; dw_size: number; max_overflow: number; wait_seconds: number };
  logs: {
    console_enabled: boolean;
    console_level: string;
    file_enabled: boolean;
    file_level: string;
    directory: string;
    rotation: string;
    retention: string;
  };
};
export type SystemResponse = { revision: string; settings: SystemSettings };

export type RuntimeMode = "demo" | "local" | "external";
export type RuntimeSettings = {
  revision: string;
  mode: RuntimeMode;
  local_data_dir: string;
  retrieval: {
    model_path: string;
    dimension: number;
    embedding_host: string;
    embedding_port: number;
    qdrant_host: string;
    qdrant_port: number;
    es_host: string;
    es_port: number;
  };
  auth: {
    enabled: boolean;
    issuer: string;
    public_origin: string;
    client_id: string;
    policy_path: string;
    client_secret?: string;
    session_secret?: string;
  };
};
export type RuntimeResponse = Omit<RuntimeSettings, "auth"> & {
  storage_root: string;
  local_mode: boolean;
  auth_changed?: boolean;
  auth: RuntimeSettings["auth"] & { client_secret_set: boolean; session_secret_set: boolean };
};
