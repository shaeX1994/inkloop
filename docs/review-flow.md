# 当前审稿与存草稿流程

`inkloop daily` 每天只生成待审稿，保存到 `workspace/out/YYYY-MM-DD/article.md`。
它不会生成封面，也不会调用微信写入接口。模型自评通过不等于人工批准。

人工审完后，把修改后的完整稿件保存为 UTF-8 文件。稿件仍使用
`【标题】`、`【封面短语】`、`【摘要】`、`【正文】`、`【参考来源】` 结构。

```bash
uv run inkloop review-approve 2026-12-03 --file workspace/out/2026-12-03/article.md
```

这条命令记录明确的人工批准，再生成封面、渲染 HTML 并尝试存入公众号草稿箱。
审稿通过与渲染 HTML 之间留有排版接点；排版器尚未实现。已上传封面或提交草稿后，
不能在同一任务中替换审定稿，避免本地稿件与远端草稿不一致。

已批准稿存草稿失败时，每小时的 `daily` 会重试，或手动执行：

```bash
uv run inkloop draft-retry 2026-12-03
```

若封面上传结果未知，系统会停在“待对账”，不会自动再次上传。先从错误输出的
“待核对尝试 ID”或 `workspace/out/YYYY-MM-DD/state.json` 的 `upload_attempt_id`
记录本次尝试 ID，再核查微信永久素材。使用记录下来的 ID 执行
`upload-resolve YYYY-MM-DD --attempt-id ID --media-id MEDIA_ID` 记录已存在的素材，
或将 `--media-id MEDIA_ID` 换成 `--confirmed-absent` 明确确认不存在。草稿提交结果未知时，
系统先按标题和封面素材 ID 分页查找；仍无法确认则先从错误输出或检查点记录
`draft_attempt_id`，再核查远端，并用记录的 ID 执行 `draft-resolve`。核查期间若
当前尝试 ID 已变化，必须重新核查当前尝试，不能沿用旧结论。对账后运行
`draft-retry`。每次写入尝试都有新的 ID；较早尝试的 ID 不能解除当前待核对状态。
升级前已处于待核对状态的检查点没有尝试 ID：确认当前检查点确实没有对应的
`*_attempt_id` 后，使用 `--attempt-id legacy` 对账。此值仅适用于无 ID 的旧记录；
新尝试一旦开始，旧对账命令就不能解除它。

飞书人工审稿交互仍待接入。目前审核通过必须由人明确执行 `review-approve`，
不能让计划任务代替人批准。个人稿件与检查点只保存在 `workspace/`。
