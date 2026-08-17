"""dataloader 层基础接口：统一信封格式与 DataLoader 抽象基类。

信封规范（见 new.md §2 / §5.1）：
    {"header": {"timestamp": <原始时间戳秒>}, "topic": <str>, "payload": {...}}
payload 约定：
    {"stamp": <原始时间戳秒>, "frame_id": <坐标系>, "type": <消息类型>, "data": <业务数据>}

- header.timestamp 供 ReplayScheduler 回放调度（动态等待，还原原始时序）。
- payload.stamp 供评测引擎时间同步（回放可变速，故评测必须以原始 stamp 为准）。
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Iterator, List, Optional


@dataclass
class TopicSchema:
    name: str
    type: str
    frequency_hz: Optional[float] = None   # 标称频率，仅用于算法初始化参考
    frame_id: Optional[str] = None
    metadata: dict = field(default_factory=dict)


def make_envelope(topic: str, msg_type: str, timestamp: float, payload: dict) -> dict:
    """构造统一信封。

    :param topic: 话题名（如 /camera/rgb/image_raw）
    :param msg_type: 消息类型标识（如 sensor_msgs/msg/Image）
    :param timestamp: 原始时间戳（Unix 秒，浮点），用于回放调度
    :param payload: 业务数据；缺省时自动补入 stamp/type 字段
    """
    payload.setdefault("stamp", timestamp)
    payload.setdefault("type", msg_type)
    return {
        "header": {"timestamp": timestamp},
        "topic": topic,
        "payload": payload,
    }


class DataLoader(ABC):
    @abstractmethod
    def open(self, source: dict) -> None:
        """打开数据源。source 为数据源配置（如 {"uri": ..., "topics": [...]}）。"""

    @abstractmethod
    def topics(self) -> List[TopicSchema]:
        """返回数据源包含的 topic 元信息。"""

    @abstractmethod
    def messages(self, start_time=None, end_time=None) -> Iterator[dict]:
        """按时间序产出统一信封（make_envelope 的产物）。

        start_time / end_time 为秒（可选），用于限定时间区间。
        """

    @abstractmethod
    def close(self) -> None:
        """释放数据源资源。"""
