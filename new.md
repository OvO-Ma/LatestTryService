# SLAM 算法评测平台后端方案（Topic 解耦版） — 完整开发指南

本文档提供一套完整的后端设计，实现数据源统一回放、算法无 SDK 接入、评测自动化的目标。
通信层基于 **tzcomm**（仿 ROS2 的机器人通信模块：`Node` / `topic`，SUBPUB / Service / Action），
替代早期基于 ZeroMQ 手工 Topic Bus 的方案。核心思想：

- **数据源适配**：通过 DataLoader 将 ROS bag、自定义设备日志等转换为统一格式的消息流。
- **Topic 通信**：所有组件（DataLoader、算法、评测引擎）仅通过 tzcomm 的 topic/Service 交互，无任何 SDK 依赖。
- **时序还原**：基于消息原始时间戳的动态调度器，精确复现原始数据的帧率波动和时序关系。

---

## 1. 总体架构

```
┌──────────────────────── 管理面（TCP）────────────────────────┐
│  tzcomm daemon ◄──注册/心跳/端口分配/参数──►  Redis 注册表       │
└───────────────────────────┬─────────────────────────────────┘
                            │ 数据面：SUBPUB（UDP 组播）/ qos=1（TCP）
┌───────────────┐   ┌────────────┐   ┌──────────────┐   ┌────────────────┐
│ DataPublisher │   │  算法 Node  │   │  评测引擎 Node │   │ BenchmarkRunner │
│ DataLoader +  │──►│ (任意语言)  │──►│ (ATE/RPE)     │   │ (任务编排)      │
│ ReplayScheduler│  │            │   │              │   │  Service 控制    │
└───────────────┘   └────────────┘   └──────────────┘   └────────────────┘
```

**关键组件说明**：

- **DataPublisher**：由 DataLoader + ReplayScheduler 组成。DataLoader 读取数据源并转换为统一信封格式，
  ReplayScheduler 按原始时间戳调度，经 tzcomm Publisher 发布到各数据 topic。
- **算法 Node**：独立运行，仅通过 tzcomm 与系统交互，可使用任何语言（Python/C++ 等，任一语言实现相同协议即可）。
- **评测引擎 Node**：订阅算法输出与真值，计算 ATE/RPE 等指标并存储结果。
- **BenchmarkRunner**：任务编排者，通过 Service 下发控制命令、触发回放与评测。
- **tzcomm daemon + Redis**：系统管理面。负责端口动态分配、节点注册/心跳监控、订阅关系图
  （类似 rqt_graph）、single_pub 仲裁——业务代码无需关心这些，`Node` 创建即自动完成。

---

## 2. 消息规范

### 2.1 tzcomm 信封（内置，用户只关心 payload）

tzcomm 自动为每条消息附加信封，帧格式为 `[topic, seq, ts_ms, payload]`（msgpack 序列化）：

| 字段 | 说明 |
|---|---|
| `topic` | 话题名（字符串） |
| `seq` | 发送方自增序号（订阅端据此检测丢包） |
| `ts_ms` | 发送系统时间戳（毫秒），回调内可用 `sub.last_ts_ms()` 读取 |
| `payload` | 业务数据，任意可 msgpack 序列化对象（dict/list/bytes） |

用户只发布/接收 `payload`。大消息（>1400B）自动应用层分片，接收端重组后回调收到完整消息，业务无感知。

### 2.2 payload 约定（回放与评测的关键）

由于回放支持加速/减速，**发送系统时间戳（ts_ms）≠ 数据原始时间**，因此约定所有消息的 payload
必须携带原始时间戳 `stamp`（Unix 秒，浮点），评测时间同步与回放调度均以它为准：

```json
{
  "stamp": 1690000000.123,
  "frame_id": "world",
  "type": "sensor_msgs/Image",
  "data": { ... }
}
```

### 2.3 Topic 命名规范

