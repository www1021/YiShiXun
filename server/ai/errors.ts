import type { GatewayAttempt } from "./types.js";

export type LlmErrorKind =
  | "no_provider"
  | "timeout"
  | "network"
  | "http"
  | "invalid_response"
  | "aborted"
  | "missing_config"
  | "unknown";

export type LlmGatewayErrorOptions = {
  kind?: LlmErrorKind;
  status?: number;
  provider?: string;
  model?: string;
  retryable?: boolean;
  attempts?: GatewayAttempt[];
  retryAfterMs?: number;
  cause?: unknown;
};

export class LlmGatewayError extends Error {
  readonly kind: LlmErrorKind;
  readonly status?: number;
  readonly provider?: string;
  readonly model?: string;
  readonly retryable: boolean;
  readonly attempts: GatewayAttempt[];
  readonly retryAfterMs?: number;

  constructor(message: string, options: LlmGatewayErrorOptions = {}) {
    super(message);
    this.name = "LlmGatewayError";
    this.kind = options.kind || "unknown";
    this.status = options.status;
    this.provider = options.provider;
    this.model = options.model;
    this.retryable = options.retryable ?? false;
    this.attempts = options.attempts ?? [];
    this.retryAfterMs = options.retryAfterMs;
    if (options.cause !== undefined) {
      (this as { cause?: unknown }).cause = options.cause;
    }
  }
}

export function isRetryableStatus(status: number) {
  return status === 408 || status === 409 || status === 425 || status === 429 || status >= 500;
}
