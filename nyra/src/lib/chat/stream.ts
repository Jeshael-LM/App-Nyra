import { previewPathPrefix } from "@/lib/preview-path-prefix";
import type { Mode } from "@/lib/chat/store";

export type Outbound = {
  role: "user" | "assistant";
  content: string;
};

export type ChatRequest = {
  mode: Mode;
  threadId: string;
  messages: Outbound[];
  profile: { name: string; note: string };
};

function apiPath(path: string): string {
  if (typeof window === "undefined") return path;
  const prefix = previewPathPrefix(window.location.hostname, window.location.pathname);
  return `${prefix ?? ""}${path}`;
}

export class ChatRequestError extends Error {
  href?: string;
  constructor(message: string, href?: string) {
    super(message);
    this.name = "ChatRequestError";
    this.href = href;
  }
}

export async function streamChat(
  input: ChatRequest,
  onDelta: (delta: string) => void,
  signal: AbortSignal,
): Promise<void> {
  const res = await fetch(apiPath("/api/chat"), {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(input),
    signal,
  });

  if (!res.ok) {
    let message = "No se pudo conectar con el asistente.";
    let href: string | undefined;
    try {
      const body = (await res.json()) as { error?: string; href?: string };
      if (typeof body.error === "string" && body.error) message = body.error;
      if (typeof body.href === "string") href = body.href;
    } catch {
      /* keep the fallback */
    }
    throw new ChatRequestError(message, href);
  }

  if (!res.body) throw new ChatRequestError("El asistente no devolvió nada.");

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  const take = (raw: string) => {
    const data = raw.trim();
    if (!data) return;
    let event: { delta?: string; error?: string; href?: string; done?: boolean };
    try {
      event = JSON.parse(data) as typeof event;
    } catch {
      return;
    }
    if (typeof event.error === "string" && event.error) {
      throw new ChatRequestError(event.error, event.href);
    }
    if (typeof event.delta === "string" && event.delta) onDelta(event.delta);
  };

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const chunks = buffer.split("\n\n");
    buffer = chunks.pop() ?? "";
    for (const chunk of chunks) {
      for (const line of chunk.split("\n")) {
        const trimmed = line.trim();
        if (!trimmed.startsWith("data:")) continue;
        take(trimmed.slice(5));
      }
    }
  }
}
