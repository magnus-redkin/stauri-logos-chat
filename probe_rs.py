#!/usr/bin/env python3
"""Console probe for the embedded Rust chat client (`logos_chat::open`).

Drives one `probe-rs` process per profile (alice, bob, carol). Unlike
`probe.py`, which goes through `logosctl` and `chat_module`, here the chat
library runs inside the process itself — the way Stauri would embed it — so
the measurements show the cost of the library plus the embedded delivery
node, without Qt, `logoscore` or one process per module.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = Path(os.environ.get("PROBE_RS_STATE", ROOT / "tmp" / "probe-rs")).resolve()
BINARY = Path(
    os.environ.get(
        "PROBE_RS_BIN", ROOT / "probe-rs" / "target" / "release" / "probe-rs"
    )
)
LIB_DIR = Path(os.environ.get("LOGOS_DELIVERY_LIB_DIR", ROOT / "tmp" / "delivery-lib"))
ALL_PROFILES = ["alice", "bob", "carol"]
CLK_TCK = os.sysconf("SC_CLK_TCK")


# A preset entry node: the route to it tells whether runs went through a VPN.
ENTRY_HOST = "node-01.do-ams3.logos.test.status.im"


def network_path() -> dict:
    """Describes how this machine reaches the fleet: TUN interfaces that are
    up and the route to an entry node. Earlier measurements silently ran
    through a VPN tunnel; every run header now records it."""
    net = Path("/sys/class/net")
    tun = sorted(
        d.name for d in net.iterdir()
        if (d / "tun_flags").exists() and (d / "operstate").read_text().strip() != "down"
    ) if net.exists() else []
    info: dict = {"tun_interfaces": tun}
    try:
        ip = socket.getaddrinfo(ENTRY_HOST, 30303, socket.AF_INET)[0][4][0]
        route = subprocess.run(
            ["ip", "route", "get", ip], capture_output=True, text=True, timeout=5
        ).stdout.split()
        info["entry_node"] = ip
        info["route_dev"] = route[route.index("dev") + 1] if "dev" in route else None
    except (OSError, subprocess.SubprocessError, IndexError) as error:
        info["error"] = str(error)
    return info


class Client:
    def __init__(
        self,
        profile: str,
        ephemeral: bool = False,
        preset: str | None = None,
        state: Path | None = None,
    ):
        if not BINARY.exists():
            raise SystemExit(
                f"probe-rs not found: {BINARY}\nBuild it: cd probe-rs && cargo build --release"
            )
        self.profile = profile
        self.dir = (state or STATE) / profile
        self.dir.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        # Per-profile overrides, e.g. PROBE_P2P_MODE_ALICE=Edge for a mixed
        # Edge/Core run (needs the `edge` build, see scripts/env-build.sh).
        for key in ("PROBE_P2P_MODE", "PROBE_LOG_LEVEL"):
            override = env.get(f"{key}_{profile.upper()}")
            if override:
                env[key] = override
        env["LD_LIBRARY_PATH"] = f"{LIB_DIR}:{env.get('LD_LIBRARY_PATH', '')}".rstrip(":")
        cmd = [str(BINARY), "--dir", str(self.dir)]
        if ephemeral:
            cmd.append("--ephemeral")
        if preset:
            cmd += ["--preset", preset]
        self.log_path = self.dir / "probe-rs.log"
        self.log = open(self.log_path, "a")
        # Every JSON event probe-rs prints (chat layer results included), with
        # the time it arrived, so a run can be reconstructed after the fact.
        self.events_path = self.dir / "events.jsonl"
        self.events_log = open(self.events_path, "a")
        self._write_run_header(cmd, env)
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.log,
            text=True,
            env=env,
            cwd=self.dir,
            bufsize=1,
        )
        self.ready = threading.Event()
        self.address: str | None = None
        self.error: str | None = None
        self.events: list[dict] = []
        self.pending: dict[str, dict] = {}
        self.lock = threading.RLock()  # Condition wraps it; _record_event re-enters
        self.cond = threading.Condition(self.lock)
        self.stdout_lines: list[str] = []
        threading.Thread(target=self._read, daemon=True).start()

    def _write_run_header(self, cmd: list[str], env: dict[str, str]) -> None:
        """Starts each run in the log with what produced it: the build
        (env/out/<build>/manifest.json, copied next to the log) and the
        PROBE_* settings. probe-rs then adds the version of the library it
        actually loaded."""
        manifest_path = env.get("PROBE_BUILD_MANIFEST")
        build = {"build": env.get("PROBE_BUILD", "unmanaged")}
        if manifest_path and Path(manifest_path).exists():
            shutil.copy(manifest_path, self.dir / "build-manifest.json")
            manifest = json.loads(Path(manifest_path).read_text())
            build.update(
                library=manifest["library"]["version"],
                library_sha256=manifest["library"]["sha256"],
                log_level_compiled=manifest["library"]["chronicles_log_level_compiled"],
                probe_rs_sha256=manifest["probe_rs"]["sha256"],
            )
        settings = {k: v for k, v in sorted(env.items()) if k.startswith("PROBE_")}
        header = {
            "run_started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "profile": self.profile,
            "command": cmd,
            **build,
            "settings": settings,
            "network": network_path(),
        }
        self.log.write("==== probe_rs.py run " + json.dumps(header) + "\n")
        self.log.flush()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                # Native library log line: keep it for debugging.
                with self.lock:
                    self.stdout_lines.append(line)
                try:
                    self.log.write(line + "\n")
                    self.log.flush()
                except ValueError:
                    pass
                continue
            with self.cond:
                kind = msg.get("type")
                if kind == "ready":
                    self.address = msg["address"]
                    self.ready.set()
                elif kind == "event":
                    self.events.append(msg)
                    self._record_event(msg)
                elif kind == "error":
                    self.error = msg.get("error")
                    self.ready.set()
                elif kind == "result":
                    self.pending[msg["command"]] = msg
                self.cond.notify_all()

    def _record_event(self, event: dict) -> None:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        with self.lock:
            self.events_log.write(json.dumps({"at": stamp, **event}, ensure_ascii=False) + "\n")
            self.events_log.flush()

    def wait_ready(self, timeout: float = 120) -> None:
        if not self.ready.wait(timeout):
            raise SystemExit(f"{self.profile}: not ready after {timeout}s; see {self.log_path}")
        if self.error:
            raise SystemExit(f"{self.profile}: {self.error}; see {self.log_path}")

    def call(self, line: str, timeout: float = 90) -> dict:
        command = line.split(" ", 1)[0]
        with self.cond:
            self.pending.pop(command, None)
        assert self.proc.stdin is not None
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                if command in self.pending:
                    return self.pending.pop(command)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SystemExit(f"{self.profile}: no result for `{line}` in {timeout}s")
                self.cond.wait(min(remaining, 0.5))
                if self.proc.poll() is not None:
                    raise SystemExit(
                        f"{self.profile}: process exited ({self.proc.returncode}) during `{line}`; "
                        f"see {self.log_path}"
                    )

    def ok(self, line: str, timeout: float = 90) -> dict:
        result = self.call(line, timeout=timeout)
        if not result.get("ok"):
            raise SystemExit(f"{line} ({self.profile}) failed: {result.get('error')}")
        return result.get("data") or {}

    def try_wait_event(self, predicate, timeout: float = 180) -> dict | None:
        """Return the first matching event, or None when ``timeout`` passes."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.cond:
                for event in self.events:
                    if predicate(event):
                        return event
                self.cond.wait(0.5)
            if self.proc.poll() is not None:
                raise SystemExit(f"{self.profile}: exited while waiting for an event")
        return None

    def wait_event(self, predicate, timeout: float = 180, what: str = "event") -> dict:
        event = self.try_wait_event(predicate, timeout)
        if event is None:
            raise SystemExit(f"{self.profile}: timed out waiting for {what}")
        return event

    def try_wait_message(
        self, convo_id: str, content: str, timeout: float = 180
    ) -> dict | None:
        return self.try_wait_event(
            lambda e: e.get("event") == "message_received"
            and e.get("convo_id") == convo_id
            and e.get("content") == content,
            timeout=timeout,
        )

    def wait_message(self, convo_id: str, content: str, timeout: float = 180) -> dict:
        event = self.try_wait_message(convo_id, content, timeout)
        if event is None:
            raise SystemExit(
                f"{self.profile}: timed out waiting for message {content!r} in {convo_id}"
            )
        return event

    def rss_kb(self) -> int:
        total = 0
        pids = [self.proc.pid]
        while pids:
            pid = pids.pop()
            try:
                with open(f"/proc/{pid}/status") as f:
                    for line in f:
                        if line.startswith("VmRSS:"):
                            total += int(line.split()[1])
            except FileNotFoundError:
                continue
            try:
                children = subprocess.run(
                    ["pgrep", "-P", str(pid)], capture_output=True, text=True
                ).stdout.split()
                pids.extend(int(c) for c in children)
            except Exception:
                pass
        return total

    def cpu_ticks(self) -> int:
        total = 0
        pids = [self.proc.pid]
        while pids:
            pid = pids.pop()
            try:
                with open(f"/proc/{pid}/stat") as f:
                    fields = f.read().rsplit(")", 1)[1].split()
                    total += int(fields[11]) + int(fields[12])
            except (FileNotFoundError, IndexError):
                continue
            try:
                children = subprocess.run(
                    ["pgrep", "-P", str(pid)], capture_output=True, text=True
                ).stdout.split()
                pids.extend(int(c) for c in children)
            except Exception:
                pass
        return total

    def close(self) -> None:
        if self.proc.poll() is None:
            try:
                assert self.proc.stdin is not None
                self.proc.stdin.write("quit\n")
                self.proc.stdin.flush()
            except Exception:
                pass
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
        self.log.close()


