"""Isolated child subprocess worker for OpenCASCADE / cascadio CAD tessellation.

Always invoked with `python -P -X utf8 -m brw.cad_worker` in an isolated temp CWD
so neither CWD module shadowing nor native OpenCASCADE crashes can impact the host.
Supports both single-file jobs and multi-file `"batch"` jobs (eliminates per-file
interpreter spawn overhead for extensions like keycap or fastener libraries).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from .cad import convert_cad_in_process


def _run_item(item: dict[str, Any]) -> dict[str, Any]:
    return convert_cad_in_process(
        input_path=Path(item["input_path"]),
        output_glb=Path(item["output_glb"]),
        tessellation=str(item.get("tessellation", "standard")),
        tol_linear=item.get("tol_linear"),
        tol_angular=item.get("tol_angular"),
        split_solids=bool(item.get("split_solids", True)),
        merge_primitives=bool(item.get("merge_primitives", True)),
        include_materials=bool(item.get("include_materials", True)),
    )


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if len(args) != 2:
        print("Usage: python -P -X utf8 -m brw.cad_worker <job.json> <result.json>", file=sys.stderr)
        return 2

    job_path = Path(args[0]).resolve()
    result_path = Path(args[1]).resolve()
    job = json.loads(job_path.read_text(encoding="utf-8"))

    try:
        if "batch" in job:
            results = [_run_item(item) for item in job["batch"]]
            payload: dict[str, Any] = {"ok": True, "results": results}
        else:
            payload = {"ok": True, "result": _run_item(job)}
        result_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return 0
    except Exception as exc:
        result_path.write_text(
            json.dumps({"ok": False, "error": str(exc)}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
