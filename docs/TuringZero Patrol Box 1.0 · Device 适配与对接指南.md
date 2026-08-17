# TuringZero Patrol Box 1\.0 · Device 适配与对接指南

---

## 第一部分 · 本体与传感器适配

### 一句话：adapter 是什么

adapter 是一个**把厂商世界翻译成契约世界**的插件。翻译完之后，上层看到的是同一套接口，不知道身后是 ROS2、WebSocket、CAN 还是裸 UDP。

```Plain Text
┌────────────────────────────────────────────────────────┐
│                      上层 / tzcomm                      │
│  只看到: IBody · ISourceRegistry · device.yaml          │
└────────────────────────┬───────────────────────────────┘
                         │  契约接口
┌────────────────────────┴───────────────────────────────┐
│               Device 契约层（E2 维护）                    │
│  插件加载 · 能力模型 · 时间模型 · 录制回放 · 故障归属        │
└────────────────────────┬───────────────────────────────┘
                         │  BackendPlugin C ABI
    ┌────────────────────┼────────────────────┐
    ▼                    ▼                    ▼
┌─────────┐      ┌─────────────┐      ┌──────────┐
│ S10     │      │ TRON1       │      │ 松灵     │
│ Adapter │      │ Adapter     │      │ Adapter  │
│ (shim+  │      │ (ws+sdk     │      │ (can-box │
│  codec) │      │  codec)     │      │  codec)  │
└─────────┘      └─────────────┘      └──────────┘
```

**新增本体 = 新增插件 \+ 描述文件，契约层零改动。** 这是全部设计的验收标准。

### 适配模式总表

三种 adapter 的厂商侧协议完全不同（TCP/JSON、WebSocket/JSON、CAN/binary、IPC），但到了 Box 侧 device 层看到的都是「一个 transport \+ 一个 codec」。

### S10 适配详解：shim \+ codec

S10 是最复杂的一个——它有 ROS2 topic、自研 ASDU 协议、两个网段。正因为复杂，它最能展示框架的通用性。

#### 3\.1 为什么用 shim 而不用直连 ROS2

**shim 就是 adapter 的本体侧那一半**，极薄——只做订阅 \+ 时戳保留 \+ 裸 UDP 转发，不含任何业务逻辑。坏了能一眼看出、五分钟重装。

#### 3\.2 数据流全路径

```Plain Text
S10 工控机（AOS / NOS）                              Patrol Box
┌─────────────────────────────┐                ┌─────────────────────────────┐
│                             │                │                             │
│ /IMU (200Hz)  ──┐           │                │  S10 codec                  │
│ /MOTION_INFO  ──┤ shim ═══════UDP════════>   │    ├→ Source(body_imu)      │
│ /MOTION_STATE ──┤           │                │    ├→ Source(body_attitude) │
│ /NAV_CMD ←──────┤     <=====UDP=========     │    ├→ Host(body) cmd/ack   │
│                 │           │                │    └→ Source(body_joints)   │
│ 雷达 SDK ───────┤ shim ═══════UDP(raw)═══>   │  lidar codec                │
│                 │           │                │    └→ Source(lidar_front)   │
│ ASDU 状态上报 ──────────TCP────────────────>  │  asdu codec                 │
│                             │                │    └→ Source(localization)  │
└─────────────────────────────┘                └─────────────────────────────┘
   钟域: s10_aos / s10_nos                        钟域: box（参考钟）
```

**一份 device\.yaml 描述全部**：

```YAML
backend: s10

hosts:
  - id: body
    role: BODY
    abstraction_level: SUBSYSTEM
    transport:
      cmd: {type: udp, peer: "10.21.31.103", port: 9101}    # 指令下行
      asdu: {type: tcp, peer: "10.21.31.103", port: 30003}   # 状态上报
      shim: {type: udp, listen: 9201}                        # shim 上行
    protocol: s10_multi                # 一个 codec 消化三条路

sources:
  - {id: body_imu,       role: IMU,          hosted_by: body, clock_domain: s10_aos}
  - {id: body_attitude,  role: ATTITUDE,     hosted_by: body, clock_domain: s10_aos}
  - {id: body_joints,    role: JOINT_STATE,  hosted_by: body, clock_domain: s10_aos}
  - {id: localization,   role: LOCALIZATION, hosted_by: body, clock_domain: s10_nos,
     vendor_blackbox: true}
  - {id: lidar_front,    role: LIDAR,        hosted_by: null, clock_domain: s10_lidar,
     transport: {type: udp, listen: 9301}, protocol: rslidar_raw}
  - {id: lidar_rear,     role: LIDAR,        hosted_by: null, clock_domain: s10_lidar,
     transport: {type: udp, listen: 9302}, protocol: rslidar_raw}
```

