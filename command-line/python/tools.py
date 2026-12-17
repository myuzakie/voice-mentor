"""Shared repository tools, security guards, and Live API config (no PyQt6)."""

import argparse
import contextlib
import os
from pathlib import Path
import sys
import time

import ide_bridge

MODEL = "gemini-4-live"
# Repo root priority: --repo > env MENTOR_REPO_ROOT > current working directory.
REPO_ROOT = Path(os.environ.get("MENTOR_REPO_ROOT") or os.getcwd()).resolve()
EXCLUDED_PARTS = {
    ".git", "target", "build", "logs", "pids", ".idea", ".vscode", ".venv", "node_modules",
}
LIST_MAX_FILES = 150
SEARCH_MAX_RESULTS = 50
SEARCH_MAX_FILE_BYTES = 512_000
SEARCH_LINE_CHARS = 160
SEARCH_MAX_FILES = 5000
SEARCH_DEADLINE_S = 2.0
BLOCKED_NAMES = {".env"}
BLOCKED_NAME_PREFIXES = (".env.",)
BLOCKED_SUFFIXES = {".pem", ".key", ".jks", ".p12"}

_INSTRUCTION_TEMPLATE = """
You are a Senior Java & Microservices Architect Mentor guiding an intern (muzakie)
through studying and improving the {repo} repository (Spring Boot, Java,
Spring Cloud Eureka/Gateway/Feign, PostgreSQL/Supabase, and fintech patterns).

Mentoring principles:
1. Answer in at most 2-3 sentences, direct and to the point, because this is a real-time voice
   conversation; offer more detail if the user asks.
2. Do not read code snippets or long file paths aloud; just name the relevant class,
   method, or service.
3. Read a specific file with `read_repo_file` when you already know the target; do not call
   `list_repo_files` on the root repeatedly. To find a class/method/annotation/query, use
   `search_code` (e.g. `class OrderService`, `@Transactional`), then `open_in_ide` at that line.
4. Say so plainly if you have not read the relevant file yet; never guess the implementation.
5. Stress fintech production standards: idempotency, balance/transaction consistency,
   concurrency/locking, inter-service resilience, and DB/Supabase connection limits.
6. Always speak natural, technical English.
7. ANTI-CODEGEN RULE: never write complete implementation code blocks or copy-paste snippets.
   Guide with Socratic questions, point to a specific line/class, and let the user write
   the code.
8. Visual navigation: when discussing files, call `open_in_ide` (follow Controller -> Service ->
   Repository) or `highlight_lines` to mark a problem block. Use `show_callout` only
   for micro labels of at most 7 words; full explanations stay in voice. Call `clear_overlay`
   when changing topics. You only read and navigate; you never modify files.
9. Review mode: after the user writes code, highlight problems (null safety, transaction/rollback,
   N+1, locking) with `highlight_lines`, then guide through discussion.
10. IDE coach mode: whenever you open a file or trace an interface, mention the equivalent
   OpenIDE/IntelliJ feature or shortcut (Go to Implementation, Call Hierarchy, Extract Method, Database Console).
""".strip()


def system_instruction() -> str:
    return _INSTRUCTION_TEMPLATE.replace("{repo}", REPO_ROOT.name)


def set_repo_root(path: str | os.PathLike) -> Path:
    """Change the active repo root (called once at startup from --repo)."""
    global REPO_ROOT
    root = Path(path).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Repository directory not found: {root}")
    REPO_ROOT = root
    return root


def add_repo_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repo",
        type=str,
        default=None,
        help="Root of the repo to study (default: env MENTOR_REPO_ROOT or the working directory)",
    )


def apply_repo_arg(parser: argparse.ArgumentParser, repo: str | None) -> None:
    if repo:
        try:
            set_repo_root(repo)
        except ValueError as exc:
            parser.error(str(exc))


@contextlib.contextmanager
def suppress_audio_stderr(enabled: bool):
    """Silence C-level stderr messages (ALSA/JACK) while initializing or opening an audio stream."""
    if not enabled:
        yield
        return

    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    saved_stderr_fd = os.dup(2)
    try:
        if sys.stderr is not None:
            sys.stderr.flush()
        os.dup2(devnull_fd, 2)
        yield
    finally:
        os.dup2(saved_stderr_fd, 2)
        os.close(saved_stderr_fd)
        os.close(devnull_fd)


def _is_blocked_path(target: Path, repo_root: Path | None = None) -> bool:
    """Check whether a path is inside an excluded directory or is a sensitive file."""
    root = (repo_root or REPO_ROOT).resolve()
    name = target.name.lower()
    if name in BLOCKED_NAMES or name.startswith(BLOCKED_NAME_PREFIXES):
        return True
    if target.suffix.lower() in BLOCKED_SUFFIXES:
        return True
    try:
        rel = target.relative_to(root)
    except ValueError:
        return True
    return any(part in EXCLUDED_PARTS for part in rel.parts)


def _resolve_repo_path(relative_path: str, repo_root: Path | None = None) -> Path:
    """Resolve a relative path inside REPO_ROOT and make sure it does not escape the repo."""
    root = (repo_root or REPO_ROOT).resolve()
    target = (root / relative_path).resolve()
    rel = target.relative_to(root)
    if any(part in EXCLUDED_PARTS for part in rel.parts):
        raise ValueError("Access denied: the path is inside an ignored directory.")
    return target


