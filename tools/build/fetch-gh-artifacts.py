#!/usr/bin/env python3
"""Download completed GitHub Actions artifacts to seed a Codemagic fallback build.

When GitHub Actions triggers Codemagic after a runner timeout/cancellation, it passes
GH_RUN_ID, GH_REPOSITORY, and MADEIRA_RUNTIME_SDK. With a read-only GitHub token
(GH_ARTIFACT_TOKEN with actions:read), this script downloads all completed native-*
and runtime-* artifacts from that run into the exact directories expected by
tools/build-ipa.sh and tools/build/runtime-components.py, then writes a shell env
file (.gh-artifacts.env) that enables reuse for restored components.

Never fails the build if credentials are missing or an artifact download fails;
any missing component is simply built from source by tools/build-ipa.sh.
"""

import argparse
import io
import json
import os
from pathlib import Path, PurePosixPath
import shlex
import sys
import urllib.error
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[2]
API_VERSION = "2022-11-28"
USER_AGENT = "madeira-ci-artifact-sync"


def api_request(url: str, token: str) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        return resp.read()


def safe_extract_zip(data: bytes, dest: Path) -> int:
    dest.mkdir(parents=True, exist_ok=True)
    count = 0
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for info in zf.infolist():
            name = info.filename
            if not name or name.endswith("/"):
                continue
            p = PurePosixPath(name)
            if p.is_absolute() or ".." in p.parts or "\\" in name:
                raise ValueError(f"unsafe zip member path: {name}")
            target = dest / Path(*p.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, open(target, "wb") as out:
                out.write(src.read())
            mode = (info.external_attr >> 16) & 0o777
            if mode:
                os.chmod(target, mode)
            count += 1
    return count


def classify_artifact(name: str, expected_sdk: str) -> tuple[str, Path, str] | None:
    if name.startswith("runtime-"):
        return ("runtime", ROOT / ".runtime-cache", "")
    for prefix, kind, dest in (
        ("native-llvm-", "llvm", ROOT / "toolchains"),
        ("native-fex-", "fex", ROOT / "FEX" / "build-ios"),
        ("native-i386-", "i386", ROOT / "app" / "Madeira" / "i386-windows"),
    ):
        if name.startswith(prefix):
            sdk = name[len(prefix):]
            if expected_sdk and sdk != expected_sdk:
                print(f"[gh-artifacts] skipping {name} (SDK {sdk} != {expected_sdk})")
                return None
            return (kind, dest, sdk)
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--env-out",
        default=str(ROOT / ".gh-artifacts.env"),
        help="Path to write shell exports for restored artifacts",
    )
    args = parser.parse_args()

    env_out = Path(args.env_out)
    if env_out.exists():
        env_out.unlink()

    run_id = os.environ.get("GH_RUN_ID", "").strip()
    if not run_id:
        print("[gh-artifacts] No GH_RUN_ID set; building all components locally.")
        return 0

    repo = os.environ.get("GH_REPOSITORY", "mugnimaestra/Madeira").strip()
    token = (
        os.environ.get("GH_ARTIFACT_TOKEN", "").strip()
        or os.environ.get("GH_TOKEN", "").strip()
        or os.environ.get("GITHUB_TOKEN", "").strip()
    )
    if not token:
        print(
            f"[gh-artifacts] GH_RUN_ID={run_id} provided, but GH_ARTIFACT_TOKEN is not set; "
            "skipping artifact reuse (add a read-only actions:read GitHub PAT as "
            "GH_ARTIFACT_TOKEN in Codemagic to enable cross-CI reuse)."
        )
        return 0

    expected_sdk = os.environ.get("MADEIRA_RUNTIME_SDK", "").strip()
    inferred_sdk = expected_sdk
    restored_runtime: list[str] = []
    restored_native: set[str] = set()

    list_url = f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100"
    try:
        payload = json.loads(api_request(list_url, token).decode("utf-8"))
    except Exception as exc:
        print(f"[gh-artifacts] WARNING: could not list artifacts for run {run_id}: {exc}")
        return 0

    artifacts = payload.get("artifacts", [])
    print(f"[gh-artifacts] Found {len(artifacts)} artifacts on {repo} run {run_id}")

    for art in artifacts:
        name = art.get("name", "")
        if art.get("expired"):
            print(f"[gh-artifacts] skipping expired artifact: {name}")
            continue
        classified = classify_artifact(name, expected_sdk)
        if not classified:
            continue
        kind, dest, sdk = classified
        dl_url = art.get("archive_download_url", "")
        if not dl_url:
            continue
        try:
            data = api_request(dl_url, token)
            n_files = safe_extract_zip(data, dest)
            print(f"[gh-artifacts] restored {name} -> {dest.relative_to(ROOT)} ({n_files} files)")
            if sdk and not inferred_sdk:
                inferred_sdk = sdk
            if kind == "runtime":
                restored_runtime.append(name.removeprefix("runtime-"))
            else:
                restored_native.add(kind)
        except Exception as exc:
            print(f"[gh-artifacts] WARNING: failed to restore {name}: {exc}")

    exports: list[str] = []
    if restored_runtime:
        exports.append("export MADEIRA_RUNTIME_REUSE=1")
        if inferred_sdk:
            exports.append(f"export MADEIRA_RUNTIME_SDK={shlex.quote(inferred_sdk)}")

    i386_dir = ROOT / "app" / "Madeira" / "i386-windows"
    if "i386" in restored_native and any(i386_dir.glob("*.dll")):
        # Enables reuse paths in tools/build-ipa.sh (i386), build-llvm-ios.sh, and build-fex-ios.sh.
        exports.append("export GITHUB_ACTIONS=true")

    if exports:
        env_out.write_text("\n".join(exports) + "\n", encoding="utf-8")
        print(
            f"[gh-artifacts] Wrote {env_out.name}: "
            f"runtime={sorted(restored_runtime)}, native={sorted(restored_native)}, "
            f"sdk={inferred_sdk or 'local'}"
        )
    else:
        print("[gh-artifacts] No reusable artifacts restored; building all components locally.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