#### 3\.3 shim 的完整逻辑（极薄）

```Python
# s10_shim.py  ——  部署在 S10 工控机上
# 职责：订阅本地 ROS2 topic → 保留 t_src → 裸 UDP 转发到 Box
# 不含任何业务逻辑；坏了能一眼看出、五分钟重装

import rclpy, socket, struct, time
from rclpy.node import Node

BOX_IP   = "10.21.31.200"   # Patrol Box 的 IP
BOX_PORT = 9201

class Shim(Node):
    def __init__(self):
        super().__init__('s10_shim')
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sub_imu = self.create_subscription(
            'sensor_msgs/msg/Imu', '/IMU', self._on_imu, 10)
        self.sub_info = self.create_subscription(
            'drdds/msg/MotionInfo', '/MOTION_INFO', self._on_motion_info, 10)
        # ... 其他 topic 同理

    def _on_imu(self, msg):
        # 保留 ROS2 header 的 t_src（ns 级精度）
        t_src_ns = msg.header.stamp.sec * 10**9 + msg.header.stamp.nanosec
        # 内核时戳作 t_rx
        t_rx_ns  = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        # 打包：[msg_type(1B) | t_src(8B) | t_rx(8B) | payload]
        header = struct.pack('<BQQ', 0x01, t_src_ns, t_rx_ns)
        # payload = 紧凑 binary，不用 JSON，shim 只搬不解
        payload = _pack_imu(msg)
        self.sock.sendto(header + payload, (BOX_IP, BOX_PORT))
```

**Box 侧的 codec 完全不知道 ROS2 存在**——它收到的是裸 UDP 帧，按 `msg_type` 分发，`t_src` / `t_rx` 已经在帧头里了。

### TRON1 适配：单进程 WebSocket \+ SDK

TRON1 没有网段隔离问题，不需要 shim。adapter 在 Box 侧作为单进程运行。

```YAML
backend: tron1

hosts:
  - id: body
    role: BODY
    abstraction_level: SUBSYSTEM       # WebSocket 控制通道
    # 注意：TRON1 同时有 RAW_CHANNEL（limxsdk），但 1.0 不用 L3
    transport: {type: websocket, url: "ws://192.168.1.2:8000"}
    protocol: tron1_ws

sources:
  - {id: body_imu,      role: IMU,         hosted_by: body, clock_domain: tron1_lowlevel}
  - {id: body_joints,   role: JOINT_STATE, hosted_by: body, clock_domain: tron1_lowlevel}
  - {id: body_odom,     role: ODOMETRY,    hosted_by: body, clock_domain: tron1_ws,
     # 仅轮足构型可用；点足构型 adapter 不注册此 source
     condition: "foot_config == WF"}
```

**与 S10 adapter 的对比**：协议完全不同（WebSocket/JSON vs TCP/ASDU \+ shim/UDP），但到了契约层，上层看到的是同一个 `IBody` \+ 同一组 Source。

### 松灵类适配：CAN\-bus 直连

```YAML
backend: agilex_scout

hosts:
  - id: body
    role: BODY
    abstraction_level: SUBSYSTEM
    transport: {type: can, channel: can_body, bus: can0}   # can-box 接管
    protocol: agilex_can_v2

sources:
  - {id: body_odom,    role: ODOMETRY,    hosted_by: body, clock_domain: box}
  # 松灵底盘多数无 IMU → 不注册
  # body_imu: NOT_PROVIDED
```

**这里展示了"不注册 = 不提供"的最简形态。** 上层查 `sources()` 拿不到 IMU，`provides.imu == NOT_PROVIDED`，降级路径自然触发。

### 嵌套适配：arm 承载 F/T

```YAML
hosts:
  - id: arm_main
    role: ARM
    abstraction_level: SUBSYSTEM
    transport: {type: ipc, endpoint: "robotserver@192.168.1.20"}
    protocol: robotserver_v1

sources:
  - id: ft_wrist
    role: FORCE_TORQUE
    hosted_by: arm_main               # ← 嵌套：经 arm 的会话到达
    clock_domain: arm_ipc
    frame_id: tool0

  - id: arm_joints
    role: JOINT_STATE
    hosted_by: arm_main
    clock_domain: arm_ipc
```

**嵌套的三个连带后果在配置里自动生效**：

1. **自检拓扑排序**：`arm_main` 必须先 activate，`ft_wrist` 才可用

2. **故障 via 链**：`ft_wrist` 超时 → `SOURCE(ft_wrist) via HOST(arm_main) via BUS(ipc)`

