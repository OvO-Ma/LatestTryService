"""runner 包：系统侧任务编排（BenchmarkRunner）。

当前提供：
    ReplayConfig / load_replay_config   回放配置加载（topics 白名单 + remap 映射 + 会话前缀）
    BenchmarkRunner                     评测任务编排（启动算法/评测、回放、Service 控制）
"""

from .config import ReplayConfig, load_replay_config
from .benchmark import BenchmarkRunner

__all__ = ["ReplayConfig", "load_replay_config", "BenchmarkRunner"]
