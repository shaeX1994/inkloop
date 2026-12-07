# 外部写入结果未知时绑定对账尝试

**教训**：远端写入发出后若响应丢失，不能把“未查到”当作未写入；人工确认也必须绑定当前那一次尝试。写请求发出前的失败则应允许自动重试。

**来源**：PR #8（CodeRabbit 多轮审查：封面上传、草稿提交、token 获取与旧对账结果）；PR #19（Sourcery：旧发送者恢复后可能与新尝试双写）；PR #24（Sourcery High：线程内测试不能证明跨进程串行化，须用真实双进程验证）。

**具体的坑**：只保存 `pending=True` 时，操作员核查尝试 A 后，新的尝试 B 可能已经开始。若拿 A 的结论清除 B 的标记，就可能重复创建草稿。反过来，获取微信 token 时失败发生在写请求之前，不应当留下必须人工对账的标记。

**结构化保障**：`tests/test_daily.py` 的 `test_stale_resolution_cannot_clear_new_attempt`、`test_legacy_pending_can_be_resolved_without_clearing_new_attempt`，以及 `tests/test_wechat_token_boundary.py` 覆盖两个边界。将来新增外部写入时也要为每次尝试持久化身份并标明请求是否可能已发出。SQLite 投递边界 `LockedDelivery` 已与人工对账共用跨调用 OS 锁（msvcrt/fcntl），`tests/test_sqlite_delivery_lock.py` 用真实双进程证明：暂停的 SQLite 发送进程会阻塞另一进程的新尝试与对账；子进程运行旧流程 `publish_approved` 的真实发送代码并暂停在远端写入中时，SQLite 新尝试同样被拒绝。锁的并发测试不能只用线程——线程共享进程内的锁语义，证明不了跨进程互斥；也不能只用模拟持锁进程冒充旧发送者——那证明不了旧流程真的持锁。运行路径切换（生产 CLI 接线）仍由 Issue #20 跟踪。
