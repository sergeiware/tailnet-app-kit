export interface LiveState<T = unknown> {
  data: T | undefined;
  stale: boolean;
  error: string | null;
  mode: "idle" | "sse" | "poll";
  ageSeconds: number | null;
}

export interface LiveClientOptions<T = unknown> {
  pollIntervalSeconds: number;
  maxBackoffSeconds: number;
  base?: string;
  onChange?: (state: LiveState<T>) => void;
  EventSource?: typeof EventSource | null;
  fetch?: typeof fetch;
  now?: () => number;
  doc?: Pick<Document, "addEventListener" | "removeEventListener" | "visibilityState">;
  win?: Pick<Window, "addEventListener" | "removeEventListener" | "dispatchEvent">;
  returnWindowMs?: number;
}

export interface LiveClient<T = unknown> {
  start(): void;
  stop(): void;
  refresh(): Promise<boolean>;
  returned(): Promise<void>;
  ageSeconds(): number | null;
  state(): LiveState<T>;
}

export declare function createLiveClient<T = unknown>(options: LiveClientOptions<T>): LiveClient<T>;
export declare function formatAge(seconds: number | null | undefined): string;
export declare const REFRESH_EVENT: "tailnet:refresh";
