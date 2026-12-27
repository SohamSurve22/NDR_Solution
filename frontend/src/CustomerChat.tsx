import { FormEvent, useEffect, useMemo, useRef, useState } from "react";
import { AlertCircle, ArrowUp, Check, Clock3, Headphones, Loader2, LogOut, MessageCircle, PlusCircle, ShieldCheck, Sparkles, UserRound } from "lucide-react";
import { AuthMe, authFetch } from "./auth";

const API = import.meta.env.VITE_API_BASE_URL || "/api/v1";

type DemoResponse = { conversation_id: number; brand: string; status: string; resolution_status: string; customer_access_token: string };
type ChatMessage = { id: string; clientId?: string; direction: "customer" | "assistant" | "system"; text: string; createdAt: Date; acked?: boolean };

function timeLabel(date: Date) {
  return date.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

function statusLabel(status: string) {
  return status.replaceAll("_", " ");
}

export default function CustomerChat({ me, onLogout }: { me: AuthMe; onLogout: () => void }) {
  const [conversation, setConversation] = useState<{ conversation_id: number; brand: string; status: string; resolution_status: string; human_takeover?: boolean } | null>(() =>
    me.conversation_id ? { conversation_id: me.conversation_id, brand: "Dellivery", status: "open", resolution_status: "unresolved" } : null,
  );
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [draft, setDraft] = useState("");
  const [loading, setLoading] = useState(false);
  const [starting, setStarting] = useState(false);
  const [remoteTyping, setRemoteTyping] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [retry, setRetry] = useState<{ id: string; text: string } | null>(null);
  const socketRef = useRef<WebSocket | null>(null);
  const bottomRef = useRef<HTMLDivElement | null>(null);
  const [connection, setConnection] = useState<"connecting" | "connected" | "reconnecting" | "offline">("offline");

  const status = useMemo(() => {
    if (!conversation) return "ready to begin";
    if (conversation.human_takeover) return "human support";
    return statusLabel(conversation.resolution_status);
  }, [conversation]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages.length, remoteTyping]);

  useEffect(() => {
    if (!conversation) return;
    let cancelled = false;
    let retryTimer: number | undefined;
    let activeSocket: WebSocket | null = null;
    let attempted = false;
    const connect = () => {
      if (cancelled) return;
      setConnection(attempted ? "reconnecting" : "connecting");
      attempted = true;
      const base = new URL(API, window.location.href);
      base.protocol = base.protocol === "https:" ? "wss:" : "ws:";
      const socket = new WebSocket(`${base.href.replace(/\/$/, "")}/ws/conversations/${conversation.conversation_id}?client=customer`);
      activeSocket = socket;
      socketRef.current = socket;
      let opened = false;
      socket.onopen = () => {
        if (cancelled || socketRef.current !== socket) return;
        opened = true;
        setConnection("connected");
        socket.send(JSON.stringify({ version: "1", type: "conversation.join", conversation_id: conversation.conversation_id }));
      };
      socket.onmessage = (event) => {
        if (cancelled || socketRef.current !== socket) return;
        const payload = JSON.parse(event.data) as {
          type: string;
          active?: boolean;
          status?: string;
          resolution_status?: string;
          human_takeover?: boolean;
          client_message_id?: string;
          history?: Array<{ message_id: number; client_message_id?: string; direction: string; message_kind?: string | null; text: string; created_at: string }>;
          message?: { message_id: number; client_message_id?: string; direction: string; text: string; created_at: string } | string;
        };
        if (payload.type === "conversation.join" && payload.history) {
          setMessages(payload.history.map((item) => ({
            id: String(item.message_id),
            clientId: item.client_message_id,
            direction: item.direction === "inbound" ? "customer" : "assistant",
            text: item.text,
            createdAt: new Date(item.created_at),
            acked: true,
          })));
        } else if (payload.type === "message.ack" && payload.client_message_id) {
          setMessages((current) => current.map((m) => (m.id === payload.client_message_id || m.clientId === payload.client_message_id ? { ...m, acked: true } : m)));
        } else if (payload.type === "message.created" && payload.message && typeof payload.message !== "string") {
          const incoming = payload.message;
          setMessages((current) => {
            if (current.some((item) => item.id === String(incoming.message_id) || item.id === incoming.client_message_id || (incoming.client_message_id && item.clientId === incoming.client_message_id))) {
              return current.map((item) =>
                item.id === incoming.client_message_id
                  ? { ...item, id: String(incoming.message_id), clientId: incoming.client_message_id, acked: true }
                  : item,
              );
            }
            return [...current, { id: String(incoming.message_id), clientId: incoming.client_message_id, direction: incoming.direction === "inbound" ? "customer" : "assistant", text: incoming.text, createdAt: new Date(incoming.created_at), acked: true }];
          });
        } else if (payload.type === "agent.typing") {
          setRemoteTyping(payload.active ? "Dellivery is typing…" : null);
        } else if (payload.type === "operator.typing") {
          setRemoteTyping(payload.active ? "Support agent is typing…" : null);
        } else if (payload.type === "conversation.updated" || payload.type === "operator.takeover" || payload.type === "operator.handback") {
          setConversation((prev) => prev ? {
            ...prev,
            status: payload.status ?? prev.status,
            resolution_status: payload.resolution_status ?? prev.resolution_status,
            human_takeover: payload.human_takeover ?? prev.human_takeover,
          } : prev);
        } else if (payload.type === "connection.error") {
          setError(typeof payload.message === "string" ? payload.message : "The chat connection reported an error.");
        }
      };
      socket.onclose = () => {
        if (socketRef.current === socket) socketRef.current = null;
        if (cancelled || activeSocket !== socket) return;
        if (!opened) {
          void authFetch(`${API}/auth/me?scope=customer`).then(async (res) => {
            if (cancelled) return;
            if (!res.ok) {
              setConnection("offline");
              setError("This chat session has expired or been replaced. Please start a new chat.");
              return;
            }
            const meBody = (await res.json().catch(() => null)) as { conversation_id?: number } | null;
            if (meBody?.conversation_id && meBody.conversation_id !== conversation.conversation_id) {
              setConnection("offline");
              setError("Another customer chat was opened in this browser. Close this tab or start a new chat.");
              return;
            }
            setConnection("reconnecting");
            retryTimer = window.setTimeout(connect, 2000);
          });
          return;
        }
        setConnection("reconnecting");
        retryTimer = window.setTimeout(connect, 1500);
      };
      socket.onerror = () => {
        if (!cancelled && socketRef.current === socket) setConnection("reconnecting");
      };
    };
    connect();
    return () => {
      cancelled = true;
      if (retryTimer) window.clearTimeout(retryTimer);
      const socket = activeSocket;
      activeSocket = null;
      if (socket) {
        socket.onopen = null;
        socket.onmessage = null;
        socket.onclose = null;
        socket.onerror = null;
        socket.close();
      }
      if (socketRef.current === socket) socketRef.current = null;
      setConnection("offline");
    };
  }, [conversation?.conversation_id]);

  async function startFreshDemo() {
    setStarting(true);
    setError("");
    setRemoteTyping(null);
    try {
      const demoRes = await authFetch(`${API}/demo/conversations`, { method: "POST" });
      const demo = await demoRes.json().catch(() => null) as DemoResponse & { detail?: string } | null;
      if (!demoRes.ok || !demo?.customer_access_token) throw new Error(demo?.detail || "Could not start a fresh demo chat.");
      const sessRes = await authFetch(`${API}/auth/customer/session`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ access_token: demo.customer_access_token }),
      });
      if (!sessRes.ok) throw new Error("Could not activate the new customer session.");
      setMessages([]);
      setConversation({ conversation_id: demo.conversation_id, brand: demo.brand, status: demo.status, resolution_status: demo.resolution_status });
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not start a fresh demo chat.");
    } finally {
      setStarting(false);
    }
  }

  async function send(text: string, messageId = `web-${crypto.randomUUID()}`) {
    const trimmed = text.trim();
    if (!conversation || !trimmed || loading) return;
    setError("");
    setRetry(null);
    setMessages((current) => [...current, { id: messageId, clientId: messageId, direction: "customer", text: trimmed, createdAt: new Date(), acked: false }]);
    setDraft("");
    setLoading(true);
    try {
      if (!socketRef.current || socketRef.current.readyState !== WebSocket.OPEN) throw new Error("Chat is reconnecting. Please try again in a moment.");
      socketRef.current.send(JSON.stringify({ version: "1", type: "message.send", conversation_id: conversation.conversation_id, client_message_id: messageId, text: trimmed }));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Message could not be sent.");
      setRetry({ id: messageId, text: trimmed });
    } finally {
      setLoading(false);
    }
  }

  async function sendStructuredAction(action: "REQUEST_HUMAN" | "OPT_OUT") {
    if (!conversation || loading) return;
    const contextId = `web-action-${crypto.randomUUID()}`;
    setLoading(true);
    setError("");
    try {
      if (!socketRef.current || socketRef.current.readyState !== WebSocket.OPEN) throw new Error("Chat is reconnecting. Please try again in a moment.");
      socketRef.current.send(JSON.stringify({ version: "1", type: "message.send", conversation_id: conversation.conversation_id, client_message_id: contextId, action }));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "That request could not be completed.");
    } finally {
      setLoading(false);
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    void send(draft);
  }

  const suggestions = [
    "Please reschedule my delivery to tomorrow evening",
    "I need to correct my address",
    "I want to pay online",
    "I did not order this",
  ];

  return <div className="min-h-screen bg-[#f1f5f4] text-slate-900">
    <header className="bg-[#075e54] px-4 py-4 text-white shadow-md">
      <div className="mx-auto flex max-w-5xl items-center justify-between">
        <div className="flex items-center gap-3"><div className="rounded-full bg-white/15 p-2"><ShieldCheck size={22} /></div><div><div className="text-lg font-bold tracking-tight">Dellivery</div><div className="text-xs text-emerald-100">NDR Rescue Assistant</div></div></div>
        <div className="flex items-center gap-2">
          <button onClick={() => void startFreshDemo()} disabled={starting} className="inline-flex items-center gap-1.5 rounded-full bg-white/15 px-3 py-1.5 text-xs font-medium hover:bg-white/25 disabled:opacity-50" title="Start a fresh isolated demo conversation">
            <PlusCircle size={14} /> New chat
          </button>
          <button onClick={onLogout} className="rounded-full bg-white/10 p-2 hover:bg-white/20" title="Sign out"><LogOut size={15} /></button>
        </div>
      </div>
    </header>
    <main className="mx-auto grid min-h-[calc(100vh-73px)] max-w-5xl gap-5 p-3 sm:p-6 lg:grid-cols-[280px_1fr]">
      <aside className="hidden rounded-2xl bg-white p-5 shadow-sm lg:block">
        <div className="mb-6 flex h-12 w-12 items-center justify-center rounded-2xl bg-emerald-50 text-[#075e54]"><MessageCircle /></div>
        <h1 className="text-2xl font-bold leading-tight">Let’s get your delivery back on track.</h1>
        <p className="mt-3 text-sm leading-6 text-slate-500">Share what happened and our assistant will help with the next step.</p>
        <div className="mt-8 space-y-3 text-sm text-slate-600"><div className="flex gap-3"><Check size={17} className="mt-0.5 text-emerald-600" /><span>Reschedule a delivery</span></div><div className="flex gap-3"><Check size={17} className="mt-0.5 text-emerald-600" /><span>Update an address</span></div><div className="flex gap-3"><Check size={17} className="mt-0.5 text-emerald-600" /><span>Connect with support</span></div></div>
        <div className="mt-8 rounded-xl bg-slate-50 p-3 text-xs leading-5 text-slate-500">This session is isolated to your current delivery conversation only.</div>
      </aside>
      <section className="flex min-h-[calc(100vh-97px)] flex-col overflow-hidden rounded-2xl bg-[#efe7de] shadow-lg sm:min-h-[650px]">
        <div className="flex items-center justify-between bg-white px-4 py-3 shadow-sm">
          <div className="flex items-center gap-3">
            <div className="flex h-10 w-10 items-center justify-center rounded-full bg-[#075e54] text-white"><Headphones size={19} /></div>
            <div>
              <div className="font-semibold">Dellivery support</div>
              <div className="flex items-center gap-1 text-xs text-emerald-700"><span className={`h-1.5 w-1.5 rounded-full ${connection === "connected" ? "bg-emerald-500" : "bg-amber-500"}`} /> {connection === "connected" ? "Connected" : connection === "reconnecting" ? "Reconnecting…" : "Connecting…"}</div>
            </div>
          </div>
          <div className="rounded-full bg-slate-100 px-3 py-1 text-[11px] font-medium capitalize text-slate-600">{status}</div>
        </div>
        {conversation?.human_takeover && <div className="border-b border-violet-100 bg-violet-50 px-4 py-2 text-xs text-violet-800">A human support agent has joined this conversation.</div>}
        <div className="flex-1 space-y-3 overflow-y-auto bg-[radial-gradient(#d7cec3_1px,transparent_1px)] [background-size:18px_18px] p-4 sm:p-6">
          {!conversation ? (
            <div className="flex h-full flex-col items-center justify-center text-center">
              <div className="mb-4 rounded-full bg-white p-4 text-[#075e54] shadow-sm"><Sparkles size={25} /></div>
              <h2 className="text-xl font-bold">Need help with a delivery?</h2>
              <p className="mt-2 max-w-xs text-sm leading-6 text-slate-500">Your secure chat session is not active. Start a fresh chat or sign in again.</p>
              <button onClick={() => void startFreshDemo()} className="mt-6 inline-flex items-center gap-2 rounded-full bg-[#075e54] px-5 py-3 text-sm font-semibold text-white shadow-sm transition hover:bg-[#064e47]">Start fresh chat</button>
            </div>
          ) : (
            <>
              {messages.map((message) => (
                <div key={message.id} className={`flex ${message.direction === "customer" ? "justify-end" : "justify-start"}`}>
                  <div className={`max-w-[88%] rounded-2xl px-3.5 py-2.5 text-sm shadow-sm ${message.direction === "customer" ? "rounded-tr-sm bg-[#d9fdd3]" : message.direction === "system" ? "bg-amber-50 text-amber-800" : "rounded-tl-sm bg-white"}`}>
                    <p>{message.text}</p>
                    <div className="mt-1 flex items-center justify-end gap-1 text-[10px] text-slate-400">
                      <span>{timeLabel(message.createdAt)}</span>
                      {message.direction === "customer" && <Check size={12} className={message.acked ? "text-cyan-600" : "text-slate-400"} />}
                    </div>
                  </div>
                </div>
              ))}
              {remoteTyping && <div className="flex justify-start"><div className="flex items-center gap-2 rounded-2xl rounded-tl-sm bg-white px-4 py-3 text-xs text-slate-500 shadow-sm"><Loader2 size={14} className="animate-spin text-[#075e54]" /> {remoteTyping}</div></div>}
              <div ref={bottomRef} />
            </>
          )}
        </div>
        {error && <div className="flex items-center gap-2 border-t border-rose-100 bg-rose-50 px-4 py-2 text-xs text-rose-700"><AlertCircle size={15} /><span className="flex-1">{error}</span>{retry && <button onClick={() => void send(retry.text, retry.id)} className="font-semibold underline">Retry</button>}</div>}
        {conversation && <div className="border-t border-slate-200 bg-white px-3 pt-3"><div className="mb-2 flex gap-2 overflow-x-auto pb-1">{suggestions.map((suggestion) => <button key={suggestion} onClick={() => void send(suggestion)} disabled={loading} className="shrink-0 rounded-full border border-emerald-200 bg-emerald-50 px-3 py-1.5 text-xs text-[#075e54] hover:bg-emerald-100 disabled:opacity-50">{suggestion}</button>)}</div><div className="mb-3 flex gap-2"><button onClick={() => void sendStructuredAction("REQUEST_HUMAN")} disabled={loading} className="inline-flex items-center gap-1 rounded-full border border-slate-200 px-3 py-1.5 text-xs text-slate-600 disabled:opacity-50"><UserRound size={13} /> Talk to a person</button><button onClick={() => void sendStructuredAction("OPT_OUT")} disabled={loading} className="inline-flex items-center gap-1 rounded-full border border-slate-200 px-3 py-1.5 text-xs text-slate-600 disabled:opacity-50"><Clock3 size={13} /> Stop updates</button></div><form onSubmit={submit} className="flex items-center gap-2 pb-3"><input value={draft} onChange={(event) => setDraft(event.target.value)} disabled={loading} placeholder="Type a message" className="min-w-0 flex-1 rounded-full border border-slate-200 bg-slate-50 px-4 py-3 text-sm outline-none focus:border-emerald-500 focus:bg-white disabled:opacity-60" /><button type="submit" disabled={!draft.trim() || loading} className="flex h-11 w-11 shrink-0 items-center justify-center rounded-full bg-[#075e54] text-white disabled:opacity-40"><ArrowUp size={18} /></button></form></div>}
      </section>
    </main>
  </div>;
}