3. **钟域继承**：`ft_wrist` 的时戳属 `arm_ipc` 域，与 `arm_joints` 同域（pairwise ≈ 0），与相机**跨域**

哪天 F/T 从 arm 里拆出来直挂 CAN：

```YAML
- id: ft_wrist
    role: FORCE_TORQUE
    hosted_by: null                    # ← 改一个字段
    transport: {type: can, channel: can_sensor, node: 0x21}
    protocol: tz_can_frame_v1
    clock_domain: box                  # ← 跟着变
```

**契约层零改动，上层零改动。** 这就是 `hosted_by` \+ 三层可组合的落地形态。

### 用户自定义外设（B 级）

```YAML
sources:
  - id: gas_sensor_1
    role: CUSTOM
    custom_role: "combustible_gas"
    schema_ref: "schemas/gas_lel.v1.json"
    transport: {type: serial, port: rs485_0, baud: 9600}
    protocol: modbus_rtu
    protocol_args: {slave: 5, reg: 0x0000, count: 2}
    clock_domain: box
    sync_tier_required: T3
```

```JSON
// schemas/gas_lel.v1.json
{
  "fields": [
    {"name": "lel_percent", "type": "f32", "unit": "%LEL", "range": [0, 100]},
    {"name": "fault",       "type": "bool"}
  ]
}
```

**用户不写任何代码**（modbus\_rtu 是内建协议），只写一份 yaml \+ 一份 schema。设备数据以 `GenericSample` 进入 device 框架，享受全部横切能力（时戳、录制、健康监测、故障归属）。编排层可按字段名做阈值判断注册为检\-事件。

### 即插即用的验证方式

> **同一个二进制，改一行 ****`backend`****，从 sim 切到 S10 切到 TRON1，代码零改动。**
> 
> 

这一条就是全部适配架构的验收标准。L3 一致性脚本（无型号分支）是它的自动化形态。

---

## 第二部分 · 上层对接：通过 tzcomm 消费 device 数据

### tzcomm 的角色

tzcomm 是 Turing OS 的轻量通信层（类 ROS2 风格但不依赖 DDS），负责跨进程 / 跨节点的 pub/sub 与 service 调用。**device 层通过 tzcomm 向外暴露数据，上层通过 tzcomm 订阅——双方都不直接调用对方的 API。**

```Plain Text
device 进程                    tzcomm                    消费者进程
┌────────────┐        ┌──────────────────┐        ┌──────────────┐
│ IBody      │        │                  │        │ N2(local)    │
│ ISourceReg ├──pub──>│ /device/body/cmd │<──sub──┤              │
│            │<──sub──│ /device/body/ack │──pub──>│              │
│            ├──pub──>│ /device/source/* │<──sub──┤ S(SLAM)      │
│            ├──pub──>│ /device/info     │<──sub──┤ 编排/平台    │
│            ├──pub──>│ /device/status   │<──sub──┤ 监控/告警    │
└────────────┘        └──────────────────┘        └──────────────┘
```

### topic 命名规范

所有 device 层发布的 topic 统一前缀 `/device/`，按三级命名：

```Plain Text
/device/{类别}/{实例ID}/{数据类型}
```

#### 10\.1 完整 topic 清单

**Info 类**（启动时发布一次，变更时更新）

**Data 类**（实时流，按 Source 实例各一个 topic）

具体实例（以 S10 为例）：

```Plain Text
/device/source/lidar_front/data       # PointCloud2，10Hz
/device/source/lidar_rear/data        # PointCloud2，10Hz
/device/source/body_imu/data          # ImuSample，200Hz
/device/source/localization/data      # Pose3 + 丢失标志，轮询
/device/source/ft_wrist/data          # ForceTorqueSample，500Hz
/device/source/body_odom/data         # OdometrySample（TRON1 才有）
/device/source/gas_sensor_1/data      # GenericSample（B 级设备）
/device/body/proprioception           # BodyRawSample
```

**Status 类**（状态变化时发布 \+ 周期心跳）

**Cmd 类**（下行指令，上层发布 → device 订阅）

### 消费者接入模板

#### 11\.1 N2（local planner）需要关注什么

