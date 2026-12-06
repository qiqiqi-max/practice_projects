export type AuthUser = {
  id: string;
  name: string;
  department: string;
  role: "analyst" | "admin";
};

export type AuthSession =
  | { mode: "local"; user: null }
  | { mode: "oidc"; user: null }
  | { mode: "oidc"; user: AuthUser; csrf_token: string; session_marker: string; expires_in: number };

const API_BASE = import.meta.env.VITE_API_BASE_URL?.replace(/\/$/, "") ?? "";
export const LOGIN_URL = `${API_BASE}/api/auth/login`;
export const SESSION_EXPIRED = "sdqa-session-expired";
export const SESSION_CHANNEL = "sdqa-session";
let csrfToken: string | undefined;

export function applyAuthSession(session: AuthSession | null) {
  csrfToken = session && "csrf_token" in session ? session.csrf_token : undefined;
}

export async function readAuthSession(signal: AbortSignal): Promise<AuthSession> {
  const response = await fetch(`${API_BASE}/api/auth/session`, { signal, cache: "no-store" });
  if (!response.ok) throw new Error("无法读取登录状态，请检查后端连接。");
  return response.json() as Promise<AuthSession>;
}

export async function requestWithSession(url: string, options: RequestInit = {}) {
  const headers = new Headers(options.headers);
  if (csrfToken && !["GET", "HEAD", "OPTIONS"].includes((options.method ?? "GET").toUpperCase())) {
    if (new URL(url, window.location.href).origin !== window.location.origin) {
      throw new Error("企业问数需要通过同源入口访问。");
    }
    headers.set("X-CSRF-Token", csrfToken);
  }
  const response = await fetch(url, { ...options, headers, credentials: "same-origin", cache: "no-store" });
  if (response.status === 401) window.dispatchEvent(new Event(SESSION_EXPIRED));
  return response;
}

export async function logout() {
  const response = await requestWithSession(`${API_BASE}/api/auth/logout`, { method: "POST" });
  if (!response.ok && response.status !== 401) throw new Error("退出失败，请重试。");
  applyAuthSession(null);
  window.dispatchEvent(new Event(SESSION_EXPIRED));
  if (typeof BroadcastChannel !== "undefined") {
    const channel = new BroadcastChannel(SESSION_CHANNEL);
    channel.postMessage(null);
    channel.close();
  }
}
