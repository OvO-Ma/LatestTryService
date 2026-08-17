"""示例算法（mock SLAM）：python -m algorithm

读取 BenchmarkRunner 注入的 TZ_* 环境变量，注册 algo/control、订阅数据、发布 est_pose。
真实算法：继承 AlgorithmTemplate 并覆写 process_input。
"""

from algorithm.template import AlgorithmTemplate


class MockSlam(AlgorithmTemplate):
    """占位算法：对首个订阅 topic 输出恒等位姿（携带输入 stamp），用于端到端验证。"""

    def process_input(self, topic, msg):
        if self.state != "RUNNING" or topic != self.subscribes[0]:
            return None
        return {"stamp": msg.get("stamp", 0.0),
                "x": 0.0, "y": 0.0, "z": 0.0,
                "qw": 1.0, "qx": 0.0, "qy": 0.0, "qz": 0.0}


if __name__ == "__main__":
    MockSlam().run()
