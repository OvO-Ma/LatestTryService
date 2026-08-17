"""ReplayScheduler — 基于消息原始时间戳的回放调度器（new.md §5.3）。

核心：**不按固定频率发送**，而是根据每条消息的时间戳动态计算等待时间，
完整复现原始数据的间隔、抖动和突发；支持速度因子 speed 加速/减速回放。

数据流：DataLoader.messages() 逐条 add_message() 入队；run() 在发布线程中
按时间戳顺序弹出并回调 publish_callback —— 这是回放层数据的**唯一出口**。
"""

import heapq
import threading
import time
from typing import Callable, Optional


class ReplayScheduler:
    """
    - 使用优先队列按时间戳排序，确保多传感器消息全局有序。
    - 发布线程根据当前虚拟时钟与目标消息时间戳的差值动态等待。
    - speed=1.0 实时，>1 加速，<1 减速。
    - finish() 通知输入结束：队列耗尽后 run() 正常退出（否则 run() 永久等待新消息）。
    """

    def __init__(self, speed: float = 1.0):
        if speed <= 0:
            raise ValueError("speed 必须为正数")
        self.speed = speed
        self._pq = []                    # 优先队列 (timestamp, seq, topic, envelope)
        self._lock = threading.Lock()
        self._wakeup = threading.Event()
        self._stop = threading.Event()
        self._input_done = threading.Event()
        self._virtual_time: Optional[float] = None
        self._start_monotonic: Optional[float] = None
        self._seq = 0

    def add_message(self, topic: str, envelope: dict):
        """加入一条待回放消息（任意线程可调）。envelope 须含 header.timestamp（秒）。"""
        ts = envelope.get("header", {}).get("timestamp")
        if ts is None:
            raise ValueError("Message must contain header.timestamp")
        with self._lock:
            heapq.heappush(self._pq, (ts, self._seq, topic, envelope))
            self._seq += 1
        self._wakeup.set()   # 唤醒等待中的发布线程（若有新消息）

    def finish(self):
        """通知调度器：不会再有新消息加入。队列耗尽后 run() 正常退出。"""
        self._input_done.set()
        self._wakeup.set()

    def _pop_next(self):
        with self._lock:
            if self._pq:
                return heapq.heappop(self._pq)
            return None

    def _wait_until(self, target_timestamp: float) -> bool:
        """等待虚拟时钟到达目标时间戳，返回 False 表示被停止。"""
        while not self._stop.is_set():
            now_mono = time.monotonic()
            # 虚拟时钟只锚定首条消息时间戳，随真实时间连续推进：
            #   current_virtual = 首条ts + (now - 首条真实时刻) * speed
            # 不随每条消息更新，避免处理耗时导致虚拟时钟被重复累加而超前。
            current_virtual = self._virtual_time + (now_mono - self._start_monotonic) * self.speed
            remaining = (target_timestamp - current_virtual) / self.speed
            if remaining <= 0:
                return True
            # 等待剩余时间，可能被新消息加入或停止信号唤醒，唤醒后重新计算
            self._wakeup.wait(timeout=remaining)
            if self._wakeup.is_set():
                self._wakeup.clear()
                continue
            return True  # 正常超时，已到达目标时间
        return False

    def run(self, publish_callback: Callable[[str, dict], None]):
        """
        启动发布循环（阻塞）。
        publish_callback: 接收 (topic, envelope) —— 回放层的唯一数据出口。
        队列耗尽且收到 finish() 后返回；stop() 可随时中断。
        """
        self._virtual_time = None
        self._start_monotonic = None

        while not self._stop.is_set():
            item = self._pop_next()
            if item is None:
                # 队列为空：输入已结束则退出，否则等待新消息或停止
                if self._input_done.is_set():
                    break
                self._wakeup.wait(timeout=0.5)
                self._wakeup.clear()
                continue

            ts, _, topic, envelope = item
            if self._virtual_time is None:
                # 第一条消息：锚定虚拟时钟（此后不再更新，时钟随真实时间推进）
                self._virtual_time = ts
                self._start_monotonic = time.monotonic()

            # 等待直到虚拟时间达到该消息的时间戳
            if not self._wait_until(ts):
                break

            # 发布
            publish_callback(topic, envelope)

    def stop(self):
        """立即停止回放（丢弃剩余队列）。"""
        self._stop.set()
        self._wakeup.set()
