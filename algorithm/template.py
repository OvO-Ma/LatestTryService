"""算法侧接入模板（new.md §6）：读环境变量 -> 建 Node -> 订阅/发布 -> algo/control。

环境变量契约（由 BenchmarkRunner 注入）：
    TZ_NAMESPACE     会话前缀（默认 ""）
    TZ_REMAP         输入 topic -> 逻辑名 JSON（默认 {}）
    TZ_RUN_ID        评测运行 id（默认 "default"）
    TZ_OUTPUT_DIR    结果输出目录（默认 ""）
    TZ_SUBSCRIBES    订阅的逻辑 topic 列表 JSON（默认 ["imu", "lidar"]）
    TZ_PUBLISHES     发布的逻辑 topic 列表 JSON（默认 ["est_pose"]）

子类只需覆写 process_input(topic, msg) -> pose payload（含 stamp）或 None：
返回非 None 时模板发布到首个输出 topic（默认 est_pose）；也可直接操作 self._pubs。
"""

import json
import os
import time


def _default_make_node(name, namespace="", remap=None):
    import tzcomm
    return tzcomm.Node(name, namespace=namespace, remap=remap or {})


def _env_list(name, default):
    raw = os.environ.get(name)
    if not raw:
        return list(default)
    try:
        val = json.loads(raw)
        return val if isinstance(val, list) else [val]
    except json.JSONDecodeError:
        return [t.strip() for t in raw.split(",") if t.strip()]


class AlgorithmTemplate:
    """算法接入骨架：注册/订阅/发布/控制服务全自动，业务逻辑集中在 process_input。"""

    def __init__(self, name="slam_algorithm", make_node=_default_make_node):
        self.session_namespace = os.environ.get("TZ_NAMESPACE", "")
        self.remap = json.loads(os.environ.get("TZ_REMAP", "{}"))
        self.run_id = os.environ.get("TZ_RUN_ID", "default")
        self.output_dir = os.environ.get("TZ_OUTPUT_DIR", "")
        self.subscribes = _env_list("TZ_SUBSCRIBES", ["imu", "lidar"])
        self.publishes = _env_list("TZ_PUBLISHES", ["est_pose"])

        self.state = "INITIALIZING"
        # 建 Node：namespace/remap 使物理 topic 与会话隔离对齐（Runner 注入）
        self.node = make_node(name, namespace=self.session_namespace, remap=self.remap)

        # 输出发布者（single_pub：全局唯一发送方）+ 状态
        self._pubs = {
            t: self.node.create_publisher(t, single_pub=True) for t in self.publishes
        }
        self.status_pub = self.node.create_publisher("status", single_pub=True)

        # 数据输入订阅（回调快速返回，转发给 process_input）
        for topic in self.subscribes:
            self.node.create_subscription(topic, self._make_input_cb(topic))

        # 控制服务
        self.node.create_service("algo/control", self._on_control)

    # ------------------------------------------------------------ 生命周期

    def run(self):
        """阻塞直到 FINISHED/ERROR（收到 STOP/SHUTDOWN 后退出），随后注销资源。"""
        try:
            while self.state not in ("FINISHED", "ERROR"):
                time.sleep(0.1)
        finally:
            self.node.close()

    # ------------------------------------------------------------ 控制服务（状态机）

    def _set_state(self, state, message=""):
        self.state = state
        self.status_pub.publish({"state": state, "message": message,
                                 "timestamp": time.time()})

    def _on_control(self, req):
        cmd = req["command"]
        if cmd == "INIT":
            self._set_state("READY", "inited")
        elif cmd == "START":
            self._set_state("RUNNING", "started")
        elif cmd == "STOP":
            self._set_state("FINISHED", "finished")
        elif cmd == "RESET":
            self._set_state("READY", "reset")
        elif cmd == "SHUTDOWN":
            self._set_state("FINISHED", "shutdown")
        else:
            return {"ok": False, "error": f"未知命令: {cmd}"}
        return {"ok": True, "state": self.state}

    # ------------------------------------------------------------ 输入处理（子类覆写点）

    def process_input(self, topic: str, msg: dict):
        """子类实现：返回要发布的 pose payload（须含 stamp），否则返回 None。

        模板默认（mock）：仅对首个订阅 topic、RUNNING 状态下输出恒等位姿。
        真实算法在这里做 SLAM 解算，可经 self._pubs 向多个输出 topic 发布。
        """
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