| 功能 | Topic / Service 名称 | 通信方式 | 方向 | 说明 |
|------|---------------------|---------|------|------|
| 节点注册 | （自动） | daemon | 节点 → daemon | `Node(name)` 创建即注册，无需业务代码 |
| 控制命令 | `algo/control` | Service | Runner → 算法 | INIT/START/STOP 等，带响应确认 |
| 状态反馈 | `/status` | SUBPUB | 算法 → Runner | 上报状态、进度（`single_pub=True`） |
| 心跳 | （内置） | daemon | 节点 → daemon | 默认 5s 心跳、15s 无心跳清理，无需业务实现 |
| 数据输入 | 由数据集定义（如 `/imu/data`） | SUBPUB | DataPublisher → 算法 | 传感器数据 |
| 数据输出 | 由算法定义（如 `/est/pose`） | SUBPUB | 算法 → 评测引擎 | 估计结果 |
| 评测触发 | `eval/run` | Service | Runner → 评测引擎 | 回放结束后触发指标计算 |

---

## 3. 算法接入协议（无 SDK）

算法只需四步即可接入：

1. **创建 Node**（`tzcomm.Node(name)`，自动注册到 daemon）。
2. **创建控制 Service**（`algo/control`），接收 INIT/START/STOP 命令。
3. **订阅数据输入 topics**（SUBPUB 回调或拉取模式）。
4. **发布状态到 `/status`，发布结果到输出 topics**。

无需实现注册消息、无需实现心跳——均由 tzcomm 自动完成。

### 3.1 自动注册

`Node("my_slam")` 创建即注册：守护进程分配端口、登记订阅关系图（`tzcomm graph` 可查看）、
启动心跳线程。注册失败（daemon 未启动等）会抛异常，不静默。

### 3.2 控制命令（Service）

算法提供 `algo/control` 服务，handler 在线程池执行（可放心 sleep/计算），返回响应对象：

```python
def on_control(req):
    cmd = req["command"]
    if cmd == "INIT":
        cfg = req["parameters"].get("config_file")
        ...
    elif cmd == "START":
        ...
    elif cmd == "STOP":
        ...
    return {"ok": True, "state": "..."}

node.create_service("algo/control", on_control)
```

支持命令：`INIT`、`START`、`STOP`、`RESET`、`SHUTDOWN`。

### 3.3 状态反馈（topic）

```python
status_pub = node.create_publisher("/status", single_pub=True)
status_pub.publish({"state": "RUNNING", "message": "processed 120 frames", "progress": 0.4})
```

状态值：`INITIALIZING`、`READY`、`RUNNING`、`FINISHED`、`ERROR`。

### 3.4 心跳（内置）

tzcomm 节点默认每 5s 心跳（`TZCOMM_HEARTBEAT_INTERVAL`），守护进程 15s 无心跳即清理
（`TZCOMM_NODE_TIMEOUT`）。算法崩溃可被自动发现，BenchmarkRunner 据此判定失败。

---

## 4. 通信基础设施（tzcomm）

### 4.1 安装与启动

```bash
pip install -e ".[daemon]"      # tzcomm 包（msgpack + redis）
sudo apt install redis-server   # Redis：注册表存储（系统组件）
sudo systemctl enable --now redis-server

# 启动守护进程（业务节点的前置，端口分配/注册表/心跳都在这里）
python -m tzcomm.cli daemon     # Windows 调试；Linux 建议 systemd 常驻（install/systemd/）
tzcomm graph                    # 查看订阅关系图（类似 rqt_graph）
tzcomm status                   # 守护进程与注册表状态
```

### 4.2 通信方式选型

| 场景 | 通信方式 | 说明 |
|---|---|---|
| 传感器数据流 / 结果输出 | SUBPUB（默认 UDP 组播） | 多对多、低延迟；大消息自动分片 |
| 大消息可靠传输（如地图、点云） | SUBPUB `qos=1`（TCP） | 可靠有序、无分片 |
| 控制命令（需确认） | Service | 请求-响应，超时/未注册有明确异常语义 |
| 长任务（如单次评测任务） | Action | goal/feedback/result，可取消 |
| 运行期调参、共享状态 | Param | 跨进程参数，变更自动通知 |

