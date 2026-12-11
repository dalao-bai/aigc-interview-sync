#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按 manifest.json 的 batches 串行同步，每批结束提交一次 state.json。

分批是为了不撞 GitHub Actions 单次运行 6 小时上限；已同步的文件靠 state 跳过，
所以重复触发是安全的。
"""

import json
import os
import subprocess
import sys

MANIFEST = json.load(open("manifest.json", encoding="utf-8"))
BATCHES = MANIFEST.get("batches") or [MANIFEST["dirs"]]


def git(*args):
    return subprocess.run(["git", *args]).returncode


git("config", "user.name", "github-actions[bot]")
git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")

failed = 0
for i, batch in enumerate(BATCHES, 1):
    group = ",".join(batch)
    print(f"=== 批次 {i}/{len(BATCHES)}: {group}", flush=True)
    env = dict(os.environ, SYNC_ONLY=group)
    if subprocess.run([sys.executable, "sync.py"], env=env).returncode != 0:
        failed += 1
        print("   本批有失败文件，继续下一批", flush=True)
    git("add", "state.json")
    if git("diff", "--staged", "--quiet") != 0:
        git("commit", "-m", "chore: update sync state")
        git("pull", "--rebase", "-q")
        git("push")

print(f"全部批次结束，失败批次 {failed}", flush=True)
sys.exit(1 if failed else 0)
