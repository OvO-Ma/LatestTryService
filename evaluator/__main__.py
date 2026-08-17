"""评测引擎独立进程入口：python -m evaluator --namespace session/task-123

Runner 启动评测引擎时传入会话配置（namespace 等），本进程注册 eval/run 服务后常驻。
"""

import argparse
import json


def main(argv=None):
    ap = argparse.ArgumentParser(description="评测引擎服务（独立进程）")
    ap.add_argument("--name", default="evaluator")
    ap.add_argument("--namespace", default="", help="会话前缀，如 session/task-123")
    ap.add_argument("--remap", default="{}", help='JSON 字符串，如 {"gt_pose": "gt"}')
    ap.add_argument("--gt-topic", default="gt_pose")
    ap.add_argument("--est-topic", default="est_pose")
    args = ap.parse_args(argv)

    import tzcomm

    from evaluator import Evaluator

    node = tzcomm.Node(
        args.name,
        namespace=args.namespace,
        remap=json.loads(args.remap),
    )
    Evaluator(node, gt_topic=args.gt_topic, est_topic=args.est_topic)
    print(f"[evaluator] ready: {args.name} ns={args.namespace!r}", flush=True)
    node.spin()


if __name__ == "__main__":
    main()
