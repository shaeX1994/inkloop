# 按方法名拦截的 AST 规则会误伤同名包装层

**教训**：用"方法名黑名单"写的静态规则（如 AST004 拦截绕过锁边界的存储调用）只看 `node.attr`，不看接收者。安全包装层若把被拦方法原样同名转发（`LockedDelivery.resolve_upload` 包 `store.resolve_upload`），包装层自己的合法调用也会被拦。给包装层起不同的名字（`reconcile_*` 对 `resolve_*`），比在规则里做接收者类型推断更简单可靠。

**来源**：PR #24（CodeRabbit Minor：AST004 会拦经锁边界的 resolve_* 调用，运行路径切换时规则将阻断合法调用）。

**具体的坑**
- 规则按名匹配、边界文件靠路径豁免：只有边界文件内部被放行；一旦运行代码经边界对象调用同名方法，规则照样报错。
- 修法二选一：检查接收者（静态推断复杂、易漏），或命名区分（一眼可读、规则不用改）。本项目选后者。

**结构化保障**：`tests/test_ast_rules.py` 的 `test_sqlite_delivery_mutations_require_locked_boundary`（边界外直调被拦）与 `test_locked_boundary_calls_are_allowed_everywhere_in_src`（经边界调用放行）。新增按名拦截规则时，两类用例都要写。