export interface UpdateGateOptions {
  apply: () => unknown;
  onNotice?: (notice: { apply: () => unknown }) => void;
  noticeAfterSeconds?: number;
  doc?: Document;
  win?: Window;
  store?: Storage;
  now?: () => number;
  justOpenedSeconds?: number;
}

export interface UpdateGate {
  ready(): void;
  consider(): boolean;
  applyNow(): unknown;
  isWaiting(): boolean;
  attach(): void;
  detach(): void;
}

export declare function canApplyNow(options?: { doc?: Document }): boolean;
export declare function savePlace(options?: { win?: Window; store?: Storage }): boolean;
export declare function restorePlace(options?: { win?: Window; store?: Storage }): boolean;
export declare function createUpdateGate(options: UpdateGateOptions): UpdateGate;
