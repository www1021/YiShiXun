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

export function memoryNamespaceLabel(namespace: string[]): string {
  if (namespace[0] === "student_type" && namespace[1]) {
    return `${studentTypeLabel(namespace[1])}学生`;
  }
  return namespace.filter(Boolean).join(" / ") || "未命名分组";
}

export function memoryKindLabel(kind?: string): string {
  switch (kind) {
    case "performance":
      return "学生表现";
    case "preference":
      return "教师偏好";
    case "strategy":
      return "教学策略";
    default:
      return "笔记";
  }
}