### 4.3 可靠性能力（内置，无需业务实现）

- **single_pub 仲裁**：同一 topic 全局唯一发送方（如 `/est/pose`），冲突创建即抛 `BusyError`。
- **大消息分片**：>1400B 自动切分，整帧上限默认 1MB（`TZCOMM_MAX_FRAME`），超限抛 `MessageTooLargeError`。
- **丢包统计**：`sub.network_stats()` 返回累计/近 1s 丢包率；`sub.frame_stats()` 返回分片重组统计。
- **两端自动解耦**：`publish` 无人订阅时正常返回；断线自动重连（TCP 模式）。

### 4.4 跨机部署要点

- 注册表（Redis）全局唯一，放在主机；每台机器各跑一个 daemon，连主机的 Redis。
- 数据面走 UDP 组播须同一网段（跨网段改用 `qos=1` 走 TCP）。
- 算法容器只需网络可达 daemon 与数据面端口，无其他耦合。

---

## 5. DataLoader 与 ReplayScheduler

### 5.1 DataLoader 统一接口

```python
from abc import ABC, abstractmethod
from typing import Iterator, List, Optional
from dataclasses import dataclass, field

@dataclass
class TopicSchema:
    name: str
    type: str
    frequency_hz: Optional[float] = None   # 标称频率，仅用于算法初始化参考
    frame_id: Optional[str] = None
    metadata: dict = field(default_factory=dict)

class DataLoader(ABC):
    @abstractmethod
    def open(self, source: dict) -> None:
        pass

    @abstractmethod
    def topics(self) -> List[TopicSchema]:
        pass

    @abstractmethod
    def messages(self, start_time=None, end_time=None) -> Iterator[dict]:
        """返回统一信封格式的消息：
           {"header": {"timestamp": 原始秒}, "topic": ..., "payload": {...}}
           payload 必须携带 "stamp"（原始时间戳）与 "frame_id" 等字段"""
        pass

    @abstractmethod
    def close(self):
        pass
```

### 5.2 RosbagDataLoader 示例

```python
import rosbag
import rospy

class RosbagDataLoader(DataLoader):
    def __init__(self):
        self.bag = None
        self.topic_names = None

    def open(self, source):
        self.bag = rosbag.Bag(source['uri'])
        self.topic_names = source.get('topics', None)

    def topics(self):
        if not self.bag:
            return []
        type_and_topic = self.bag.get_type_and_topic_info()[1]
        return [TopicSchema(name=t, type=info.msg_type) for t, info in type_and_topic.items()]

    def messages(self, start_time=None, end_time=None):
        if not self.bag:
            return
        for topic, msg, t in self.bag.read_messages(
                topics=self.topic_names,
                start_time=rospy.Time(start_time) if start_time else None,
                end_time=rospy.Time(end_time) if end_time else None):
            # 统一信封：header.timestamp 用于回放调度，payload 携带原始 stamp 供评测同步
            stamp = t.to_sec()
            envelope = {
                "header": {"timestamp": stamp},
                "topic": topic,
                "payload": {
                    "stamp": stamp,
                    "frame_id": getattr(msg, 'header', None).frame_id if hasattr(msg, 'header') else "",
                    "type": type(msg).__name__,
                    "data": self._ros_msg_to_dict(msg)
                }
            }
            yield envelope

    def _ros_msg_to_dict(self, msg):
        # 简化：实际可根据需要序列化（例如使用 rosbridge 的转换或 Protobuf）
        return {"data": str(msg)}

    def close(self):
        if self.bag:
            self.bag.close()
```

### 5.3 ReplayScheduler — 精确还原原始时序

这是保证回放真实性的核心组件。它**不是按照固定频率**发送，而是根据每条消息的时间戳动态计算等待时间，
完整复现原始数据的间隔、抖动和突发。

