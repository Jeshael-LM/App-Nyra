import { useEffect, useRef, useState } from "react";
import { ArrowUp, ChevronRight, Menu, Plus, Settings, Square, Trash2 } from "lucide-react";
import { Markdown } from "@/components/cirrus/markdown";
import { ChatRequestError, streamChat } from "@/lib/chat/stream";
import { MODES, useChatStore, type Mode } from "@/lib/chat/store";

const SUGGESTIONS: { mode: Mode; label: string; text: string }[] = [
  {
    mode: "preguntar",
    label: "Preguntar",
    text: "Explícame en pocas líneas qué significa una API de nube a nube.",
  },
  {
    mode: "desarrollar",
    label: "Desarrollar",
    text: "Escríbeme una función TypeScript que valide un correo, y dime cómo probarla.",
  },
  {
    mode: "hablar",
    label: "Hablar",
    text: "Ayúdame a ordenar lo que tengo que hacer hoy, sin convertirlo en una lista enorme.",
  },
];

function relTime(ts: number): string {
  const seconds = Math.max(0, Date.now() - ts) / 1000;
  if (seconds < 60) return "ahora";
  if (seconds < 3600) return `hace ${Math.floor(seconds / 60)} min`;
  if (seconds < 86400) return `hace ${Math.floor(seconds / 3600)} h`;
  return `hace ${Math.floor(seconds / 86400)} d`;
}