```Python
# N2 启动时
cap  = tzcomm.wait_for('/device/info/capability')     # 拿到运动包络
tmodes = tzcomm.wait_for('/device/info/terrain_modes') # 拿到地形模式列表
# 从 cap.terrain_modes 里读 cmd_dof / vx_range / vy_range / wz_range
# 用这些参数化自己的运动基元生成器，不为形态写分支

# N2 实时循环
tzcomm.subscribe('/device/body/proprioception', on_proprioception)
tzcomm.subscribe('/device/body/cmd_ack',        on_cmd_ack)
# 临时源（W2，S 还没输出融合 odom）：
tzcomm.subscribe('/device/source/body_odom/data', on_odom_temp)

def on_cmd_ack(ack: CommandAck):
    if ack.status == CLAMPED:
        # 我的指令被限幅了，看 clamped_mask 知道哪几维
        replan_with_tighter_bounds(ack.clamped_mask)
    elif ack.status == PREEMPTED:
        # 被更高优先级抢占（遥控器？安全层？）
        yield_control(ack.preempted_by)

# N2 发布指令
tzcomm.publish('/device/body/cmd_vel', VelocityCommand(
    vx=0.5, vy=0.0, wz=0.1,
    stamp_ns=now(), seq=next_seq(), arbiter=ARBITER_NAV
))
```

**N2 的四条纪律**：

1. **不硬编码运动包络**——从 `capability` 读，切 `TerrainMode` 后重读

2. **用 ****`CommandAck`**** 区分状态**——不要靠"观察本体没动"来猜

3. **odom 是临时源**——配置里标明，阶段二替换成 S 的融合输出

4. **原生 SE\(3\)**——在需要处显式投影 SE\(2\)

#### 11\.2 S（SLAM）需要关注什么

```Python
# S 启动时
sources = tzcomm.wait_for('/device/info/sources')
clocks  = tzcomm.wait_for('/device/info/clock_domains')

# 找到主雷达和主 IMU（Box 侧外挂，同 clock_domain）
main_lidar = find(sources, role='LIDAR', clock_domain='box')
main_imu   = find(sources, role='IMU',   clock_domain='box')
assert pairwise_sigma_ns(main_lidar.id, main_imu.id) < 100_000  # < 100μs

# 订阅
tzcomm.subscribe(f'/device/source/{main_lidar.id}/data', on_lidar)
tzcomm.subscribe(f'/device/source/{main_imu.id}/data',   on_imu)

# SLAM 每帧处理时
def on_lidar(cloud):
    # 1) 用 cloud.ts.t_ref_ns 对齐 IMU，不用 t_src
    # 2) 用 cloud.ts.sync_class 判断质量
    # 3) 查 BaseStability → 门控
    prop = latest_proprioception
    if prop.stability in (TRANSIENT, UNSTABLE):
        skip_update()
    # 4) 本体雷达只做补盲
    #    /device/source/lidar_front/data 和 lidar_rear/data
    #    clock_domain 可能是 s10_lidar（S1 级），pairwise 与主雷达 > 1ms
    #    → 不用于精密建图，只用于避障点云

# 钟域变化事件
tzcomm.subscribe('/device/clock/event', on_clock_event)
def on_clock_event(evt):
    if evt.type == 'DOMAIN_UNLOCKED':
        mark_data_suspect(evt.domain, evt.since_ns)
```

**S 的四条纪律**：

1. **只用 ****`t_ref_ns`**——不要碰 `t_src`（除非离线重新解算）

2. **用 ****`pairwise_sigma_ns()`**** 决定加权**——不硬编码本体权重

3. **`SIGMA_UNKNOWN`**** 时有明确行为**——降级或拒绝，不能当 0

4. **只信 ****`cov_origin == TZ_CHARACTERIZED`**——其余按 `UNKNOWN` 处理

#### 11\.3 O（力控 / 操作）需要关注什么

```Python
# 力控启动时
ft_desc = find(sources, role='FORCE_TORQUE')
arm_desc = find(sources, role='JOINT_STATE', hosted_by='arm_main')

# 验证同域（力控对齐的前提）
assert ft_desc.clock_domain == arm_desc.clock_domain  # arm_ipc

# 但视觉伺服时：
camera_desc = find(sources, role='CAMERA')
sigma = pairwise_sigma_ns(ft_desc.id, camera_desc.id)
# sigma 可能 > 1ms（跨域），融合策略要据此调整

# 订阅
tzcomm.subscribe(f'/device/source/{ft_desc.id}/data', on_ft)
tzcomm.subscribe(f'/device/source/{arm_desc.id}/data', on_arm_joints)
```

#### 11\.4 编排 / 平台需要关注什么

```Python
# 编排关心三样：状态机、故障、B 级设备数据

# 1) 状态机
tzcomm.subscribe('/device/body/state', on_body_state)
def on_body_state(state):
    if state.mode == FALLEN:
        trigger_recovery_or_abort_task()

# 2) 故障
tzcomm.subscribe('/device/faults', on_faults)
def on_faults(faults):
    for f in faults:
        if f.severity >= FAULT:
            abort_task(reason=f.via_chain)

# 3) B 级设备 —— 按字段名做阈值判断注册为检-事件
tzcomm.subscribe('/device/source/gas_sensor_1/data', on_gas)
def on_gas(sample: GenericSample):
    val = sample.fields['lel_percent']
    if val > 20.0:
        emit_event('gas_alarm', level='WARN', value=val)
```

