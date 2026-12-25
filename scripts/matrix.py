#!/usr/bin/env python3
"""Runs the `roundtrip` matrix and tabulates the result.

Each config is one pair of node modes and a pause after the invitation
arrives; each trial uses a fresh PROBE_RS_STATE so the identity and the
store start empty. Results go to <out>/results.jsonl and <out>/summary.txt;
logs and events stay in <out>/<config>/trial-<n>/{alice,bob}/.

Usage: scripts/matrix.py [--out DIR] [--trials N] [--wait SEC] [--only CFG ...]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DEFAULT = ROOT / "env" / "out" / "matrix"

# build -> modes. A config's name starts with the build's prefix.
CONFIGS: dict[str, dict] = {
    "core-core": {"build": "trace", "modes": {"alice": "Core", "bob": "Core"}, "pause": 0.0},
    "edge-core-p0": {"build": "edge", "modes": {"alice": "Edge", "bob": "Core"}, "pause": 0.0},
    "edge-edge-p0": {"build": "edge", "modes": {"alice": "Edge", "bob": "Edge"}, "pause": 0.0},
    "edge-edge-p3": {"build": "edge", "modes": {"alice": "Edge", "bob": "Edge"}, "pause": 3.0},
    "edge-edge-p0-v041": {"build": "edge-v041", "modes": {"alice": "Edge", "bob": "Edge"}, "pause": 0.0},
    "edge-edge-p3-v041": {"build": "edge-v041", "modes": {"alice": "Edge", "bob": "Edge"}, "pause": 3.0},
}


def build_env(build: str) -> dict[str, str]:
    """Environment of a build as written by scripts/env-build.sh (env.sh)."""
    env_file = ROOT / "env" / "out" / build / "env.sh"
    out = subprocess.run(
        ["bash", "-c", f"set -a; . {env_file}; env -0"],
        capture_output=True, check=True,
    ).stdout
    env = {}
    for item in out.split(b"\0"):
        if b"=" in item:
            k, v = item.split(b"=", 1)
            env[k.decode()] = v.decode()
    return env


def tunnel_state() -> str:
    """Were the runs going through a VPN tunnel? Recorded per trial."""
    r = subprocess.run(["ip", "route", "get", "178.128.140.206"], capture_output=True, text=True)
    parts = r.stdout.split()
    return parts[parts.index("dev") + 1] if "dev" in parts else "unknown"


def run_trial(cfg: str, conf: dict, trial: int, out: Path, wait: float) -> dict:
    state = out / cfg / f"trial-{trial}"
    if state.exists():
        subprocess.run(["rm", "-rf", str(state)], check=True)
    state.mkdir(parents=True)
    env = os.environ.copy()
    env.update(build_env(conf["build"]))
    env["PROBE_RS_STATE"] = str(state)
    env["PROBE_LOG_LEVEL"] = "DEBUG"
    for profile, mode in conf["modes"].items():
        env[f"PROBE_P2P_MODE_{profile.upper()}"] = mode
    started = time.time()
    proc = subprocess.run(
        [sys.executable, str(ROOT / "probe_rs.py"), "roundtrip",
         "--pause", str(conf["pause"]), "--wait", str(wait)],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    (state / "stdout.txt").write_text(proc.stdout)
    (state / "stderr.txt").write_text(proc.stderr)
    timing = {}
    for line in proc.stdout.splitlines():
        if line.startswith("TIMING "):
            timing = json.loads(line[len("TIMING "):])
    result = {
        "config": cfg, "trial": trial, "ok": proc.returncode == 0,
        "exit": proc.returncode, "timing": timing,
        "seconds": round(time.time() - started, 1),
        "route_dev": tunnel_state(),
        "started": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(started)),
        "error": next((l for l in proc.stdout.splitlines() if "timed out" in l), ""),
    }
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=OUT_DEFAULT)
    parser.add_argument("--trials", type=int, default=10)
    parser.add_argument("--wait", type=float, default=60.0)
    parser.add_argument("--only", nargs="*", default=None)
    args = parser.parse_args()
    configs = {k: v for k, v in CONFIGS.items() if not args.only or k in args.only}
    args.out.mkdir(parents=True, exist_ok=True)
    results = []
    for cfg, conf in configs.items():
        for trial in range(1, args.trials + 1):
            res = run_trial(cfg, conf, trial, args.out, args.wait)
            results.append(res)
            with open(args.out / "results.jsonl", "a") as f:
                f.write(json.dumps(res, ensure_ascii=False) + "\n")
            mark = "OK  " if res["ok"] else "FAIL"
            print(f"{cfg} trial {trial}: {mark} {res['seconds']}s {res['timing']} "
                  f"{res['error']}", flush=True)
    lines = ["config                         ok/total  hello_s (min..max)  invite_s"]
    for cfg in configs:
        rs = [r for r in results if r["config"] == cfg]
        ok = [r for r in rs if r["ok"]]
        hello = [r["timing"].get("hello_s") for r in ok if "hello_s" in r["timing"]]
        inv = [r["timing"].get("invite_s") for r in rs if "invite_s" in r["timing"]]
        hs = f"{min(hello):.2f}..{max(hello):.2f}" if hello else "-"
        ivs = f"{min(inv):.2f}..{max(inv):.2f}" if inv else "-"
        lines.append(f"{cfg:30} {len(ok):2}/{len(rs):<6}  {hs:18} {ivs}")
    (args.out / "summary.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
