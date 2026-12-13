import { Fragment, Suspense, lazy, useEffect, useState } from "react";
import App from "./App";
import { applyAuthSession, LOGIN_URL, logout, readAuthSession, SESSION_CHANNEL, SESSION_EXPIRED } from "./lib/authApi";
import type { AuthSession } from "./lib/authApi";

const AdminApp = lazy(() => import("./admin/AdminApp"));

export default function Root() {
  const [hash, setHash] = useState(window.location.hash);
  const [session, setSession] = useState<AuthSession | null>(null);
  const [sessionError, setSessionError] = useState("");
  const [retry, setRetry] = useState(0);
  const [signingOut, setSigningOut] = useState(false);

  useEffect(() => {
    let request: AbortController | undefined;
    let expiresTimer: number | undefined;
    let sessionMarker: string | null = null;
    const channel = typeof BroadcastChannel === "undefined" ? null : new BroadcastChannel(SESSION_CHANNEL);
    const refresh = async (clear: boolean) => {
      request?.abort();
      const controller = new AbortController();
      request = controller;
      if (clear) {
        applyAuthSession(null);
        setSession(null);
      }
      setSessionError("");
      try {
        const current = await readAuthSession(
          AbortSignal.any([controller.signal, AbortSignal.timeout(10_000)]),
        );
        if (!controller.signal.aborted) {
          window.clearTimeout(expiresTimer);
          const nextMarker = "session_marker" in current ? current.session_marker : null;
          if (nextMarker !== sessionMarker) {
            sessionMarker = nextMarker;
            channel?.postMessage(nextMarker);
          }
          if ("expires_in" in current) {
            expiresTimer = window.setTimeout(() => void refresh(true), current.expires_in * 1000);
          }
          applyAuthSession(current);
          setSession(current);
        }
      } catch {
        if (!controller.signal.aborted) {
          applyAuthSession(null);
          setSession(null);
          setSessionError("无法读取登录状态，请检查后端连接后重试。");
        }
      }
    };
    const reviewVisibleSession = window.setInterval(() => {
      if (sessionMarker && document.visibilityState === "visible") void refresh(false);
    }, 30_000);
    const onExpired = () => void refresh(true);
    const onFocus = () => void refresh(false);
    if (channel) channel.onmessage = event => { if (event.data !== sessionMarker) onExpired(); };
    window.addEventListener(SESSION_EXPIRED, onExpired);
    window.addEventListener("focus", onFocus);
    window.addEventListener("pageshow", onFocus);
    void refresh(true);
    return () => {
      request?.abort();
      window.clearTimeout(expiresTimer);
      window.clearInterval(reviewVisibleSession);
      channel?.close();
      window.removeEventListener(SESSION_EXPIRED, onExpired);
      window.removeEventListener("focus", onFocus);
      window.removeEventListener("pageshow", onFocus);
    };
  }, [retry]);

  useEffect(() => {
    const navigate = () => {
      const next = window.location.hash;
      const admin = document.querySelector<HTMLElement>("[data-admin-dirty]");
      if (!next.startsWith("#/admin") && admin?.dataset.adminDirty === "true"
        && !window.confirm("有尚未保存的更改，离开管理台后将丢失。确定离开吗？")) {
        window.history.replaceState(null, "", "#/admin");
        return;
      }
      setHash(next);
    };
    window.addEventListener("hashchange", navigate);
    return () => window.removeEventListener("hashchange", navigate);
  }, []);
  const signOut = async () => {
    setSigningOut(true);
    try {
      await logout();
      setSession({ mode: "oidc", user: null });
      window.history.replaceState(null, "", "/");
      setHash("");
    } catch (error) {
      setSessionError(error instanceof Error ? error.message : "退出失败，请重试。");
    } finally {
      setSigningOut(false);
    }
  };

  if (!session || (session.mode === "oidc" && !session.user)) {
    return (
      <main className="login-screen grid h-dvh overflow-auto place-items-center p-4">
        <section className="w-full max-w-md space-y-4 rounded-3xl border border-slate-200 bg-white p-8 shadow-subtle">
          <h1 className="text-2xl font-semibold text-slate-900">数据分析工作台</h1>
          {sessionError ? (
            <>
              <p role="alert" className="text-sm text-slate-700">{sessionError}</p>
              <button type="button" className="min-h-11 rounded-lg border px-4 text-sm" onClick={() => setRetry(value => value + 1)}>重试</button>
            </>
          ) : session ? (
            <>
              <p className="text-sm text-slate-700">登录后查看所在部门授权的大区指标和个人查询记录。</p>
              <a className="inline-flex min-h-11 items-center rounded-full bg-[var(--ui-blue)] px-4 text-sm font-semibold text-white hover:bg-blue-800" href={LOGIN_URL}>使用企业账号登录</a>
            </>
          ) : <p role="status" className="text-sm text-slate-700">正在检查登录状态…</p>}
        </section>
      </main>
    );
  }

  const enterprise = session.mode === "oidc";
  const allowAdmin = !enterprise || session.user?.role === "admin";
  const showAdmin = hash.startsWith("#/admin") && allowAdmin;
  const sessionMarker = "session_marker" in session ? session.session_marker : "local";
  const content = showAdmin
    ? <Suspense fallback={<div className="p-8 text-sm text-slate-700">正在加载管理台…</div>}><AdminApp enterprise={enterprise} /></Suspense>
    : <App enterprise={enterprise} allowAdmin={allowAdmin} />;
  if (!session.user) return content;
  return (
    <div className="flex h-dvh flex-col overflow-hidden">
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-slate-200 bg-white px-4 py-1.5 text-sm text-slate-700">
        <span>{session.user.name} · {session.user.department}</span>
        {sessionError && <span role="alert">{sessionError}</span>}
        <button type="button" className="min-h-10 rounded-lg border border-slate-300 px-3 hover:bg-slate-100 disabled:opacity-50" disabled={signingOut} onClick={() => void signOut()}>退出登录</button>
      </div>
      <div className="min-h-0 flex-1 overflow-auto"><Fragment key={sessionMarker}>{content}</Fragment></div>
    </div>
  );
}