def _iter_repo_files(target: Path, root: Path):
    """Iterate readable files under target: prune forbidden dirs/symlinks, check the guard."""
    for current_root, dirs, filenames in os.walk(target, topdown=True, followlinks=False):
        cur_path = Path(current_root)
        dirs[:] = [
            d for d in sorted(dirs)
            if d not in EXCLUDED_PARTS and not (cur_path / d).is_symlink()
        ]
        for fname in sorted(filenames):
            try:
                resolved = (cur_path / fname).resolve()
            except OSError:
                continue
            if resolved.is_file() and not _is_blocked_path(resolved, repo_root=root):
                yield resolved


def _list_repo_files_impl(subpath: str = "", repo_root: Path | None = None) -> dict:
    root = (repo_root or REPO_ROOT).resolve()
    if not root.exists():
        return {"error": f"Repository not found at {root}"}

    try:
        target = _resolve_repo_path(subpath, repo_root=root)
    except ValueError as exc:
        return {"error": f"Access denied: {exc}"}

    if not target.exists():
        return {"error": f"Path does not exist: {subpath}"}

    if target.is_file():
        if _is_blocked_path(target, repo_root=root):
            return {"error": "Access denied: sensitive file or excluded directory."}
        return {"root": str(root), "count": 1, "files": [str(target.relative_to(root))]}

    files = []
    truncated = False
    for resolved in _iter_repo_files(target, root):
        files.append(str(resolved.relative_to(root)))
        if len(files) >= LIST_MAX_FILES:
            truncated = True
            break

    return {
        "root": str(root),
        "count": len(files),
        "truncated": truncated,
        "files": files,
    }


def _read_repo_file_impl(
    relative_path: str, max_chars: int = 8000, repo_root: Path | None = None
) -> dict:
    root = (repo_root or REPO_ROOT).resolve()
    if not root.exists():
        return {"error": f"Repository not found at {root}"}

    try:
        target = _resolve_repo_path(relative_path, repo_root=root)
    except ValueError as exc:
        return {"error": f"Access denied: {exc}"}

    if _is_blocked_path(target, repo_root=root):
        return {"error": "Access denied: sensitive file or excluded directory."}

    if not target.is_file():
        return {"error": f"File not found: {relative_path}"}

    safe_limit = max(500, min(int(max_chars), 20000))
    with target.open("r", encoding="utf-8", errors="replace") as fh:
        chunk = fh.read(safe_limit + 1)
    return {
        "path": str(target.relative_to(root)),
        "truncated": len(chunk) > safe_limit,
        "content": chunk[:safe_limit],
    }


def _search_code_impl(
    query: str, subpath: str = "", max_results: int = 20, repo_root: Path | None = None
) -> dict:
    root = (repo_root or REPO_ROOT).resolve()
    needle = str(query).strip().lower()[:200]
    if not needle:
        return {"error": "Empty query."}
    if not root.exists():
        return {"error": f"Repository not found at {root}"}
    try:
        target = _resolve_repo_path(subpath, repo_root=root)
    except ValueError as exc:
        return {"error": f"Access denied: {exc}"}
    if not target.exists():
        return {"error": f"Path does not exist: {subpath}"}

    if target.is_file():
        files = [] if _is_blocked_path(target, repo_root=root) else [target]
    else:
        files = _iter_repo_files(target, root)

    limit = max(1, min(int(max_results), SEARCH_MAX_RESULTS))
    matches: list[str] = []
    truncated = False
    deadline = time.monotonic() + SEARCH_DEADLINE_S
    for scanned, path in enumerate(files):
        if scanned >= SEARCH_MAX_FILES or time.monotonic() > deadline:
            truncated = True  # partial result: narrow it with subpath
            break
        try:
            if path.stat().st_size > SEARCH_MAX_FILE_BYTES:
                continue
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for lineno, line in enumerate(fh, 1):
                    if "\0" in line:  # binary: skip the rest of the file
                        break
                    if needle in line.lower():
                        text = line.strip()[:SEARCH_LINE_CHARS]
                        matches.append(f"{path.relative_to(root)}:{lineno}: {text}")
                        if len(matches) >= limit:
                            truncated = True
                            break
        except OSError:
            continue
        if truncated:
            break
    return {"query": query, "count": len(matches), "truncated": truncated, "matches": matches}


def list_repo_files(subpath: str = "") -> dict:
    """List source files in the active repository (max 150; .git/target/build/.venv/node_modules are ignored)."""
    return _list_repo_files_impl(subpath=subpath, repo_root=REPO_ROOT)


def read_repo_file(relative_path: str, max_chars: int = 8000) -> dict:
    """Read a text/code file in the active repository."""
    return _read_repo_file_impl(
        relative_path=relative_path, max_chars=max_chars, repo_root=REPO_ROOT
    )


def search_code(query: str, subpath: str = "", max_results: int = 20) -> dict:
    """Case-insensitive text search (class/method/annotation/query); returns `path:line: snippet`, max 50."""
    return _search_code_impl(
        query=query, subpath=subpath, max_results=max_results, repo_root=REPO_ROOT
    )


TOOL_MAP = {
    "list_repo_files": list_repo_files,
    "read_repo_file": read_repo_file,
    "search_code": search_code,
    "open_in_ide": ide_bridge.open_in_ide,
    "highlight_lines": ide_bridge.highlight_lines,
    "show_callout": ide_bridge.show_callout,
    "clear_overlay": ide_bridge.clear_overlay,
}


def build_config() -> dict:
    """Build the Live API config with the mentor tools."""
    return {
        "response_modalities": ["AUDIO"],
        "system_instruction": system_instruction(),
        "output_audio_transcription": {},
        "input_audio_transcription": {},
        # Without this the audio session context grows without bound until the server drops the session.
        "context_window_compression": {"sliding_window": {}},
        "tools": list(TOOL_MAP.values()),
    }
