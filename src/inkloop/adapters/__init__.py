"""适配器：ports 接口的具体实现（gemini、openai、feishu、wechat ...）。

厂商 SDK 只能在这里导入；密钥只能在这里通过 get_secret_value() 取出。
"""
