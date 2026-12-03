# 持有密钥的 CI 步骤不运行、不信任 PR 的任何内容

**教训**：凡是带密钥的 job，代码、配置、审查标准都要来自已合并的 base；PR 只能作为"被读取的数据"出现。
外发前先检查要发出去的全部材料，带令牌的请求不跟随重定向。

**来源**：PR #2（OpenAI 对抗审查首轮 REJECT，19 个 high；CodeRabbit 多轮）

**具体的坑**
- 第一版用 `pull_request` 触发，带 `OPENAI_API_KEY` 的 job 直接运行 PR 分支里的审查脚本：PR 改一行脚本就能把密钥发出去。
  → `pull_request_target` + 检出 `base.sha`；PR 的提交只 `git fetch` 成引用，读 diff，不执行（`--no-ext-diff --no-textconv`）。
- PR 能修改自己的审查标准（原则文档、脚本、gitleaks 配置）：同样都从 base 读取。修改审查流程的 PR 要等合并后才生效，这是代价。
- action 用标签（`@v4`）引用，标签可以被改指。→ 特权 job 固定到 40 位提交 SHA。
- `upsert_pr_comment` 用默认 `urlopen`，重定向时会把 GitHub 令牌转发到别的主机。→ 自定义不跟随重定向的 opener；端点只允许 HTTPS。
- diff 里被删除的行、上下文行、PR 标题和描述同样会发给外部模型：扫描要覆盖"实际发出去的全部内容"，不只是新增行。
- 更新已有评论时只按标记匹配，可能改写人类写的评论。→ 同时匹配作者 `github-actions[bot]` 与首行标记。
- 首次部署时 base 上还没有脚本，工作流只能跳过，所以第一次合并必须人工把关（见 review-pipeline-bootstrap）。

**结构化保障**：`tests/test_workflows.py`（`pull_request_target` 工作流：action 固定 SHA、checkout 不保留凭据、不检出 PR head）；
`test_adversarial_review.py` 中的不跟随重定向、HTTPS 校验、发送前扫描用例。
