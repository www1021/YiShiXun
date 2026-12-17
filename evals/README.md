# Agent 评测（promptfoo）

评测不复制业务代码，而是通过 `runEvalCase.ts` 直接调用生产链路：

- `promptfooconfig.yaml` → `createTrainingEvaluation`（规则预检 → 模型网关 → LLM 评委 → JSON 校验）
- `promptfooconfig.orchestrator.yaml` → `planClassroomTurnWithAgent`（Function Calling 循环 + 工具参数校验）

## 运行

```bash
# 需要至少配置一个模型服务商（QWEN_API_KEY / MIMO_ANTHROPIC_API_KEY / MINIMAX_API_KEY / OLLAMA_BASE_URL）
npm run eval:validate      # 只校验 YAML，不调用模型
npm run eval:judge         # 评委评测（第 1 条用例被预检拦截，不消耗 token）
npm run eval:orchestrator  # 调度智能体评测
npx promptfoo view         # 查看上次结果
```

## 说明

- 评测默认关闭遥测（`PROMPTFOO_DISABLE_TELEMETRY=1`）且 `--no-cache`，避免旧结果掩盖回归。
- 模型服务商由环境变量控制：评委读 `LLM_JUDGE_PROVIDER`，调度智能体读 `LLM_DEFAULT_PROVIDER`。
  本地可用 mock OpenAI 服务指向 `OLLAMA_BASE_URL` 验证评测管道，不花真实 token。
- `runEvalCase.ts` 会把执行结果以 JSON 输出，断言集中在确定性结构检查（字段完整、维度名、分数范围、
  evidence 非空、工具选择合法）；如需语义质量断言，可在用例下追加 promptfoo 的 `llm-rubric`。
- 建议把每次真实运行的结果作为 prompt/模型变更的回归基线，而不是追求堆大量用例。
