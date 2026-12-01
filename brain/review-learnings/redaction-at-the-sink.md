# 脱敏要做在所有输出的汇合点，覆盖完整值

**教训**：只在某一个出口脱敏（比如只在我们自己的 formatter 里），别的出口就会漏。值的边界也要按语法判断，不能按"遇到某个字符就停"。

**来源**：PR #1（Sourcery high ×1，CodeRabbit major/minor ×4）

**具体的坑**
- 只在 `RedactingFormatter` 里脱敏：库使用者用自己的 handler 时完全不经过它。→ 改成在 `LogRecord` 创建时脱敏（`install_record_redaction`），加载密钥时自动启用。
- `logging.Formatter` 会把未脱敏的堆栈缓存到 `record.exc_text`，其他 handler 直接复用。→ 格式化后恢复原值。
- 日志参数格式化失败时，后续 handler 会用原始参数重试。→ 失败时替换为固定消息并清空 `args`。
- `"password": "alpha,beta"`、`'al\"pha beta'`：按分隔符截断会残留后缀。→ 带引号的值匹配到结束引号（含转义）。
- `https://u:p@ss@host`：只遮到第一个 `@` 会残留。→ 限定在 authority 内（不跨 `/ ? #`），遮到最后一个 `@`。
- 带凭据的 URL（`base_url`、`proxy`）也是密钥。→ 一律 `SecretStr` 并注册。

**结构化保障**：`tests/test_redaction.py` 中的 `test_full_value_is_masked`、`test_record_redaction_covers_plain_handlers`、`test_format_failure_does_not_leak_args` 等。新增输出通道时，先问"它经过 LogRecord 吗？不经过就要单独接 `redact`"。