```python
import heapq
import threading
import time
from typing import Optional, Callable

class ReplayScheduler:
    """
    基于消息原始时间戳的回放调度器。
    - 使用优先队列按时间戳排序，确保多传感器消息全局有序。
    - 发布线程根据当前虚拟时钟与目标消息时间戳的差值动态等待，
      精确还原原始帧率（包括波动）。
    - 支持速度因子 speed（1.0 实时，>1 加速，<1 减速）。
    """

    def __init__(self, speed: float = 1.0):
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
        ts = envelope.get("header", {}).get("timestamp")
        if ts is None:
            raise ValueError("Message must contain header.timestamp")
        with self._lock:
            heapq.heappush(self._pq, (ts, self._seq, topic, envelope))
            self._seq += 1
        self._wakeup.set()   # 唤醒等待线程（如果有新消息）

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
        """等待虚拟时钟到达目标时间戳，返回 False 表示被停止"""
        while not self._stop.is_set():
            now_mono = time.monotonic()
            # 虚拟时钟只锚定首条消息时间戳，随真实时间连续推进：
            #   current_virtual = 首条ts + (now - 首条真实时刻) * speed
            # 不要随每条消息更新虚拟时钟，否则处理耗时会被重复累加导致时钟超前
            current_virtual = self._virtual_time + (now_mono - self._start_monotonic) * self.speed
            remaining = (target_timestamp - current_virtual) / self.speed
            if remaining <= 0:
                return True
            # 等待剩余时间，但可能被新消息插入或停止信号唤醒
            self._wakeup.wait(timeout=remaining)
            if self._wakeup.is_set():
                self._wakeup.clear()
                # 被唤醒后重新计算时间（例如有新消息插入，但不影响当前目标时间）
                continue
            return True  # 正常超时，已达到目标时间
        return False

    def run(self, publish_callback: Callable[[str, dict], None]):
        """
        启动发布循环（阻塞）。
        publish_callback: 接收 (topic, envelope) 并发布到 tzcomm
        """
        self._virtual_time = None
        self._start_monotonic = None

        while not self._stop.is_set():
            item = self._pop_next()
            if item is None:
                # 队列为空：输入已结束（finish()）则退出，否则等待新消息或停止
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
        self._stop.set()
        self._wakeup.set()
```

**关键特性**：

- 完全基于消息实际时间戳，**不是固定帧率**。
- 支持多传感器交错（所有消息放在同一优先队列，按时间戳排序）。
- 支持加速/减速回放。
- 若消息时间戳间隔不规则（如 99Hz 或 101Hz），等待时间会相应变化，真实还原原始波动。
- 消息须按时间戳**非递减**顺序 `add_message`（DataLoader 顺序读取 bag 天然满足）；
  堆只保证已入队消息的全局排序。

### 5.4 DataPublisher — 与 tzcomm 集成

发布侧：为每个 topic 创建一个 tzcomm Publisher（缓存复用）。**`publish` 任意线程可调用**，
ReplayScheduler 的运行线程可直接发布；无人订阅时正常返回，不会阻塞回放。

**单跳直发，无中转**：DataPublisher 直接把消息发布到「信封 topic 名」对应的物理 topic，
不存在"订阅 device 再转发"的中间环节。

**名字翻译交给 tzcomm remap/namespace**（不自己改名字）：评测执行时每个算法一个 docker、
按 session_id 隔离。Runner 建 node 时注入配置，DataPublisher 无需感知会话与映射：

```python
runner_node = tzcomm.Node(
    "benchmark_runner",
    namespace=f"session/{sid}",                     # 会话前缀：所有实体加 session 前缀
    remap={                                         # 代码名(信封topic名) -> 线上名
        "/device/source/body_imu/data": "imu",      # device 层输入对齐 -> 算法逻辑名
        "/device/source/lidar_front/data": "lidar",
        "/est/pose": "est_pose",
    },
)
```

