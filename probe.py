#!/usr/bin/env python3
"""Console probe for chat-first chats through logos-chat-module.

The script drives two isolated logosctl daemons (alice and bob) and calls
chat_module via `logosctl call`. This lets us test 1:1 and group chats
without Tauri, inspect the module's JSON responses and capture format samples.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STACK = Path(os.environ.get("LOGOS_STACK", ROOT / "tmp" / "stack"))
LOGOSCTL = Path(os.environ.get("LOGOSCTL", STACK / "logos" / "bin" / "logosctl"))
STATE = Path(os.environ.get("LOGOS_STATE", ROOT / "tmp" / "state"))


def profile_dir(profile: str) -> Path:
    return STATE / profile


def profile_home(profile: str) -> Path:
    return profile_dir(profile) / "home"


def run(profile: str, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    if not LOGOSCTL.exists():
        raise SystemExit(f"logosctl not found: {LOGOSCTL}\nBuild the stack first: scripts/build-stack.sh")
    env = os.environ.copy()
    env["HOME"] = str(profile_home(profile))
    profile_home(profile).mkdir(parents=True, exist_ok=True)
    cmd = [str(LOGOSCTL), "--config-dir", str(profile_dir(profile)), *args]
    p = subprocess.run(cmd, text=True, capture_output=True, env=env)
    if check and p.returncode != 0:
        raise SystemExit(f"command failed: {' '.join(cmd)}\nstdout: {p.stdout}\nstderr: {p.stderr}")
    return p


def parse_json(text: str):
    try:
        return json.loads(text.strip())
    except json.JSONDecodeError:
        # logosctl may print warnings before the JSON
        for line in reversed(text.strip().splitlines()):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
        return None


def call(profile: str, method: str, *args: str):
    p = run(profile, "call", "chat_module", method, *args)
    data = parse_json(p.stdout)
    if data is None:
        raise SystemExit(f"failed to parse {method} response: {p.stdout!r}")
    if data.get("status") != "ok":
        raise SystemExit(f"{method} ({profile}) failed: {data}")
    result = data.get("result")
    if isinstance(result, dict) and "success" in result:
        if not result.get("success"):
            raise SystemExit(f"{method} ({profile}) returned an error: {result.get('error')}")
        return result.get("value")
    return result


def start_daemons(profiles: list[str]) -> None:
    for profile in profiles:
        r = run(profile, "daemon", "start", "--detach", check=False)
        if r.returncode != 0 and "already" not in (r.stdout + r.stderr).lower():
            print(r.stdout + r.stderr, file=sys.stderr)
            raise SystemExit(f"failed to start daemon {profile}")


def stop_daemons(profiles: list[str]) -> None:
    for profile in profiles:
        run(profile, "daemon", "stop", check=False)


def lgx_files() -> list[str]:
    lgx_dir = STACK / "lgx"
    files = sorted(str(p) for p in lgx_dir.glob("*.lgx"))
    if not files:
        raise SystemExit(f"no .lgx files in {lgx_dir} — build the stack first: scripts/build-stack.sh")
    return files


def install_modules(profiles: list[str]) -> None:
    files = lgx_files()
    for profile in profiles:
        p = run(profile, "install", *files, "-y", check=False)
        if p.returncode != 0:
            print(p.stdout + p.stderr, file=sys.stderr)
            raise SystemExit(f"install ({profile}) failed")


def load_chat(profiles: list[str]) -> None:
    for profile in profiles:
        run(profile, "module", "load", "chat_module")


def wait_online(profile: str, timeout: float = 180.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            st = call(profile, "status")
        except SystemExit:
            time.sleep(2)
            continue
        state = st.get("delivery_state")
        if state in ("online", "offline"):
            print(f"{profile}: delivery {state}")
            return
        if state == "error":
            raise SystemExit(f"{profile}: delivery error: {st.get('detail')}")
        time.sleep(2)
    raise SystemExit(f"{profile}: delivery did not come up within {timeout:.0f}s")


def wait_for(predicate, timeout: float = 180.0, interval: float = 3.0, what: str = "condition"):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise SystemExit(f"timed out waiting for: {what}; last: {last!r}")


def ensure_ready(profiles: list[str]) -> None:
    start_daemons(profiles)
    install_modules(profiles)
    load_chat(profiles)
    for profile in profiles:
        try:
            call(profile, "init", 'json:{"delivery_preset":"logos.dev","log_level":"debug"}')
        except SystemExit:
            # a repeated init in an already initialised daemon is allowed but not required
            pass
    for profile in profiles:
        wait_online(profile)
    # initial delivery subscriptions are sent asynchronously
    time.sleep(5)


def cmd_roundtrip(args: argparse.Namespace) -> None:
    profiles = ["alice", "bob"]
    ensure_ready(profiles)

    alice_addr = call("alice", "get_address")
    print("alice address:", alice_addr)
    call("alice", "set_display_name", "Alice")
    call("bob", "set_display_name", "Bob")

    convo = call("bob", "create_conversation", alice_addr)
    print("bob convo:", convo)
    wait_for(
        lambda: any(c.get("convo_id") == convo for c in (call("alice", "list_conversations") or [])),
        what="alice sees the invitation",
    )
    print("alice joined", convo)

    call("bob", "send_message", convo, "hello-from-bob")
    wait_for(
        lambda: any(m.get("content") == "hello-from-bob" for m in (call("alice", "get_messages", convo) or [])),
        what="alice got bob's message",
    )
    print("alice got message")

    call("alice", "send_message", convo, "hi-bob-got-it")
    wait_for(
        lambda: any(m.get("content") == "hi-bob-got-it" for m in (call("bob", "get_messages", convo) or [])),
        what="bob got alice's reply",
    )
    print("bob got reply")
    print("OK")


def cmd_raw(args: argparse.Namespace) -> None:
    p = run(args.profile, *args.argv)
    print(p.stdout, end="")
    if p.stderr:
        print(p.stderr, file=sys.stderr, end="")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    for name in ("start", "stop", "install", "load"):
        sub.add_parser(name)

    p_init = sub.add_parser("init")
    p_init.add_argument("profile", choices=["alice", "bob"])

    p_status = sub.add_parser("status")
    p_status.add_argument("profile", choices=["alice", "bob"])

    p_addr = sub.add_parser("address")
    p_addr.add_argument("profile", choices=["alice", "bob"])

    p_dm = sub.add_parser("dm")
    p_dm.add_argument("profile", choices=["alice", "bob"])
    p_dm.add_argument("peer_address")

    p_send = sub.add_parser("send")
    p_send.add_argument("profile", choices=["alice", "bob"])
    p_send.add_argument("convo_id")
    p_send.add_argument("text")

    p_msgs = sub.add_parser("messages")
    p_msgs.add_argument("profile", choices=["alice", "bob"])
    p_msgs.add_argument("convo_id")

    sub.add_parser("roundtrip")

    p_raw = sub.add_parser("raw")
    p_raw.add_argument("profile", choices=["alice", "bob"])
    p_raw.add_argument("argv", nargs=argparse.REMAINDER)

    args = parser.parse_args()
    profiles = ["alice", "bob"]

    if args.cmd == "start":
        start_daemons(profiles)
    elif args.cmd == "stop":
        stop_daemons(profiles)
    elif args.cmd == "install":
        install_modules(profiles)
    elif args.cmd == "load":
        load_chat(profiles)
    elif args.cmd == "init":
        print(json.dumps(call(args.profile, "init", 'json:{"delivery_preset":"logos.dev","log_level":"debug"}'), indent=2))
    elif args.cmd == "status":
        print(json.dumps(call(args.profile, "status"), indent=2))
    elif args.cmd == "address":
        print(call(args.profile, "get_address"))
    elif args.cmd == "dm":
        print(call(args.profile, "create_conversation", args.peer_address))
    elif args.cmd == "send":
        print(call(args.profile, "send_message", args.convo_id, args.text))
    elif args.cmd == "messages":
        print(json.dumps(call(args.profile, "get_messages", args.convo_id), indent=2, ensure_ascii=False))
    elif args.cmd == "roundtrip":
        cmd_roundtrip(args)
    elif args.cmd == "raw":
        cmd_raw(args)


if __name__ == "__main__":
    main()
