# 逐项隔离检查点与恢复失败

**教训**：批量恢复应在读取和补建每一项检查点时就隔离异常。只给后续业务处理加 `try`，仍会让一份旧状态阻断当天任务。

**来源**：PR #8（CodeRabbit：损坏旧检查点、孤立领取、恢复目录不可写）。

**具体的坑**：`state.json` 可是损坏 JSON 或非对象 JSON；进程也可能在选题已领取、检查点尚未写入时退出。旧目录不可写时，补建该项状态会失败。上述失败都应作为该篇的安全诊断与告警返回，并继续处理其他篇和当天选题。

**结构化保障**：`tests/test_daily.py` 的 `test_corrupt_old_checkpoint_is_isolated_and_preserved`、`test_orphan_claim_is_recovered_without_reclaiming_todays_topic`、`test_unwritable_orphan_claim_does_not_block_today`。