翻译顺序（tzcomm `_resolve_topic`）：先 remap（key 是代码里写的名字），再加 namespace 前缀。
上例中 `/device/source/body_imu/data` 最终落到物理 topic `session/{sid}/imu`；算法容器
同样配置 `namespace=session/{sid}` 并以逻辑名 `imu` 订阅，即可对上。

> 命名约定：逻辑名建议不带前导 `/`（tzcomm 测试即此约定）；remap 值不带前导 `/`，
> namespace 不带尾 `/`，否则拼接会出现 `//`。所有要转发的源都应显式 remap
> （转发集合本来就小且明确）；未 remap 的 topic 会带 namespace 前缀原样发出。

```python
import threading

class DataPublisher:
    def __init__(self, node, scheduler):
        self.node = node              # tzcomm.Node（可带 remap/namespace，由 Runner 创建）
        self.scheduler = scheduler
        self._pubs = {}

    def publish_callback(self, topic, envelope):
        # envelope 为统一信封：只发布 payload；topic 名由 node 的 remap/namespace 翻译
        pub = self._pubs.get(topic)
        if pub is None:
            pub = self.node.create_publisher(topic, single_pub=True)
            self._pubs[topic] = pub
        pub.publish(envelope["payload"])

    def run(self, loader):
        # 启动调度器线程
        thread = threading.Thread(
            target=self.scheduler.run,
            args=(self.publish_callback,),
            daemon=True
        )
        thread.start()

        try:
            # 读取数据并加入调度器
            for envelope in loader.messages():
                self.scheduler.add_message(envelope['topic'], envelope)
        finally:
            # 通知调度器输入结束：队列耗尽后 run() 退出，join 不会永久阻塞
            self.scheduler.finish()

        # 等待调度完成（可设置最大等待时间）
        thread.join()
```

---

## 6. 算法侧模板（无 SDK，基于 tzcomm）

算法只需安装 tzcomm，读取环境变量契约接入，无需平台 SDK。实现位于 `algorithm/`，
`AlgorithmTemplate` 自动完成：读 env -> 建 Node（namespace/remap）-> 订阅数据 ->
发布输出/状态 -> 注册 `algo/control` 服务。**子类只需覆写 `process_input`**。

**环境变量契约（BenchmarkRunner 注入）**：

| 变量 | 说明 | 默认 |
|---|---|---|
| `TZ_NAMESPACE` | 会话前缀（隔离） | `""` |
| `TZ_REMAP` | 输入 topic -> 逻辑名 JSON | `{}` |
| `TZ_SUBSCRIBES` | 订阅的逻辑 topic 列表 JSON | `["imu","lidar"]` |
| `TZ_PUBLISHES` | 发布的逻辑 topic 列表 JSON | `["est_pose"]` |
| `TZ_RUN_ID` | 评测运行 id | `default` |
| `TZ_OUTPUT_DIR` | 结果输出目录 | `""` |

