"""algorithm 包：算法侧接入（无 SDK，基于 tzcomm + 环境变量契约）。

对外暴露：
    AlgorithmTemplate   算法骨架：读 env -> 建 Node -> 订阅/发布 -> algo/control
    子类覆写 process_input(topic, msg) 即完成接入；示例见 algorithm/__main__.py
"""

from .template import AlgorithmTemplate

__all__ = ["AlgorithmTemplate"]
