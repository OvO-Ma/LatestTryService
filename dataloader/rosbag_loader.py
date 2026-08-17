"""基于 ROS2 rosbag2 的 DataLoader 实现（适配当前环境的 ROS2 Humble）。

ROS 依赖（rosbag2_py / rclpy / rosidl_runtime_py）以懒加载方式引入：
未 source ROS2 环境时，导入本包不报错，仅在 open() 时给出明确提示。
"""

from typing import Iterator, List, Optional

from .base import DataLoader, TopicSchema, make_envelope


def _header_info(msg):
    """尽力提取 ROS 消息头部信息，返回 (stamp, frame_id)。

    stamp 为 rclpy 的 Time 对象（可能为全零，表示未赋值）；无 header 返回 (None, "")。
    """
    header = getattr(msg, "header", None)
    if header is None:
        return None, ""
    return getattr(header, "stamp", None), (getattr(header, "frame_id", "") or "")


class RosbagDataLoader(DataLoader):
    """读取 ROS2 rosbag 目录（sqlite3 存储）并转为统一信封格式。

    source 配置：
        {"uri": "/path/to/bag_dir", "topics": ["/camera/rgb/image_raw", "/imu/data"]}
    topics 省略时读取 bag 内全部 topic。

    说明：
    - 信封 header.timestamp / payload.stamp 优先取消息头部时间戳，
      头部无有效时间戳时回退为 bag 记录时间（秒）。
    - messages() 为一次性迭代器（读完即到尾部），符合 ReplayScheduler
      的"读取数据 -> 加入调度队列"用法。
    """

    def __init__(self):
        self._reader = None
        self._topic_names: Optional[List[str]] = None
        self._topic_types: dict = {}

    def open(self, source: dict) -> None:
        try:
            import rosbag2_py
        except ImportError as e:
            raise RuntimeError(
                "缺少 ROS2 环境：请先 source /opt/ros/humble/setup.bash（rosbag2_py 不可用）"
            ) from e

        uri = source["uri"]
        self._topic_names = source.get("topics")   # None = 读取全部 topic

        storage_opts = rosbag2_py.StorageOptions(uri=uri, storage_id="sqlite3")
        converter_opts = rosbag2_py.ConverterOptions(
            input_serialization_format="cdr", output_serialization_format="cdr"
        )
        reader = rosbag2_py.SequentialReader()
        reader.open(storage_opts, converter_opts)

        self._reader = reader
        self._topic_types = {
            tm.topic_metadata.name: tm.topic_metadata.type
            for tm in reader.get_metadata().topics_with_message_count
        }
        if self._topic_names is None:
            self._topic_names = list(self._topic_types)

    def topics(self) -> List[TopicSchema]:
        if self._reader is None:
            return []
        return [
            TopicSchema(name=t, type=self._topic_types.get(t, ""))
            for t in self._topic_names
        ]

    def messages(self, start_time=None, end_time=None) -> Iterator[dict]:
        if self._reader is None:
            return

        # topic 过滤用 StorageFilter；时间过滤在读取循环内做（bag 按时间序输出）
        topics = self._topic_names or None
        if topics is not None:
            from rosbag2_py import StorageFilter
            self._reader.set_filter(StorageFilter(topics=topics))

        from rclpy.serialization import deserialize_message
        from rosidl_runtime_py.utilities import get_message

        while self._reader.has_next():
            topic, data, t_ns = self._reader.read_next()
            stamp_bag = t_ns / 1e9
            if start_time is not None and stamp_bag < start_time:
                continue
            if end_time is not None and stamp_bag > end_time:
                break

            msg = self._deserialize(topic, data, deserialize_message, get_message)
            header_stamp, frame_id = _header_info(msg)

            # 优先用消息头部时间戳（更贴近数据原始时间），否则用 bag 记录时间
            if header_stamp is not None and (header_stamp.sec or header_stamp.nanosec):
                stamp = header_stamp.sec + header_stamp.nanosec / 1e9
            else:
                stamp = stamp_bag

            msg_type = self._topic_types.get(topic, "")
            payload = {
                "stamp": stamp,
                "frame_id": frame_id,
                "type": msg_type,
                "data": self._msg_to_dict(msg),
            }
            yield make_envelope(topic, msg_type, stamp, payload)

    def _deserialize(self, topic, data, deserialize_message, get_message):
        msg_type = self._topic_types.get(topic)
        if not msg_type:
            return None
        return deserialize_message(data, get_message(msg_type))

    def _msg_to_dict(self, msg):
        # 简化：实际可按消息类型定制序列化（如 Protobuf / rosbridge 转换）
        return {"data": str(msg)} if msg is not None else {}

    def close(self) -> None:
        self._reader = None