```python
import json
import os
import time

class AlgorithmTemplate:
    def __init__(self, name="slam_algorithm"):
        self.session_namespace = os.environ.get("TZ_NAMESPACE", "")
        self.remap = json.loads(os.environ.get("TZ_REMAP", "{}"))
        self.subscribes = json.loads(os.environ.get("TZ_SUBSCRIBES", '["imu","lidar"]'))
        self.publishes = json.loads(os.environ.get("TZ_PUBLISHES", '["est_pose"]'))
        self.state = "INITIALIZING"

        # 建 Node：namespace/remap 使物理 topic 与会话隔离对齐
        self.node = tzcomm.Node(name, namespace=self.session_namespace, remap=self.remap)
        self._pubs = {t: self.node.create_publisher(t, single_pub=True)
                      for t in self.publishes}
        self.status_pub = self.node.create_publisher("status", single_pub=True)

        # 数据输入订阅（回调快速返回，转发给 process_input）
        for topic in self.subscribes:
            self.node.create_subscription(topic, self._make_input_cb(topic))
        # 控制服务（状态机：INIT/START/STOP/RESET/SHUTDOWN）
        self.node.create_service("algo/control", self._on_control)

    def run(self):
        """阻塞直到 FINISHED/ERROR（收到 STOP/SHUTDOWN 后退出）。"""
        try:
            while self.state not in ("FINISHED", "ERROR"):
                time.sleep(0.1)
        finally:
            self.node.close()

    def _on_control(self, req):
        cmd = req["command"]
        if cmd == "INIT":     self._set_state("READY", "inited")
        elif cmd == "START":  self._set_state("RUNNING", "started")
        elif cmd == "STOP":   self._set_state("FINISHED", "finished")
        elif cmd == "RESET":  self._set_state("READY", "reset")
        elif cmd == "SHUTDOWN": self._set_state("FINISHED", "shutdown")
        else: return {"ok": False, "error": f"未知命令: {cmd}"}
        return {"ok": True, "state": self.state}

    def _set_state(self, state, message=""):
        self.state = state
        self.status_pub.publish({"state": state, "message": message,
                                 "timestamp": time.time()})

    # ---- 子类覆写点 ----
    def process_input(self, topic: str, msg: dict):
        """返回要发布的 pose payload（须含 stamp），否则返回 None。
        模板默认：仅首个订阅 topic、RUNNING 状态输出恒等位姿（mock 用）。"""
        if self.state != "RUNNING" or topic != self.subscribes[0]:
            return None
        return {"stamp": msg.get("stamp", 0.0),
                "x": 0.0, "y": 0.0, "z": 0.0,
                "qw": 1.0, "qx": 0.0, "qy": 0.0, "qz": 0.0}

    def _make_input_cb(self, topic):
        def cb(msg):
            pose = self.process_input(topic, msg)
            if pose is not None:
                self._pubs[self.publishes[0]].publish(pose)
        return cb
```

示例算法（mock，端到端验证用）：`python -m algorithm`

```python
from algorithm.template import AlgorithmTemplate

class MockSlam(AlgorithmTemplate):
    """占位算法：对首个订阅 topic 输出恒等位姿（携带输入 stamp）。"""
    def process_input(self, topic, msg):
        if self.state != "RUNNING" or topic != self.subscribes[0]:
            return None
        return {"stamp": msg.get("stamp", 0.0),
                "x": 0.0, "y": 0.0, "z": 0.0,
                "qw": 1.0, "qx": 0.0, "qy": 0.0, "qz": 0.0}

if __name__ == "__main__":
    MockSlam().run()
```

> 注意：订阅回调中禁止调用阻塞式 API（如 `client.call(...)`，库会检测并抛错）；
> 控制命令用 Service 是因为它需要响应确认（请求-响应语义）。

---

## 7. 评测引擎

评测引擎作为独立进程/Node：回调收集真值与估计轨迹（回调只 append，快速返回），
通过 `eval/run` Service 在回放结束后触发指标计算。**node 由调用方创建**（会话隔离
namespace=session/{sid}、名字翻译 remap 都由 node 配置），本类只关心逻辑名
（`gt_pose` / `est_pose`），实现位于 `evaluator/`：