def start_clients(profiles: list[str], ephemeral: bool = False) -> dict[str, Client]:
    clients = {p: Client(p, ephemeral=ephemeral) for p in profiles}
    for client in clients.values():
        client.wait_ready()
    return clients


def close_clients(clients: dict[str, Client]) -> None:
    for client in clients.values():
        client.close()


def cmd_roundtrip(args: argparse.Namespace) -> None:
    wait = args.wait
    # Seconds per step, printed as one TIMING line even when a step times
    # out, so scripts/matrix.py can tabulate runs.
    timing: dict = {}
    t_start = time.monotonic()
    clients = start_clients(["alice", "bob"])
    timing["ready_s"] = round(time.monotonic() - t_start, 2)
    try:
        alice, bob = clients["alice"], clients["bob"]
        print("alice address:", alice.address)
        print("bob address:", bob.address)
        t_direct = time.monotonic()
        convo = bob.ok(f"direct {alice.address}")["convo_id"]
        print("bob direct convo:", convo)
        alice.wait_event(
            lambda e: e.get("convo_id") == convo
            and e.get("event") in ("conversation_started", "message_received"),
            timeout=wait,
            what="alice sees the invitation",
        )
        print("alice joined", convo)
        if args.pause:
            # In Edge the new filter subscription needs about a second; a
            # message sent before it is lost (docs: logos_migration §7.1).
            print(f"pause {args.pause}s before the first message")
            time.sleep(args.pause)
        timing["invite_s"] = round(time.monotonic() - t_direct, 2)
        t_hello = time.monotonic()
        bob.ok(f"send {convo} hello-from-bob")
        alice.wait_message(convo, "hello-from-bob", timeout=wait)
        timing["hello_s"] = round(time.monotonic() - t_hello, 2)
        print("alice got message")
        t_reply = time.monotonic()
        alice.ok(f"send {convo} hi-bob-got-it")
        bob.wait_message(convo, "hi-bob-got-it", timeout=wait)
        timing["reply_s"] = round(time.monotonic() - t_reply, 2)
        print("bob got reply")
        print("OK")
    finally:
        print("TIMING " + json.dumps(timing), flush=True)
        close_clients(clients)


