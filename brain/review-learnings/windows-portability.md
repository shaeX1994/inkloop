# Windows 上的差异

**教训**：运行环境是用户的 Windows 电脑。Linux 上通过不代表 Windows 上通过，CI 必须两边都跑。

**来源**：PR #1（Windows CI 失败 ×1，Sourcery ×1）；PR #3（`/tmp` 路径 ×2）

**具体的坑**
- 打开目录：Linux 抛 `IsADirectoryError`，Windows 抛 `PermissionError`。→ 先 `is_dir()` 判断。
- `zoneinfo` 在 Windows 上没有系统时区库。→ 依赖 `tzdata; sys_platform == 'win32'`。
- 文本读写不写 `encoding` 时，Windows 默认用 GBK。
- POSIX 文件权限检查（`chmod 600`）在 Windows 上没有意义，测试要 `skipif`。
- 文档和 skill 里写死 `/tmp/...`：原生 Windows 会解析成当前盘符根下的 `tmp`，通常不存在。→ 用仓库内被忽略的目录（如 `workspace/`），写文件前 `mkdir(parents=True)`。

**结构化保障**
- ruff `PLW1514`（未指定 encoding 的文本读写）已启用，CI 会拦。
- CI 矩阵含 `windows-latest`。