```python
import json
import os

class Evaluator:
    def __init__(self, node, gt_topic="gt_pose", est_topic="est_pose", service="eval/run"):
        self.node = node
        self.gt = []      # 元素: payload（含 stamp）
        self.est = []
        # 数据收集：回调只 append，绝不阻塞
        self.node.create_subscription(gt_topic, self.gt.append)
        self.node.create_subscription(est_topic, self.est.append)
        # 评测服务：回放结束后由 Runner 调用（线程池执行）
        self.node.create_service(service, self._on_eval)

    def _on_eval(self, req):
        # 失败返回 ok=False（错误透出），不抛异常
        try:
            results = self.evaluate()
        except Exception as e:
            return {"ok": False, "error": str(e)}
        self.save_results(results, req.get("run_id"), req.get("output_dir"))
        return {"ok": True, "metrics": results}

    def evaluate(self):
        # 按 payload["stamp"]（原始时间戳）组装轨迹，与回放速度无关
        if not self.gt or not self.est:
            raise ValueError(f"缺少数据: gt={len(self.gt)} est={len(self.est)}")
        from evo.core import metrics, sync, trajectory

        def _traj(payloads):
            pos = [[p["x"], p["y"], p["z"]] for p in payloads]
            quat_wxyz = [[p["qw"], p["qx"], p["qy"], p["qz"]] for p in payloads]
            ts = [p["stamp"] for p in payloads]
            return trajectory.PoseTrajectory3D(
                positions_xyz=pos, orientations_quat_wxyz=quat_wxyz, timestamps=ts)

        traj_gt, traj_est = sync.associate_trajectories(_traj(self.gt), _traj(self.est))
        if len(traj_gt.timestamps) == 0:
            raise ValueError("时间戳同步后无匹配对")

        ate = metrics.APE(metrics.PoseRelation.translation_part)
        ate.process_data((traj_gt, traj_est))
        rpe = metrics.RPE(metrics.PoseRelation.translation_part)
        rpe.process_data((traj_gt, traj_est))
        return {
            "num_matched": len(traj_gt.timestamps),
            "ate_rmse": ate.get_statistic(metrics.StatisticsType.rmse),
            "ate_mean": ate.get_statistic(metrics.StatisticsType.mean),
            "rpe_trans_rmse": rpe.get_statistic(metrics.StatisticsType.rmse),
            "rpe_trans_mean": rpe.get_statistic(metrics.StatisticsType.mean),
        }

    def save_results(self, results, run_id, output_path):
        if output_path:
            os.makedirs(output_path, exist_ok=True)
            with open(os.path.join(output_path, f"metrics_{run_id}.json"), "w") as f:
                json.dump(results, f, indent=2)
```

独立进程入口（Runner 以 `python -m evaluator --namespace session/{sid}` 启动，注册 `eval/run` 后常驻）：

```bash
python -m evaluator --namespace session/task-123
```

---

## 8. BenchmarkRunner（系统侧任务编排）

负责启动算法与评测引擎、启动数据回放、下发控制命令、触发评测。Runner 自身也是一个
tzcomm Node（namespace/remap 由回放配置注入，与会话隔离对齐），用 Service client 与
算法、评测引擎交互。实现位于 `runner/benchmark.py`：

```python
import json
import os
import subprocess

from dataloader import DataPublisher, ReplayScheduler, RosbagDataLoader
from runner.config import load_replay_config


class BenchmarkRunner:
    def __init__(self, cfg, session_id, algo_cmd, output_dir, run_id="default"):
        self.cfg = cfg
        self.session_id = session_id
        self.algo_cmd = algo_cmd
        self.output_dir = output_dir
        self.run_id = run_id

        # Runner 自身节点：namespace/remap 使服务与数据话题和算法、评测对齐
        self.node = tzcomm.Node("benchmark_runner",
                                namespace=cfg.namespace_for(session_id),
                                remap=cfg.remap)
        self.ctl = self.node.create_service_client("algo/control")
        self.eval_cli = self.node.create_service_client("eval/run")

    def run(self, timeout_register=30, timeout_eval=120):
        eval_proc = algo_proc = None
        loader = None
        try:
            # 1. 启动评测引擎进程（注册 eval/run 后常驻）
            eval_proc = subprocess.Popen(
                ["python", "-m", "evaluator",
                 "--namespace", self.cfg.namespace_for(self.session_id)])

            # 2. 启动算法进程（namespace/remap 经环境变量注入）
            algo_env = {**os.environ,
                        "TZ_NAMESPACE": self.cfg.namespace_for(self.session_id),
                        "TZ_REMAP": json.dumps(self.cfg.remap),
                        "TZ_RUN_ID": self.run_id,
                        "TZ_OUTPUT_DIR": self.output_dir}
            algo_proc = subprocess.Popen(self.algo_cmd, shell=True, env=algo_env)

            # 3. 等待两端注册（wait_for_server 轮询服务端注册，超时返回 False）
            if not self.ctl.wait_for_server(timeout_register):
                raise RuntimeError("算法注册超时")
            if not self.eval_cli.wait_for_server(timeout_register):
                raise RuntimeError("评测引擎注册超时")

            # 4. 下发 INIT / START（Service 请求-响应，等待算法确认）
            self.ctl.call({"command": "INIT",
                           "parameters": {"config_file": None}}, timeout=2.0)
            self.ctl.call({"command": "START",
                           "parameters": {"dataset_id": self.cfg.uri}}, timeout=2.0)

            # 5. 数据回放（阻塞至调度器队列排空）
            loader = RosbagDataLoader()
            loader.open({"uri": self.cfg.uri, "topics": self.cfg.topics})
            scheduler = ReplayScheduler(speed=self.cfg.speed)
            DataPublisher(self.node, scheduler).run(loader)

            # 6. STOP 并等待算法退出
            try:
                self.ctl.call({"command": "STOP"}, timeout=2.0)
            except Exception:
                pass          # 算法可能已自行结束
            algo_proc.wait(timeout=timeout_register)

            # 7. 触发评测并取回指标
            resp = self.eval_cli.call(
                {"output_dir": self.output_dir, "run_id": self.run_id},
                timeout=timeout_eval)
            print(f"[runner] {self.session_id} 评测结果: {resp}")
            return resp
        finally:
            if loader is not None:
                loader.close()
            if eval_proc is not None:
                eval_proc.terminate()
            self.node.close()
```

