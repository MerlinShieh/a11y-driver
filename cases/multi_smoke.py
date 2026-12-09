#!/usr/bin/env python3
"""多机冒烟：同一批用例在两台设备上并发跑，出一张设备矩阵（REQ-015 / M5.3）。

用法：
    python cases/multi_smoke.py <令牌> 127.0.0.1:5555 127.0.0.1:5557

设备标签直接用 ADB 地址——hub 侧用 `/v1/devices/bind` 绑过别名的话，
`device=127.0.0.1:5557` 就能精确路由到那台机器。
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "client"))

from engine_client import EngineClient  # noqa: E402
from runner import run_matrix, save_matrix  # noqa: E402


def case_basics(case):
    """身份与无障碍：每台设备都必须过。"""
    with case.step("查询设备身份") as step:
        info = case.c._json("/v1/device")
        step.detail = f"{info.get('model')} / sdk{info.get('sdk')} / {info.get('app_version')}"
        assert info.get("install_id"), "install_id 为空"

    with case.step("无障碍已就绪"):
        assert case.c.ping().get("accessibility") is True, "无障碍未授权"


def case_ui(case):
    """界面可读：节点树能取到、当前应用能读到、截图能落地。"""
    with case.step("读取节点树") as step:
        tree = case.c.hierarchy()
        step.detail = f"包名 {tree.get('package')}"
        assert tree.get("ok") is not False, "节点树读取失败"

    with case.step("读取前台应用"):
        package = case.c.current_app()
        assert package, "前台包名为空"

    with case.step("整屏截图"):
        path = case.c.screenshot(os.path.join(case.shots_dir, "smoke.png"))
        size = os.path.getsize(path)
        assert size > 1000, f"截图过小（{size} 字节）"


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    token = sys.argv[1]
    labels = sys.argv[2:]

    factory = EngineClient("127.0.0.1", 7912, token)
    targets = {label: factory.for_device(label) for label in labels}

    print(f"目标设备：{', '.join(labels)}")
    matrix = run_matrix(
        [("基础检查", case_basics), ("界面可读", case_ui)],
        targets,
        shots_root=os.path.join("reports", "shots", "matrix"),
    )
    save_matrix(matrix)
    return 0 if matrix.failed() == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