def cmd_group(args: argparse.Namespace) -> None:
    clients = start_clients(ALL_PROFILES)
    try:
        alice, bob, carol = clients["alice"], clients["bob"], clients["carol"]
        addresses = {p: c.address for p, c in clients.items()}
        print("addresses:", json.dumps(addresses, indent=2))
        group_id = alice.ok("group Stauri Test Group Group-probe-from-probe-rs")["convo_id"]
        print("group convo:", group_id)
        alice.ok(f"add {group_id} {bob.address}")
        bob.wait_event(
            lambda e: e.get("convo_id") == group_id
            and e.get("event") in ("conversation_started", "members_changed"),
            timeout=300,
            what="bob joins the group",
        )
        print("bob joined")
        bob.ok(f"add {group_id} {carol.address}")
        carol.wait_event(
            lambda e: e.get("convo_id") == group_id
            and e.get("event") in ("conversation_started", "members_changed"),
            timeout=300,
            what="carol joins the group",
        )
        print("carol joined")

        for profile in ALL_PROFILES:
            members = clients[profile].ok(f"members {group_id}")["members"]
            if len(members) != 3:
                raise SystemExit(f"{profile}: roster is {members}, expected 3")
            print(f"{profile} members:", members)

        alice.ok(f"send {group_id} hello-group-from-alice")
        bob.wait_message(group_id, "hello-group-from-alice", timeout=180)
        carol.wait_message(group_id, "hello-group-from-alice", timeout=180)
        print("alice's group message delivered")
        bob.ok(f"send {group_id} reply-group-from-bob")
        alice.wait_message(group_id, "reply-group-from-bob", timeout=180)
        carol.wait_message(group_id, "reply-group-from-bob", timeout=180)
        print("bob's group reply delivered")
        carol.ok(f"send {group_id} hi-group-from-carol")
        alice.wait_message(group_id, "hi-group-from-carol", timeout=180)
        bob.wait_message(group_id, "hi-group-from-carol", timeout=180)
        print("carol's group message delivered")
        print("OK")
    finally:
        close_clients(clients)


