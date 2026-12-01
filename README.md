# inkloop

AI 内容生产 agent 框架：**选题库 → 资料检索 → 写作 → 自评优化 → 人工审稿 → 风格沉淀 → 公众号草稿**。

> 开发中。当前完成：仓库骨架、配置与密钥安全层、CI。

## 设计要点

- **流程编排**：LangGraph 状态机，审稿环节用 `interrupt` 暂停，人工审完后从检查点恢复，进程重启不丢进度。
- **选题库**：飞书多维表格，可随时调整优先级；选题状态 `待写 → 写作中 → 待审 → 修改中 → 已定稿 → 已存草稿 / 废弃`。
- **每日写稿**：定时写一篇，不等前一篇审完；待审积压超过上限时暂停并提醒。
- **自评**：按评分标准分维度打分，评审模型与写作模型分开，迭代有轮数上限和提分阈值。
- **风格沉淀**：审稿意见与修改前后对比 → 带版本号的风格指南 + 范文库。
- **发布**：生成封面、Markdown 转公众号 HTML、存入草稿箱；发布时间由人决定。

## 个人数据与开源

框架代码开源；以下内容**永不进 git**，由 `.gitignore` + pre-commit + CI 三层拦截：

| 内容 | 位置 |
|---|---|
| API 密钥 | 仓库之外，默认 `~/.inkloop/secrets.toml` |
| 运行参数、选题、风格指南、范文、数据库 | `workspace/` |

## 快速开始

```bash
uv sync
uv run pre-commit install

# 1. 工作区
cp -r workspace.example workspace

# 2. 密钥（放在仓库之外，按模板填写）
mkdir -p ~/.inkloop && cp config/secrets.example.toml ~/.inkloop/secrets.toml

# 3. 自检（只显示是否已配置，不输出任何密钥）
uv run inkloop doctor
```

## 密钥安全

- 密钥字段为 `SecretStr`，`print` / `repr` / 日志中只显示 `**********`。
- 加载后的所有密钥值会注册到日志脱敏器，任何日志（含异常堆栈）中出现都会被替换。
- 程序拒绝加载位于 git 仓库内的密钥文件。
- 提交前 gitleaks 扫描，CI 再扫一次。

## 开发：本地一键验证

```bash
uv run python scripts/verify.py          # 与 CI 相同的全部检查
uv run python scripts/verify.py --fast   # 只做静态检查
```

依次检查：格式、lint（ruff 扩展规则）、mypy strict、架构契约（import-linter）、项目 AST 规则、
个人数据守卫、测试与覆盖率（全量 ≥ 90%）、密钥扫描。PR 还会额外检查改动行覆盖率 ≥ 90%，
以及"改代码必须带测试、修 bug 必须带回归测试"。

## 开发：审查与自动合并

每个 PR 都要过三道关，全部通过后**自动合并**（squash）。自动合并用的是 GitHub 原生的 auto-merge：仓库已开启 "Allow auto-merge"，开 PR 的人（或 agent）在 PR 上启用后，GitHub 会在所有必需检查和审批满足时自动执行合并，不需要额外的合并 workflow。

| 层 | 工具 | 拦什么 |
|---|---|---|
| 1. 确定性检查 | ruff、mypy strict、pytest（Linux + Windows） | 代码规范、类型错误、功能回归 |
| 2. 安全扫描 | gitleaks、个人数据守卫、GitHub CodeQL（security-extended） | 密钥泄露、个人数据入库、注入等安全漏洞 |
| 3. AI 代码审查 | CodeRabbit（`.coderabbit.yaml`） | 逻辑缺陷、可靠性、设计问题；有 major 及以上问题时 request changes，阻止合并 |
| 4. 跨模型对抗审查 | OpenAI 模型（`scripts/adversarial_review.py`） | 代码由 Claude 编写，换另一家模型从 Skeptic / Architect / Minimalist 三个视角挑刺；有被主审确认的 high 问题时 REJECT，阻止合并 |

两层 AI 审查都以 [`docs/principles.md`](docs/principles.md) 的工程原则为依据。

规则：
- CodeRabbit 审查通过后自动 approve，这是合并必需的那 1 个 approval；有新提交时旧 approval 失效，重新审查。
- 合并风险高于 moderate 的 PR，以及触碰密钥/CI 配置且风险高于 low 的 PR，CodeRabbit 不自动批准，转为人工审批。
- 作者不能用 `@coderabbitai approve` 绕过审查（`allow_author_approval: false`）。
- 仓库 star 数少于 10 时 CodeRabbit 需要手动触发，开 PR 后评论 `@coderabbitai review`。
