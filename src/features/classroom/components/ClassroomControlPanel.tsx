import { Pause, Play, Send, SlidersHorizontal, Trash2 } from "lucide-react";
import { useState } from "react";
import type { ClassroomControlAction, ClassroomControlState } from "../types";

type ClassroomControlPanelProps = {
  control?: ClassroomControlState;
  disabled: boolean;
  /** 返回 true 表示服务端已应用，可清空输入框 */
  onControl: (action: ClassroomControlAction, instruction?: string) => Promise<boolean>;
};

export function ClassroomControlPanel({
  control,
  disabled,
  onControl
}: ClassroomControlPanelProps) {
  const [instruction, setInstruction] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const paused = control?.mode === "paused";
  const directives = control?.directives || [];
  const busy = disabled || submitting;

  async function run(action: ClassroomControlAction, text?: string) {
    if (busy) {
      return;
    }
    setSubmitting(true);
    try {
      const ok = await onControl(action, text);
      if (ok && action === "steer") {
        setInstruction("");
      }
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <section className="classroom-control-panel" aria-label="课堂调控">
      <header className="classroom-control-head">
        <div>
          <strong>
            <SlidersHorizontal size={15} strokeWidth={2.2} /> 课堂调控
          </strong>
          <span>
            {paused
              ? "模拟已暂停，继续后教师发言才会触发学生反应。"
              : "可随时暂停模拟，或下达调控指令改变后续学生表现（下一轮生效）。"}
          </span>
        </div>
        <span
          className={`classroom-control-badge ${paused ? "is-paused" : "is-running"}`}
        >
          {paused ? "已暂停" : "运行中"}
        </span>
      </header>

      <div className="classroom-control-actions">
        <button
          type="button"
          className="classroom-control-button"
          disabled={!control || busy}
          onClick={() => void run(paused ? "resume" : "pause")}
        >
          {paused ? (
            <Play size={14} strokeWidth={2.2} />
          ) : (
            <Pause size={14} strokeWidth={2.2} />
          )}
          {paused ? "继续课堂" : "暂停课堂"}
        </button>
        {directives.length > 0 ? (
          <button
            type="button"
            className="classroom-control-button subtle"
            disabled={busy}
            onClick={() => void run("clear_steer")}
          >
            <Trash2 size={14} strokeWidth={2.2} />
            清除调控指令
          </button>
        ) : null}
      </div>

      <form
        className="classroom-control-form"
        onSubmit={(event) => {
          event.preventDefault();
          const text = instruction.trim();
          if (!text) {
            return;
          }
          void run("steer", text);
        }}
      >
        <label>
          <span>调控指令</span>
          <input
            type="text"
            value={instruction}
            maxLength={200}
            disabled={!control || busy}
            placeholder="例如：让沉默的学生更愿意举手；本轮不要触发纪律事件"
            onChange={(event) => setInstruction(event.target.value)}
          />
        </label>
        <button
          type="submit"
          className="classroom-control-button"
          disabled={!control || busy || !instruction.trim()}
        >
          <Send size={14} strokeWidth={2.2} />
          应用指令
        </button>
      </form>

      {directives.length > 0 ? (
        <ol className="classroom-control-directives" aria-label="已生效的调控指令">
          {directives.map((directive) => (
            <li key={directive.id}>{directive.instruction}</li>
          ))}
        </ol>
      ) : (
        <p className="classroom-control-empty">
          暂无调控指令；指令最多保留 5 条，会同时约束调度智能体与学生 Agent。
        </p>
      )}
    </section>
  );
}
