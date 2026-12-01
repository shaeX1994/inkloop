# 白名单要精确，并在禁止规则之后判断

**教训**：凡是"禁止 X，但放行 Y"的规则，先判断禁止、再判断放行，白名单写精确值而不是通配，匹配时不区分大小写（Windows / macOS 文件系统默认不区分）。

**来源**：PR #1（Sourcery、CodeRabbit 共 5 条）

**具体的坑**
- `*.example.toml` 放在禁止规则之前判断：`workspace/private.example.toml` 借道进库。
- `workspace.example/*` 通配：可以往示例目录里放数据库。→ 示例目录只允许 `.toml` / `.md`。
- `Workspace/`、`.env.local`、`*.db-wal` 等变体没覆盖。
- gitleaks 按路径放行 `tests/`：测试目录里的真凭据也被放行。→ 按值放行，且每条加 `^…$` 锚点，避免子串匹配。

**结构化保障**：`tests/test_personal_data_guard.py` 参数化覆盖上述变体；`.gitleaks.toml` 只按锚定的精确值放行。