def cmd_restart(args: argparse.Namespace) -> None:
    clients = start_clients(["alice", "bob"])
    alice_addr = clients["alice"].address
    bob_addr = clients["bob"].address
    convo = clients["bob"].ok(f"direct {alice_addr}")["convo_id"]
    clients["alice"].wait_event(
        lambda e: e.get("convo_id") == convo and e.get("event") == "conversation_started",
        what="alice sees the invitation",
    )
    clients["bob"].ok(f"send {convo} before-restart")
    clients["alice"].wait_message(convo, "before-restart")
    close_clients(clients)

    restarted = start_clients(["alice", "bob"])
    try:
        print("alice address after restart:", restarted["alice"].address)
        print("bob address after restart:  ", restarted["bob"].address)
        print("addresses kept:", restarted["alice"].address == alice_addr and restarted["bob"].address == bob_addr)
        for profile in ("alice", "bob"):
            print(f"{profile} list:", json.dumps(restarted[profile].ok("list"), indent=2))
        send = restarted["bob"].call(f"send {convo} after-restart")
        print("send after restart:", json.dumps(send))
        if send.get("ok"):
            restarted["alice"].wait_message(convo, "after-restart", timeout=60)
            print("message after restart delivered")
        print("OK")
    finally:
        close_clients(restarted)


