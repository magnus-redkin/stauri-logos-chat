#!/usr/bin/env python3
"""Fetches, over IPv4, the fixed-output downloads a nix build failed on.

Why: from this machine IPv6 to the Fastly CDN (cache.nixos.org,
tarballs.nixos.org, static.rust-lang.org) connects but drops the TLS
handshake, and curl inside a nix fetchurl builder does not fall back to IPv4.
This script reads a nix build log, finds each builder that failed with
"cannot download", downloads its URL with `curl -4`, checks the hash the
derivation fixes and adds the file to the store under the same name. The
store path then equals the derivation's output, so the next build finds it
done. Nothing is trusted that the derivation did not already pin by hash.

Only flat (single-file) outputs with direct http(s) URLs are handled;
anything else is reported and left to nix.

Usage: scripts/env-ipv4-prefetch.py BUILD_LOG
       scripts/env-ipv4-prefetch.py --planned INSTALLABLE...   (before a
       build: every download `nix build --dry-run` says it would build)
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile

NIX_ENV = {**os.environ, "NIX_CONFIG": "experimental-features = nix-command flakes"}


def failed_downloads(log: str) -> dict[str, list[str]]:
    """drv path -> URLs its builder tried, for builders that could not download."""
    tried = re.findall(r"^\S+> trying (https?://\S+)", log, re.M)
    failed = re.findall(r"builder for '(/nix/store/[^']+\.drv)' failed", log)
    result = {}
    for drv in dict.fromkeys(failed):
        # fetchurl names its output after the URL basename, so the failed
        # derivation and the URLs it tried are matched by that name
        name = re.sub(r"^/nix/store/[a-z0-9]{32}-", "", drv)[: -len(".drv")]
        urls = [u for u in dict.fromkeys(tried) if u.rsplit("/", 1)[-1] == name]
        if urls:
            result[drv] = urls
    return result


def output_of(drv: str) -> dict:
    shown = json.loads(subprocess.check_output(
        ["nix", "derivation", "show", f"{drv}^*"], env=NIX_ENV, stderr=subprocess.DEVNULL))
    shown = shown.get("derivations", shown)
    return next(iter(shown.values()))["outputs"]["out"]


def planned_downloads(installables: list[str]) -> dict[str, list[str]]:
    """drv path -> URLs, for every flat download nix plans to build for INSTALLABLES.

    Uses `nix build --dry-run`, so outputs nix can substitute (and the sources
    behind them) are not fetched at all.
    """
    plan = subprocess.run(["nix", "build", "--dry-run", *installables], env=NIX_ENV,
                          capture_output=True, text=True).stderr
    drvs = re.findall(r"^\s+(/nix/store/\S+\.drv)$",
                      plan.split("will be built:", 1)[1] if "will be built:" in plan else "", re.M)
    if not drvs:
        return {}
    shown = json.loads(subprocess.check_output(
        ["nix", "derivation", "show", *(d + "^*" for d in drvs)],
        env=NIX_ENV, stderr=subprocess.DEVNULL))
    shown = shown.get("derivations", shown)
    result = {}
    for drv, info in shown.items():
        out = info.get("outputs", {}).get("out", {})
        if out.get("method") != "flat" or "hash" not in out:
            continue
        env = info.get("env", {})
        attrs = json.loads(env["__json"]) if "__json" in env else env
        urls = attrs.get("urls") or attrs.get("url") or []
        urls = urls.split() if isinstance(urls, str) else urls
        urls = [u for u in urls if u.startswith(("https://", "http://"))]
        drv = drv if drv.startswith("/") else "/nix/store/" + drv
        if urls:
            result[drv] = urls
        else:
            print(f"ipv4-prefetch: no direct URL for {drv} (mirror:// or none); left to nix")
    return result


def main() -> int:
    if sys.argv[1] == "--planned":
        downloads = planned_downloads(sys.argv[2:])
        if not downloads:
            print("ipv4-prefetch: nothing missing")
            return 0
    else:
        downloads = failed_downloads(open(sys.argv[1], errors="replace").read())
        if not downloads:
            print("ipv4-prefetch: no failed downloads in the log")
            return 1
    ok = True
    for drv, urls in downloads.items():
        out = output_of(drv)
        path = out["path"] if out["path"].startswith("/") else "/nix/store/" + out["path"]
        if os.path.exists(path):
            continue
        if out.get("method") != "flat" or out.get("hashAlgo") != "sha256":
            print(f"ipv4-prefetch: skip {drv}: {out.get('method')}/{out.get('hashAlgo')} output")
            ok = False
            continue
        name = path.split("-", 1)[1]
        with tempfile.TemporaryDirectory() as tmp:
            file = os.path.join(tmp, name)
            for url in urls:
                if subprocess.call(["curl", "-4", "-fsSL", "--retry", "5", "-o", file, url]) == 0:
                    break
            else:
                print(f"ipv4-prefetch: could not download {name}")
                ok = False
                continue
            digest = hashlib.sha256(open(file, "rb").read()).hexdigest()
            if digest != out["hash"]:
                print(f"ipv4-prefetch: hash mismatch for {name}: {digest} != {out['hash']}")
                ok = False
                continue
            added = subprocess.check_output(
                ["nix-store", "--add-fixed", "sha256", file], env=NIX_ENV, text=True).strip()
            print(f"ipv4-prefetch: {name} -> {added}")
            ok = ok and added == path
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
