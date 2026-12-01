# brain

本仓库的经验库：代码审查、踩坑、调试中得到、未来会再用上的知识。
写法与维护方式改编自 Lauren Tan 的 [brainmaxxing](https://github.com/poteto/brainmaxxing)（MIT）。

- 每个主题一个文件，文件名即主题。
- 收录门槛（至少满足一条）：**高信号**（不写下来 agent 会稳定犯错）、**高频**（多数任务会碰到）、**高影响**（犯错代价大）。
- 能写成 lint 规则、测试、脚本、CI 检查的，优先写成这些，这里只留一行指向它。文字提醒最容易被忽略。
- 经验每次合并后用 `review-reflect` 补充，定期用 `review-meditate` 整理；反复出现的经验提升进 [`docs/principles.md`](../docs/principles.md)。

## 审查经验（review-learnings）

- [[review-learnings/redaction-at-the-sink]]：脱敏要做在所有输出的汇合点，覆盖完整值
- [[review-learnings/allowlist-after-denylist]]：白名单要精确、在禁止规则之后判断
- [[review-learnings/git-machine-readable-output]]：解析 git 输出用 `-z` 等机器格式，历史检查覆盖合并提交
- [[review-learnings/windows-portability]]：Windows 上的目录、编码、时区差异
- [[review-learnings/diagnostics-must-not-echo-input]]：报错信息不回显用户输入
- [[review-learnings/review-pipeline-bootstrap]]：审查流水线自身的坑（自批准、自动合并、API 限制）
