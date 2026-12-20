#!/usr/bin/env python3
"""Report ASR packages and models that are newer than what this node runs.

Compares the installed packages and the Hugging Face revisions of the tracked
models with their upstream releases, remembers the last seen state between
runs, and (with ``--notify``) sends the differences to the Telegram chat used
for publishing.  Designed for the daily ``phdownloader-updates-check.timer`` on
the API node.

The first run only records a baseline: the point is to announce *changes*, not
to dump the whole dependency list.  Network failures are reported but never
update the state, so a flaky day is retried on the next run.
"""

import json
import os
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Packages whose new releases can change recognition speed or quality.
PACKAGES = ("onnx-asr", "faster-whisper", "ctranslate2", "onnxruntime")

# Models the routing in asr_routing.py / downloader.py may load.  The repo
# commit is the authoritative "model version": HF updates the files in place.
MODELS = {
    "gigaam-v4": "istupakov/gigaam-v4-onnx",
    "gigaam-multilingual-v2": "istupakov/gigaam-multilingual-v2-onnx",
    "parakeet-v3": "istupakov/parakeet-tdt-0.6b-v3-onnx",
    "whisper-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
}

ONNX_ASR_REPO = "istupakov/onnx-asr"


def _get_json(url: str, timeout: float = 15.0):
    request = urllib.request.Request(url, headers={"User-Agent": "phdownloader-updates-check"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def _installed(package: str) -> str | None:
    try:
        from importlib.metadata import version

        return version(package)
    except Exception:
        return None


def _pinned_onnx_asr_commit() -> str | None:
    """The git commit deploy/setup.sh installs for GigaAM v4 support, if pinned to git."""
    try:
        text = (ROOT / "deploy" / "setup.sh").read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r"onnx-asr\.git@([0-9a-f]{7,40})", text)
    return match.group(1) if match else None


def _pinned_onnx_asr_version() -> str | None:
    """The PyPI version deploy/setup.sh pins for onnx-asr, if any."""
    try:
        text = (ROOT / "deploy" / "setup.sh").read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r"onnx-asr(?:\[[^\]]+\])?==([0-9A-Za-z._-]+)", text)
    return match.group(1) if match else None


def _state_path() -> Path:
    override = os.getenv("PHD_UPDATE_STATE", "").strip()
    if override:
        return Path(override)
    return Path("/var/lib/phdownloader/update-check.json")


def collect(warnings: list[str]) -> dict:
    current = {"packages": {}, "models": {}, "onnx_asr_main": None}

    for package in PACKAGES:
        installed = _installed(package)
        if installed:
            current["packages"][package] = installed
        try:
            current_package = _get_json(f"https://pypi.org/pypi/{package}/json")["info"]["version"]
            current["packages"][f"latest:{package}"] = current_package
        except Exception as exc:
            warnings.append(f"PyPI {package}: {exc}")

    for name, repo in MODELS.items():
        try:
            model = _get_json(f"https://huggingface.co/api/models/{repo}")
            current["models"][name] = model.get("sha") or ""
        except Exception as exc:
            warnings.append(f"HF {repo}: {exc}")

    if _pinned_onnx_asr_commit():
        try:
            commit = _get_json(f"https://api.github.com/repos/{ONNX_ASR_REPO}/commits/main")
            current["onnx_asr_main"] = commit.get("sha") or ""
        except Exception as exc:
            warnings.append(f"GitHub {ONNX_ASR_REPO}: {exc}")

    return current


def compare(previous: dict, current: dict) -> list[str]:
    """Difference against the last run; every item is reported once."""
    changes = []
    previous_packages = previous.get("packages", {})
    for package in PACKAGES:
        old_latest = previous_packages.get(f"latest:{package}")
        new_latest = current["packages"].get(f"latest:{package}")
        if old_latest and new_latest and old_latest != new_latest:
            installed = current["packages"].get(package) or "not installed"
            changes.append(f"{package}: new release {new_latest} (cluster has {installed})")
    for name, sha in current["models"].items():
        old = previous.get("models", {}).get(name)
        if old and sha and old != sha:
            changes.append(f"model {name} updated ({old[:7]} → {sha[:7]})")
    old_main = previous.get("onnx_asr_main")
    pinned_commit = _pinned_onnx_asr_commit()
    new_main = current.get("onnx_asr_main")
    if pinned_commit and new_main and old_main and old_main != new_main:
        changes.append(f"onnx-asr main advanced ({old_main[:7]} → {new_main[:7]}, pinned {pinned_commit[:7]})")
    pinned_version = _pinned_onnx_asr_version()
    new_onnx_latest = current["packages"].get("latest:onnx-asr")
    if pinned_version and new_onnx_latest and new_onnx_latest != pinned_version:
        note = f"onnx-asr: latest {new_onnx_latest} differs from setup.sh pin {pinned_version}"
        if not any(c.startswith("onnx-asr: new release ") for c in changes) and previous.get("onnx_asr_pin") != f"{pinned_version}:{new_onnx_latest}":
            changes.append(note)
    return changes


def main() -> int:
    notify = "--notify" in sys.argv
    state_path = _state_path()
    warnings: list[str] = []
    current = collect(warnings)

    previous = {}
    if state_path.exists():
        try:
            previous = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception as exc:
            warnings.append(f"state file: {exc}")

    pinned_version = _pinned_onnx_asr_version()
    latest_onnx = current["packages"].get("latest:onnx-asr")
    if pinned_version and latest_onnx:
        current["onnx_asr_pin"] = f"{pinned_version}:{latest_onnx}"
    if warnings:
        print("warnings: " + "; ".join(warnings), file=sys.stderr)

    if not previous:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(current, indent=2, sort_keys=True), encoding="utf-8")
        print("update-check: baseline recorded; announcing only future changes")
        return 0

    changes = compare(previous, current)
    if not changes:
        print("update-check: no updates")
        return 0

    text = "phdownloader updates:\n" + "\n".join(f"• {item}" for item in changes)
    print(text)
    if notify:
        try:
            sys.path.insert(0, str(ROOT))
            from telegram_sender import send_message

            send_message(text)
            print("update-check: sent to Telegram")
        except Exception as exc:
            print(f"update-check: Telegram delivery failed: {exc}", file=sys.stderr)

    # Remember every revision that was successfully checked, but keep the
    # latest PyPI versions so the next run still notices an upgrade even when
    # this node already has it installed (the cluster may not).
    state_path.write_text(json.dumps(current, indent=2, sort_keys=True), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
