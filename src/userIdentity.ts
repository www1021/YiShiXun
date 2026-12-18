/**
 * 匿名用户 id（多用户数据隔离）：
 * 首次访问时生成并写入 cookie `ysx_uid`，之后所有 /api 请求（含 SSE 与 WebSocket）自动携带，
 * Node BFF 据此隔离记忆、画像与记忆开关。清空 cookie 即视为新用户。
 */
const USER_COOKIE = "ysx_uid";
const USER_ID_PATTERN = /^[A-Za-z0-9_-]{1,64}$/;
const COOKIE_MAX_AGE_SECONDS = 365 * 24 * 60 * 60;

export function readUserIdCookie(): string {
  if (typeof document === "undefined") {
    return "";
  }
  for (const part of document.cookie.split(";")) {
    const index = part.indexOf("=");
    if (index < 0) {
      continue;
    }
    if (part.slice(0, index).trim() !== USER_COOKIE) {
      continue;
    }
    try {
      return decodeURIComponent(part.slice(index + 1).trim());
    } catch {
      return "";
    }
  }
  return "";
}

function generateAnonymousUserId(): string {
  const random =
    typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
      ? crypto.randomUUID().replace(/-/g, "").slice(0, 16)
      : `${Math.random().toString(16).slice(2, 10)}${Math.random().toString(16).slice(2, 10)}`;
  return `u_${random}`;
}

export function ensureAnonymousUserId(): string {
  const existing = readUserIdCookie();
  if (USER_ID_PATTERN.test(existing)) {
    return existing;
  }
  const userId = generateAnonymousUserId();
  if (typeof document !== "undefined") {
    document.cookie = `${USER_COOKIE}=${userId}; path=/; max-age=${COOKIE_MAX_AGE_SECONDS}; samesite=lax`;
  }
  return userId;
}
