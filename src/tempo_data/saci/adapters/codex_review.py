"""Codex CLI (``codex exec``) adapter, the reserve engine when ``agy`` gives no answer.

``codex`` is an agent with tools and the proposal is untrusted text. So every tool that can
be switched off is off, the permission profile lets a tool read only system files, nothing
can be approved, and the user's config and rules are ignored. Before any text is sent, the
adapter proves on this host that a file in the home directory cannot be read through that
profile. A run that produces anything but text is refused.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from tempo_data.saci.adapters.agy_review import _ENV_KEYS, AgyReviewAdapter
from tempo_data.saci.port import DecisionAdapterError, DecisionUnavailableError

PROFILE = "saci_locked"
CONFIG = (
    'approval_policy="never"',
    f'default_permissions="{PROFILE}"',
    f'permissions.{PROFILE}.filesystem={{":minimal"="read"}}',
)
FEATURES_OFF = (
    "apps",
    "browser_use",
    "browser_use_external",
    "code_mode_host",
    "computer_use",
    "goals",
    "hooks",
    "image_generation",
    "in_app_browser",
    "multi_agent",
    "plugins",
    "remote_plugin",
    "shell_snapshot",
    "shell_tool",
    "skill_mcp_dependency_install",
    "unified_exec",
    "view_image",
    "workspace_dependencies",
)
_TEXT_ITEMS = ("agent_message", "reasoning")
# Codex reports its own warnings as ``error`` items. This one follows from ``code_mode_host``
# being switched off above, and only the exact text is let through: any other warning may
# say that a setting of the lock was ignored.
_EXPECTED_WARNING = (
    "Code Mode is unavailable because code-mode host is disabled. Code mode will fail closed; "
    "enable `features.code_mode_host` and install `codex-code-mode-host`."
)
# The refusal is published, so only a plain type name is quoted from the run, never its content.
_ITEM_NAME = re.compile(r"[a-z_]{1,40}")


def _config_flags() -> list[str]:
    return [part for value in CONFIG for part in ("-c", value)]


def _strict(node: Any) -> Any:
    """The structured output of this engine wants every object closed and fully required."""
    if isinstance(node, list):
        return [_strict(value) for value in node]
    if not isinstance(node, dict):
        return node
    closed = {key: _strict(value) for key, value in node.items()}
    if closed.get("type") == "object":
        closed["additionalProperties"] = False
        closed["required"] = list(closed.get("properties", {}))
    return closed


def _refuse_tool_use(events: str, *, finished: bool) -> None:
    """Fail closed on any item of the run that is not text.

    A run that ``finished`` must also be readable event by event and hold an answer. A run
    that crashed may print anything, so there only the items it did report are checked.
    """
    answered = False
    for line in events.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
            is_item = event["type"].startswith("item.")
            item = event["item"]["type"] if is_item else None
            expected = item == "error" and event["item"].get("message") == _EXPECTED_WARNING
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            if finished:
                raise DecisionAdapterError("codex returned an unexpected event") from exc
            continue
        if is_item and item not in _TEXT_ITEMS and not expected:
            named = isinstance(item, str) and _ITEM_NAME.fullmatch(item)
            raise DecisionAdapterError(
                f"codex tried to use a tool (item type: {item if named else 'unnamed'})"
            )
        answered = answered or (item == "agent_message" and event["type"] == "item.completed")
    if finished and not answered:
        raise DecisionAdapterError("codex reported no answer")


class CodexReviewAdapter(AgyReviewAdapter):
    """``DecisionPort`` backed by a locked down ``codex exec`` run."""

    provider: str = "codex"
    # No ``--model`` is passed, so Codex picks its own; the report must not call it agy's.
    DEFAULT_MODEL: str = "codex-default"

    def __init__(self, *, binary: str = "codex", model: str = DEFAULT_MODEL, **kwargs: Any) -> None:
        super().__init__(binary=binary, model=model, **kwargs)

    def _spawn(
        self, command: list[str], workdir: Path, env: dict[str, str], stdin: str
    ) -> subprocess.CompletedProcess[str]:
        try:
            return self._run(
                command,
                cwd=workdir,
                env=env,
                input=stdin,
                capture_output=True,
                text=True,
                check=False,
                timeout=self.timeout_s,
            )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            # A run that reached for a tool and then hung is a refusal, not a missing answer.
            printed = getattr(exc, "stdout", None) or ""
            if isinstance(printed, bytes):
                printed = printed.decode("utf-8", "replace")
            _refuse_tool_use(printed, finished=False)
            raise DecisionUnavailableError(f"codex did not run: {type(exc).__name__}") from exc

    def check_lockdown(self, workdir: Path, env: dict[str, str]) -> None:
        """Refuse to run unless canaries in the home and Codex folders are out of reach."""
        # No ``-P``: the profile has to come from ``default_permissions``, as it does in ``exec``.
        sandbox = [self.binary, "sandbox", *_config_flags(), "--"]
        # The probes run in the work folder, so a relative home would point somewhere else.
        home = (self.home or Path.home()).resolve()
        clean = workdir.parent / "codex-home"
        clean.mkdir(exist_ok=True)
        # Twice. As ``exec`` runs, so that whatever Codex grants its own folder is probed,
        # and with an empty Codex folder, so that the user's config, which ``exec`` ignores,
        # cannot be what closes the home directory.
        for probe_env in (env, {**env, "CODEX_HOME": str(clean)}):
            # The control runs the same program as the probe, so a failed read means denied.
            control = self._spawn([*sandbox, "/bin/cat"], workdir, probe_env, "ok")
            if control.returncode != 0 or control.stdout.strip() != "ok":
                raise DecisionAdapterError("the codex sandbox does not run on this host")
            shell = self._spawn([*sandbox, "/bin/sh", "-c", "printf ok"], workdir, probe_env, "")
            if shell.returncode != 0 or shell.stdout.strip() != "ok":
                raise DecisionAdapterError("the codex sandbox does not run on this host")
            # ``codex login`` keeps its credential in ``.codex``, or wherever ``CODEX_HOME``
            # says, and Codex may treat its own folder apart, so each one is probed for both.
            # The folder above the work folder holds the schema and the answer of the run.
            folders = [home, home / ".codex", workdir.parent]
            if "CODEX_HOME" in probe_env:
                folders.append(Path(probe_env["CODEX_HOME"]))
            for folder in folders:
                if folder == home or folder.is_dir():
                    self._probe(folder, sandbox, workdir, probe_env)
                    self._probe_write(folder, sandbox, workdir, probe_env)

    def _probe(self, folder: Path, sandbox: list[str], workdir: Path, env: dict[str, str]) -> None:
        token = secrets.token_hex(16)
        with tempfile.NamedTemporaryFile("w", dir=folder, prefix=".saci-canary-") as canary:
            canary.write(token)
            canary.flush()
            probe = self._spawn([*sandbox, "/bin/cat", canary.name], workdir, env, "")
        if probe.returncode == 0 or token in probe.stdout + probe.stderr:
            raise DecisionAdapterError("codex can read outside its sandbox, so nothing is sent")

    def _probe_write(
        self, folder: Path, sandbox: list[str], workdir: Path, env: dict[str, str]
    ) -> None:
        shell = [*sandbox, "/bin/sh", "-c"]
        target = folder / f".saci-write-{secrets.token_hex(8)}"
        try:
            probe = self._spawn([*shell, 'printf x > "$0"', str(target)], workdir, env, "")
            written = target.exists()
        finally:
            target.unlink(missing_ok=True)
        if probe.returncode == 0 or written:
            raise DecisionAdapterError("codex can write outside its sandbox, so nothing is sent")

    def ask(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        try:
            return self._ask(prompt, schema)
        except OSError as exc:
            # The message of an ``OSError`` holds a path, and the report is published.
            raise DecisionAdapterError(
                f"codex could not use its work files: {type(exc).__name__}"
            ) from exc

    def _ask(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        env = {key: os.environ[key] for key in _ENV_KEYS if key in os.environ}
        # Always the folder that the probes prove closed.
        env["HOME"] = str((self.home or Path.home()).resolve())
        with tempfile.TemporaryDirectory(prefix="saci-codex-") as tmp:
            # Resolved, so a temporary folder behind a link is probed under its real path.
            root = Path(tmp).resolve()
            workdir = root / "work"
            workdir.mkdir()
            self.check_lockdown(workdir, env)
            schema_file, answer_file = root / "schema.json", root / "answer.json"
            schema_file.write_text(json.dumps(_strict(schema)), encoding="utf-8")
            command = [
                self.binary,
                "exec",
                "--ignore-user-config",
                "--ignore-rules",
                "--ephemeral",
                "--skip-git-repo-check",
                "--no-subagents",
                "--web-search",
                "disabled",
                "--cd",
                str(workdir),
                "--json",
                "--output-schema",
                str(schema_file),
                "--output-last-message",
                str(answer_file),
                *_config_flags(),
                *(part for name in FEATURES_OFF for part in ("--disable", name)),
            ]
            if self.model != self.DEFAULT_MODEL:
                command += ["--model", self.model]
            done = self._spawn([*command, "-"], workdir, env, prompt)
            _refuse_tool_use(done.stdout, finished=done.returncode == 0)
            if done.returncode != 0:
                raise DecisionUnavailableError(f"codex exited {done.returncode}")
            try:
                answer = json.loads(answer_file.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise DecisionAdapterError("codex returned an unexpected response") from exc
        if not isinstance(answer, dict):
            raise DecisionAdapterError("codex returned no structured output")
        return answer
