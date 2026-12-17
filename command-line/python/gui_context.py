"""Qt-free GUI context logic: chip suggestions from the active repo, tool activity labels, microphone curation."""

import ast
import os
import re
from pathlib import Path

from gui_strings import STR, TOOL_ACTIVITY, TOOL_ACTIVITY_FULL

# Fixed file names (not a content scan); only their presence in the repo root is checked.
CONTEXT_FILES = (
    "pom.xml", "build.gradle", "package.json", "pyproject.toml", "requirements.txt",
    "go.mod", "Cargo.toml", "docker-compose.yml", "docker-compose.yaml", "Dockerfile", "README.md",
)


def suggest_chips(root: Path, limit: int = 3) -> list[tuple[str, str]]:
    """(label, prompt): 'Summarize architecture' + up to two context files present in the repo; the rest is generic."""
    chips = [(STR["chip_arch"], STR["chip_arch_prompt"])]
    for name in CONTEXT_FILES:
        if len(chips) >= limit:
            break
        try:
            found = (root / name).is_file()
        except OSError:
            found = False
        if found:
            chips.append((STR["chip_file"].format(name=name), STR["chip_file_prompt"].format(name=name)))
    if len(chips) < limit:
        chips.append((STR["chip_flow"], STR["chip_flow_prompt"]))
    return chips


def tool_activity(call_text: str) -> tuple[str, str]:
    """'read_repo_file({'path': 'a/pom.xml'})' -> ('Reading…', 'Reading pom.xml…')."""
    m = re.match(r"\s*(\w+)\((.*)\)\s*$", call_text, re.S)
    name = m.group(1) if m else ""
    short = TOOL_ACTIVITY.get(name, STR["detail_tool"])
    arg = ""
    if m:
        try:
            args = ast.literal_eval(m.group(2))
            first = next(iter(args.values()), "") if isinstance(args, dict) else ""
            arg = os.path.basename(str(first))[:40]
        except (ValueError, SyntaxError):
            pass
    full = TOOL_ACTIVITY_FULL.get(name, short).format(arg=arg or "file")
    return short, full


_DEFAULT_NAMES = ("default", "default source")


def _looks_raw(name: str) -> bool:
    return " " not in name and ("_" in name or "." in name)


def curate_inputs(
    devices: list[tuple[int, str]],
    known_in: dict[str, str],
    known_out: set[str],
    active: int | None,
    show_all: bool,
) -> list[tuple[int, str, str]]:
    """(idx, label, raw_name). Hide ONLY devices proven to be outputs/monitors by API data
    (sink ids from audioOutputs()); unknown ones stay with a neutral label. Duplicate defaults are merged."""
    out: list[tuple[int, str, str]] = []
    seen_default = False
    for idx, name in devices:
        if name.lower() in _DEFAULT_NAMES:
            if seen_default and idx != active:
                continue
            seen_default = True
            out.append((idx, STR["default_device"], name))
            continue
        is_output = name in known_out or (name.endswith(".monitor") and name[:-8] in known_out)
        if is_output and not show_all and idx != active:
            continue
        if name in known_in:
            label = known_in[name]
        else:
            label = STR["device_neutral"].format(idx=idx) if _looks_raw(name) else name
        out.append((idx, label, name))
    return out
