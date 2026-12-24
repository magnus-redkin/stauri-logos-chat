#!/usr/bin/env python3
"""Console probe for chat-first chats through logos-chat-module.

The script drives isolated logosctl daemons (alice, bob, carol) and calls
chat_module via `logosctl call`. This lets us test 1:1 and group chats
without Tauri, inspect the module's JSON responses, capture format samples and
measure process resources.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STACK = Path(os.environ.get("LOGOS_STACK", ROOT / "tmp" / "stack"))
LOGOSCTL = Path(os.environ.get("LOGOSCTL", STACK / "logos" / "bin" / "logosctl"))
STATE = Path(os.environ.get("LOGOS_STATE", ROOT / "tmp" / "state"))
ALL_PROFILES = ["alice", "bob", "carol"]
CLK_TCK = os.sysconf("SC_CLK_TCK")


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


def call_raw(profile: str, method: str, *args: str):
    p = run(profile, "call", "chat_module", method, *args, check=False)
    data = parse_json(p.stdout)
    if data is None:
        return {
            "status": "error",
            "error": "unparseable response",
            "stdout": p.stdout,
            "stderr": p.stderr,
            "returncode": p.returncode,
        }
    if p.returncode != 0 and data.get("status") == "ok":
        data["returncode"] = p.returncode
    return data


def call(profile: str, method: str, *args: str):
    data = call_raw(profile, method, *args)
    if data.get("status") != "ok":
        raise SystemExit(f"{method} ({profile}) failed: {data}")
    result = data.get("result")
    if isinstance(result, dict) and "success" in result:
        if not result.get("success"):
            raise SystemExit(f"{method} ({profile}) returned an error: {result.get('error')}")
        return result.get("value")
    return result


def find_convo(profile: str, convo_id: str):
    for convo in call(profile, "list_conversations") or []:
        if convo.get("convo_id") == convo_id:
            return convo
    return None


def find_message(profile: str, convo_id: str, content: str, sender: str | None = None):
    for message in call(profile, "get_messages", convo_id) or []:
        if message.get("content") != content:
            continue
        if sender is not None and message.get("sender") != sender:
            continue
        return message
    return None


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


def ensure_ready(profiles: list[str], preset: str = "logos.dev") -> None:
    start_daemons(profiles)
    install_modules(profiles)
    load_chat(profiles)
    for profile in profiles:
        try:
            call(
                profile,
                "init",
                'json:' + json.dumps({"delivery_preset": preset, "log_level": "debug"}),
            )
        except SystemExit:
            # a repeated init in an already initialised daemon is allowed but not required
            pass
    for profile in profiles:
        wait_online(profile)
    # initial delivery subscriptions are sent asynchronously
    time.sleep(5)


def write_samples(profiles: list[str], filename: str = "module-responses.json") -> Path:
    samples = {}
    for profile in profiles:
        conversations = call(profile, "list_conversations") or []
        data = {
            "conversations": conversations,
            "messages": {},
            "group_members": {},
            "debug_data": {},
        }
        for convo in conversations:
            cid = convo["convo_id"]
            data["messages"][cid] = call(profile, "get_messages", cid) or []
            if convo.get("kind") == "group":
                data["group_members"][cid] = call(profile, "list_group_members", cid) or []
                try:
                    data["debug_data"][cid] = call(profile, "get_debug_data", cid)
                except SystemExit:
                    data["debug_data"][cid] = None
        samples[profile] = data
    out_dir = ROOT / "samples"
    out_dir.mkdir(exist_ok=True)
    path = out_dir / filename
    path.write_text(json.dumps(samples, indent=2, ensure_ascii=False) + "\n")
    print("samples written:", path.relative_to(ROOT))
    return path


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
        lambda: find_convo("alice", convo),
        what="alice sees the invitation",
    )
    print("alice joined", convo)

    call("bob", "send_message", convo, "hello-from-bob")
    wait_for(
        lambda: find_message("alice", convo, "hello-from-bob"),
        what="alice got bob's message",
    )
    print("alice got message")

    call("alice", "send_message", convo, "hi-bob-got-it")
    wait_for(
        lambda: find_message("bob", convo, "hi-bob-got-it"),
        what="bob got alice's reply",
    )
    print("bob got reply")
    print("OK")


def cmd_group(args: argparse.Namespace) -> None:
    profiles = ALL_PROFILES
    ensure_ready(profiles)

    addresses = {profile: call(profile, "get_address") for profile in profiles}
    for profile in profiles:
        call(profile, "set_display_name", profile.capitalize())
    print("addresses:", json.dumps(addresses, indent=2))

    name = "Stauri Test Group"
    description = "Group probe from stauri-logos-chat"
    group_id = call("alice", "create_group_conversation", name, description)
    print("group convo:", group_id)

    call("alice", "add_group_members", group_id, "json:" + json.dumps([addresses["bob"]]))
    print("bob invited by alice")
    wait_for(
        lambda: find_convo("bob", group_id),
        timeout=360,
        interval=5,
        what="bob joins the group",
    )
    print("bob joined:", json.dumps(find_convo("bob", group_id), ensure_ascii=False))

    call("bob", "add_group_members", group_id, "json:" + json.dumps([addresses["carol"]]))
    print("carol invited by bob")
    wait_for(
        lambda: find_convo("carol", group_id),
        timeout=360,
        interval=5,
        what="carol joins the group",
    )
    print("carol joined:", json.dumps(find_convo("carol", group_id), ensure_ascii=False))

    def roster_complete() -> bool:
        for profile in profiles:
            members = call(profile, "list_group_members", group_id) or []
            committed = {m.get("address") for m in members if not m.get("pending")}
            if committed != set(addresses.values()):
                return False
        return True

    wait_for(
        roster_complete,
        timeout=360,
        interval=5,
        what="the group roster converges to three members",
    )
    for profile in profiles:
        print(f"{profile} members:", json.dumps(call(profile, "list_group_members", group_id), ensure_ascii=False))

    for profile in profiles:
        convo = find_convo(profile, group_id)
        if not convo or convo.get("protocol") != "GroupV3":
            raise SystemExit(f"{profile} does not name the group protocol GroupV3: {convo!r}")
    print("all members report GroupV3")

    call("alice", "send_message", group_id, "hello-group-from-alice")
    wait_for(
        lambda: find_message("bob", group_id, "hello-group-from-alice", addresses["alice"])
        and find_message("carol", group_id, "hello-group-from-alice", addresses["alice"]),
        timeout=180,
        what="bob and carol receive alice's group message with sender attribution",
    )
    print("alice's group message delivered")

    call("bob", "send_message", group_id, "reply-group-from-bob")
    wait_for(
        lambda: find_message("alice", group_id, "reply-group-from-bob", addresses["bob"])
        and find_message("carol", group_id, "reply-group-from-bob", addresses["bob"]),
        timeout=180,
        what="alice and carol receive bob's group message with sender attribution",
    )
    print("bob's group reply delivered")

    call("carol", "send_message", group_id, "hi-group-from-carol")
    wait_for(
        lambda: find_message("alice", group_id, "hi-group-from-carol", addresses["carol"])
        and find_message("bob", group_id, "hi-group-from-carol", addresses["carol"]),
        timeout=180,
        what="alice and bob receive carol's group message with sender attribution",
    )
    print("carol's group message delivered")

    for profile in profiles:
        debug = call(profile, "get_debug_data", group_id)
        print(f"{profile} debug data:", json.dumps(debug, ensure_ascii=False))

    write_samples(profiles)
    print("OK")


def summarize_conversations(profile: str) -> dict:
    result = {}
    for convo in call(profile, "list_conversations") or []:
        cid = convo["convo_id"]
        result[cid] = {
            "conversation": convo,
            "messages": call(profile, "get_messages", cid) or [],
        }
    return result


def cmd_restart(args: argparse.Namespace) -> None:
    profiles = ALL_PROFILES
    before = {profile: summarize_conversations(profile) for profile in profiles}
    print("before restart:")
    for profile in profiles:
        print(f"  {profile}:")
        for cid, item in before[profile].items():
            convo = item["conversation"]
            print(
                f"    {cid}: kind={convo.get('kind')} protocol={convo.get('protocol')} "
                f"messages={len(item['messages'])} history_only={convo.get('history_only')}"
            )

    stop_daemons(profiles)
    time.sleep(2)
    ensure_ready(profiles)

    report = {"before": before, "after": {}, "errors": {}}
    for profile in profiles:
        after = summarize_conversations(profile)
        report["after"][profile] = after
        for cid, old in before[profile].items():
            new = after.get(cid)
            if not new:
                raise SystemExit(f"{profile}: conversation {cid} disappeared after restart")
            convo = new["conversation"]
            if not convo.get("history_only"):
                raise SystemExit(f"{profile}: conversation {cid} is not history_only after restart: {convo}")
            if new["messages"] != old["messages"]:
                raise SystemExit(
                    f"{profile}: messages in {cid} changed across restart: "
                    f"{old['messages']!r} -> {new['messages']!r}"
                )
            print(
                f"{profile}: {cid} history_only={convo.get('history_only')} "
                f"protocol={convo.get('protocol')} messages={len(new['messages'])}"
            )

        report["errors"][profile] = {}
        for cid in before[profile]:
            send_result = call_raw(profile, "send_message", cid, "should-fail-after-restart")
            report["errors"][profile][f"send_message:{cid}"] = send_result
            print(f"{profile} send to history_only {cid}:", json.dumps(send_result, ensure_ascii=False))
            if not (isinstance(send_result.get("result"), dict) and send_result["result"].get("success") is False):
                # The CLI may also report the failure through status/error.
                if send_result.get("status") == "ok":
                    raise SystemExit(f"{profile}: send to history_only {cid} unexpectedly succeeded: {send_result}")
            convo = before[profile][cid]["conversation"]
            if convo.get("kind") == "group":
                address = call(profile, "get_address")
                add_result = call_raw(
                    profile,
                    "add_group_members",
                    cid,
                    "json:" + json.dumps([address]),
                )
                report["errors"][profile][f"add_group_members:{cid}"] = add_result
                print(f"{profile} invite to history_only group {cid}:", json.dumps(add_result, ensure_ascii=False))
                if isinstance(add_result.get("result"), dict) and add_result["result"].get("success") is True:
                    raise SystemExit(f"{profile}: invite to history_only group {cid} unexpectedly succeeded")

    samples_dir = ROOT / "samples"
    samples_dir.mkdir(exist_ok=True)
    (samples_dir / "restart-history.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    )
    print("restart report written: samples/restart-history.json")
    print("OK")


def read_proc(pid: int):
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        status = Path(f"/proc/{pid}/status").read_text()
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return None
    args = [part.decode(errors="replace") for part in cmd if part]
    if not args:
        return None
    rest = stat[stat.rfind(")") + 2 :].split()
    ticks = int(rest[11]) + int(rest[12])
    rss_kb = 0
    for line in status.splitlines():
        if line.startswith("VmRSS:"):
            rss_kb = int(line.split()[1])
            break
    name = "daemon"
    if "--name" in args:
        idx = args.index("--name")
        if idx + 1 < len(args):
            name = args[idx + 1]
    return {"pid": pid, "name": name, "rss_kb": rss_kb, "ticks": ticks, "cmdline": " ".join(args)}


def snapshot(profiles: list[str]) -> dict:
    markers = {profile: str(profile_dir(profile)) for profile in profiles}
    result = {profile: [] for profile in profiles}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        info = read_proc(pid)
        if not info:
            continue
        cmdline = info.pop("cmdline")
        for profile, marker in markers.items():
            if marker in cmdline:
                result[profile].append(info)
                break
    return result


def start_sampler(profiles: list[str], interval: float = 0.5):
    samples = []
    stop = threading.Event()

    def loop() -> None:
        prev = snapshot(profiles)
        prev_t = time.monotonic()
        while not stop.wait(interval):
            cur = snapshot(profiles)
            cur_t = time.monotonic()
            samples.append((cur_t - prev_t, prev, cur))
            prev, prev_t = cur, cur_t

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    return samples, stop, thread


def summarize_window(profiles: list[str], samples: list) -> dict:
    out = {}
    for profile in profiles:
        duration = 0.0
        max_total_rss = 0
        cpu_total = 0.0
        modules: dict[str, dict] = {}
        for dt, prev, cur in samples:
            duration += dt
            procs = cur.get(profile, [])
            max_total_rss = max(max_total_rss, sum(p["rss_kb"] for p in procs))
            prev_by_pid = {p["pid"]: p for p in prev.get(profile, [])}
            for proc in procs:
                old = prev_by_pid.get(proc["pid"])
                delta = (proc["ticks"] - old["ticks"]) if old else 0
                cpu_total += delta / CLK_TCK
                mod = modules.setdefault(proc["name"], {"max_rss_kb": 0, "cpu_s": 0.0})
                mod["max_rss_kb"] = max(mod["max_rss_kb"], proc["rss_kb"])
                mod["cpu_s"] += delta / CLK_TCK
        out[profile] = {
            "duration_s": round(duration, 1),
            "max_total_rss_mb": round(max_total_rss / 1024, 1),
            "cpu_seconds": round(cpu_total, 2),
            "avg_cpu_percent": round(cpu_total / duration * 100, 1) if duration else 0.0,
            "modules": {
                name: {
                    "max_rss_mb": round(mod["max_rss_kb"] / 1024, 1),
                    "cpu_s": round(mod["cpu_s"], 2),
                }
                for name, mod in sorted(modules.items())
            },
        }
    return out


def cmd_resources(args: argparse.Namespace) -> None:
    profiles = ALL_PROFILES
    ensure_ready(profiles)

    samples, stop, thread = start_sampler(profiles)
    print("idle window: 5s")
    time.sleep(5)
    stop.set()
    thread.join()
    idle = summarize_window(profiles, samples)

    alice_addr = call("alice", "get_address")
    convo = call("bob", "create_conversation", alice_addr)
    wait_for(
        lambda: find_convo("alice", convo),
        timeout=120,
        what="alice sees the direct invite for the resource test",
    )

    samples, stop, thread = start_sampler(profiles)
    for i in range(5):
        call("bob", "send_message", convo, f"resource-message-{i}")
        call("alice", "send_message", convo, f"resource-reply-{i}")
        time.sleep(0.5)
    wait_for(
        lambda: find_message("alice", convo, "resource-message-4")
        and find_message("bob", convo, "resource-reply-4"),
        timeout=180,
        what="resource test messages are delivered",
    )
    stop.set()
    thread.join()
    active = summarize_window(profiles, samples)

    report = {
        "profiles": profiles,
        "workload": "5 alternating direct messages in each direction",
        "idle": idle,
        "active": active,
    }
    samples_dir = ROOT / "samples"
    samples_dir.mkdir(exist_ok=True)
    (samples_dir / "resources.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    print("resources written: samples/resources.json")
    print("OK")


def cmd_raw(args: argparse.Namespace) -> None:
    p = run(args.profile, *args.argv)
    print(p.stdout, end="")
    if p.stderr:
        print(p.stderr, file=sys.stderr, end="")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    for name in ("start", "stop", "install", "load", "roundtrip", "group", "restart", "samples", "resources"):
        sub.add_parser(name)

    for name in ("init", "status", "address"):
        p = sub.add_parser(name)
        p.add_argument("profile", choices=ALL_PROFILES)

    p_dm = sub.add_parser("dm")
    p_dm.add_argument("profile", choices=ALL_PROFILES)
    p_dm.add_argument("peer_address")

    p_send = sub.add_parser("send")
    p_send.add_argument("profile", choices=ALL_PROFILES)
    p_send.add_argument("convo_id")
    p_send.add_argument("text")

    p_msgs = sub.add_parser("messages")
    p_msgs.add_argument("profile", choices=ALL_PROFILES)
    p_msgs.add_argument("convo_id")

    p_raw = sub.add_parser("raw")
    p_raw.add_argument("profile", choices=ALL_PROFILES)
    p_raw.add_argument("argv", nargs=argparse.REMAINDER)

    args = parser.parse_args()
    profiles = ALL_PROFILES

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
    elif args.cmd == "group":
        cmd_group(args)
    elif args.cmd == "restart":
        cmd_restart(args)
    elif args.cmd == "samples":
        write_samples(profiles)
    elif args.cmd == "resources":
        cmd_resources(args)
    elif args.cmd == "raw":
        cmd_raw(args)


if __name__ == "__main__":
    main()
