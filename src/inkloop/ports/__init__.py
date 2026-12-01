"""端口：core 依赖的抽象接口（Protocol）。

例如 LLM、选题来源、审稿渠道、发布渠道、通知。只定义接口和数据类型，不含实现，
也不依赖任何厂商 SDK。分层约束见 pyproject.toml 的 [tool.importlinter]。
"""