命令行入口（控制平面/脚本调用）：

```bash
python -m runner.benchmark \
    --config configs/replay_example.yaml \
    --session-id task-123 \
    --algo-cmd '["python","my_slam.py"]' \
    --output-dir /tmp/runs/task-123
```

**算法进程环境变量契约**（算法按 §6 模板读取）：`TZ_NAMESPACE`（会话前缀）、
`TZ_REMAP`（输入->逻辑名 JSON）、`TZ_SUBSCRIBES`/`TZ_PUBLISHES`（算法订阅/发布
逻辑名，由 Runner 从配置推导：白名单 topic 的 remap 值=订阅，其余 remap 条目=发布）、
`TZ_RUN_ID`、`TZ_OUTPUT_DIR`。

异常语义：`wait_for_server` 超时返回 False；`call` 超时抛 `TimeoutError`、
服务端未注册抛 `RegistryError`、handler 异常透传 `TzError`——均不静默。

---

## 9. 部署建议

- **注册表（Redis）**：全局唯一，放主机；每台机器各跑一个 tzcomm daemon 连它（systemd 常驻）。
- **DataPublisher**：按任务启动，可由 BenchmarkRunner 内联（如上）或独立进程。
- **算法**：以容器或独立进程运行，只需 `pip install tzcomm` + 网络可达 daemon 与数据面。
- **评测引擎**：作为服务常驻或按任务启动（独立进程，注册 `eval/run` 服务）。
- **控制平面**：BenchmarkRunner 之上可再加 FastAPI 提供 REST API，负责任务提交、状态查询等。

---

## 10. 总结

本方案实现了：

- **数据源无关**：ROS bag、自定义设备日志等通过 DataLoader 适配。
- **无 SDK 依赖**：算法只需安装 tzcomm（`Node`/`topic`/`Service`），按协议通信，无需平台 SDK；
  注册、心跳、端口分配、订阅关系图等均由 tzcomm 守护进程自动完成。
- **精确时序回放**：ReplayScheduler 基于消息原始时间戳动态调度，完整保留帧率波动，
  评测同步基于 payload 内原始 `stamp`，与回放速度无关。
- **模块解耦**：所有组件通过 tzcomm topic/Service 交互，SUB PUB（UDP 组播/TCP）、Service、Action
  三种通信方式按场景选型，易于扩展和维护。

你可以按照此文档逐步开发，根据实际需要选择 DataLoader 的数据源适配与序列化格式（msgpack 已内置，也可自定义）。
