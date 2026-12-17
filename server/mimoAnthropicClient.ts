import { streamChatCompletion } from "./ai/gateway.js";
import { ArtifactExtractor } from "./ai/artifacts.js";
import type {
  ChatMessage,
  ChatRole,
  ImageContentBlock,
  MessageContent,
  TextContentBlock
} from "./ai/types.js";

export type {
  ChatMessage,
  ChatRole,
  ImageContentBlock,
  MessageContent,
  TextContentBlock
} from "./ai/types.js";
export { LlmGatewayError as UpstreamModelError } from "./ai/errors.js";

export type StreamChatOptions = {
  messages: ChatMessage[];
  enableThinking?: boolean;
  signal?: AbortSignal;
  onDelta: (content: string) => void;
  onThinkingDelta: (content: string) => void;
};

export type StreamMimoAnthropicResult = {
  rawAssistantContent: string;
  visibleAssistantContent: string;
  artifactRequests: unknown[];
};

export async function streamMimoAnthropicChat({
  messages,
  enableThinking = false,
  signal,
  onDelta,
  onThinkingDelta
}: StreamChatOptions): Promise<StreamMimoAnthropicResult> {
  const artifactExtractor = new ArtifactExtractor();
  let visibleAssistantContent = "";

  const result = await streamChatCompletion({
    provider: "mimo",
    task: "chat.stream",
    system: buildSystemPrompt(),
    messages,
    enableThinking,
    maxTokens: enableThinking ? 4096 : 2048,
    signal,
    onDelta(content) {
      const visibleDelta = artifactExtractor.push(content);
      if (visibleDelta) {
        visibleAssistantContent += visibleDelta;
        onDelta(visibleDelta);
      }
    },
    onThinkingDelta
  });

  const flushedVisibleContent = artifactExtractor.flush();
  if (flushedVisibleContent) {
    visibleAssistantContent += flushedVisibleContent;
    onDelta(flushedVisibleContent);
  }

  return {
    rawAssistantContent: result.text,
    visibleAssistantContent,
    artifactRequests: artifactExtractor.getArtifactRequests()
  };
}

function buildSystemPrompt() {
  return [
    "你是师范生实训平台的教学助手。请用中文回答，面向师范生完成教案、说课、课堂观察、实习反思等教学任务。",
    "如果用户明确要求生成可下载文件、文档、PPT、Word 或 Markdown，请在正常回答之后追加一个 artifacts JSON 块。",
    "artifacts JSON 块必须严格使用以下格式，并且不要在块外解释 JSON：",
    "<artifacts_json>",
    "{\"artifacts\":[{\"name\":\"文件名.docx\",\"type\":\"docx\",\"title\":\"标题\",\"content\":\"正文\",\"sections\":[{\"heading\":\"小节标题\",\"body\":\"段落正文\",\"bullets\":[\"要点\"]}],\"slides\":[{\"title\":\"幻灯片标题\",\"bullets\":[\"要点\"],\"notes\":\"讲稿备注\"}]}]}",
    "</artifacts_json>",
    "type 只能是 md、docx、pptx。没有文件需求时不要输出 artifacts JSON 块。"
  ].join("\n");
}
