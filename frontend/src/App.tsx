import { useEffect, useMemo, useRef, useState } from "react";
import { Activity, AlertTriangle, CheckCircle2, ChevronLeft, ChevronRight, Clock3, LogOut, MessageSquare, RefreshCw, ShieldCheck, UserRound } from "lucide-react";
import CustomerChat from "./CustomerChat";
import Login from "./Login";
import { AuthMe, authFetch, getMe, logout } from "./auth";

const API = import.meta.env.VITE_API_BASE_URL || "/api/v1";
type Overview = {
  total_ndr_shipments: number;
  pending_ndrs: number;
  contacted_shipments: number;
  resolved_shipments: number;
  rescued_shipments: number;
  pending_resolutions: number;
  failed_resolutions: number;
  active_conversations: number;
  rescue_rate_percent: number;
  median_time_to_resolve_seconds: number | null;
};
type Conversation = {
  conversation_id: number;
  shipment_id: number;
  awb: string;
  awb_masked?: string | null;
  brand: string;
  ndr_reason?: string | null;
  shipment_status?: string | null;
  conversation_status: string;
  resolution_status: string;
  tms_writeback_status?: string | null;
  needs_intervention?: boolean;
  human_takeover: boolean;
  last_activity: string | null;
};
type Detail = Conversation & {
  shipment_status: string;
  payment_mode: string;
  messages: { message_id: number; direction: string; delivery_status: string; message_kind: string | null; created_at: string; body: string }[];
  actions: Action[];
  audits: { audit_id: number; actor: string; action: string; created_at: string; details: Record<string, unknown> }[];
};
type Action = {
  action_id: number;
  conversation_id: number;
  awb: string;
  awb_masked?: string | null;
  action_type: string;
  status: string;
  attempt_count: number;
  error_code: string | null;
  tms_reference: string | null;
  tms_http_status?: number | null;
  trace_id?: string | null;
  created_at: string | null;
  completed_at: string | null;
};

async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const res = await authFetch(`${API}${path}`, { ...init, headers: { "Content-Type": "application/json", ...(init.headers || {}) } });
  if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail || `Request failed (${res.status})`);
  return res.json();
}

function Status({ value }: { value: string }) {
  const good = ["SUCCEEDED", "rescheduled", "address_updated", "prepaid", "resolved", "RESCHEDULED", "PREPAID"].includes(value);
  const bad = ["FAILED", "opted_out", "closed", "RTO"].includes(value);
  return <span className={`pill ${good ? "bg-emerald-100 text-emerald-700" : bad ? "bg-rose-100 text-rose-700" : "bg-amber-100 text-amber-700"}`}>{value.replaceAll("_", " ")}</span>;
}

function Metric({ label, value, icon }: { label: string; value: string | number; icon: React.ReactNode }) {
  return <div className="card p-4"><div className="mb-2 flex items-center justify-between text-slate-500"><span className="text-xs font-medium">{label}</span>{icon}</div><div className="text-2xl font-bold">{value}</div></div>;
}

