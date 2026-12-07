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

运行路径已切换到 SQLite：投递状态与待对账尝试 ID 以数据库为唯一来源，不再读
`state.json`。若封面上传结果未知，系统会停在“待对账”，不会自动再次上传。
丢失命令输出时，运行 `inkloop delivery-status YYYY-MM-DD` 从 SQLite 投递记录取回
当前状态与“待核对封面上传尝试 ID / 待核对草稿提交尝试 ID”，再核查微信永久素材。
使用记录下来的 ID 执行
`upload-resolve YYYY-MM-DD --attempt-id ID --media-id MEDIA_ID` 记录已存在的素材，
或将 `--media-id MEDIA_ID` 换成 `--confirmed-absent` 明确确认不存在。草稿提交结果未知时，
系统先按标题和封面素材 ID 分页查找；仍无法确认则用 `delivery-status` 取回
草稿尝试 ID，再核查远端，并用记录的 ID 执行 `draft-resolve`。核查期间若
当前尝试 ID 已变化，必须重新核查当前尝试，不能沿用旧结论。对账后运行
`draft-retry`。每次写入尝试都有新的 ID；较早尝试的 ID 不能解除当前待核对状态。

目标公众号账号在批准后发生变化时，投递会被拒绝（提示“须重新人工批准”），
不会把旧批准稿发到新账号；须对新账号重新执行 `review-approve`。

飞书人工审稿交互仍待接入。目前审核通过必须由人明确执行 `review-approve`，
不能让计划任务代替人批准。个人稿件与检查点只保存在 `workspace/`。
