"""LLM CLI adapter registry for research-hub.

Provides detect_llm_cli(), invoke_llm_cli(), and _extract_first_json()
moved from auto.py so multiple modules can import without circular deps.

Built-in adapters support claude, codex, gemini, opencode, cursor, aichat.
User-configurable adapters can be added via config.json `llm_cli_adapters` key.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

from research_hub.errors import MissingExternalTool


# Built-in adapter registry. Each entry:
#   cmd:   list of args; {path} is resolved executable path; {prompt} is inline prompt
#   stdin: if True, prompt is passed via stdin; if False, prompt is in cmd (via {prompt})
#   hint:  install hint shown when CLI not found
_CODEX_DISABLED_FEATURES: tuple[str, ...] = (
    "shell_tool",
    "unified_exec",
    "shell_snapshot",
    "exec_policy",
    "apply_patch_freeform",
    "multi_agent",
    "apps",
    "plugins",
)

_NO_TOOL_BUILTIN_CLIS = frozenset({"codex", "claude"})

_BUILTIN_ADAPTERS: dict[str, dict] = {
    "claude": {
        "cmd": ["{path}", "-p"],
        "no_tool_args": ["--bare", "--strict-mcp-config", "--no-session-persistence", "--tools", ""],
        "stdin": True,
        "read_only_no_tools": True,
        "hint": "npm i -g @anthropic-ai/claude-code",
    },
    "codex": {
        "cmd": [
            "{path}",
            "exec",
            "--ignore-user-config",
            "--strict-config",
            "--sandbox",
            "read-only",
            "--ephemeral",
            "--skip-git-repo-check",
            "-c",
            'web_search="disabled"',
            *[item for feat in _CODEX_DISABLED_FEATURES for item in ("--disable", feat)],
            "-",
        ],
        "stdin": True,
        "read_only_no_tools": True,
        "hint": "npm i -g @openai/codex",
    },
    "gemini": {
        "cmd": ["{path}", "--approval-mode", "plan", "-p", "Process the prompt supplied on stdin."],
        "stdin": True,
        "read_only_no_tools": False,
        "hint": "pip install google-gemini-cli",
    },
    "opencode": {
        "cmd": ["{path}", "run"],
        "stdin": True,
        "read_only_no_tools": False,
        "hint": "npm i -g opencode",
    },
    "cursor": {
        "cmd": ["{path}", "--repl", "-p"],
        "stdin": True,
        "read_only_no_tools": False,
        "hint": "Install Cursor IDE (https://cursor.sh)",
    },
    "aichat": {
        "cmd": ["{path}"],
        "stdin": True,
        "read_only_no_tools": False,
        "hint": "https://github.com/sigoden/aichat",
    },
}

# Detection order - preferred CLIs first (retired gemini is excluded from auto-selection)
_DETECTION_ORDER = ("claude", "codex", "opencode", "aichat", "cursor")


def _patched_auto_symbol(name: str, original):
    """Return a monkeypatched research_hub.auto symbol, when present.

    Older tests and callers patched the back-compat exports on auto.py. The
    canonical implementation lives here now, but honoring those patches keeps
    the public compatibility surface intact.
    """
    auto_mod = sys.modules.get("research_hub.auto")
    if auto_mod is None:
        return None
    candidate = getattr(auto_mod, name, None)
    if candidate is None or candidate is original:
        return None
    if getattr(candidate, "_llm_cli_backcompat_wrapper", False):
        return None
    return candidate


def _load_config_adapters() -> dict:
    """Load user-defined adapters from HubConfig without causing circular imports.

    Returns empty dict on any error (config not initialized, missing key, etc.)
    so callers are always safe to call this.
    """
    try:
        from research_hub.config import get_config  # noqa: PLC0415 (lazy import avoids circular)
        cfg = get_config()
        adapters = getattr(cfg, "llm_cli_adapters", {}) or {}
        return adapters if isinstance(adapters, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _get_adapters(user_adapters: dict | None = None) -> dict[str, dict]:
    """Merge built-in adapters with optional user-defined adapters.

    When user_adapters is None (the default for most callers), adapters are
    loaded automatically from HubConfig.llm_cli_adapters so custom CLIs work
    everywhere without threading user_adapters through every call site.

    Explicit user_adapters={} suppresses config loading (tests, isolated calls).
    """
    adapters = dict(_BUILTIN_ADAPTERS)
    if user_adapters is None:
        user_adapters = _load_config_adapters()
    if user_adapters:
        adapters.update(user_adapters)
    return adapters


def _is_no_tool_capable(cli_name: str, adapter: dict) -> bool:
    if cli_name in _NO_TOOL_BUILTIN_CLIS:
        return bool(adapter.get("read_only_no_tools", True))
    return bool(adapter.get("read_only_no_tools", False))


def _resolve_cli_executable(cli_name: str) -> Optional[str]:
    """Resolve an LLM CLI executable, honoring CODEX_PATH before PATH lookup."""
    if cli_name == "codex":
        override = os.environ.get("CODEX_PATH", "").strip()
        if override:
            candidate = Path(override)
            if candidate.is_file():
                return str(candidate)
            return None
    return shutil.which(cli_name)


def _resolve_codex_launcher(resolved: str) -> list[str]:
    """Resolve Windows Codex npm shims directly to node + codex.js so arguments never pass through cmd.exe."""
    path = Path(resolved)
    if sys.platform == "win32" and path.suffix.lower() in {".cmd", ".ps1", ".bat"}:
        script = path.parent / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        node = shutil.which("node")
        if not node or not script.is_file():
            raise RuntimeError("Unsupported Codex launcher shim; install the official CLI")
        return [node, str(script)]
    return [resolved]


def verify_llm_cli_no_tools(cli_name: str) -> bool:
    """Return True iff cli_name is a built-in CLI whose no-tool isolation profile verifies."""
    adapter = _BUILTIN_ADAPTERS.get(cli_name)
    if not adapter or not _is_no_tool_capable(cli_name, adapter):
        return False
    resolved = _resolve_cli_executable(cli_name)
    if not resolved:
        return False
    try:
        if cli_name == "codex":
            _verify_codex_no_tools(resolved)
        elif cli_name == "claude":
            _verify_claude_no_tools(resolved)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return False
    return True


def _verify_codex_no_tools(resolved: str) -> None:
    launcher = _resolve_codex_launcher(resolved)
    help_proc = subprocess.run(
        [*launcher, "exec", "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15.0,
    )
    required_flags = ("--ignore-user-config", "--strict-config", "--sandbox", "--ephemeral")
    if help_proc.returncode != 0 or any(flag not in help_proc.stdout for flag in required_flags):
        raise RuntimeError("Codex CLI does not support verified no-tool isolation flags")
    feat_proc = subprocess.run(
        [*launcher, "features", "list"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15.0,
    )
    feat_names = {line.split()[0] for line in feat_proc.stdout.splitlines() if line.split()}
    if feat_proc.returncode != 0 or not set(_CODEX_DISABLED_FEATURES).issubset(feat_names):
        raise RuntimeError("Codex CLI does not support disabling all required execution features")


def _verify_claude_no_tools(resolved: str) -> None:
    help_proc = subprocess.run(
        [resolved, "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15.0,
    )
    required_flags = ("--bare", "--strict-mcp-config", "--no-session-persistence", "--tools")
    if help_proc.returncode != 0 or any(flag not in help_proc.stdout for flag in required_flags):
        raise RuntimeError("Claude CLI does not support verified no-tool isolation flags")


def detect_llm_cli(
    user_adapters: dict | None = None,
    *,
    no_tools: bool = False,
) -> Optional[str]:
    """Return the first LLM CLI found on PATH, or None.

    Detection order: claude -> codex -> opencode -> aichat -> cursor,
    then any additional user-defined adapters.

    user_adapters: optional dict from config.json llm_cli_adapters (same schema
    as _BUILTIN_ADAPTERS entries). Pass None to use built-ins only.
    When no_tools=True, skips adapters without a verified no-tool read-only profile.
    """
    patched = _patched_auto_symbol("detect_llm_cli", detect_llm_cli)
    if patched is not None:
        if no_tools:
            import inspect as _inspect

            _sig = _inspect.signature(patched)
            if "no_tools" in _sig.parameters or any(
                p.kind == _inspect.Parameter.VAR_KEYWORD for p in _sig.parameters.values()
            ):
                return patched(no_tools=True)
        return patched()

    adapters = dict(_BUILTIN_ADAPTERS) if no_tools else _get_adapters(user_adapters)
    # Check built-in order first (excluding retired built-ins like gemini), then user-defined keys
    detection_order = list(_DETECTION_ORDER) + [
        k for k in adapters if k not in _DETECTION_ORDER and k not in _BUILTIN_ADAPTERS
    ]
    for name in detection_order:
        adapter = adapters.get(name)
        if not adapter:
            continue
        if no_tools and not _is_no_tool_capable(name, adapter):
            continue
        resolved = _resolve_cli_executable(name)
        if not resolved:
            continue
        if no_tools:
            try:
                if name == "codex":
                    _verify_codex_no_tools(resolved)
                elif name == "claude":
                    _verify_claude_no_tools(resolved)
            except (RuntimeError, OSError, subprocess.SubprocessError):
                continue
        return name
    return None


def invoke_llm_cli(
    cli_name: str,
    prompt: str,
    timeout_sec: float = 180.0,
    user_adapters: dict | None = None,
    no_tools: bool = False,
) -> str:
    """Invoke the named LLM CLI with prompt, return stdout.

    Uses the adapter registry to determine invocation pattern:
    - If adapter.stdin=True: prompt passed via stdin
    - If adapter.stdin=False: {prompt} placeholder in cmd is replaced with prompt

    v0.50.1 behaviour preserved: resolve full path via shutil.which() so
    Windows npm .cmd shims are found (subprocess needs PATHEXT-extended paths).
    """
    patched = _patched_auto_symbol("_invoke_llm_cli", invoke_llm_cli)
    if patched is not None:
        if no_tools:
            import inspect as _inspect

            _sig = _inspect.signature(patched)
            if "no_tools" in _sig.parameters or any(
                p.kind == _inspect.Parameter.VAR_KEYWORD for p in _sig.parameters.values()
            ):
                return patched(cli_name, prompt, no_tools=True)
        return patched(cli_name, prompt)

    adapters = dict(_BUILTIN_ADAPTERS) if no_tools else _get_adapters(user_adapters)
    adapter = adapters.get(cli_name)
    if adapter is None:
        raise ValueError(
            f"Unknown LLM CLI '{cli_name}'. Known: {list(adapters)}"
        )
    if no_tools and not _is_no_tool_capable(cli_name, adapter):
        raise RuntimeError(
            f"LLM CLI '{cli_name}' lacks a verified no-tool read-only profile for untrusted prompts"
        )

    resolved = _resolve_cli_executable(cli_name)
    if not resolved:
        raise MissingExternalTool(
            cli_name,
            install_hint=adapter.get("hint", f"Install {cli_name} and add it to PATH"),
        )
    if no_tools and cli_name == "codex":
        _verify_codex_no_tools(resolved)
    elif no_tools and cli_name == "claude":
        _verify_claude_no_tools(resolved)

    use_stdin = adapter.get("stdin", True)
    extra_no_tool = list(adapter.get("no_tool_args") or []) if no_tools else []
    raw_cmd = list(adapter["cmd"]) + extra_no_tool
    launcher = _resolve_codex_launcher(resolved) if cli_name == "codex" else [resolved]
    cmd: list[str] = []
    for arg in raw_cmd:
        if arg == "{path}":
            cmd.extend(launcher)
        elif arg == "{prompt}":
            cmd.append(prompt)
        else:
            cmd.append(arg)
    stdin_input = prompt if use_stdin else None

    try:
        if no_tools or cli_name == "codex":
            import tempfile

            with tempfile.TemporaryDirectory(prefix="research-hub-llm-", ignore_cleanup_errors=True) as isolated_cwd:
                proc = subprocess.run(
                    cmd,
                    input=stdin_input,
                    cwd=isolated_cwd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_sec,
                )
        else:
            proc = subprocess.run(
                cmd,
                input=stdin_input,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
            )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{cli_name} timed out after {timeout_sec}s") from None
    if proc.returncode != 0:
        raise RuntimeError(
            f"{cli_name} exited {proc.returncode}: {proc.stderr.strip()[:300]}"
        )
    return proc.stdout


# ---------------------------------------------------------------------------
# Back-compat aliases - old callers used _invoke_llm_cli (private name)
# ---------------------------------------------------------------------------
_invoke_llm_cli = invoke_llm_cli  # noqa: N816 (keep old name for any lingering internal refs)


def _extract_first_json(text: str) -> Optional[dict]:
    """Find the first valid JSON object in `text`, ignoring code fences and prose."""
    patched = _patched_auto_symbol("_extract_first_json", _extract_first_json)
    if patched is not None:
        return patched(text)

    if not text:
        return None
    fence_starts = [i for i in range(len(text)) if text.startswith("```", i)]
    candidates: list[str] = []
    for i in range(0, len(fence_starts) - 1, 2):
        start = fence_starts[i]
        end = fence_starts[i + 1]
        block = text[start + 3 : end]
        if block.lstrip().lower().startswith("json"):
            block = block.split("\n", 1)[1] if "\n" in block else ""
        candidates.append(block)
    candidates.append(text)
    for c in candidates:
        c = c.strip()
        first_brace = c.find("{")
        last_brace = c.rfind("}")
        if first_brace == -1 or last_brace == -1 or last_brace <= first_brace:
            continue
        try:
            return json.loads(c[first_brace : last_brace + 1])
        except json.JSONDecodeError:
            continue
    return None
