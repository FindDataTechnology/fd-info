#!/usr/bin/env python3
"""工具面自证——共享判据 `evaluate`，本仓负责把只列注解的 manifest 补齐声明集。

fd-info 的 manifest 只有 `tool_annotations`（无 tool_groups）；共享驱动 0.5.6 才
原生支持这种形状。为了不把依赖卡在最新版，这里在调用前补一个 `tools` 声明数组，
其余四臂全部走共享实现。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from fd_open_data_protocol.surface_selfcheck import evaluate

REPO = Path(__file__).resolve().parents[1]


def build_server():
    from fd_info.server import build_server as _build

    return _build()


def main() -> int:
    manifest = json.loads((REPO / "tool-surface.json").read_text())
    if not manifest.get("tools"):
        manifest["tools"] = [{"name": n} for n in (manifest.get("tool_annotations") or {})]
    runtime = {t.name for t in asyncio.run(build_server().list_tools())}
    r = evaluate(repo="fd-info", manifest=manifest, runtime=runtime, runtime_error=None)
    tag = {0: "PASS", 1: "FAIL", 2: "UNDECIDABLE"}[r.code]
    print(f"SELFCHECK {tag} [fd-info]: {r.counts.get('runtime_tools', '?')} 运行时工具")
    for p in r.problems:
        print(f"  ✗ {p}")
    for p in r.undecidable:
        print(f"  ? {p}")
    return r.code


if __name__ == "__main__":
    sys.exit(main())
