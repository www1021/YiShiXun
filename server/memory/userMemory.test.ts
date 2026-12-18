import test from "node:test";
import assert from "node:assert/strict";
import {
  attachMemoryContextToMessages,
  formatMemoryContext,
  memoryKindLabel,
  mergeMemoryRefs,
  userMemoryNamespace
} from "./userMemory.js";
import { runWithUserId } from "../requestContext.js";
import type { ChatMessage } from "../ai/types.js";

test("formatMemoryContext renders profile and items, empty when both empty", () => {
  assert.equal(formatMemoryContext("", []), "");
  assert.equal(formatMemoryContext("   ", [{ text: "  " }]), "");

  const block = formatMemoryContext("- 教学偏好：情境导入\n- 注意：活动不超过 2 个", [
    { text: "偏好情境导入，每节课活动不超过 2 个", kind: "preference" },
    { text: "我是小学三年级语文老师", kind: "fact" },
    { text: "评价语要具体", kind: "note" }
  ]);
  assert.match(block, /\[用户长期记忆\]/);
  assert.match(block, /用户画像：/);
  assert.match(block, /- 教学偏好：情境导入/);
  assert.match(block, /\[教学偏好\] 偏好情境导入/);
  assert.match(block, /\[个人信息\] 我是小学三年级语文老师/);
  assert.match(block, /\[备注\] 评价语要具体/);
});

test("attachMemoryContextToMessages appends block to last user message without mutating input", () => {
  const messages: ChatMessage[] = [
    { role: "user", content: "第一句" },
    { role: "assistant", content: "回答" },
    { role: "user", content: [{ type: "text", text: "第二句" }] }
  ];
  const original = JSON.stringify(messages);
  const result = attachMemoryContextToMessages(messages, "\n\n[用户长期记忆]\n画像");
  assert.equal(JSON.stringify(messages), original);
  assert.equal(result[0], messages[0]);
  assert.equal(result[1], messages[1]);
  assert.deepEqual(result[2].content, [
    { type: "text", text: "第二句" },
    { type: "text", text: "[用户长期记忆]\n画像" }
  ]);

  const stringResult = attachMemoryContextToMessages(
    [{ role: "user", content: "你好" }],
    "记忆块"
  );
  assert.deepEqual(stringResult[0].content, [
    { type: "text", text: "你好" },
    { type: "text", text: "记忆块" }
  ]);

  // 空块不修改消息；没有用户消息时不注入
  assert.equal(attachMemoryContextToMessages(messages, "   "), messages);
  assert.deepEqual(
    attachMemoryContextToMessages([{ role: "assistant", content: "你好" }], "记忆块"),
    [{ role: "assistant", content: "你好" }]
  );
});

test("mergeMemoryRefs dedupes by text and keeps first occurrence", () => {
  const merged = mergeMemoryRefs(
    [{ key: "a", text: "偏好情境导入", kind: "preference" }],
    [{ key: "b", text: " 偏好情境导入 ", kind: "preference" }, { text: "活动不超过 2 个", kind: "note" }]
  );
  assert.equal(merged.length, 2);
  assert.equal(merged[0].key, "a");
  assert.equal(merged[1].text, "活动不超过 2 个");
  assert.equal(memoryKindLabel("preference"), "教学偏好");
  assert.equal(memoryKindLabel("fact"), "个人信息");
  assert.equal(memoryKindLabel(undefined), "备注");
});

test("userMemoryNamespace follows the current request user", () => {
  assert.deepEqual(userMemoryNamespace(), ["user", "default"]);
  const namespaced = runWithUserId("u_abc123", () => userMemoryNamespace());
  assert.deepEqual(namespaced, ["user", "u_abc123"]);
});