### 协议对齐：消费者如何知道数据格式

**消费者不需要提前知道每个 Source 的数据格式**——它在启动时从 `/device/info/sources` 查到 descriptor，descriptor 里有 `schema_ref`（B 级）或内建角色名（A 级，格式已由契约定义）。

```Plain Text
消费者启动
    │
    ├─ 订阅 /device/info/sources  ──> 拿到所有 SourceDescriptor
    │     每个 descriptor 含:
    │       - id, role, hosted_by, clock_domain
    │       - sync_tier_required
    │       - rate_hz, frame_id
    │       - schema_ref（B 级设备）
    │
    ├─ 按 role 筛选自己需要的
    │     S: role in (LIDAR, IMU)
    │     N2: role in (ODOMETRY, ATTITUDE)
    │     O: role in (FORCE_TORQUE, JOINT_STATE)
    │     编排: 全部（含 CUSTOM）
    │
    ├─ 按 clock_domain 查 pairwise
    │     决定哪些源可以对齐、精度如何
    │
    └─ 订阅 /device/source/{id}/data
          A 级：反序列化为强类型（ImuSample / PointCloud2 / ...）
          B 级：反序列化为 GenericSample，按 schema 的字段名访问
```

### info / data / status 的设计意图

**分开的理由**：

- **info 不跟 data 混**——data 是高频流，消费者不想在每帧里重新解析能力描述。info 只在启动和变更时发，消费者读一次缓存即可

- **status 不跟 data 混**——故障、钟域变化、电池电量这些，N2/S 需要但不想在每帧数据回调里处理。独立 topic 让它们有独立的处理优先级

- **cmd 与 ack 分开**——ack 是 device 发布的，cmd 是上层发布的。方向相反，不能混在同一 topic

### 消费者的启动时序

```Plain Text
1. 等待 /device/info/capability         (latched, 一定能拿到)
2. 等待 /device/info/sources             (latched)
3. 等待 /device/info/clock_domains       (latched)
4. 等待 /device/info/description         (latched)
5. 验证自己需要的 Source 是否存在
   └─ 不存在 → 降级日志，不崩溃
6. 验证 pairwise_sigma_ns 是否满足自己的精度需求
   └─ 不满足 → 降级日志，切换到更保守的策略
7. 订阅 /device/source/{id}/data
8. 订阅 /device/body/state + /device/faults
9. 进入主循环
```

**步骤 5 和 6 是关键——消费者必须学会在"不完美"的情况下工作**，而不是 assert 然后崩。三态 `NOT_PROVIDED / PROVIDED / PROVIDED_DEGRADED` 正是为此设计的。

### 一张图总结

```Plain Text
┌─────────────────────────────────────┐
                        │          消费者进程                   │
                        │  N2 / S / O / 编排 / P / 用户脚本    │
                        └──────────────┬──────────────────────┘
                                       │ tzcomm pub/sub
                        ┌──────────────┴──────────────────────┐
                        │    /device/info/*      (能力·描述)   │
                        │    /device/source/*/data (实时流)    │
                        │    /device/body/*       (指令·回执)  │
                        │    /device/status/*     (状态·故障)  │
                        │    /device/clock/*      (钟域事件)   │
                        └──────────────┬──────────────────────┘
                                       │
                        ┌──────────────┴──────────────────────┐
                        │          Device 契约层                │
                        │  IBody · ISourceRegistry · 时间模型   │
                        │  录制回放 · 故障归属 · sim/real 同构   │
                        └──────────────┬──────────────────────┘
                                       │ BackendPlugin
               ┌───────────────────────┼───────────────────────┐
               │                       │                       │
     ┌─────────┴──────────┐  ┌────────┴─────────┐  ┌─────────┴──────────┐
     │   S10 adapter      │  │  TRON1 adapter   │  │  松灵 adapter      │
     │   shim(工控机)      │  │  ws+sdk codec    │  │  can-box codec     │
     │   + codec(Box)     │  │  (Box 单进程)     │  │  (Box 单进程)      │
     └────────────────────┘  └──────────────────┘  └────────────────────┘
     │                       │                       │
     ▼                       ▼                       ▼
   S10 本体               TRON1 本体               松灵底盘
   ASDU/ROS2              WebSocket/SDK             CAN
```



