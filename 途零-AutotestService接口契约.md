# 途零\-AutotestService接口契约

# 途零 · Autotest Service 接口契约\(v1\.0\-draft · 待第1周评审冻结\)

> 本文档定义 Patrol Box 项目的**统一自动化测试服务\(autotest service\)**的需求、目的、架构与接口契约。对应 v0\.5 规划中 M 第 1 周需冻结的"测试壳 real/sim 同构接口"。冻结后走接口变更纪律\(动机\+影响面→M批准→通知下游→版本化\)。
> 
> **配套需同步冻结**:device 接口、simulator 接口——三者共享同一 World Interface 抽象\(见 §4\.1\),不得各自为政。
> 
> 

---

## 1\. 需求\(Requirements\)

### 1\.1 业务需求

- 算法\(SLAM/Nav/Manipulation\)已过项目验证,本项目核心是**收口\+打通链路**,而"链路通没通"完全依赖测试能否验证。故 autotest service 是关键路径工具,是算法收口验收的前提。

- 需支持三种数据源:**dataset 回放、simulator 仿真、real device 实机**,且对算法呈现**完全一致的接口**,算法代码零修改。

- 需支持**可复现、可回归、可归档**的评测\(benchmark 历史基线\)。

- 需支持**交叉测试**:不同算法版本对比、不同组件组合、多个 testcase 合并批量跑。

### 1\.2 功能需求

|\#|需求|说明|
|---|---|---|
|F1|数据源透明|dataset/sim/real 对算法同接口,算法不知自己在哪种环境|
|F2|开环 \+ 闭环两模式|SLAM 开环回放;Nav/Manip 闭环交互|
|F3|时钟由 service 掌控|支持加速/暂停/单步;算法禁读墙上时钟|
|F4|reset 接口|同算法实例跨 testcase 复用\(清状态、保模型\)|
|F5|benchmark checker 插件化|每模块独立评判插件,新增维度=加插件,不动协议|
|F6|client 控制端|配置 service、编排交叉测试、收集 log、出报告|
|F7|可回归/归档|结果版本化,作为历史基线|

### 1\.3 非功能需求

- 协议语义与传输层解耦\(进程内/gRPC/ZeroMQ 均可承载\)。

- 算法侧接入负担低\(实习生可正确实现\)。

- 冲刺期\(6周\)可分批交付:先 dataset 开环,再 sim 闭环,再 real。

---

## 2\. 目的\(Purpose\)

把测试从"散落的测试脚本"升级为"**数据源透明的评测服务**",实现:

1. **算法零修改**:同一份算法代码,在 dataset/sim/real 三种环境下被测,无需改动——复用 HAL"算法不知本体"的哲学到"算法不知数据源"。

2. **解耦测试**:数据\(dataset\)、评判\(benchmark checker\)、被测算法\(SUT\)三者分离,任意组合。

3. **交叉测试**:算法版本 × testcase × checker 自由矩阵化,支撑多模块并行测试与回归。

4. **可复现**:时钟受控 \+ 数据固化,任何一次评测可精确重放,便于 bug 定位。

灵感源自 ACM/OJ:judger 与选手代码只有窄接口、judger 与 data 分离、数据源对选手透明。本设计是其**时序化 \+ 闭环化 \+ 有状态化**的机器人版本。

---

## 3\. 两种评测模式\(架构分岔的根源\)

OJ 是无状态批处理;机器人算法是时序、有状态、闭环。故分两模式,**共享同一协议**,数据流拓扑不同:

### 模式 A · 开环回放\(Replay\)—— SLAM

数据单向喂,算法输出不影响数据流。

```
[DatasetWorld] ──帧序列──> [SLAM SUT] ──RESULT(位姿/地图)──> [recorder] ──> [checker] ──> 评分
   (真值随数据存)                                                          ↑ ground truth
```

### 模式 B · 闭环交互\(Interactive\)—— Nav / Manipulation

算法输出喂回 World,改变状态,产生下一帧观测。

```
┌────> [Nav/Manip SUT] ──ACTION(指令)──┐
      │                                        ↓
  observation                          [SimWorld 或 RealWorld]
      │                                        │
      └────────────────────────────────────────┘  (闭环)
  evaluator 旁路记录轨迹/成功率/安全 ──> [checker] ──> 评分
```

**要害**:SimWorld 与 RealWorld 是可互换的 world provider,同接口→算法分不清 sim/real。

**模式由算法回 RESULT 还是 ACTION 自然区分,service 不需两套协议。**

---

## 4\. 架构设计\(Architecture\)

