import { AsyncLocalStorage } from "node:async_hooks";
import { randomBytes } from "node:crypto";
import type { NextFunction, Request, Response } from "express";

/**
 * 匿名用户身份（多用户数据隔离）：
 * - 浏览器首次访问时由前端写入 `ysx_uid` cookie；BFF 也接受 `X-User-Id` 请求头（脚本 / 测试用）；
 * - 都没有时生成新的匿名 id 并通过 Set-Cookie 下发；
 * - 当前请求的 userId 存入 AsyncLocalStorage，`callAgentService` 自动把它透传为
 *   Python Agent Service 的 `X-User-Id` 请求头，后台任务（记忆抽取 / 画像刷新）同样继承上下文。
 *
 * 注意：这是隔离不是鉴权——匿名 id 可被伪造，请勿把服务直接暴露公网。
 */

export const USER_COOKIE = "ysx_uid";
export const USER_HEADER = "x-user-id";
export const DEFAULT_USER_ID = "default";

const USER_ID_PATTERN = /^[A-Za-z0-9_-]{1,64}$/;
const COOKIE_MAX_AGE_MS = 365 * 24 * 60 * 60 * 1000;

type UserContext = { userId: string };

const storage = new AsyncLocalStorage<UserContext>();

export function isValidUserId(value: string | undefined | null): value is string {
  return typeof value === "string" && USER_ID_PATTERN.test(value);
}

export function getCurrentUserId(): string {
  return storage.getStore()?.userId || DEFAULT_USER_ID;
}

export function runWithUserId<T>(userId: string, callback: () => T): T {
  return storage.run({ userId: isValidUserId(userId) ? userId : DEFAULT_USER_ID }, callback);
}

export function generateUserId(): string {
  return `u_${randomBytes(8).toString("hex")}`;
}

export function readCookie(header: string | undefined, name: string): string {
  if (!header) {
    return "";
  }
  for (const part of header.split(";")) {
    const index = part.indexOf("=");
    if (index < 0) {
      continue;
    }
    if (part.slice(0, index).trim() !== name) {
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

type RequestHeaders = {
  "x-user-id"?: string | string[];
  cookie?: string | string[];
};

export function resolveUserIdFromHeaders(headers: RequestHeaders): {
  userId: string;
  isNew: boolean;
} {
  const rawHeader = Array.isArray(headers[USER_HEADER])
    ? headers[USER_HEADER]?.[0]
    : headers[USER_HEADER];
  const fromHeader = typeof rawHeader === "string" ? rawHeader.trim() : "";
  if (isValidUserId(fromHeader)) {
    return { userId: fromHeader, isNew: false };
  }
  const cookieHeader = Array.isArray(headers.cookie) ? headers.cookie.join("; ") : headers.cookie;
  const fromCookie = readCookie(cookieHeader, USER_COOKIE);
  if (isValidUserId(fromCookie)) {
    return { userId: fromCookie, isNew: false };
  }
  return { userId: generateUserId(), isNew: true };
}

export function userContextMiddleware(request: Request, response: Response, next: NextFunction): void {
  const { userId, isNew } = resolveUserIdFromHeaders(request.headers);
  // 记在 request 上：multer 等异步 body 解析完成后会丢失 AsyncLocalStorage 上下文，
  // 路由内需要用 resumeUserContext(request, next) 恢复同一个 userId（不能重新生成）。
  (request as Request & { userId?: string }).userId = userId;
  if (isNew) {
    response.cookie(USER_COOKIE, userId, {
      maxAge: COOKIE_MAX_AGE_MS,
      sameSite: "lax",
      path: "/"
    });
  }
  runWithUserId(userId, () => next());
}

export function requestUserId(request: Request): string {
  const stored = (request as Request & { userId?: string }).userId;
  if (isValidUserId(stored)) {
    return stored;
  }
  return resolveUserIdFromHeaders(request.headers).userId;
}

/** 在异步中间件（如 multer）之后恢复当前请求的用户上下文。 */
export function resumeUserContext(request: Request, next: NextFunction): void {
  runWithUserId(requestUserId(request), () => next());
}
