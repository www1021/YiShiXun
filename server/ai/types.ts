export type ChatRole = "user" | "assistant";

export type TextContentBlock = {
  type: "text";
  text: string;
};

export type ImageContentBlock = {
  type: "image";
  source: {
    type: "base64";
    media_type: string;
    data: string;
  };
};

export type MessageContent = string | Array<TextContentBlock | ImageContentBlock>;

export type ToolCall = {
  id: string;
  name: string;
  arguments: string;
};

export type ChatMessage =
  | {
      role: ChatRole;
      content: MessageContent;
      /** assistant 发起的工具调用（OpenAI tool_calls / Anthropic tool_use） */
      toolCalls?: ToolCall[];
    }
  | {
      role: "tool";
      content: string;
      /** 对应 assistant tool_calls 的调用 id */
      toolCallId: string;
      /** 工具名，便于模型理解与日志排查 */
      name?: string;
    };

export type ToolDefinition = {
  name: string;
  description: string;
  /** JSON Schema（type: "object"） */
  parameters: Record<string, unknown>;
};

export type ProviderProtocol = "openai" | "anthropic";

export type ProviderConfig = {
  id: string;
  protocol: ProviderProtocol;
  baseUrl: string;
  apiKey: string;
  model: string;
  path: string;
  headers?: Record<string, string>;
  extraBody?: Record<string, unknown>;
  maxTokensField?: "max_tokens" | "max_completion_tokens";
  includeStreamUsage?: boolean;
};

export type TokenUsage = {
  promptTokens: number;
  completionTokens: number;
  totalTokens: number;
  estimated: boolean;
};

export type GatewayAttempt = {
  provider: string;
  model: string;
  ok: boolean;
  status?: number;
  errorType?: string;
  errorMessage?: string;
  latencyMs: number;
  httpAttempts: number;
};
