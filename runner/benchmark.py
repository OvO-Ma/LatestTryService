"""BenchmarkRunner（new.md §8）：系统侧任务编排。

流程：读回放配置 -> 启动算法/评测引擎进程 -> 等待注册 -> INIT/START ->
数据回放（DataPublisher）-> STOP -> 触发 eval/run -> 返回评测结果。

- **Runner 自身是一个 tzcomm Node**：namespace/remap 由配置注入，使服务名与
  数据话题和算法、评测引擎对齐（会话隔离）。
- **算法进程**：namespace/remap 经环境变量注入（TZ_NAMESPACE / TZ_REMAP），
  算法侧按 new.md §6 模板读取。
- **评测引擎进程**：`python -m evaluator --namespace session/{sid}`，注册 eval/run 后常驻。
- 依赖边界（node 工厂 / 进程启动 / 数据源工厂）可注入，便于单元测试。
"""

import json
import os
import subprocess

from dataloader import DataPublisher, ReplayScheduler, RosbagDataLoader
from runner.config import ReplayConfig, load_replay_config


def _default_make_node(name, namespace="", remap=None):
    import tzcomm
    return tzcomm.Node(name, namespace=namespace, remap=remap or {})


class BenchmarkRunner:
    def __init__(self, cfg, session_id, algo_cmd, output_dir, run_id="default",
                 make_node=_default_make_node, popen=subprocess.Popen,
                 loader_factory=RosbagDataLoader):
        self.cfg = cfg
        self.session_id = session_id
        self.algo_cmd = algo_cmd
        self.output_dir = output_dir
        self.run_id = run_id
        self._popen = popen
        self._loader_factory = loader_factory

        self.node = make_node("benchmark_runner",
                              namespace=cfg.namespace_for(session_id),
                              remap=cfg.remap)
        self.ctl = self.node.create_service_client("algo/control")
        self.eval_cli = self.node.create_service_client("eval/run")

        # 推导算法侧订阅/发布逻辑名（供 TZ_SUBSCRIBES / TZ_PUBLISHES 注入）：
        # 白名单 topic 的 remap 值 -> 算法订阅；不在白名单的 remap 条目 -> 算法发布
        self.subscribes = [cfg.remap[t] for t in cfg.topics if t in cfg.remap]
        self.publishes = [v for k, v in cfg.remap.items() if k not in cfg.topics]

    def _start(self, cmd, env=None):
        """启动子进程：字符串命令用 shell，list 命令直接 Popen。"""
        if isinstance(cmd, str):
            return self._popen(cmd, shell=True, env=env)
        return self._popen(cmd, env=env)

    def run(self, timeout_register=30, timeout_eval=120):
        """执行一次评测，返回 eval/run 的响应（{"ok": bool, "metrics": {...}}）。"""
        eval_proc = algo_proc = None
        loader = None
        try:
            # 1) 启动评测引擎进程（注册 eval/run 后常驻）
            eval_proc = self._start(
                ["python", "-m", "evaluator",
                 "--namespace", self.cfg.namespace_for(self.session_id)])

            # 2) 启动算法进程（namespace/remap/订阅发布经环境变量注入）
            algo_env = {**os.environ,
                        "TZ_NAMESPACE": self.cfg.namespace_for(self.session_id),
                        "TZ_REMAP": json.dumps(self.cfg.remap),
                        "TZ_SUBSCRIBES": json.dumps(self.subscribes),
                        "TZ_PUBLISHES": json.dumps(self.publishes),
                        "TZ_RUN_ID": self.run_id,
                        "TZ_OUTPUT_DIR": self.output_dir}
            algo_proc = self._start(self.algo_cmd, env=algo_env)

            # 3) 等待两端注册（Service 注册表就绪）
            if not self.ctl.wait_for_server(timeout_register):
                raise RuntimeError("算法注册超时")
            if not self.eval_cli.wait_for_server(timeout_register):
                raise RuntimeError("评测引擎注册超时")

            # 4) 下发控制命令（INIT / START，等待算法确认）
            self.ctl.call({"command": "INIT",
                           "parameters": {"config_file": None}}, timeout=2.0)
            self.ctl.call({"command": "START",
                           "parameters": {"dataset_id": self.cfg.uri}}, timeout=2.0)

            # 5) 数据回放（阻塞至调度器队列排空）
            loader = self._loader_factory()
            loader.open({"uri": self.cfg.uri, "topics": self.cfg.topics})
            scheduler = ReplayScheduler(speed=self.cfg.speed)
            DataPublisher(self.node, scheduler).run(loader)

            # 6) STOP 并等待算法退出
            try:
                self.ctl.call({"command": "STOP"}, timeout=2.0)
            except Exception:
                pass          # 算法可能已自行结束
            if algo_proc is not None:
                algo_proc.wait(timeout=timeout_register)

            # 7) 触发评测并返回结果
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


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="运行一次评测（BenchmarkRunner）")
    ap.add_argument("--config", required=True, help="回放 YAML 配置")
    ap.add_argument("--session-id", required=True)
    ap.add_argument("--algo-cmd", required=True,
                    help="算法启动命令：字符串 或 JSON 数组，如 '[\"python\",\"my_slam.py\"]'")
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--run-id", default="default")
    args = ap.parse_args(argv)

    try:
        algo_cmd = json.loads(args.algo_cmd)
    except json.JSONDecodeError:
        algo_cmd = args.algo_cmd

    runner = BenchmarkRunner(
        load_replay_config(args.config), args.session_id,
        algo_cmd, args.output_dir, run_id=args.run_id)
    runner.run()


if __name__ == "__main__":
    main()
