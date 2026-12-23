export declare function isInstalled(options?: { win?: Window; nav?: Navigator }): boolean;
export declare function attachPullToRefresh(options: {
  refresh: () => Promise<unknown> | unknown;
  doc?: Document;
  win?: Window;
  nav?: Navigator;
  thresholdPx?: number;
  onProgress?: (fraction: number) => void;
}): () => void;
