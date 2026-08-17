"""Runner 层配置：加载回放 YAML，产出 DataLoader / tzcomm Node 所需的参数。

YAML 字段（见 configs/replay_example.yaml）：
    dataset.uri    数据源（ROS2 rosbag 目录）
    dataset.speed  回放速度（1.0 实时，>1 加速，<1 减速）
    topics         输入 topic 白名单（loader.open 的 topics，省略则读全部）
    remap          输入 topic -> 输出逻辑名（tzcomm Node remap）
    namespace      会话前缀模板，可含 {session_id}（运行时替换，按 session 隔离）

用法（BenchmarkRunner）：
    cfg = load_replay_config("configs/replay_example.yaml")
    loader.open({"uri": cfg.uri, "topics": cfg.topics})
    node = tzcomm.Node("benchmark_runner",
                       namespace=cfg.namespace_for(session_id),
                       remap=cfg.remap)
    DataPublisher(node, scheduler)
"""

from dataclasses import dataclass, field
from typing import Dict, List

import yaml


@dataclass
class ReplayConfig:
    uri: str
    topics: List[str] = field(default_factory=list)
    remap: Dict[str, str] = field(default_factory=dict)
    namespace_template: str = ""
    speed: float = 1.0

    def namespace_for(self, session_id: str) -> str:
        """会话前缀：替换模板中的 {session_id}（无占位符时原样返回）。"""
        return self.namespace_template.replace("{session_id}", session_id)


def load_replay_config(path: str) -> ReplayConfig:
    """读取回放 YAML 配置；缺 dataset.uri 直接报错（错误在源头）。"""
    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    ds = raw.get("dataset") or {}
    uri = ds.get("uri")
    if not uri:
        raise ValueError(f"回放配置缺少 dataset.uri: {path}")
    return ReplayConfig(
        uri=uri,
        speed=float(ds.get("speed", 1.0)),
        topics=list(raw.get("topics") or []),
        remap=dict(raw.get("remap") or {}),
        namespace_template=str(raw.get("namespace") or ""),
    )