def check_stored(
    client: Client,
    convo: str,
    group: str | None,
    expected: list[tuple[str, str, str, str | None]],
    alice_addr: str,
    bob_addr: str,
    stage: str,
    delivered: bool | None = None,
) -> dict:
    """Checks the probe's own store (`history`, `conversations`) for one client."""
    profile = client.profile
    messages = client.ok(f"history {convo}")["messages"]
    got = [(m["direction"], m["content"], m["message_id"]) for m in messages]
    if got != [(d, c, i) for d, c, i, _ in expected]:
        raise SystemExit(f"{profile}: {stage}: history is {got}, expected {expected}")
    for message, (direction, _, _, sender) in zip(messages, expected):
        if message["sender"] != sender:
            raise SystemExit(
                f"{profile}: {stage}: sender {message['sender']} for {message['content']!r}, expected {sender}"
            )
        if message["convo_id"] != convo or message["seq"] <= 0:
            raise SystemExit(f"{profile}: {stage}: bad row {message}")
        if direction == "sent" and delivered and not message["delivered"]:
            raise SystemExit(f"{profile}: {stage}: sent message not marked delivered")

    rows = {row["convo_id"]: row for row in client.ok("conversations")["conversations"]}
    direct = rows.get(convo)
    if direct is None:
        raise SystemExit(f"{profile}: {stage}: direct conversation is not stored")
    if (
        direct["class"] != "direct"
        or direct["protocol"] not in ("DirectV1", "GroupV1")
        or set(direct["members"]) != {alice_addr, bob_addr}
    ):
        raise SystemExit(f"{profile}: {stage}: direct row is {direct}")
    stored = [direct]
    if group is not None:
        grp = rows.get(group)
        if (
            grp is None
            or grp["class"] != "group"
            or grp["protocol"] != "GroupV3"
            or grp["title"] != "Persist"
            or grp["description"] != "persist-group-description"
            or grp["members"] != [alice_addr]
        ):
            raise SystemExit(f"{profile}: {stage}: group row is {grp}")
        stored.append(grp)
    elif len(rows) != 1:
        raise SystemExit(f"{profile}: {stage}: unexpected conversations {list(rows)}")
    # `live` depends on what libchat restored in this process; the rest must
    # be identical across the restart.
    return {
        "history": messages,
        "conversations": [
            {key: value for key, value in row.items() if key != "live"} for row in stored
        ],
    }


def cmd_persist(args: argparse.Namespace) -> None:
    """Checks the app-side store: messages and conversations survive a restart."""
    state = ROOT / "tmp" / "persist-state"
    shutil.rmtree(state, ignore_errors=True)
    clients = {p: Client(p, state=state) for p in ("alice", "bob")}
    for client in clients.values():
        client.wait_ready()
    alice, bob = clients["alice"], clients["bob"]
    try:
        alice_addr, bob_addr = alice.address, bob.address
        print("addresses:", alice_addr, bob_addr)
        convo = bob.ok(f"direct {alice.address}")["convo_id"]
        alice.wait_event(
            lambda e: e.get("convo_id") == convo and e.get("event") == "conversation_started",
            what="alice sees the invitation",
        )
        sent_bob = bob.ok(f"send {convo} persist-from-bob")["message_id"]
        alice.wait_message(convo, "persist-from-bob")
        sent_alice = alice.ok(f"send {convo} persist-from-alice")["message_id"]
        bob.wait_message(convo, "persist-from-alice")
        group = alice.ok("group Persist persist-group-description")["convo_id"]

        expected_history = {
            "alice": [
                ("received", "persist-from-bob", sent_bob, bob_addr),
                ("sent", "persist-from-alice", sent_alice, None),
            ],
            "bob": [
                ("sent", "persist-from-bob", sent_bob, None),
                ("received", "persist-from-alice", sent_alice, alice_addr),
            ],
        }
        before = {}
        for name, client in (("alice", alice), ("bob", bob)):
            delivered = client.try_wait_event(
                lambda e, sent_id=sent_alice if name == "alice" else sent_bob: e.get("event") == "message_delivered"
                and e.get("message_id") == sent_id,
                timeout=60,
            )
            print(f"{name}: delivery event for own message: {delivered is not None}")
            before[name] = check_stored(
                client,
                convo,
                group if name == "alice" else None,
                expected_history[name],
                alice_addr,
                bob_addr,
                stage="before restart",
                delivered=delivered is not None,
            )
            for row in client.ok("conversations")["conversations"]:
                if not row["live"]:
                    raise SystemExit(f"{name}: before restart: {row['convo_id']} is not live")
        print("stored before restart: OK")
    finally:
        close_clients(clients)

    restarted = {p: Client(p, state=state) for p in ("alice", "bob")}
    for client in restarted.values():
        client.wait_ready()
    try:
        alice2, bob2 = restarted["alice"], restarted["bob"]
        if alice2.address != alice_addr or bob2.address != bob_addr:
            raise SystemExit("addresses changed across restart")
        for name, client in (("alice", alice2), ("bob", bob2)):
            live = [row["convo_id"] for row in client.ok("list")["conversations"]]
            print(f"{name} list after restart:", json.dumps(live))
            after = check_stored(
                client,
                convo,
                group if name == "alice" else None,
                expected_history[name],
                alice_addr,
                bob_addr,
                stage="after restart",
            )
            if after != before[name]:
                raise SystemExit(
                    f"{name}: stored state changed across restart:\n"
                    f"before: {json.dumps(before[name], indent=2)}\n"
                    f"after:  {json.dumps(after, indent=2)}"
                )
            for row in client.ok("conversations")["conversations"]:
                if row["live"] != (row["convo_id"] in live):
                    raise SystemExit(
                        f"{name}: live={row['live']} for {row['convo_id']}, libchat lists {live}"
                    )
            print(
                f"{name} conversations after restart:",
                json.dumps(
                    [
                        {k: row[k] for k in ("convo_id", "class", "protocol", "title", "members", "live")}
                        for row in client.ok("conversations")["conversations"]
                    ]
                ),
            )
        print("stored after restart matches")
        print("OK")
    finally:
        close_clients(restarted)


