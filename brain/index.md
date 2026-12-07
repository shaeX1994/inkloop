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
- [review-pipeline-bootstrap](review-learnings/review-pipeline-bootstrap.md)：审查流水线自身的坑（PR #1、#11：审批条件、必需检查、自动化退役）
- [uncertain-external-writes](review-learnings/uncertain-external-writes.md)：外部写入结果未知时，以尝试 ID 绑定对账并区分请求前失败
- [checkpoint-recovery-isolation](review-learnings/checkpoint-recovery-isolation.md)：逐项隔离损坏检查点与恢复失败，保住当天任务
- [stable-creation-identity](review-learnings/stable-creation-identity.md)：创建请求的稳定 ID 由调用方持有，重试才不会生成重复记录
- [approval-as-evidence](review-learnings/approval-as-evidence.md)：批准必须绑定稿件版本与账号，并以审稿记录驱动状态流转
- [migration-snapshot-integrity](review-learnings/migration-snapshot-integrity.md)：迁移快照须覆盖同一时刻的真实源数据并拒绝异常路径
- [migration-recovery-semantics](review-learnings/migration-recovery-semantics.md)：按旧流程恢复语义导入检查点并固定迁移统计口径
- [name-based-rules-vs-wrappers](review-learnings/name-based-rules-vs-wrappers.md)：按方法名拦截的 AST 规则会误伤同名包装层，包装层用不同命名
- [migration-rebuild-guards](review-learnings/migration-rebuild-guards.md)：迁移重建按归属集合与基线守卫，不倒退不改绑，旧库按历史语义升级
