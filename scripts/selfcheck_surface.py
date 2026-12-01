#!/usr/bin/env python3
"""工具面自证——薄入口，判据在 `fd_open_data_protocol.surface_selfcheck`。

四条臂：manifest↔运行时双向一致、commercial 只读、行为属性齐备、级别合法。
本仓 manifest 只列 `tool_annotations`（无 tool_groups），共享驱动按注解键推导声明集。
"""

from __future__ import annotations

import sys
from pathlib import Path

from fd_open_data_protocol.surface_selfcheck import run_selfcheck

REPO = Path(__file__).resolve().parents[1]


def build_server():
    from fd_info.server import build_server as _build

    return _build()


if __name__ == "__main__":
    sys.exit(run_selfcheck(manifest_path=REPO / "tool-surface.json", repo_root=REPO, build_server=build_server))
