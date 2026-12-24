#!/usr/bin/env python3
"""Compatibility probe: embedded `logos-chat` client <-> official `chat_module`.

One side is `probe-rs`, which links the `logos-chat` library directly (the way
Stauri would embed it). The other side is a `logosctl` daemon running the
official `chat_module` 0.4.1 module — the same backend Logos Basecamp Chat
uses. Both join the selected preset (`logos.dev` by default) and the default
account registry.

Checks, in both directions: a direct conversation, a 1:1 message exchange and
a group (creation, invite, roster, messages).

The devnet networks are lossy from some hosts: a delivery node periodically
loses its relay mesh and a publish can fail with "Unable to send within the
delivery window" on either side. Message sends and group invitations are
therefore retried with fresh content/ids; the retries are reported so a flaky
run is still distinguishable from a protocol failure.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path

import probe
import probe_rs

ROOT = Path(__file__).resolve().parent
COMPAT_STATE = ROOT / "tmp" / "compat-state"
PRESET = "logos.dev"
MODULE_PROFILE = "moda"
STEPS = ("direct-rs2mod", "direct-mod2rs", "group-rs2mod", "group-mod2rs")

SEND_ATTEMPTS = 4
SEND_TIMEOUT = 60.0
INVITE_ATTEMPTS = 3
INVITE_TIMEOUT = 200.0


def find_convo(profile: str, convo_id: str):
    for convo in probe.call(profile, "list_conversations") or []:
        if convo.get("convo_id") == convo_id:
            return convo
    return None


def find_message(profile: str, convo_id: str, content: str):
    for message in probe.call(profile, "get_messages", convo_id) or []:
        if message.get("content") == content:
            return message
    return None


def try_wait_for(predicate, timeout: float, interval: float = 2.0):
    """Poll ``predicate`` until it returns something truthy or ``timeout`` passes."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(interval)
    return None


def send_embedded(client: probe_rs.Client, convo_id: str, prefix: str, receiver):
    """Send from the embedded client until ``receiver(text)`` returns a message."""
    last = None
    for attempt in range(1, SEND_ATTEMPTS + 1):
        text = f"{prefix}-{attempt}"
        client.ok(f"send {convo_id} {text}")
        last = receiver(text)
        if last:
            return text, last
        print(f"  embedded send {attempt}/{SEND_ATTEMPTS} not delivered: {text}")
    raise SystemExit(f"{prefix!r} not delivered from embedded after {SEND_ATTEMPTS} attempts")


def send_module(convo_id: str, prefix: str, receiver):
    """Send from the official module until ``receiver(text)`` returns a message."""
    last = None
    for attempt in range(1, SEND_ATTEMPTS + 1):
        text = f"{prefix}-{attempt}"
        probe.call(MODULE_PROFILE, "send_message", convo_id, text)
        last = receiver(text)
        if last:
            return text, last
        print(f"  module send {attempt}/{SEND_ATTEMPTS} not delivered: {text}")
    raise SystemExit(f"{prefix!r} not delivered from module after {SEND_ATTEMPTS} attempts")


def step_direct_rs2mod(client: probe_rs.Client, mod_addr: str, rs_addr: str) -> None:
    print("==> direct: embedded creates, both exchange")
    conv = client.ok(f"direct {mod_addr}")["convo_id"]
    print("convo:", conv)
    seen = try_wait_for(lambda: find_convo(MODULE_PROFILE, conv), timeout=180)
    if not seen:
        raise SystemExit("module never saw the direct invitation")
    _, msg = send_embedded(
        client,
        conv,
        "compat-rs2mod-direct",
        lambda t: try_wait_for(
            lambda: find_message(MODULE_PROFILE, conv, t),
            timeout=SEND_TIMEOUT,
        ),
    )
    assert msg.get("sender") == rs_addr, msg
    _, event = send_module(
        conv,
        "compat-mod2rs-direct",
        lambda t: client.try_wait_message(conv, t, timeout=SEND_TIMEOUT),
    )
    assert event.get("sender") == mod_addr, event
    print("direct from embedded: OK")


def step_direct_mod2rs(client: probe_rs.Client, mod_addr: str, rs_addr: str) -> None:
    print("==> direct: module creates, both exchange")
    conv = None
    for attempt in range(1, INVITE_ATTEMPTS + 1):
        conv = probe.call(MODULE_PROFILE, "create_conversation", rs_addr)
        print(f"convo (attempt {attempt}):", conv)
        event = client.try_wait_event(
            lambda e: e.get("convo_id") == conv
            and e.get("event") in ("conversation_started", "message_received"),
            timeout=90 if attempt < INVITE_ATTEMPTS else INVITE_TIMEOUT,
        )
        if event:
            break
        print(f"  module invitation {attempt}/{INVITE_ATTEMPTS} not delivered: {conv}")
    else:
        raise SystemExit("embedded never saw the module's direct invitation")
    _, event = send_module(
        conv,
        "compat-mod2rs-new",
        lambda t: client.try_wait_message(conv, t, timeout=SEND_TIMEOUT),
    )
    assert event.get("sender") == mod_addr, event
    _, msg = send_embedded(
        client,
        conv,
        "compat-rs2mod-new",
        lambda t: try_wait_for(
            lambda: find_message(MODULE_PROFILE, conv, t),
            timeout=SEND_TIMEOUT,
        ),
    )
    assert msg.get("sender") == rs_addr, msg
    print("direct from module: OK")


