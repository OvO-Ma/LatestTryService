"""DataPublisher — 将 ReplayScheduler 调度出的消息发布到 tzcomm（new.md §5.4）。

数据流：DataLoader.messages() -> ReplayScheduler 队列 -> publish_callback（本类，
按 topic 创建 tzcomm Publisher 并 publish payload）。

- **无中转**：本类直接把消息发布到「信封 topic 名」对应的物理 topic，单跳直发，
  不存在"订阅再转发"的中间环节。
- **名字翻译交给 tzcomm remap/namespace**：评测会话隔离（/session/{sid}/...）与
  输入->输出映射由 Node 的 remap/namespace 完成（Runner 建 node 时注入配置），
  本类不再重复实现改名逻辑：
      runner_node = tzcomm.Node("benchmark_runner",
                                namespace=f"/session/{sid}",
                                remap={"/device/source/body_imu/data": "/imu"})
      # 物理 topic = /session/{sid}/imu（remap 先、namespace 前缀后）
- 每个 topic 只创建一个 Publisher（缓存复用）；single_pub=True 由 tzcomm daemon
  仲裁全局唯一发送方，保证回放数据只有本发布者一个出口。
- run() 为阻塞调用：读完 loader 后通知调度器输入结束，等队列排空后返回。
"""

import threading


class DataPublisher:
    def __init__(self, node, scheduler):
        self.node = node              # 提供 create_publisher() 的对象（如 tzcomm.Node，可带 remap/namespace）
        self.scheduler = scheduler
        self._pubs = {}

    def publish_callback(self, topic: str, envelope: dict):
        """ReplayScheduler 的出口回调：发布 payload（topic 名由 node 的 remap/namespace 翻译）。"""
        pub = self._pubs.get(topic)
        if pub is None:
            pub = self.node.create_publisher(topic, single_pub=True)
            self._pubs[topic] = pub
        pub.publish(envelope["payload"])

    def run(self, loader):
        """阻塞执行整段回放：loader.messages() 全部入队并按原始时序发布。

        :param loader: DataLoader 实例（open() 之后）。
        """
        thread = threading.Thread(
            target=self.scheduler.run,
            args=(self.publish_callback,),
            daemon=True,
        )
        thread.start()

        try:
            for envelope in loader.messages():
                self.scheduler.add_message(envelope["topic"], envelope)
        finally:
            # 通知调度器输入结束：队列耗尽后 run() 正常退出，join 不会永久阻塞
            self.scheduler.finish()

        thread.join()
