export const STUDENT_TYPE_LABELS: Record<string, string> = {
  top_student: "学霸型",
  weak_student: "基础薄弱型",
  silent_student: "沉默型",
  naughty_student: "调皮型",
  misunderstanding_student: "误解型"
};

export function studentTypeLabel(type: string): string {
  return STUDENT_TYPE_LABELS[type] || type || "未知类型";
}

export function isUserMemoryNamespace(namespace: string[]): boolean {
  return namespace[0] === "user";
}

export function memoryNamespaceLabel(namespace: string[]): string {
  if (namespace[0] === "user") {
    return "我的记忆";
  }
  if (namespace[0] === "student_type") {
    // 新格式 ["student_type", userId, type]，兼容旧数据 ["student_type", type]
    const type = namespace.length >= 3 ? namespace[2] : namespace[1];
    if (type) {
      return `${studentTypeLabel(type)}学生`;
    }
  }
  return namespace.filter(Boolean).join(" / ") || "未命名分组";
}

export function memoryKindLabel(kind?: string): string {
  switch (kind) {
    case "performance":
      return "学生表现";
    case "preference":
      return "教学偏好";
    case "fact":
      return "个人信息";
    case "strategy":
      return "教学策略";
    default:
      return "备注";
  }
}

export function memorySourceLabel(source?: string): string {
  switch (source) {
    case "manual":
      return "手动添加";
    case "explicit":
      return "对话中说「记住」";
    case "chat_extract":
      return "对话中自动提炼";
    case "agent":
      return "智能体沉淀";
    default:
      return "";
  }
}
