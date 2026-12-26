import { FormEvent, useState } from "react";
import { AlertCircle, Loader2, LockKeyhole, MessageCircle, ShieldCheck, UserRound } from "lucide-react";
import { authFetch, AuthMe } from "./auth";

export default function Login({ onAuthenticated }: { onAuthenticated: (me: AuthMe) => void }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState<"operator" | "customer" | null>(null);
  const [error, setError] = useState("");

  async function loginOperator(event: FormEvent) {
    event.preventDefault();
    setBusy("operator");
    setError("");
    try {
      const response = await authFetch("/api/v1/auth/operator/login", {
        method: "POST",
        body: JSON.stringify({ username, password }),
      });
      const body = await response.json().catch(() => null) as { detail?: string; role?: AuthMe["role"] } | null;
      if (!response.ok) throw new Error(body?.detail || `Login failed (${response.status})`);
      onAuthenticated({ role: "OPERATOR", username });
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Login failed");
    } finally {
      setBusy(null);
    }
  }

  async function startCustomerChat() {
    setBusy("customer");
    setError("");
    try {
      const demo = await authFetch("/api/v1/demo/conversations", { method: "POST" });
      const demoBody = await demo.json().catch(() => null) as { detail?: string; customer_access_token?: string } | null;
      if (!demo.ok || !demoBody?.customer_access_token) throw new Error(demoBody?.detail || "Could not start the demo chat");
      const exchange = await authFetch("/api/v1/auth/customer/session", {
        method: "POST",
        body: JSON.stringify({ access_token: demoBody.customer_access_token }),
      });
      const session = await exchange.json().catch(() => null) as { detail?: string; conversation_id?: number } | null;
      if (!exchange.ok || !session?.conversation_id) throw new Error(session?.detail || "Could not start the customer session");
      onAuthenticated({ role: "CUSTOMER", conversation_id: session.conversation_id });
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not start the customer session");
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="min-h-screen bg-[#f1f5f4] px-4 py-10 text-slate-900">
      <div className="mx-auto w-full max-w-md">
        <div className="mb-6 text-center">
          <div className="mx-auto mb-3 flex h-14 w-14 items-center justify-center rounded-2xl bg-[#075e54] text-white shadow-sm"><ShieldCheck size={26} /></div>
          <h1 className="text-2xl font-bold tracking-tight">Dellivery</h1>
          <p className="mt-1 text-sm text-slate-500">Sign in to continue to NDR Rescue</p>
        </div>
        <div className="rounded-2xl bg-white p-6 shadow-sm">
          {error && <div className="mb-4 flex items-center gap-2 rounded-lg bg-rose-50 p-3 text-sm text-rose-700"><AlertCircle size={16} /><span>{error}</span></div>}
          <form onSubmit={(event) => void loginOperator(event)} className="space-y-4">
            <div>
              <label className="mb-1 block text-sm font-medium" htmlFor="username">Operator username</label>
              <div className="flex items-center gap-2 rounded-lg border border-slate-300 px-3 focus-within:border-cyan-500">
                <UserRound size={16} className="text-slate-400" />
                <input id="username" value={username} onChange={(event) => setUsername(event.target.value)} autoComplete="username" required className="w-full bg-transparent py-2.5 text-sm outline-none" placeholder="operator" />
              </div>
            </div>
            <div>
              <label className="mb-1 block text-sm font-medium" htmlFor="password">Password</label>
              <div className="flex items-center gap-2 rounded-lg border border-slate-300 px-3 focus-within:border-cyan-500">
                <LockKeyhole size={16} className="text-slate-400" />
                <input id="password" type="password" value={password} onChange={(event) => setPassword(event.target.value)} autoComplete="current-password" required className="w-full bg-transparent py-2.5 text-sm outline-none" placeholder="Your password" />
              </div>
            </div>
            <button type="submit" disabled={busy !== null} className="flex w-full items-center justify-center gap-2 rounded-lg bg-slate-950 px-4 py-2.5 text-sm font-semibold text-white disabled:opacity-60">
              {busy === "operator" && <Loader2 size={16} className="animate-spin" />} Operator sign in
            </button>
          </form>
          <div className="my-5 flex items-center gap-3 text-xs text-slate-400"><div className="h-px flex-1 bg-slate-200" />CUSTOMER<div className="h-px flex-1 bg-slate-200" /></div>
          <button onClick={() => void startCustomerChat()} disabled={busy !== null} className="flex w-full items-center justify-center gap-2 rounded-lg bg-[#075e54] px-4 py-2.5 text-sm font-semibold text-white disabled:opacity-60">
            {busy === "customer" ? <Loader2 size={16} className="animate-spin" /> : <MessageCircle size={16} />} Start secure demo chat
          </button>
          <p className="mt-3 text-center text-xs leading-5 text-slate-500">Customers do not need an account. You get access only to this delivery conversation.</p>
        </div>
      </div>
    </div>
  );
}