function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return "—";
  if (seconds < 60) return `${Math.round(seconds)}s`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m`;
  return `${(seconds / 3600).toFixed(1)}h`;
}

function Dashboard({ onLogout, username }: { onLogout: () => void; username?: string | null }) {
  const [overview, setOverview] = useState<Overview | null>(null);
  const [rows, setRows] = useState<Conversation[]>([]);
  const [totalRows, setTotalRows] = useState(0);
  const [page, setPage] = useState(1);
  const pageSize = 25;
  const [actions, setActions] = useState<Action[]>([]);
  const [detail, setDetail] = useState<Detail | null>(null);
  const [filter, setFilter] = useState("");
  const [reasonFilter, setReasonFilter] = useState("");
  const [sortOrder, setSortOrder] = useState<"latest" | "oldest">("latest");
  const [actionFilter, setActionFilter] = useState("");
  const [search, setSearch] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [liveStatus, setLiveStatus] = useState<"connecting" | "live" | "reconnecting">("connecting");
  const [operatorText, setOperatorText] = useState("");
  const operatorSocket = useRef<WebSocket | null>(null);
  const selectedIdRef = useRef<number | null>(null);

  useEffect(() => {
    selectedIdRef.current = detail?.conversation_id ?? null;
  }, [detail?.conversation_id]);

  const load = async () => {
    try {
      setError("");
      const params = new URLSearchParams({
        page: String(page),
        page_size: String(pageSize),
        sort: sortOrder,
      });
      if (filter) params.set("filter", filter);
      if (reasonFilter) params.set("reason", reasonFilter);
      if (search.trim()) params.set("search", search.trim());
      const [o, c, a] = await Promise.all([
        api<Overview>("/operator/overview"),
        api<{ items: Conversation[]; total: number }>(`/operator/conversations?${params.toString()}`),
        api<{ items: Action[] }>(`/operator/actions?page=1&page_size=20${actionFilter ? `&status=${actionFilter}` : ""}`),
      ]);
      setOverview(o);
      setRows(c.items);
      setTotalRows(c.total);
      setActions(a.items);
      if (selectedIdRef.current) {
        setDetail(await api<Detail>(`/operator/conversations/${selectedIdRef.current}`));
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Unable to load console");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void load();
  }, [page, filter, reasonFilter, sortOrder, search, actionFilter]);

  useEffect(() => {
    const base = new URL(API, window.location.href);
    base.protocol = base.protocol === "https:" ? "wss:" : "ws:";
    let cancelled = false;
    let retryTimer: number | undefined;
    let socket: WebSocket | null = null;
    const connect = () => {
      if (cancelled) return;
      setLiveStatus((prev) => (prev === "live" ? "reconnecting" : "connecting"));
      socket = new WebSocket(`${base.href.replace(/\/$/, "")}/ws/operator`);
      socket.onopen = () => {
        if (!cancelled) setLiveStatus("live");
      };
      socket.onmessage = () => {
        if (!cancelled) void load();
      };
      socket.onclose = () => {
        if (!cancelled) {
          setLiveStatus("reconnecting");
          retryTimer = window.setTimeout(connect, 2000);
        }
      };
    };
    connect();
    return () => {
      cancelled = true;
      if (retryTimer) window.clearTimeout(retryTimer);
      socket?.close();
    };
  }, [page, filter, reasonFilter, sortOrder, search, actionFilter]);

  useEffect(() => {
    if (!detail) return;
    const base = new URL(API, window.location.href);
    base.protocol = base.protocol === "https:" ? "wss:" : "ws:";
    let cancelled = false;
    let retryTimer: number | undefined;
    const connect = () => {
      if (cancelled) return;
      const socket = new WebSocket(`${base.href.replace(/\/$/, "")}/ws/conversations/${detail.conversation_id}?client=operator`);
      operatorSocket.current = socket;
      socket.onopen = () => socket.send(JSON.stringify({ version: "1", type: "conversation.join", conversation_id: detail.conversation_id }));
      socket.onmessage = (event) => {
        const payload = JSON.parse(event.data) as { type?: string; message?: string };
        if (payload.type === "connection.error") setError(payload.message || "Operator socket error");
        if (["message.created", "conversation.updated", "operator.takeover", "operator.handback"].includes(payload.type || "")) void load();
      };
      socket.onclose = () => {
        if (!cancelled) retryTimer = window.setTimeout(connect, 1500);
      };
      socket.onerror = () => setError("Live operator connection failed");
    };
    connect();
    return () => { cancelled = true; if (retryTimer) window.clearTimeout(retryTimer); operatorSocket.current?.close(); operatorSocket.current = null; };
  }, [detail?.conversation_id]);

  const select = async (id: number) => {
    try {
      setDetail(await api<Detail>(`/operator/conversations/${id}`));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Unable to load conversation");
    }
  };

  const sendOperatorEvent = (type: string, text?: string) => {
    if (!detail || !operatorSocket.current || operatorSocket.current.readyState !== WebSocket.OPEN) {
      setError("Live operator connection is not ready");
      return;
    }
    operatorSocket.current.send(JSON.stringify({ version: "1", type, conversation_id: detail.conversation_id, ...(text ? { text, client_message_id: `operator-${crypto.randomUUID()}` } : {}) }));
  };

  const sendOperatorMessage = () => {
    if (!operatorText.trim()) return;
    sendOperatorEvent("message.send", operatorText.trim());
    setOperatorText("");
  };

  const simulateCustomer = async (conversationId: number) => {
    try {
      setError("");
      const result = await api<{ conversation_id: number; customer_access_token: string }>(`/operator/conversations/${conversationId}/simulate-customer`, { method: "POST" });
      window.open(`/chat#sim_token=${encodeURIComponent(result.customer_access_token)}`, "_blank", "noopener");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Unable to start customer simulation");
    }
  };

  const title = useMemo(() => detail ? `${detail.brand} · ${detail.awb_masked || detail.awb}` : "Conversation inbox", [detail]);
  const totalPages = Math.max(1, Math.ceil(totalRows / pageSize));

  return (
    <div className="min-h-screen">
      <header className="bg-slate-950 px-4 py-4 text-white">
        <div className="mx-auto flex max-w-7xl items-center justify-between">
          <div>
            <div className="flex items-center gap-2 text-lg font-bold"><ShieldCheck className="text-cyan-400" /> Dellivery Operations</div>
            <div className="text-xs text-slate-400">NDR rescue control room · {liveStatus === "live" ? "Live WebSocket" : "Reconnecting…"}</div>
          </div>
          <div className="flex items-center gap-2">
            {username && <span className="hidden text-xs text-slate-300 sm:inline">{username}</span>}
            <button onClick={() => void load()} className="rounded-lg border border-slate-700 p-2 hover:bg-slate-800" title="Refresh"><RefreshCw size={17} /></button>
            <button onClick={onLogout} className="rounded-lg border border-slate-700 px-3 py-2 text-xs font-medium hover:bg-slate-800" title="Sign out">Sign out</button>
          </div>
        </div>
      </header>
      <main className="mx-auto max-w-7xl space-y-5 p-4 md:p-6">
        {error && <div className="flex items-center gap-2 rounded-lg bg-rose-50 p-3 text-sm text-rose-700"><AlertTriangle size={17} />{error}</div>}
        <section className="grid grid-cols-2 gap-3 md:grid-cols-4 lg:grid-cols-8">
          {overview && <>
            <Metric label="Total NDRs" value={overview.total_ndr_shipments} icon={<Activity size={16} />} />
            <Metric label="Pending NDRs" value={overview.pending_ndrs} icon={<Clock3 size={16} />} />
            <Metric label="Contacted" value={overview.contacted_shipments} icon={<MessageSquare size={16} />} />
            <Metric label="Resolved" value={overview.resolved_shipments} icon={<CheckCircle2 size={16} />} />
            <Metric label="Rescued" value={overview.rescued_shipments} icon={<ShieldCheck size={16} />} />
            <Metric label="Failed" value={overview.failed_resolutions} icon={<AlertTriangle size={16} />} />
            <Metric label="Rescue rate" value={`${overview.rescue_rate_percent}%`} icon={<Activity size={16} />} />
            <Metric label="Median resolve" value={formatDuration(overview.median_time_to_resolve_seconds)} icon={<Clock3 size={16} />} />
          </>}
        </section>

        <div className="grid gap-5 lg:grid-cols-[minmax(0,1.1fr)_minmax(380px,0.9fr)]">
          <section className="card overflow-hidden">
            <div className="border-b border-slate-200 p-4">
              <div className="mb-3 flex items-center justify-between">
                <h1 className="font-semibold">Shipments &amp; Conversations ({totalRows})</h1>
                <span className="text-xs text-slate-500">Page {page} of {totalPages}</span>
              </div>
              <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
                <input value={search} onChange={e => { setPage(1); setSearch(e.target.value); }} placeholder="Search AWB or brand" className="rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-cyan-500" />
                <select value={filter} onChange={e => { setPage(1); setFilter(e.target.value); }} className="rounded-lg border border-slate-300 px-3 py-2 text-sm">
                  <option value="">All statuses</option>
                  <option value="active">Active</option>
                  <option value="resolved">Resolved</option>
                  <option value="human_takeover">Human takeover</option>
                  <option value="opt_out">Opt-out</option>
                </select>
                <select value={reasonFilter} onChange={e => { setPage(1); setReasonFilter(e.target.value); }} className="rounded-lg border border-slate-300 px-3 py-2 text-sm">
                  <option value="">All NDR reasons</option>
                  <option value="CUSTOMER_NOT_REACHABLE">Customer Not Reachable</option>
                  <option value="ADDRESS_ISSUE">Address Issue</option>
                  <option value="COD_NOT_READY">COD Not Ready</option>
                  <option value="CUSTOMER_REFUSED">Customer Refused</option>
                </select>
                <select value={sortOrder} onChange={e => { setPage(1); setSortOrder(e.target.value as "latest" | "oldest"); }} className="rounded-lg border border-slate-300 px-3 py-2 text-sm">
                  <option value="latest">Latest activity</option>
                  <option value="oldest">Oldest activity</option>
                </select>
              </div>
            </div>
            <div className="divide-y divide-slate-100">
              {loading ? <div className="p-8 text-center text-sm text-slate-500">Loading shipments…</div> : rows.length === 0 ? <div className="p-8 text-center text-sm text-slate-500">No shipments match the filter.</div> : rows.map(row => (
                <button key={row.conversation_id} onClick={() => void select(row.conversation_id)} className={`flex w-full items-center justify-between p-4 text-left hover:bg-slate-50 ${detail?.conversation_id === row.conversation_id ? "bg-cyan-50" : ""}`}>
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2 font-medium">
                      <span>{row.brand}</span>
                      <span className="font-mono text-xs text-slate-500">{row.awb_masked || row.awb}</span>
                      {row.shipment_status && <Status value={row.shipment_status} />}
                    </div>
                    <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-slate-500">
                      {row.ndr_reason && <span>NDR: {row.ndr_reason.replaceAll("_", " ")}</span>}
                      {row.last_activity && <span>· {new Date(row.last_activity).toLocaleString()}</span>}
                    </div>
                    <div className="mt-2 flex flex-wrap gap-2">
                      <Status value={row.conversation_status} />
                      <Status value={row.resolution_status} />
                      {row.tms_writeback_status && <Status value={row.tms_writeback_status} />}
                      {row.human_takeover && <span className="pill bg-violet-100 text-violet-700">human</span>}
                      {row.needs_intervention && !row.human_takeover && <span className="pill bg-rose-100 text-rose-700">intervention</span>}
                    </div>
                  </div>
                  <ChevronRight size={18} className="shrink-0 text-slate-400" />
                </button>
              ))}
            </div>
            <div className="flex items-center justify-between border-t border-slate-200 px-4 py-3 text-xs text-slate-600">
              <button disabled={page <= 1} onClick={() => setPage(p => Math.max(1, p - 1))} className="inline-flex items-center gap-1 rounded border border-slate-300 px-2.5 py-1 disabled:opacity-40"><ChevronLeft size={14} /> Prev</button>
              <span>Page {page} / {totalPages}</span>
              <button disabled={page >= totalPages} onClick={() => setPage(p => Math.min(totalPages, p + 1))} className="inline-flex items-center gap-1 rounded border border-slate-300 px-2.5 py-1 disabled:opacity-40">Next <ChevronRight size={14} /></button>
            </div>
          </section>

          <section className="card min-h-[500px]">
            {detail ? <>
              <div className="flex items-start justify-between border-b border-slate-200 p-4">
                <div>
                  <h2 className="font-semibold">{title}</h2>
                  <p className="mt-1 text-xs text-slate-500">Shipment: {detail.shipment_status} · Payment: {detail.payment_mode}{detail.ndr_reason ? ` · NDR: ${detail.ndr_reason.replaceAll("_", " ")}` : ""}</p>
                  <div className="mt-2 flex flex-wrap gap-2"><Status value={detail.conversation_status} /><Status value={detail.resolution_status} />{detail.tms_writeback_status && <Status value={detail.tms_writeback_status} />}</div>
                </div>
                <div className="flex items-center gap-2">
                  {detail.conversation_status !== "closed" && detail.resolution_status !== "opted_out" && (
                    <button onClick={() => void simulateCustomer(detail.conversation_id)} className="rounded-lg bg-[#075e54] px-3 py-1.5 text-xs font-semibold text-white hover:bg-[#064e47]">Simulate customer</button>
                  )}
                  <UserRound className={detail.human_takeover ? "text-violet-600" : "text-slate-300"} />
                </div>
              </div>
              <div className="max-h-[340px] space-y-3 overflow-auto p-4">
                {detail.messages.map(m => <div key={m.message_id} className={`rounded-lg p-3 text-sm ${m.direction === "INBOUND" ? "mr-8 bg-slate-100" : "ml-8 bg-cyan-50"}`}><div className="mb-1 text-[11px] font-semibold uppercase text-slate-500">{m.direction} · {m.message_kind || "message"}</div>{m.body}</div>)}
              </div>
              <div className="border-t border-slate-200 p-4">
                <div className="mb-3 flex gap-2">
                  {detail.human_takeover
                    ? <><button onClick={() => sendOperatorEvent("operator.handback")} className="rounded-lg bg-slate-800 px-3 py-2 text-sm font-medium text-white">Hand back to automation</button><span className="text-xs text-violet-700">Automated actions are blocked</span></>
                    : detail.conversation_status === "closed" || detail.resolution_status === "opted_out"
                      ? <span className="text-xs text-slate-500">Closed / opted-out conversations cannot be taken over.</span>
                      : <button onClick={() => sendOperatorEvent("operator.takeover")} className="rounded-lg bg-violet-600 px-3 py-2 text-sm font-medium text-white">Take over</button>}
                </div>
                {detail.human_takeover && <div className="flex gap-2"><input value={operatorText} onChange={e => setOperatorText(e.target.value)} placeholder="Send an operator message" className="min-w-0 flex-1 rounded-lg border border-slate-300 px-3 py-2 text-sm" /><button disabled={!operatorText.trim()} onClick={sendOperatorMessage} className="rounded-lg bg-cyan-600 px-3 py-2 text-sm font-medium text-white disabled:opacity-50">Send</button></div>}
              </div>
              <div className="border-t border-slate-200 p-4">
                <h3 className="mb-2 text-sm font-semibold">Resolution actions</h3>
                {detail.actions.length === 0 ? <p className="text-xs text-slate-500">No actions recorded.</p> : detail.actions.map(a => (
                  <div key={a.action_id} className="flex flex-col gap-1 border-b border-slate-100 py-2 text-xs">
                    <div className="flex items-center justify-between"><span>{a.action_type} <span className="text-slate-400">#{a.action_id} · attempts {a.attempt_count}</span></span><Status value={a.status} /></div>
                    {(a.error_code || a.tms_http_status || a.tms_reference) && <div className="text-[11px] text-slate-500">{a.tms_reference ? `Ref: ${a.tms_reference} · ` : ""}{a.tms_http_status ? `HTTP ${a.tms_http_status} · ` : ""}{a.error_code ? `Error: ${a.error_code}` : ""}</div>}
                  </div>
                ))}
              </div>
            </> : <div className="flex h-full min-h-[500px] flex-col items-center justify-center p-8 text-center text-slate-500"><MessageSquare size={35} className="mb-3 text-slate-300" /><p className="font-medium">Select a shipment</p><p className="mt-1 text-sm">Customer content is protected at the API boundary.</p></div>}
          </section>
        </div>

        <section className="card overflow-hidden">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 p-4">
            <div><h2 className="font-semibold">Resolution management</h2><p className="text-xs text-slate-500">Execution state is controlled by the backend lifecycle.</p></div>
            <select value={actionFilter} onChange={e => setActionFilter(e.target.value)} className="rounded-lg border border-slate-300 px-3 py-2 text-sm">
              <option value="">All statuses</option>
              <option>PENDING</option>
              <option>EXECUTING</option>
              <option>SUCCEEDED</option>
              <option>FAILED</option>
              <option>REQUIRES_RECONCILIATION</option>
            </select>
          </div>
          <div className="overflow-x-auto">
            <table className="w-full text-left text-sm">
              <thead className="bg-slate-50 text-xs uppercase text-slate-500"><tr><th className="p-3">AWB</th><th className="p-3">Action</th><th className="p-3">Attempts</th><th className="p-3">Status</th><th className="p-3">TMS / Error</th></tr></thead>
              <tbody className="divide-y divide-slate-100">
                {actions.map(a => <tr key={a.action_id}><td className="p-3 font-mono text-xs">{a.awb_masked || a.awb}</td><td className="p-3">{a.action_type}</td><td className="p-3">{a.attempt_count}</td><td className="p-3"><Status value={a.status} /></td><td className="p-3 text-xs text-slate-500">{a.error_code ? <span className="text-rose-600">{a.error_code}</span> : a.tms_reference || (a.tms_http_status ? `HTTP ${a.tms_http_status}` : "—")}</td></tr>)}
              </tbody>
            </table>
            {actions.length === 0 && <div className="p-5 text-center text-sm text-slate-500">No resolution actions match the filter.</div>}
          </div>
        </section>
      </main>
    </div>
  );
}

