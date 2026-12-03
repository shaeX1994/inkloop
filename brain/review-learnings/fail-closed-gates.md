# 门禁失败要关闭：拿不准就判不通过

**教训**：一个检查只要输入异常、输出解析不了、执行中途失败或超时，结论就必须是"不通过 / ERROR"，
绝不能退化成"没发现问题"。审查只覆盖部分内容时，也要判 ERROR。

**来源**：PR #2（OpenAI 对抗审查：Malformed findings can pass、Unreviewed diff tail can pass、Failed comment update still succeeds、Workflow timeout hides review result 等）

**具体的坑**
- 模型返回的 JSON 字段缺失或类型不对时按"空列表"处理，等于没问题。→ 严格解析，结构不对抛 `ReviewProtocolError` 判 ERROR。
- 主审驳回意见但不给理由，也被接受。→ 驳回必须带非空理由。
- diff 超长时截断后送审，后半段没人看却判 PASS。→ 超长直接 ERROR。
- 无法解析的文件路径被当作"不是个人数据"。→ 解析不出的路径记为 `"?"`，直接拦截。
- 发布评论失败只打日志，检查仍是绿的；工作流超时只留下上一次的"通过"评论。→ 发布重试用尽后作业失败；超时预算留足。
- 兜底 `except Exception` 是合理的，前提是它把结论推向 ERROR；用 `# noqa: BLE001 - 理由` 写明。

**结构化保障**：`test_adversarial_review.py` 中的协议错误、截断、未知路径、发布失败用例；ruff BLE001 要求每个兜底捕获写明理由。
