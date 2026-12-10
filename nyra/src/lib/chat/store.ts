import { create } from "zustand";
import { persist } from "zustand/middleware";

export type Mode = "hablar" | "preguntar" | "desarrollar";

export type ChatMessage = {
  id: string;
  role: "user" | "assistant";
  content: string;
  href?: string;
};

export type Thread = {
  id: string;
  title: string;
  mode: Mode;
  messages: ChatMessage[];
  updatedAt: number;
};

export type Profile = {
  name: string;
  note: string;
};

type State = {
  threads: Thread[];
  activeId: string | null;
  profile: Profile;
  setActive: (id: string | null) => void;
  setMode: (mode: Mode) => void;
  setProfile: (profile: Partial<Profile>) => void;
  beginTurn: (content: string, mode: Mode) => { threadId: string; messages: ChatMessage[] };
  commitAssistant: (threadId: string, content: string, href?: string) => void;
  removeThread: (id: string) => void;
};

const MAX_THREADS = 30;
const MAX_MESSAGES = 40;

function uid(): string {
  return crypto.randomUUID();
}

function titleFrom(content: string): string {
  const line = content.replace(/\s+/g, " ").trim();
  if (!line) return "Nueva conversación";
  return line.length > 42 ? `${line.slice(0, 42)}…` : line;
}

export const useChatStore = create<State>()(
  persist(
    (set, get) => ({
      threads: [],
      activeId: null,
      profile: { name: "", note: "" },
      setActive: (activeId) => set({ activeId }),
      setMode: (mode) => {
        const activeId = get().activeId;
        if (!activeId) return;
        set({
          threads: get().threads.map((thread) =>
            thread.id === activeId ? { ...thread, mode } : thread,
          ),
        });
      },
      setProfile: (profile) => set({ profile: { ...get().profile, ...profile } }),
      beginTurn: (content, mode) => {
        const now = Date.now();
        const message: ChatMessage = { id: uid(), role: "user", content };
        const current = get().threads;
        let threadId = get().activeId;
        let threads: Thread[];
        if (!threadId || !current.some((thread) => thread.id === threadId)) {
          threadId = uid();
          threads = [
            {
              id: threadId,
              title: titleFrom(content),
              mode,
              messages: [message],
              updatedAt: now,
            },
            ...current,
          ].slice(0, MAX_THREADS);
        } else {
          threads = current
            .map((thread) =>
              thread.id === threadId
                ? {
                    ...thread,
                    mode,
                    title: thread.messages.length === 0 ? titleFrom(content) : thread.title,
                    messages: [...thread.messages, message].slice(-MAX_MESSAGES),
                    updatedAt: now,
                  }
                : thread,
            )
            .sort((a, b) => b.updatedAt - a.updatedAt);
        }
        set({ threads, activeId: threadId });
        const saved = threads.find((thread) => thread.id === threadId);
        return { threadId, messages: saved?.messages ?? [message] };
      },
      commitAssistant: (threadId, content, href) => {
        const text = content.trim();
        if (!text) return;
        set({
          threads: get().threads.map((thread) =>
            thread.id === threadId
              ? {
                  ...thread,
                  messages: [
                    ...thread.messages,
                    {
                      id: uid(),
                      role: "assistant" as const,
                      content: text,
                      href: href || undefined,
                    },
                  ].slice(-MAX_MESSAGES),
                  updatedAt: Date.now(),
                }
              : thread,
          ),
        });
      },
      removeThread: (idToRemove) => {
        const threads = get().threads.filter((thread) => thread.id !== idToRemove);
        const activeId =
          get().activeId === idToRemove ? null : get().activeId;
        set({ threads, activeId });
      },
    }),
    {
      name: "cirrus-v1",
      partialize: (state) => ({
        threads: state.threads,
        activeId: state.activeId,
        profile: state.profile,
      }),
    },
  ),
);

export const MODES: { id: Mode; label: string; hint: string }[] = [
  { id: "hablar", label: "Hablar", hint: "Una conversación, sin formato de informe." },
  { id: "preguntar", label: "Preguntar", hint: "La respuesta primero, luego el contexto." },
  { id: "desarrollar", label: "Desarrollar", hint: "Código usable y el paso siguiente." },
];