def cmd_resources(args: argparse.Namespace) -> None:
    clients = start_clients(ALL_PROFILES)
    try:
        alice, bob = clients["alice"], clients["bob"]
        print("idle window: 5s")
        time.sleep(5)
        idle_kb = {p: c.rss_kb() for p, c in clients.items()}
        idle_cpu = {p: c.cpu_ticks() for p, c in clients.items()}

        convo = bob.ok(f"direct {alice.address}")["convo_id"]
        alice.wait_event(
            lambda e: e.get("convo_id") == convo and e.get("event") == "conversation_started",
            timeout=120,
            what="alice sees the direct invite for the resource test",
        )

        start = time.monotonic()
        start_cpu = {p: c.cpu_ticks() for p, c in clients.items()}
        for i in range(5):
            bob.ok(f"send {convo} resource-message-{i}")
            alice.ok(f"send {convo} resource-reply-{i}")
            time.sleep(0.5)
        for i in range(5):
            alice.wait_message(convo, f"resource-message-{i}", timeout=180)
            bob.wait_message(convo, f"resource-reply-{i}", timeout=180)
        duration = time.monotonic() - start
        active_kb = {p: c.rss_kb() for p, c in clients.items()}
        active_cpu = {p: c.cpu_ticks() for p, c in clients.items()}

        report = {
            "profiles": ALL_PROFILES,
            "workload": "5 alternating direct messages in each direction",
            "idle": {
                p: {"rss_mb": round(idle_kb[p] / 1024, 1)} for p in ALL_PROFILES
            },
            "active": {
                p: {
                    "rss_mb": round(active_kb[p] / 1024, 1),
                    "avg_cpu_percent": round(
                        (active_cpu[p] - start_cpu[p]) / CLK_TCK / duration * 100, 1
                    ),
                }
                for p in ALL_PROFILES
            },
        }
        samples_dir = ROOT / "samples"
        samples_dir.mkdir(exist_ok=True)
        (samples_dir / "resources-rs.json").write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report, indent=2))
        print("resources written: samples/resources-rs.json")
        print("OK")
    finally:
        close_clients(clients)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, func in (
        ("roundtrip", cmd_roundtrip),
        ("group", cmd_group),
        ("restart", cmd_restart),
        ("persist", cmd_persist),
        ("resources", cmd_resources),
    ):
        cmd = sub.add_parser(name)
        cmd.set_defaults(func=func)
        if name == "roundtrip":
            cmd.add_argument(
                "--pause", type=float, default=0.0,
                help="seconds between alice joining and bob's first message",
            )
            cmd.add_argument(
                "--wait", type=float, default=180.0,
                help="seconds to wait for each message or event",
            )
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
