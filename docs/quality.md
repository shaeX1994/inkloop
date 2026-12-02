# 代码质量体系

目标：让机器挡住风格问题和低级错误，人工审查只看架构、安全、性能和业务正确性。
五层，越往前越便宜、越确定。

| 层 | 作用 | 状态 |
|---|---|---|
| 1. 硬约束 | 写错就过不了 | 已启用 |
| 2. 测试 | 行为不对就过不了 | 已启用 |
| 3. 生成-验证循环 | agent 自己先过一遍再提交 | 部分启用（`verify.py`）；Stop hook 规划中 |
| 4. 审查 | 机器审查 + 聚焦的人工审查 | 已启用 |
| 5. 运行时 | 上线后能发现、能止损 | 设计完成，路线图第 7 步实现 |

## 1. 硬约束层

**语言级**
- mypy strict：覆盖 `src/inkloop` 与 `scripts`。
- ruff：规则集见 `pyproject.toml`。重点有：
  - BLE / TRY：禁止盲目捕获和空 except；
  - T20：产品代码禁止 print（日志才会被脱敏）；
  - DTZ：禁止不带时区的时间（定时任务）；
  - PTH：路径用 pathlib；
  - PLW1514：文本读写必须指定编码；
  - S：安全。

**项目级：架构契约**（import-linter，`pyproject.toml` 的 `[tool.importlinter]`）
- 分层依赖：`cli > adapters > core > ports > config > redaction`，下层不能导入上层。
- core 与 ports 只依赖 ports，不能导入配置、脱敏、适配器或命令行模块（直接和间接导入都不行）。
- 厂商 SDK 和网络库（google、openai、lark_oapi、httpx、requests、urllib）只能在 adapters 里导入。

**项目级：AST 规则**（`scripts/check_ast_rules.py`）

| 规则 | 内容 |
|---|---|
| AST001 | 密钥只能在 adapters 中取值；config.py 只放行注册脱敏和校验的两个函数；把 `.get_secret_value` 赋给别名同样拦截 |
| AST002 | 网络调用必须显式写 `timeout=<非 None 的值>`；会解析 import 别名；`**kwargs` 视为没有设置超时 |
| AST003 | except 块不能为空 |

单行豁免写法：`# ast-ok: AST00x 理由`，理由必填。

**CI 强制**：pre-commit 和 CI 跑同一组检查。新增的检查作为现有 job 的步骤加入，不改 job 名，分支保护无需调整。

## 2. 测试层

- **覆盖率**：全量 ≥ 90%（`fail_under`）；PR 改动的行 ≥ 90%（diff-cover）。
- **属性测试**（hypothesis）：对"任意输入都必须成立"的不变量做随机检验，比如脱敏、个人数据守卫、配置校验。CI 用固定种子保证结果可复现；本地随机运行，持续寻找新的反例。
- **回归测试**：PR 卫生检查（`scripts/check_pr_hygiene.py`）有两条规则：
  - 改了 `src/` 或 `scripts/`，就必须新增或修改 `tests/`（只删除测试不算）；
  - `fix:` 类 PR 必须带回归测试。

  确实不需要测试时，在 PR 描述里写一行 `no-test: 理由`，理由必须和 `no-test:` 在同一行。
- **修过的 bug 要变成测试**：每个回归测试都要用"去掉修复后测试失败"来确认它真的有效。
- **文档完整性**：经验库和决策记录的格式约定写成测试（`tests/test_docs_integrity.py`）。

## 3. 生成-验证循环

agent 每次改代码都按这个顺序：

1. **复述目标和验收标准**：写进 PR 描述的"目标复述"，避免跑偏。
2. **写计划和影响面**：动手之前写下要改哪些文件、为什么。
3. **实现**。
4. **验证**：`uv run python scripts/verify.py`，跑的检查与 CI 相同；有 `origin/main` 时还会跑 PR 卫生和改动行覆盖率。
5. **失败就带着错误信息修复**，最多 3 轮。3 轮仍不过，停下来报告卡在哪里，不要硬凑通过（比如加豁免、删测试）。
6. **交接**：更新 `progress.md`（`session-handoff` skill）。

规划中（PR B）：Claude Code 的 Stop hook。agent 准备结束一轮时自动跑 `verify.py --fast`，不通过就带着错误打回，最多 3 轮。同时检查本轮改了代码有没有更新 `progress.md`。

## 4. 审查层

| 审查者 | 职责 | 是否卡合并 |
|---|---|---|
| CodeRabbit | 通用代码审查；对敏感路径收紧自动批准的风险门槛 | 是（approve） |
| OpenAI 对抗审查 | 跨模型找 Claude 的盲区：Skeptic / Architect / Minimalist 三个视角 + 主审 | 是（REJECT / ESCALATE / ERROR 阻止合并；ESCALATE = Claude 主审与 GPT 审查员辩论后仍有 Critical/High 分歧，需所有者裁决。配置 `ANTHROPIC_API_KEY` 即同意把 PR 描述、diff、原则与发现同时发给 Anthropic） |
| CodeQL | 安全静态分析 | 是 |
| Sourcery | 补充意见 | 否，但讨论必须已解决 |
| 人工 | 架构、安全、性能、业务正确性 | PR 描述中"需要人工关注"一节列出 |

所有审查讨论都必须已解决，PR 才能合并。审查发现的模式由 `review-reflect` 沉淀进 `brain/`；能写成检查的，写成检查。

## 5. 运行时与可观测性（路线图第 7 步实现）

| 能力 | 设计 |
|---|---|
| 结构化日志 | JSON 日志，统一经过记录级脱敏；每篇文章一个 `run_id`（即 LangGraph 的 thread_id），贯穿选题、写作、审稿、存草稿 |
| 指标 | SQLite `runs` 表：每一步的耗时、token 用量与成本、重试次数、结果；每日汇总推送到飞书 |
| 错误追踪 | 可选 Sentry：配置里填了 DSN 才启用；上报前先脱敏 |
| 心跳告警 | 03:00 的写稿任务结束时写心跳；早上检查，没有心跳就通过飞书提醒（dead man's switch） |
| feature flag | `settings.toml` 的 `[features]`，例如 `dry_run`（只生成，不存草稿）、`judge_model`、`save_to_wechat` |
| 影子运行 | 新的提示词或模型以 `dry_run` 方式和现行版本并行跑同一个选题，结果只用于对比，不进入审稿 |
| 金丝雀：提示词评测回归 | 一组固定的"黄金选题"加评分标准，用 promptfoo 评测；新版本平均分不低于现行版本、且没有单项明显退步，才能上线 |

工程上的"金丝雀"在这里换成评测回归：写作系统的"版本"主要是提示词、模型和风格指南，它们出问题时不会报错，只会悄悄写得更差。
