export type AuthMe = {
  role: "CUSTOMER" | "OPERATOR";
  username?: string | null;
  conversation_id?: number | null;
};

export function getCookie(name: string): string {
  const match = document.cookie.split("; ").find((item) => item.startsWith(`${name}=`));
  return match ? decodeURIComponent(match.slice(name.length + 1)) : "";
}

export async function authFetch(input: string, init: RequestInit = {}): Promise<Response> {
  const method = (init.method || "GET").toUpperCase();
  const headers = new Headers(init.headers || {});
  if (init.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  if (!["GET", "HEAD", "OPTIONS"].includes(method)) {
    const csrf = getCookie("dellivery_csrf");
    if (csrf) headers.set("X-CSRF-Token", csrf);
  }
  return fetch(input, { ...init, headers, credentials: "include" });
}

export async function getMe(scope?: "operator" | "customer"): Promise<AuthMe | null> {
  const query = scope ? `?scope=${scope}` : "";
  const response = await authFetch(`/api/v1/auth/me${query}`);
  if (!response.ok) return null;
  return (await response.json()) as AuthMe;
}

export async function logout(scope?: "operator" | "customer"): Promise<void> {
  const query = scope ? `?scope=${scope}` : "";
  await authFetch(`/api/v1/auth/logout${query}`, { method: "POST" });
}