export function NyraApp() {
  const threads = useChatStore((s) => s.threads);
  const activeId = useChatStore((s) => s.activeId);
  const profile = useChatStore((s) => s.profile);
  const setActive = useChatStore((s) => s.setActive);
  const setMode = useChatStore((s) => s.setMode);
  const setProfile = useChatStore((s) => s.setProfile);
  const beginTurn = useChatStore((s) => s.beginTurn);
  const commitAssistant = useChatStore((s) => s.commitAssistant);
  const removeThread = useChatStore((s) => s.removeThread);

  const active = threads.find((thread) => thread.id === activeId) ?? null;
  const [draftMode, setDraftMode] = useState<Mode>("hablar");
  const mode = active?.mode ?? draftMode;
  const modeHint = MODES.find((item) => item.id === mode)?.hint ?? "";

  const [draft, setDraft] = useState("");
  const [open, setOpen] = useState(false);
  const [panel, setPanel] = useState<"chats" | "settings">("chats");
  const [pendingDelete, setPendingDelete] = useState<string | null>(null);
  const [live, setLive] = useState<{ threadId: string; content: string } | null>(null);

  const gen = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const scrollerRef = useRef<HTMLDivElement>(null);
  const stickRef = useRef(true);
  const inputRef = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  useEffect(() => {
    if (!stickRef.current) return;
    const el = scrollerRef.current;
    if (!el) return;
    el.scrollTop = el.scrollHeight;
  }, [active?.messages, live?.content, activeId]);

  function resizeInput(el: HTMLTextAreaElement) {
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 128)}px`;
  }

  function stop() {
    abortRef.current?.abort();
  }

  function nueva() {
    stop();
    setActive(null);
    setDraftMode("hablar");
    setOpen(false);
    setPanel("chats");
    setDraft("");
  }

  function openThread(id: string) {
    stop();
    setActive(id);
    setOpen(false);
    setPanel("chats");
  }

  function remove(id: string) {
    if (live?.threadId === id) {
      gen.current += 1;
      abortRef.current?.abort();
      abortRef.current = null;
      setLive(null);
    }
    removeThread(id);
    setPendingDelete(null);
  }

  function chooseMode(next: Mode) {
    if (active) setMode(next);
    else setDraftMode(next);
  }

  async function send(text: string, modeOverride?: Mode) {
    const content = text.trim();
    if (!content || live) return;
    const nextMode = modeOverride ?? (active?.mode ?? draftMode);
    if (modeOverride && !active) setDraftMode(modeOverride);
    const { threadId, messages } = beginTurn(content, nextMode);
    setDraft("");
    if (inputRef.current) inputRef.current.style.height = "auto";
    stickRef.current = true;

    const token = ++gen.current;
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    let acc = "";
    setLive({ threadId, content: "" });
    const snapshot = useChatStore.getState().profile;

    try {
      await streamChat(
        {
          mode: nextMode,
          threadId,
          messages: messages.map((message) => ({ role: message.role, content: message.content })),
          profile: snapshot,
        },
        (delta) => {
          if (gen.current !== token) return;
          acc += delta;
          setLive({ threadId, content: acc });
        },
        ctrl.signal,
      );
      if (gen.current !== token) return;
      commitAssistant(
        threadId,
        acc.trim() ? acc : "No hubo respuesta. Inténtalo otra vez.",
      );
    } catch (error) {
      if (gen.current !== token) return;
      if (ctrl.signal.aborted) {
        if (acc.trim()) commitAssistant(threadId, acc);
        return;
      }
      const message = error instanceof Error ? error.message : "No se pudo hablar con el asistente.";
      const href = error instanceof ChatRequestError ? error.href : undefined;
      commitAssistant(threadId, acc.trim() ? `${acc}\n\n${message}` : message, href);
    } finally {
      if (gen.current === token) {
        setLive(null);
        abortRef.current = null;
      }
    }
  }

  const busy = live !== null;
  const greeting = profile.name.trim();

  return (
    <div className="flex h-dvh overflow-hidden bg-bg text-fg">
      {open ? (
        <button
          type="button"
          className="fixed inset-0 z-30 bg-ink/30 md:hidden"
          aria-label="Cerrar menú"
          onClick={() => setOpen(false)}
        />
      ) : null}

      <aside className={`nav-drawer top-safe flex-col bg-bg-deep md:border-r md:border-border ${open ? "nav-open" : ""}`}>
        <div className="px-4 pt-5 pb-4">
          <p className="font-display text-4xl leading-none italic">Nyra</p>
          <p className="pt-2 text-sm text-muted">Asistente, nube a nube</p>
        </div>
        <div className="px-3 pb-3">
          <button
            type="button"
            className="icon-btn flex h-11 w-full items-center gap-2 rounded-md border border-border bg-surface px-3 text-sm font-medium"
            onClick={nueva}
          >
            <Plus className="size-4" />
            Nueva conversación
          </button>
        </div>

        {panel === "settings" ? (
          <form className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto px-4 pb-4" onSubmit={(e) => e.preventDefault()}>
            <button
              type="button"
              className="self-start text-sm font-medium text-accent"
              onClick={() => setPanel("chats")}
            >
              Volver
            </button>
            <div className="space-y-2">
              <label htmlFor="tu-nombre" className="text-sm font-medium">
                Tu nombre
              </label>
              <input
                id="tu-nombre"
                value={profile.name}
                maxLength={40}
                placeholder="Cómo debe llamarte"
                onChange={(e) => setProfile({ name: e.target.value.slice(0, 40) })}
                className="h-11 w-full rounded-md border border-border bg-surface px-3 text-base outline-none"
              />
            </div>
            <div className="space-y-2">
              <label htmlFor="tu-nota" className="text-sm font-medium">
                Cómo quieres que te ayude
              </label>
              <textarea
                id="tu-nota"
                value={profile.note}
                maxLength={400}
                rows={5}
                placeholder="Por ejemplo: español de México, respuestas cortas, estoy aprendiendo Python."
                onChange={(e) => setProfile({ note: e.target.value.slice(0, 400) })}
                className="w-full resize-none rounded-md border border-border bg-surface px-3 py-3 text-base outline-none"
              />
            </div>
            <p className="text-sm text-muted">
              Se guarda en este teléfono y viaja con cada mensaje. La nube responde; la clave no sale del servidor.
            </p>
          </form>
        ) : (
          <>
            <div className="min-h-0 flex-1 overflow-y-auto px-2 pb-2">
              {threads.length === 0 ? (
                <p className="px-2 py-6 text-sm text-muted">Todavía no hay conversaciones.</p>
              ) : (
                <ul className="space-y-1">
                  {threads.map((thread) => {
                    const selected = thread.id === activeId;
                    return (
                      <li key={thread.id}>
                        <div className={`flex items-stretch rounded-md border ${selected ? "border-border bg-surface" : "border-transparent"}`}>
                          <button
                            type="button"
                            className="min-w-0 flex-1 px-3 py-3 text-left"
                            onClick={() => openThread(thread.id)}
                          >
                            <span className="block truncate text-sm font-medium">{thread.title}</span>
                            <span className="mt-1 block text-xs text-muted">
                              {MODES.find((item) => item.id === thread.mode)?.label} · {relTime(thread.updatedAt)}
                            </span>
                          </button>
                          {pendingDelete === thread.id ? (
                            <button
                              type="button"
                              className="px-3 text-sm font-medium text-danger"
                              onClick={() => remove(thread.id)}
                            >
                              Borrar
                            </button>
                          ) : (
                            <button
                              type="button"
                              className="icon-btn px-3 text-subtle"
                              aria-label={`Borrar ${thread.title}`}
                              onClick={() => setPendingDelete(thread.id)}
                            >
                              <Trash2 className="size-4" />
                            </button>
                          )}
                        </div>
                      </li>
                    );
                  })}
                </ul>
              )}
            </div>
            <div className="border-t border-border p-3">
              <button
                type="button"
                className="icon-btn flex h-11 w-full items-center gap-2 rounded-md px-3 text-sm font-medium"
                onClick={() => setPanel("settings")}
              >
                <Settings className="size-4" />
                Ajustes
              </button>
            </div>
          </>
        )}
      </aside>

      <section className="flex min-w-0 flex-1 flex-col">
        <header className="top-safe border-b border-border bg-surface">
          <div className="flex items-center gap-2 px-3 py-2 md:px-5">
            <button
              type="button"
              className="icon-btn inline-flex size-11 items-center justify-center rounded-md md:hidden"
              aria-label="Conversaciones"
              onClick={() => setOpen(true)}
            >
              <Menu className="size-5" />
            </button>
            <div className="min-w-0 flex-1">
              {active ? (
                <>
                  <h1 className="truncate text-sm font-medium">{active.title}</h1>
                  <p className="truncate text-xs text-muted">Nube a nube</p>
                </>
              ) : (
                <p className="hidden text-sm font-medium md:block">Nueva conversación</p>
              )}
            </div>
            <button
              type="button"
              className="icon-btn inline-flex size-11 items-center justify-center rounded-md md:hidden"
              aria-label="Nueva conversación"
              onClick={nueva}
            >
              <Plus className="size-5" />
            </button>
          </div>
          {busy ? (
            <div className="think-bar" role="status" aria-label="Nyra está escribiendo">
              <span />
            </div>
          ) : null}
        </header>

        <div
          ref={scrollerRef}
          className="min-h-0 flex-1 overflow-y-auto"
          onScroll={(event) => {
            const el = event.currentTarget;
            stickRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
          }}
        >
          {!active ? (
            <div className="mx-auto flex min-h-full max-w-xl flex-col justify-center px-4 py-10">
              <p className="text-sm text-muted">Asistente personal</p>
              <h1 className="pt-2 font-display text-5xl leading-none italic">Nyra</h1>
              <p className="max-w-md pt-4 text-base">
                {greeting ? `Hola, ${greeting}. ` : ""}
                Pregunta, conversa o desarrolla desde el teléfono. La respuesta vuelve desde la nube.
              </p>
              <div className="mt-8 space-y-2">
                {SUGGESTIONS.map((item) => (
                  <button
                    key={item.text}
                    type="button"
                    className="flex w-full items-center gap-3 rounded-lg border border-border bg-surface px-4 py-3 text-left"
                    disabled={busy}
                    onClick={() => void send(item.text, item.mode)}
                  >
                    <span className="min-w-0 flex-1">
                      <span className="block text-xs font-medium text-accent">{item.label}</span>
                      <span className="mt-1 block text-sm">{item.text}</span>
                    </span>
                    <ChevronRight className="size-4 shrink-0 text-subtle" />
                  </button>
                ))}
              </div>
            </div>
          ) : (
            <div className="mx-auto flex max-w-3xl flex-col gap-5 px-4 py-5 md:px-6" role="log" aria-label="Conversación">
              {active.messages.map((message) =>
                message.role === "user" ? (
                  <div key={message.id} className="flex justify-end">
                    <p className="w-fit max-w-full rounded-xl bg-ink px-4 py-3 break-words whitespace-pre-wrap text-paper md:max-w-md">
                      {message.content}
                    </p>
                  </div>
                ) : (
                  <article key={message.id} className="max-w-2xl rounded-xl border border-border bg-surface px-4 py-4">
                    <p className="pb-2 font-display text-base italic leading-none">Nyra</p>
                    <Markdown source={message.content} />
                    {message.href ? (
                      <a
                        href={message.href}
                        target="_blank"
                        rel="noreferrer"
                        className="mt-3 inline-flex text-sm font-medium text-accent underline"
                      >
                        Ver créditos
                      </a>
                    ) : null}
                  </article>
                ),
              )}
              {live && live.threadId === active.id ? (
                <article className="max-w-2xl rounded-xl border border-border bg-surface px-4 py-4" aria-live="polite">
                  <p className="pb-2 font-display text-base italic leading-none">Nyra</p>
                  {live.content ? (
                    <Markdown source={live.content} />
                  ) : (
                    <p className="text-muted">Escribiendo…</p>
                  )}
                </article>
              ) : null}
            </div>
          )}
        </div>

        <form
          className="composer-pad border-t border-border bg-bg px-3 pt-3 md:px-5"
          onSubmit={(event) => {
            event.preventDefault();
            void send(draft);
          }}
        >
          <div className="mx-auto max-w-3xl rounded-xl border border-border bg-surface p-3">
            <div className="grid grid-cols-3 gap-1 rounded-md bg-bg p-1">
              {MODES.map((item) => {
                const selected = item.id === mode;
                return (
                  <button
                    key={item.id}
                    type="button"
                    className={`mode-btn h-11 rounded-sm text-sm font-medium ${
                      selected ? "bg-ink text-paper" : "text-muted"
                    }`}
                    aria-pressed={selected}
                    onClick={() => chooseMode(item.id)}
                  >
                    {item.label}
                  </button>
                );
              })}
            </div>
            <p className="px-1 pt-2 text-xs text-muted">{modeHint}</p>
            <div className="mt-2 flex items-end gap-2">
              <label htmlFor="mensaje" className="sr-only">
                Mensaje
              </label>
              <textarea
                id="mensaje"
                ref={inputRef}
                rows={1}
                value={draft}
                placeholder={
                  mode === "desarrollar"
                    ? "Describe lo que quieres construir"
                    : mode === "preguntar"
                      ? "Haz una pregunta"
                      : "Escribe lo que quieras decir"
                }
                className="composer-input min-h-11 w-full flex-1 resize-none bg-transparent py-2 text-base outline-none placeholder:text-subtle"
                onChange={(event) => {
                  setDraft(event.target.value);
                  resizeInput(event.target);
                }}
                onKeyDown={(event) => {
                  if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing) return;
                  if (window.matchMedia("(pointer: coarse)").matches) return;
                  event.preventDefault();
                  void send(draft);
                }}
              />
              {busy ? (
                <button
                  type="button"
                  className="send-btn inline-flex size-11 shrink-0 items-center justify-center rounded-md bg-ink text-paper"
                  aria-label="Detener"
                  onClick={stop}
                >
                  <Square className="size-4" />
                </button>
              ) : (
                <button
                  type="submit"
                  className="send-btn inline-flex size-11 shrink-0 items-center justify-center rounded-md bg-ink text-paper disabled:opacity-40"
                  aria-label="Enviar"
                  disabled={!draft.trim()}
                >
                  <ArrowUp className="size-5" />
                </button>
              )}
            </div>
          </div>
        </form>
      </section>
    </div>
  );
}
