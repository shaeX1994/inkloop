# 解析 git 输出用机器格式，历史检查覆盖合并提交

**教训**：程序读取 git 输出时用 `-z`（NUL 分隔、不转义），按字节读取再按 UTF-8 解码；检查"某段历史里出现过什么文件"时，要包括合并提交和后来被删除的文件。

**来源**：PR #1（CodeRabbit major ×2）、PR #2（diff 文件头解析）

**具体的坑**
- `git ls-files` 默认会把中文路径加引号并转义成 `"workspace/\351\200\211..."`，`fnmatch` 匹配不上，守卫被绕过。
- `subprocess.run(..., text=True)` 在中文 Windows 上按 GBK 解码。→ 读字节，自己用 UTF-8 解码。
- 只检查当前 tree：先提交个人数据、再删除，文件仍留在历史里。→ `--since BASE` 检查 PR 历史。
- `git log` 默认不输出合并提交的差异：只在合并时塞进来的文件查不到。→ 加 `-m`。
- 从 diff 里取文件路径时，读到第一个 `@@` 就停：hunk 正文里以 `+++ ` 开头的行会被误当成文件头，整个片段逃过检查。
  重命名要同时看 `rename from`（旧路径）和新路径。

**结构化保障**：`test_git_paths_handle_chinese_and_history`、`test_history_catches_file_added_only_in_merge_commit`（已确认去掉 `-m` 后该测试失败）。
