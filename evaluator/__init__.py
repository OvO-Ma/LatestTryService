"""评测引擎（new.md §7）：独立 Node，订阅真值/估计轨迹，提供 eval/run 服务。

- **数据收集**：订阅回调只 append、快速返回（tzcomm 接收线程约束）。
- **指标**：evo APE(ATE)/RPE（平移），基于 payload 内原始 stamp 时间同步，与回放速度无关。
- **会话隔离**：node 由调用方创建（Runner 注入 namespace=session/{sid} 等），
  本类只关心逻辑名（gt_pose / est_pose），物理名由 node 的 remap/namespace 翻译。

payload 约定（与 dataloader 一致）：
    {"stamp": 原始秒, "x":.., "y":.., "z":.., "qw":.., "qx":.., "qy":.., "qz":..}
"""

import json
import os


def _to_trajectory(payloads, trajectory):
    pos, quat_wxyz, ts = [], [], []
    for p in payloads:
        pos.append([p["x"], p["y"], p["z"]])
        quat_wxyz.append([p["qw"], p["qx"], p["qy"], p["qz"]])
        ts.append(p["stamp"])
    return trajectory.PoseTrajectory3D(
        positions_xyz=pos, orientations_quat_wxyz=quat_wxyz, timestamps=ts
    )


class Evaluator:
    """评测引擎：收集轨迹 + 提供 eval/run 服务（回放结束后由 Runner 调用）。"""

    def __init__(self, node, gt_topic="gt_pose", est_topic="est_pose", service="eval/run"):
        self.node = node
        self.gt = []      # 元素: payload（含 stamp）
        self.est = []
        self.node.create_subscription(gt_topic, self.gt.append)
        self.node.create_subscription(est_topic, self.est.append)
        self.node.create_service(service, self._on_eval)

    def _on_eval(self, req):
        """Service handler（线程池执行）：算指标并落盘，失败返回 ok=False 不抛异常。"""
        try:
            results = self.evaluate()
        except Exception as e:
            return {"ok": False, "error": str(e)}
        self.save_results(results, req.get("run_id"), req.get("output_dir"))
        return {"ok": True, "metrics": results}

    def evaluate(self):
        """按 payload 原始 stamp 同步轨迹并计算 ATE/RPE。"""
        if not self.gt or not self.est:
            raise ValueError(f"缺少数据: gt={len(self.gt)} est={len(self.est)}")
        try:
            from evo.core import metrics, sync, trajectory
        except ImportError as e:
            raise RuntimeError("缺少 evo，请先 pip install evo") from e

        traj_gt = _to_trajectory(self.gt, trajectory)
        traj_est = _to_trajectory(self.est, trajectory)
        traj_gt, traj_est = sync.associate_trajectories(traj_gt, traj_est)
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