```
┌──────────────────────────────────────────────────────────────┐
│  Client (控制端)  §6                                            │
│   配置service · 编排交叉测试矩阵 · 收集log · 触发/出报告          │
└───────────────────────────┬──────────────────────────────────┘
                            │ 控制指令(§6.2)
┌───────────────────────────┴──────────────────────────────────┐
│  Autotest Service (Judger 判题层)  §5                          │
│   任务调度(算法×testcase×checker) · 会话管理 · 记录算法输出     │
│   调用 checker 出分 · 时钟控制 · 产出可回归报告                  │
│   ┌────────────────┐   ┌──────────────────────────────────┐  │
│   │ checker 插件注册 │   │ 会话池(支持多SUT实例,交叉测试)    │  │
│   │ (special judge)│   │                                  │  │
│   └────────────────┘   └──────────────────────────────────┘  │
└───────────────────────────┬──────────────────────────────────┘
                            │ 统一算法通讯协议(§5)
┌───────────────────────────┴──────────────────────────────────┐
│  World Interface (§4.1) = HAL 测试面镜像 + 时钟扩展            │
│   ┌──────────────┐  ┌──────────────┐  ┌──────────────┐        │
│   │ DatasetWorld │  │ SimWorld     │  │ RealWorld    │        │
│   │ 开环回放      │  │ 闭环仿真      │  │ 闭环实机(HAL)│        │
│   └──────────────┘  └──────────────┘  └──────────────┘        │
└───────────────────────────┬──────────────────────────────────┘
                            │ 【算法只见此层,看不到上面是谁】
┌───────────────────────────┴──────────────────────────────────┐
│  SUT (System Under Test): SLAM / Nav / Manipulation · 代码零改  │
└──────────────────────────────────────────────────────────────┘
```

### 4\.1 World Interface = HAL 的测试面镜像\(核心架构决策\)

**不新造接口**:World Interface 就是现有 HAL 接口\(§device 同步\) \+ 一个**时钟/推进控制扩展**。理由:HAL 已在做"算法不区分本体";测试只是让它多做"算法不区分数据源"。两者是同一抽象的两个投影,必须复用同一套定义。

三种 World 实现同一 `IWorld` 接口:

```
IWorld {
  reset(testcase) -> InitialObservation   // 加载/切换 testcase,返回首帧观测
  step(action?) -> (Observation, done, info)  // 推进一步;开环忽略action
  get_ground_truth() -> GroundTruth        // 仅评测态可用(dataset/sim有;real可选)
  close()
}
```

- `DatasetWorld.step()`:忽略 action,按序返回下一帧;done=数据耗尽。

- `SimWorld.step(action)`:把 action 施加到仿真,推进物理,返回新观测。

- `RealWorld.step(action)`:把 action 经 HAL 下发实机,读回传感器。real 的 GT 可能缺失\(见 §7\)。

**device 接口同步点**:RealWorld 直接封装 device 契约\(运动指令下发 \+ 传感器读取\)。device 契约的运动指令 schema 与 SimWorld 的 action schema **必须一致**——这是"sim/real 同接口"在 device 侧的落地。

**simulator 接口同步点**:SimWorld 的 observation schema 与 DatasetWorld/RealWorld 的 observation schema **必须一致**。simulator 输出的激光/IMU/位姿格式 = dataset 回放格式 = real 传感器格式。

---

## 5\. 算法 ↔ Service 通讯协议\(核心契约\)

### 5\.1 会话生命周期

```
Service                                  SUT(算法)
  │  ── INIT(config) ─────────────────>   │  声明模块类型/传感器规格/超参/版本
  │  <── READY(capabilities) ──────────   │  握手,上报版本与能力
  │                                        │
  │  ── RESET(testcase_meta) ──────────>   │  清状态、保模型;准备新testcase
  │  <── RESET_ACK ────────────────────   │
  │                                        │
  │  ── STEP(observation, timestamp) ──>   │  喂一帧
  │  <── ACTION(cmd) 或 RESULT(estimate) ─  │  闭环回ACTION / 开环回RESULT
  │        ...循环STEP...                   │
  │  ── STEP(...done=true) ────────────>   │
  │                                        │
  │  ── RESET(next_testcase) ──────────>   │  交叉测试:同实例跑下一testcase
  │  <── RESET_ACK ────────────────────   │
  │        ...(多testcase循环)...           │
  │                                        │
  │  ── TERMINATE(reason) ─────────────>   │
  │  <── FINAL(self_stats) ────────────   │
```

### 5\.2 消息定义

