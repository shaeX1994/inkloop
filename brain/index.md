# brain

本仓库的经验库：代码审查、踩坑、调试中得到、未来会再用上的知识。
写法与维护方式改编自 Lauren Tan 的 [brainmaxxing](https://github.com/poteto/brainmaxxing)（MIT）。

- 每个主题一个文件，文件名即主题。
- 收录门槛（至少满足一条）：**高信号**（不写下来 agent 会稳定犯错）、**高频**（多数任务会碰到）、**高影响**（犯错代价大）。
- 能写成 lint 规则、测试、脚本、CI 检查的，优先写成这些，这里只留一行指向它。文字提醒最容易被忽略。
- 经验每次合并后用 `review-reflect` 补充，定期用 `review-meditate` 整理；反复出现的经验提升进 [`docs/principles.md`](../docs/principles.md)。

## 审查经验（review-learnings）

- [redaction-at-the-sink](review-learnings/redaction-at-the-sink.md)：脱敏要做在所有输出的汇合点，覆盖完整值
- [allowlist-after-denylist](review-learnings/allowlist-after-denylist.md)：白名单要精确、在禁止规则之后判断
- [git-machine-readable-output](review-learnings/git-machine-readable-output.md)：解析 git 输出用 `-z` 等机器格式，历史检查覆盖合并提交
- [windows-portability](review-learnings/windows-portability.md)：Windows 上的目录、编码、时区差异
- [diagnostics-must-not-echo-input](review-learnings/diagnostics-must-not-echo-input.md)：报错信息不回显用户输入
- [review-pipeline-bootstrap](review-learnings/review-pipeline-bootstrap.md)：审查流水线自身的坑（自批准、自动合并、API 限制、PR 依赖）
- [privileged-workflow-trust-boundary](review-learnings/privileged-workflow-trust-boundary.md)：持有密钥的 CI 步骤不运行、不信任 PR 的内容
- [fail-closed-gates](review-learnings/fail-closed-gates.md)：门禁拿不准就判不通过，部分覆盖也算失败
- [external-call-retry](review-learnings/external-call-retry.md)：重试按可恢复性分类，重试与失败路径都要测试
- [lossless-text-processing](review-learnings/lossless-text-processing.md)：文本清洗先定失败安全的方向，按语法边界精确匹配

## 原则候选（出现 2 次以上，等 `review-meditate` 判断）

- **精确匹配与失败安全方向**：PR #1（脱敏遮不全）、PR #3（清洗删过头）、PR #2（门禁解析不了就放行，见 fail-closed-gates）。已出现 3 次，下次 meditate 优先评估是否提升为原则。
