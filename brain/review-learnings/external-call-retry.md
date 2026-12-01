# 外部调用的重试要按"可恢复"分类，并且有测试

**教训**：重试条件要覆盖所有临时性失败，同时排除确定性失败；重试和最终失败两条路径都要有测试。

**来源**：PR #2（CodeRabbit：重试只覆盖 `URLError` 和 `TimeoutError`；重试与失败路径没有测试）

**具体的坑**
- 只重试 `URLError`/`TimeoutError`：连接被重置（`ConnectionError`）、`http.client.HTTPException`（如 `RemoteDisconnected`）、
  响应被截断导致的 `JSONDecodeError` 都会直接失败。
- 状态码要分类：408/409/429 和 5xx 重试，其他 4xx（鉴权失败、参数错误）立即失败，不浪费额度。
- 每次调用都要有超时（AST002 已强制），重试之间退避。

**结构化保障**：AST002（外部调用必须带 timeout）；`test_adversarial_review.py` 的重试 / 用尽 / 不可重试状态码用例。