function App() {
  const [me, setMe] = useState<AuthMe | null | undefined>(undefined);
  useEffect(() => {
    let cancelled = false;
    const hash = window.location.hash;
    const match = hash.match(/sim_token=([^&]+)/);
    if (match) {
      const token = decodeURIComponent(match[1]);
      window.history.replaceState(null, "", "/chat");
      authFetch(`${API}/auth/customer/session`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ access_token: token }),
      })
        .then(async (res) => {
          if (!res.ok) throw new Error("Invalid simulation token");
          return res.json() as Promise<AuthMe>;
        })
        .then((value) => { if (!cancelled) setMe(value); })
        .catch(() => { if (!cancelled) setMe(null); });
      return () => { cancelled = true; };
    }
    const scope = window.location.pathname.startsWith("/chat") ? "customer" : "operator";
    getMe(scope).then((value) => { if (!cancelled) setMe(value); }).catch(() => { if (!cancelled) setMe(null); });
    return () => { cancelled = true; };
  }, []);
  useEffect(() => {
    if (!me) return;
    const onChat = window.location.pathname.startsWith("/chat");
    if (me.role === "CUSTOMER" && !onChat) window.history.replaceState(null, "", "/chat");
    if (me.role === "OPERATOR" && onChat) window.history.replaceState(null, "", "/");
  }, [me]);
  if (me === undefined) return <div className="flex min-h-screen items-center justify-center text-sm text-slate-500">Checking your session…</div>;
  if (me === null) return <Login onAuthenticated={setMe} />;
  if (me.role === "CUSTOMER") return <CustomerChat me={me} onLogout={async () => { await logout("customer").catch(() => undefined); setMe(null); }} />;
  return <Dashboard username={me.username} onLogout={async () => { await logout("operator").catch(() => undefined); window.history.replaceState(null, "", "/"); setMe(null); }} />;
}

export default App;
