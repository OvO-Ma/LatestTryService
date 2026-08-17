"""dataloader 包：数据源统一加载与回放层。

对外暴露（与 new.md §5 一致）：
    DataLoader          抽象基类（open/topics/messages/close）
    TopicSchema         topic 元信息
    make_envelope       统一信封构造
    RosbagDataLoader    ROS2 rosbag 加载器
    ReplayScheduler     基于原始时间戳的回放调度器
    DataPublisher       回放出口：调度器消息 -> tzcomm Publisher
"""

from .base import DataLoader, TopicSchema, make_envelope
from .rosbag_loader import RosbagDataLoader
from .replay import ReplayScheduler
from .publisher import DataPublisher

__all__ = [
    "DataLoader",
    "TopicSchema",
    "make_envelope",
    "RosbagDataLoader",
    "ReplayScheduler",
    "DataPublisher",
]