def step_group_rs2mod(client: probe_rs.Client, mod_addr: str, rs_addr: str) -> None:
    print("==> group: embedded creates and invites module")
    group = None
    for attempt in range(1, INVITE_ATTEMPTS + 1):
        group = client.ok("group Compat-Group-RS Embedded-side")["convo_id"]
        print(f"group (attempt {attempt}):", group)
        client.ok(f"add {group} {mod_addr}")
        joined = try_wait_for(
            lambda: find_convo(MODULE_PROFILE, group),
            timeout=180 if attempt < INVITE_ATTEMPTS else INVITE_TIMEOUT,
        )
        if joined:
            break
        print(f"  group invite {attempt}/{INVITE_ATTEMPTS} not delivered: {group}")
    else:
        raise SystemExit("module never joined the embedded's group")
    roster = try_wait_for(
        lambda: (r := set(client.ok(f"members {group}")["members"])) == {rs_addr, mod_addr} and r,
        timeout=60,
    )
    assert roster == {rs_addr, mod_addr}, roster
    members = try_wait_for(
        lambda: (m := {x["address"] for x in probe.call(MODULE_PROFILE, "list_group_members", group) or []})
        == {rs_addr, mod_addr}
        and m,
        timeout=60,
    )
    assert members == {rs_addr, mod_addr}, members
    _, msg = send_embedded(
        client,
        group,
        "compat-group-rs2mod",
        lambda t: try_wait_for(
            lambda: find_message(MODULE_PROFILE, group, t),
            timeout=SEND_TIMEOUT,
        ),
    )
    assert msg.get("sender") == rs_addr, msg
    _, event = send_module(
        group,
        "compat-group-mod2rs",
        lambda t: client.try_wait_message(group, t, timeout=SEND_TIMEOUT),
    )
    assert event.get("sender") == mod_addr, event
    print("group from embedded: OK")


def step_group_mod2rs(client: probe_rs.Client, mod_addr: str, rs_addr: str) -> None:
    print("==> group: module creates and invites embedded")
    group = None
    for attempt in range(1, INVITE_ATTEMPTS + 1):
        group = probe.call(
            MODULE_PROFILE, "create_group_conversation", "Compat-Group-Module", "Module-side"
        )
        print(f"group (attempt {attempt}):", group)
        probe.call(MODULE_PROFILE, "add_group_members", group, "json:" + json.dumps([rs_addr]))
        event = client.try_wait_event(
            lambda e: e.get("convo_id") == group
            and e.get("event") in ("conversation_started", "members_changed"),
            timeout=180 if attempt < INVITE_ATTEMPTS else INVITE_TIMEOUT,
        )
        if event:
            break
        print(f"  group invite {attempt}/{INVITE_ATTEMPTS} not delivered: {group}")
    else:
        raise SystemExit("embedded never joined the module's group")
    members = try_wait_for(
        lambda: (m := {x["address"] for x in probe.call(MODULE_PROFILE, "list_group_members", group) or []})
        == {rs_addr, mod_addr}
        and m,
        timeout=60,
    )
    assert members == {rs_addr, mod_addr}, members
    roster = try_wait_for(
        lambda: (r := set(client.ok(f"members {group}")["members"])) == {rs_addr, mod_addr} and r,
        timeout=60,
    )
    assert roster == {rs_addr, mod_addr}, roster
    _, event = send_module(
        group,
        "compat-group2-mod2rs",
        lambda t: client.try_wait_message(group, t, timeout=SEND_TIMEOUT),
    )
    assert event.get("sender") == mod_addr, event
    _, msg = send_embedded(
        client,
        group,
        "compat-group2-rs2mod",
        lambda t: try_wait_for(
            lambda: find_message(MODULE_PROFILE, group, t),
            timeout=SEND_TIMEOUT,
        ),
    )
    assert msg.get("sender") == rs_addr, msg
    print("group from module: OK")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep", action="store_true", help="keep state between runs")
    parser.add_argument("--preset", default=PRESET, help="delivery preset on both sides")
    parser.add_argument(
        "--only",
        default="",
        help="comma-separated steps: " + ",".join(STEPS),
    )
    args = parser.parse_args()
    selected = [s.strip() for s in args.only.split(",") if s.strip()]
    for step in selected:
        if step not in STEPS:
            raise SystemExit(f"unknown step: {step} (known: {', '.join(STEPS)})")
    steps = selected or list(STEPS)
    runners = {
        "direct-rs2mod": step_direct_rs2mod,
        "direct-mod2rs": step_direct_mod2rs,
        "group-rs2mod": step_group_rs2mod,
        "group-mod2rs": step_group_mod2rs,
    }

    if not args.keep:
        shutil.rmtree(COMPAT_STATE, ignore_errors=True)
    mod_state = COMPAT_STATE / "mod"
    rs_state = COMPAT_STATE / "rs"
    probe.STATE = mod_state

    client = None
    try:
        print("==> starting official chat_module daemon")
        probe.ensure_ready([MODULE_PROFILE], preset=args.preset)
        mod_addr = probe.call(MODULE_PROFILE, "get_address")
        print("module address:", mod_addr)

        print("==> starting embedded logos-chat client")
        client = probe_rs.Client(MODULE_PROFILE, preset=args.preset, state=rs_state)
        client.wait_ready()
        rs_addr = client.address
        print("embedded address:", rs_addr)

        for step in steps:
            runners[step](client, mod_addr, rs_addr)

        print("OK")
    finally:
        if client is not None:
            client.close()
        probe.stop_daemons([MODULE_PROFILE])


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
