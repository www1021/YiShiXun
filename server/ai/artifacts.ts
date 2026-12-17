import type { ChatMessage } from "./types.js";

export function compactMessages(messages: ChatMessage[]) {
  return messages
    .map((message) => {
      if (typeof message.content === "string") {
        return { role: message.role, content: message.content.trim() };
      }

      return {
        role: message.role,
        content: message.content.filter((block) =>
          block.type === "text" ? block.text.trim().length > 0 : block.source.data.length > 0
        )
      };
    })
    .filter((message) =>
      typeof message.content === "string"
        ? message.content.length > 0
        : message.content.length > 0
    );
}

export class ArtifactExtractor {
  private readonly startMarker = "<artifacts_json>";
  private readonly endMarker = "</artifacts_json>";
  private mode: "visible" | "artifact" | "done" = "visible";
  private tail = "";
  private artifactBuffer = "";

  push(chunk: string) {
    if (this.mode === "done") {
      return chunk;
    }

    if (this.mode === "artifact") {
      return this.pushArtifact(chunk);
    }

    const combined = this.tail + chunk;
    const startIndex = combined.indexOf(this.startMarker);

    if (startIndex >= 0) {
      this.mode = "artifact";
      this.tail = "";
      const visible = combined.slice(0, startIndex).trimEnd();
      return (
        visible +
        this.pushArtifact(combined.slice(startIndex + this.startMarker.length))
      );
    }

    const keepLength = Math.max(this.startMarker.length - 1, 0);

    if (combined.length <= keepLength) {
      this.tail = combined;
      return "";
    }

    const visible = combined.slice(0, combined.length - keepLength);
    this.tail = combined.slice(combined.length - keepLength);
    return visible;
  }

  flush() {
    if (this.mode === "visible") {
      const visible = this.tail;
      this.tail = "";
      return visible;
    }

    return "";
  }

  getArtifactRequests() {
    if (!this.artifactBuffer.trim()) {
      return [];
    }

    try {
      const parsed = JSON.parse(this.artifactBuffer.trim()) as {
        artifacts?: unknown[];
      };
      return Array.isArray(parsed.artifacts) ? parsed.artifacts : [];
    } catch {
      return [];
    }
  }

  private pushArtifact(chunk: string) {
    const combined = this.artifactBuffer + chunk;
    const endIndex = combined.indexOf(this.endMarker);

    if (endIndex >= 0) {
      this.artifactBuffer = combined.slice(0, endIndex);
      this.mode = "done";
      return combined.slice(endIndex + this.endMarker.length).trimStart();
    }

    this.artifactBuffer = combined;
    return "";
  }
}
