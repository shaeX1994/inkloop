# 创建请求由调用方持有稳定身份

**教训**：在写入函数内部生成 UUID，不能保证“写入已提交、返回值丢失”后的重试幂等。请求身份须在调用前由上游持久化，并传入存储层。

**来源**：PR #16（CodeRabbit：`create_topic` 重试生成两个可分别领取的同名选题）。

**具体的坑**：标题不是唯一键；两次不同的同名选题必须共存。同一次请求重试则要用同一个稳定 ID，且同 ID 不同内容应报冲突。

**结构化保障**：`tests/test_sqlite_state.py` 的 `test_create_topic_retry_returns_same_id_and_rejects_conflicting_data` 与同名选题测试。SQLite 文本主键显式 `NOT NULL`，避免 `NULL` 绕过主键唯一约束。
