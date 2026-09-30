"""Stand-in for sophist-capture.exe in tests: same CLI, same stdout protocol.

    python fake_capture_helper.py <script.json> list
    python fake_capture_helper.py <script.json> capture --pid N

script.json:
    {"list": <what `list` prints>,
     "captures": [{"header": {...} | null, "chunks": 5, "exit": 0,
                   "stderr": "", "hang": false}, ...]}

Each capture run takes the next entry (the last one repeats) and appends
its --pid to <script>.pids.
"""

from __future__ import annotations

import json
import math
import sys
import time
from pathlib import Path


def main() -> int:
    script = Path(sys.argv[1])
    cmd = sys.argv[2:]
    cfg = json.loads(script.read_text())
    if cmd == ["list"]:
        sys.stdout.write(json.dumps(cfg["list"]) + "\n")
        return 0
    pid = cmd[2]
    counter = script.with_suffix(".count")
    n = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(n + 1))
    with script.with_suffix(".pids").open("a") as f:
        f.write(pid + "\n")
    run = cfg["captures"][min(n, len(cfg["captures"]) - 1)]
    out = sys.stdout.buffer
    header = run.get("header")
    if header is not None:
        out.write((json.dumps(header) + "\n").encode())
        out.flush()
        samples = int(header["rate"] * 0.02)
        frame = b"".join(
            int(8000 * math.sin(i / 5)).to_bytes(2, "little", signed=True) * header["channels"]
            for i in range(samples)
        )
        for _ in range(run.get("chunks", 0)):
            out.write(frame)
            out.flush()
            time.sleep(0.005)
    if run.get("hang"):
        time.sleep(60)
    sys.stderr.write(run.get("stderr", ""))
    return int(run.get("exit", 0))


if __name__ == "__main__":
    sys.exit(main())
