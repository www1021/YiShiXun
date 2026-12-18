import test from "node:test";
import assert from "node:assert/strict";
import {
  DEFAULT_USER_ID,
  getCurrentUserId,
  isValidUserId,
  readCookie,
  resolveUserIdFromHeaders,
  runWithUserId,
  USER_COOKIE
} from "./requestContext.js";

test("resolveUserIdFromHeaders prefers header, then cookie, else generates a new id", () => {
  const fromHeader = resolveUserIdFromHeaders({ "x-user-id": "u_header", cookie: "ysx_uid=u_cookie" });
  assert.deepEqual(fromHeader, { userId: "u_header", isNew: false });

  const fromCookie = resolveUserIdFromHeaders({ cookie: `foo=bar; ${USER_COOKIE}=u_cookie` });
  assert.deepEqual(fromCookie, { userId: "u_cookie", isNew: false });

  // 非法 header 被忽略，继续看 cookie
  const invalidHeader = resolveUserIdFromHeaders({
    "x-user-id": "bad id/../x",
    cookie: `${USER_COOKIE}=u_cookie`
  });
  assert.deepEqual(invalidHeader, { userId: "u_cookie", isNew: false });

  const fresh = resolveUserIdFromHeaders({});
  assert.equal(fresh.isNew, true);
  assert.match(fresh.userId, /^u_[a-f0-9]{16}$/);
  assert.equal(isValidUserId(fresh.userId), true);

  assert.equal(readCookie("a=1; ysx_uid=u_abc%2D1", USER_COOKIE), "u_abc-1");
  assert.equal(readCookie(undefined, USER_COOKIE), "");
  assert.equal(isValidUserId("u_abc"), true);
  assert.equal(isValidUserId("u_abc def"), false);
  assert.equal(isValidUserId("x".repeat(65)), false);
});

test("runWithUserId scopes current user and propagates across async work", async () => {
  assert.equal(getCurrentUserId(), DEFAULT_USER_ID);

  const seen = await runWithUserId("u_alpha", async () => {
    const immediate = getCurrentUserId();
    await new Promise((resolve) => setTimeout(resolve, 5));
    return [immediate, getCurrentUserId()];
  });
  assert.deepEqual(seen, ["u_alpha", "u_alpha"]);

  // 非法 userId 退回 default
  assert.equal(runWithUserId("bad id", () => getCurrentUserId()), DEFAULT_USER_ID);
  // 离开上下文后恢复默认
  assert.equal(getCurrentUserId(), DEFAULT_USER_ID);
});
