export interface TogoLMOptions {
  apiKey?: string;
  baseUrl?: string;
}

export interface Source {
  title: string;
  url: string;
  score: number;
}

export interface HistoryMessage {
  role: "user" | "assistant";
  content: string;
}

export interface QueryResponse {
  answer: string;
  sources: Source[];
  model: string;
  latency_ms: number;
  /** Step-by-step card when the question is about an administrative procedure. */
  procedure?: Record<string, unknown> | null;
}

/** Bytes to send: a photo for query(), a recording for transcribe(). */
export interface Attachment {
  data: Uint8Array | ArrayBuffer;
  mimeType: string;
}

export interface PaidPlan {
  label: string;
  monthly_fcfa: number;
  quota_per_day: number;
}

export type StreamEvent =
  | { type: "thinking"; text: string }
  | { type: "chunk"; text: string }
  | { type: "sources"; sources: Source[]; latency_ms: number }
  | { type: "error"; message: string };

export declare class TogoLMError extends Error {
  status: number;
  body: string;
}

export interface QueryParams {
  question: string;
  category?: string;
  language?: string;
  maxTokens?: number;
  history?: HistoryMessage[];
  image?: Attachment;
}

export declare class TogoLM {
  constructor(options?: TogoLMOptions);
  query(params: QueryParams): Promise<QueryResponse>;
  queryStream(params: QueryParams): AsyncGenerator<StreamEvent>;
  embed(text: string): Promise<{ embedding: number[]; model: string; token_count: number }>;
  search(q: string, params?: { category?: string; source?: string; limit?: number }): Promise<unknown>;
  categories(): Promise<{ categories: string[]; total: number }>;
  stats(): Promise<unknown>;
  documents(params?: {
    page?: number;
    pageSize?: number;
    category?: string;
    source?: string;
    language?: string;
  }): Promise<unknown>;
  document(id: string): Promise<unknown>;
  recentDocuments(params?: { limit?: number }): Promise<unknown>;
  procedures(params?: { q?: string; limit?: number; offset?: number }): Promise<unknown>;
  procedure(id: string): Promise<unknown>;
  speech(params: { text: string; language?: "fr" | "en" | "ee" | "kbp"; part?: 0 | 1 }): Promise<Uint8Array | null>;
  transcribe(params: { audio: Uint8Array | ArrayBuffer; mimeType?: string; language?: "fr" | "ee" | "kbp" }): Promise<{ text: string; [key: string]: unknown }>;
  createAlert(params: { email: string; query: string; category?: string }): Promise<unknown>;
  registerKey(params: { email: string; name: string; useCase?: string }): Promise<{
    api_key: string;
    key_prefix: string;
    plan: string;
    quota_per_day: number;
    message: string;
  }>;
  me(): Promise<unknown>;
  usage(params?: { days?: number }): Promise<unknown>;
  rotateKey(): Promise<{ api_key: string; [key: string]: unknown }>;
  plans(): Promise<{ available: boolean; plans: Record<string, PaidPlan>; networks: string[] }>;
  checkout(params: { plan: string; phone: string; network: "FLOOZ" | "TMONEY" | string; months?: number }): Promise<unknown>;
  payments(): Promise<unknown>;
  payment(identifier: string): Promise<unknown>;
}

export default TogoLM;