|消息|方向|载荷|说明|
|---|---|---|---|
|`INIT`|Svc→SUT|module\_type, sensor\_config, hyperparams, session\_id|会话初始化;**换配置/换版本走这里\(重连\)**|
|`READY`|SUT→SUT|algo\_version, capabilities\(开环/闭环、所需传感器\)|握手;版本记录用于可追溯|
|`RESET`|Svc→SUT|testcase\_meta\(id, 坐标系约定等\)|**清状态、保模型**;交叉测试跨testcase切换|
|`RESET_ACK`|SUT→Svc|ok / error|确认已就绪跑新testcase|
|`STEP`|Svc→SUT|observation, timestamp, done|核心帧;observation schema 按 module\_type|
|`ACTION`|SUT→Svc|control\_cmd\(v/ω 或 力控目标…\)|**闭环**:喂回 World|
|`RESULT`|SUT→Svc|estimate\(位姿/地图/事件…\)|**开环**:仅记录供比对|
|`TERMINATE`|Svc→SUT|reason\(done/timeout/out\_of\_bound/error\)|结束会话|
|`FINAL`|SUT→Svc|self\_stats\(可选\)|收尾|

### 5\.3 reset 语义\(已定调,冻结\)

- **RESET = 轻量级 testcase 切换**:清空算法运行状态\(位姿估计、地图、滤波器状态、轨迹缓存等\),**保留已加载的模型/参数/权重**。用于"同一算法实例连续跑多个 testcase"。

- **换超参 / 换算法版本 / 换组件 = 走完整 INIT\(断开重连新会话\)**,不由 RESET 承担。

- 理由:reset 语义单一,算法侧实现负担小、不易错\(实习生可正确实现\);交叉测试中"同算法多testcase"用 RESET,"多算法版本对比"用多会话。

- **算法侧实现约定**:算法必须实现一个 `on_reset()`,把内部状态恢复到"刚加载完模型、尚未接收任何观测"的干净态。禁止 reset 后残留上一 testcase 的状态。

### 5\.4 时钟约定\(冻结\)

- `STEP` 携带 `timestamp`,**算法禁止读取系统墙上时钟**,一切时间以 timestamp 为准。

- 效果:SimWorld/DatasetWorld 可跑得比实时快\(加速\)、可暂停\(单步调试\);RealWorld 下 timestamp 即真实时间。算法对快/慢/暂停无感。

- 这是可复现与可加速的根基。

### 5\.5 observation schema\(按模块,传输层统一\)

|module\_type|observation 主要字段|开环/闭环|回复类型|
|---|---|---|---|
|SLAM|laser\_scan/点云, imu, \(可选轮式里程计\)|开环|RESULT\(pose, map\)|
|Nav|当前位姿, 局部地图/代价地图, goal|闭环|ACTION\(v, ω / 路径\)|
|Manipulation|力/力矩/触觉, 视觉, 末端位姿, 目标|闭环|ACTION\(力控目标/关节指令\)|

schema 不同,但都走同一 `STEP` 信封\(对应 OJ 不同题目输入格式不同但都走 stdin\)。

---

## 6\. Client 控制端设计

> client 是运维与编排层,让评测可配置、可编排、可观测。设计覆盖交叉测试等实际需求。
> 
> 

### 6\.1 Client 职责

|功能|说明|
|---|---|
|**service 配置**|设置传输层、超时、时钟倍率\(加速/实时/单步\)、日志级别|
|**交叉测试编排**|定义测试矩阵:算法版本集 × testcase 集 × checker 集,批量提交|
|**会话管理**|启动/复用 SUT 实例;决定哪些用 RESET 复用、哪些开新会话|
|**World 选择**|指定数据源\(dataset/sim/real\)及具体 testcase|
|**log 收集**|汇聚 service \+ 各 SUT 会话日志,按 session\_id 归集|
|**报告输出**|触发 checker 出分,生成可回归报告\(支持与历史基线对比\)|
|**回归模式**|一键跑既定 benchmark 套件,输出 pass/fail \+ 指标对比|

### 6\.2 Client → Service 控制接口

```
Client                                Service
  │  ── CONFIGURE(transport, clock_rate, log_level, timeout) ──>  │
  │  <── CONFIG_ACK ──────────────────────────────────────────   │
  │                                                               │
  │  ── SUBMIT_MATRIX(test_matrix) ───────────────────────────>   │  交叉测试矩阵
  │  <── MATRIX_ACCEPTED(job_id) ─────────────────────────────   │
  │                                                               │
  │  ── QUERY(job_id) ────────────────────────────────────────>  │  轮询进度
  │  <── PROGRESS(done/total, partial_results) ───────────────   │
  │                                                               │
  │  ── FETCH_REPORT(job_id, format) ─────────────────────────>  │
  │  <── REPORT(scores, vs_baseline, artifacts, log_refs) ────   │
```

### 6\.3 test\_matrix 结构\(交叉测试核心\)

```
test_matrix {
  algorithms: [ {module_type, version, binary/endpoint, hyperparams} , ... ]
  worlds:     [ {type: dataset|sim|real, testcase_id, params} , ... ]
  checkers:   [ {name, config} , ... ]     // 每模块的评判插件
  policy: {
    reuse_instance: true/false   // 同算法跨testcase是否用RESET复用(true=省启动开销)
    clock_rate: N                // 加速倍率
    stop_on_fail: true/false
    parallelism: K               // 并行会话数
  }
}
```

