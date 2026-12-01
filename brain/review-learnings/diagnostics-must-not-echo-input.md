# 报错信息不回显用户输入

**教训**：配置、外部响应等来自用户或外部的内容，可能夹带密钥。报错时只报"哪个字段、什么类型的错"，不报值；连字段名也可能是用户误填的内容。

**来源**：PR #1（CodeRabbit ×2）

**具体的坑**
- pydantic 的 `ValidationError` 默认带 `input_value`。→ 只取 `loc`。
- 未知字段的 `loc` 就是用户写的键名，可能是误填的凭据。→ `extra_forbidden` 时显示 `<未知字段>`。
- TOML 解析错误会带上下文。→ 只报异常类型。
- 空字符串密钥会让 `doctor` 误报"已配置"。→ 边界校验非空。

**结构化保障**：`test_invalid_field_error_does_not_echo_value`、`test_unknown_key_name_not_echoed`、`test_empty_secret_values_rejected`。
