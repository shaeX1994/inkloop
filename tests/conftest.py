"""测试全局配置。

hypothesis：CI 用固定种子（derandomize），保证检查结果可复现、不因随机输入时红时绿；
本地默认随机，持续寻找新的反例。发现反例后，把它写成固定的回归测试。
"""

import os

from hypothesis import settings

settings.register_profile("ci", derandomize=True, deadline=None, print_blob=True)
settings.register_profile("dev", deadline=None)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "dev"))