- **reuse\_instance=true** → service 对同一 algorithm 跨多个 testcase 走 RESET 复用实例\(§5\.3\),显著省启动开销;false → 每 testcase 开新会话\(更强隔离\)。

- 一个 matrix 可同时含多算法版本\(多会话\)与多 testcase\(RESET 复用\),覆盖"版本对比 \+ 批量 testcase"的交叉需求。

### 6\.4 report 内容

- 每个 \(algorithm × testcase × checker\) 单元格的得分;

- 与历史基线\(baseline\)的对比\(回归:变好/变差/持平\);

- 产物引用:轨迹图、错误帧、录屏/数据引用\(对应 v0\.5 demo 留痕\);

- log 引用\(按 session\_id\)。

---

## 7\. checker 插件接口\(benchmark 评判,special judge\)

```
IChecker {
  name -> str
  evaluate(records, ground_truth, config) -> Score{metrics: {...}, passed: bool}
}
```

- checker 与协议解耦;新增测试维度 = 注册一个 checker,不动协议\(呼应动态发现插件哲学\)。

- **MVP checker\(冲刺期,每模块一个最朴素的\)**:

    - SLAM:APE/RPE\(绝对/相对轨迹误差\)vs dataset GT。

    - Nav:到点率、路径成功率、安全裕度\(最小障碍距离\)。

    - Manip:力控误差、贴合精度、测厚采集成功率。

- **real 模式 GT 缺失处理**:real 无精确 GT 时,checker 退化为"可完成性/一致性"检查\(如是否到点、是否稳定贴合\),或与 sim 结果做交叉一致性比对。dataset/sim 有 GT 时做精确误差。

---

## 8\. 与 v0\.5 规划的落地衔接

### 8\.1 分批交付节奏\(嵌入工具链关键路径\)

|批次|内容|时点|首批消费者|
|---|---|---|---|
|B1|DatasetWorld \+ 开环协议\(INIT/READY/RESET/STEP/RESULT/FINAL\)\+ SLAM checker|阶段一第2周|S\(SLAM\)|
|B2|SimWorld \+ 闭环\(ACTION\)\+ Nav/Manip checker|阶段一末–阶段二初|N2、O|
|B3|RealWorld\(封装 device 契约\)\+ 三源一致性验证|阶段二|N2、O、E1/E2|
|B4|Client 交叉测试矩阵 \+ 回归报告 \+ 历史基线|阶段二|全体\(回归\)|

### 8\.2 冻结依赖\(第1周必须一起冻结的三份接口\)

1. **本文档**:算法↔service 协议 \+ World Interface \+ client 控制接口。

2. **device 接口**:运动指令 schema\(= SimWorld action schema\)、传感器读取 schema\(= observation schema\)。

3. **simulator 接口**:observation 输出格式\(= dataset/real 格式\)。

三者共享 observation/action schema,**必须同批评审、同时冻结**,否则"sim/real 同接口"不成立。

### 8\.3 责任人

- **M**:冻结本契约\(协议/World Interface/client 接口\);审核 device/sim schema 一致性。

- **P**:实现 service、三种 World、client、checker 框架\(工具链关键路径\)。

- **E1/E2**:device 接口实现,保证 RealWorld 的 action/obs schema 与 sim 一致。

- **S/N2/O**:作为首批消费者,按咬合矩阵接入并签字验收对应批次。

---

## 9\. 待评审确认项\(第1周评审会\)

- observation/action 各模块 schema 的**具体字段**\(本文档定框架,字段级待 M\+算法工程师敲定\)。

- 传输层选型\(建议冲刺期先进程内或本地 gRPC,不上分布式\)。

- real 模式 GT 获取方式\(有无外部动捕/高精度定位可作 GT\)。

- checker MVP 指标的**阈值**\(=v0\.5 中 `[待验证]` 基线,与工程师沟通后填\)。

- test\_matrix 的持久化格式\(YAML/JSON\)与报告归档位置。

---

## 附:设计要点速记\(给工程师对齐用\)

1. World Interface 不是新接口,是 HAL \+ 时钟扩展。device/sim/real 同 schema。

2. 开环回 RESULT、闭环回 ACTION,一套协议两种模式。

3. 时钟归 service,算法禁读墙上时钟 → 可加速/可暂停/可复现。

4. RESET 只清状态保模型\(跨testcase\);换版本/换参走 INIT 重连。

5. checker 是插件\(special judge\),新增维度不动协议。

6. client 管配置/交叉测试矩阵/log/报告;reuse\_instance 决定是否 RESET 复用。

7. 冲刺期先 dataset 开环\(B1\)让 SLAM 跑起来,再 sim 闭环,再 real。

