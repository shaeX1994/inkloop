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

## 开发

PR 合入 `main` 前必须通过：ruff（检查 + 格式）、mypy（strict）、pytest（Linux + Windows）、gitleaks、个人数据守卫。
