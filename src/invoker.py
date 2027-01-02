"""Pluggable agent invocation.

The gateway does not assume any particular agent runtime. An **executor**
turns an ``(agent_id, prompt, context)`` triple into a process invocation.
Two executors ship in the box:

``subprocess`` (default)
    Renders a configurable command template and runs it as an async
    subprocess. The template is supplied via ``A2A_INVOKER_TEMPLATE``.

``echo``
    Returns the rendered prompt without executing anything. Useful for
    smoke-testing the gateway (auth, rate limiting, registry, MCP bridge)
    without provisioning a real agent runtime.

Select the executor with ``A2A_INVOKER_EXECUTOR``.

Command template
----------------
``A2A_INVOKER_TEMPLATE`` is a shell-style command line, parsed with
``shlex.split``, containing zero or more of these placeholders:

    ``{agent_id}``  the agent id as registered in ``capabilities.yaml``
    ``{prompt}``    the full prompt (context prepended when supplied)
    ``{context}``   the context alone, empty string when not supplied

Placeholders are substituted **after** the template is split into argv, so
a value containing spaces or quotes stays a single argument and can never
inject additional arguments. Substitution is single-pass, so a prompt that
itself contains ``{context}`` is passed through literally. The rendered
command is executed directly (``create_subprocess_exec``) — never through a
shell.

If the prompt is passed positionally, end your flags with ``--`` so a prompt
beginning with a dash is not parsed as an option by the target program::

    A2A_INVOKER_TEMPLATE='my-agent-cli --name {agent_id} -- {prompt}'

Example — a CLI that takes the agent name and prompt as flags::

    A2A_INVOKER_TEMPLATE='my-agent-cli --name {agent_id} --prompt {prompt}'

Example — a local HTTP shim::

    A2A_INVOKER_TEMPLATE='curl -sf -X POST http://localhost:9000/run/{agent_id} --data-binary @-'

The shim template omits ``{prompt}`` on purpose, so the prompt arrives on
stdin. Never put ``{prompt}`` after curl's ``-d``/``--data``: a prompt that
starts with ``@`` would make curl read and send that local file.

If ``{prompt}`` is absent from the template the prompt is written to the
command's stdin instead, so line-oriented tools work without modification.

Child environment and working directory
---------------------------------------
The agent process never receives the gateway's own secrets: every name in
:data:`GATEWAY_SECRET_ENV` is removed from its environment. Everything else
(``PATH``, ``HOME``, locale, the agent runtime's own credentials) is passed
through unchanged.

``A2A_INVOKER_CWD`` sets the child's working directory. When it is unset and
the gateway's own working directory holds its env file (a ``.env`` there, or
the file ``A2A_GATEWAY_ENV_FILE`` names), the child starts in the user's home
directory instead, so an agent asked to read the env file in its working
directory does not find the key file.

See ``examples/`` for ready-made configurations.
"""

from __future__ import annotations

import asyncio
import inspect
import math
import os
import shlex
import uuid
from dataclasses import dataclass
from typing import Optional

from .log_safety import get_logger
from . import authz
from .text_safety import class_name, encodes_as_utf8

# One-line records: see src/log_safety.py.
logger = get_logger(__name__)

DEFAULT_TIMEOUT_SECONDS = 300

#: Environment variables that belong to the gateway and must never reach an
#: agent process. API_KEYS and ELEVATED_API_KEYS define who may call which
#: agent, so an agent that could print them would hand a standard-key caller
#: the elevated keys. The audit token authenticates the gateway to its sink.
#: A2A_GATEWAY_ENV_FILE is the path of the file those values are loaded from.
GATEWAY_SECRET_ENV = (
    "API_KEYS",
    "ELEVATED_API_KEYS",
    "A2A_AUDIT_EVENT_ROUTER_TOKEN",
    "A2A_GATEWAY_ENV_FILE",
    # The gateway's credential for the AAB control plane (src/authz.py).
    "AAB_PEP_TOKEN",
)


class InvokerConfigError(RuntimeError):
    """Raised when the invoker is not configured well enough to run."""


def child_env() -> dict[str, str]:
    """The environment for an agent process: ours, minus GATEWAY_SECRET_ENV.

    When AAB authorized this invoke, the agent also receives the delegation
    chain it acts under (``AAB_DELEGATION_CHAIN``), so its own calls are
    bounded by its caller's authority. A chain value inherited from the
    gateway's own environment is never passed on.
    """
    env = {k: v for k, v in os.environ.items() if k not in GATEWAY_SECRET_ENV and k != authz.CHAIN_ENV}
    env.update(authz.child_chain_env())
    return env


def _same_dir(a: str, b: str) -> bool:
    try:
        return os.path.realpath(a) == os.path.realpath(b)
    except (OSError, ValueError):
        return False


def child_cwd() -> Optional[str]:
    """The working directory for an agent process, or None to inherit ours.

    Raises:
        InvokerConfigError: if A2A_INVOKER_CWD is set but is not a directory,
            or the gateway's directory holds its env file and there is no
            home directory to use instead.
    """
    configured = os.environ.get("A2A_INVOKER_CWD", "").strip()
    if configured:
        path = os.path.expanduser(configured)
        if not os.path.isdir(path):
            raise InvokerConfigError("A2A_INVOKER_CWD is not a directory.")
        return path
    here = os.getcwd()
    env_file = os.environ.get("A2A_GATEWAY_ENV_FILE", "").strip()
    holds_env_file = os.path.exists(os.path.join(here, ".env")) or (
        bool(env_file) and _same_dir(os.path.dirname(os.path.abspath(env_file)), here)
    )
    if not holds_env_file:
        return None
    home = os.path.expanduser("~")
    if not os.path.isdir(home) or _same_dir(home, here):
        raise InvokerConfigError(
            "The gateway's working directory holds its env file and no other "
            "directory is available for the agent. Set A2A_INVOKER_CWD."
        )
    return home


@dataclass
class InvocationResult:
    """Result of an agent invocation."""

    success: bool
    output: Optional[str] = None
    error: Optional[str] = None
    return_code: Optional[int] = None


#: ``return_code`` must lie in this range (a signed 64-bit integer). An exact
#: int of more than 4300 digits cannot be written as JSON text under Python's
#: default limit, so the closing audit event that carried it was dropped.
RETURN_CODE_MIN = -(2**63)
RETURN_CODE_MAX = 2**63 - 1


class BadResult(TypeError):
    """What :func:`checked_result` raises for a result the gateway cannot use.

    ``detail`` completes "executor ... " in a log line; it names types only,
    never a value.
    """

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def checked_result(result: object) -> InvocationResult:
    """A plain :class:`InvocationResult` copied from an executor's ``result``.

    An executor is operator code, and so is the object it returns: a subclass
    can make any field a property that answers one way on the first read and
    raises (or answers differently) on the next. Each field is therefore read
    exactly once, here, and checked: ``success`` a bool, ``output`` and
    ``error`` text (or None) that encodes as UTF-8, ``return_code`` a plain int
    (not a bool or another int subclass) from :data:`RETURN_CODE_MIN` to
    :data:`RETURN_CODE_MAX`, or None. The copy has no properties, so every later read gives the
    checked value. Raises :class:`BadResult` for a wrong type or text; whatever
    a field read raises is raised unchanged. Both go to the caller's handlers,
    which end the invocation failed.
    """
    if not issubclass(type(result), InvocationResult):
        raise BadResult(f"returned {class_name(result)}, not an InvocationResult")
    success = result.success
    output = result.output
    error = result.error
    return_code = result.return_code
    values = {"success": success, "output": output, "error": error, "return_code": return_code}
    bad = [f for f in ("output", "error") if values[f] is not None and not issubclass(type(values[f]), str)]
    if type(success) is not bool:
        bad.append("success")
    if return_code is not None and (
        type(return_code) is not int or not RETURN_CODE_MIN <= return_code <= RETURN_CODE_MAX
    ):
        # NaN, an object, or an int too long to write as text made the closing
        # audit event unencodable (it was never sent); a bool made it wrong.
        # The comparison never converts the int to text.
        bad.append("return_code")
    if bad:
        names = ", ".join(class_name(values[f]) for f in bad)
        raise BadResult(f"returned a wrongly typed {'/'.join(bad)} ({names})")
    # A str subclass: keep the plain characters only.
    output = None if output is None else str.__str__(output)
    error = None if error is None else str.__str__(error)
    unencodable = [f for f, v in (("output", output), ("error", error)) if v is not None and not encodes_as_utf8(v)]
    if unencodable:
        raise BadResult(f"returned a {'/'.join(unencodable)} that is not valid UTF-8")
    return InvocationResult(success=success, output=output, error=error, return_code=return_code)


def _timeout_seconds() -> int:
    raw = os.environ.get("A2A_INVOKER_TIMEOUT_S", str(DEFAULT_TIMEOUT_SECONDS))
    try:
        number = float(raw)
        # inf, -inf and 1e400 parse as floats but int() raises OverflowError,
        # which failed every subprocess invocation.
        if not math.isfinite(number):
            raise ValueError(raw)
        value = int(number)
    except (TypeError, ValueError):
        logger.warning(
            "A2A_INVOKER_TIMEOUT_S=%r is not a finite number; using %ds",
            raw,
            DEFAULT_TIMEOUT_SECONDS,
        )
        return DEFAULT_TIMEOUT_SECONDS
    if value <= 0:
        logger.warning(
            "A2A_INVOKER_TIMEOUT_S=%r must be positive; using %ds",
            raw,
            DEFAULT_TIMEOUT_SECONDS,
        )
        return DEFAULT_TIMEOUT_SECONDS
    return value


def build_command(
    template: str,
    agent_id: str,
    prompt: str,
    context: Optional[str] = None,
) -> list[str]:
    """Render ``template`` into an argv list.

    The template is tokenised first, then each token has its placeholders
    substituted. Substituted values therefore never split into extra argv
    entries regardless of the characters they contain.

    Raises:
        InvokerConfigError: if the template is empty or unparseable.
    """
    if not template or not template.strip():
        raise InvokerConfigError(
            "A2A_INVOKER_TEMPLATE is not set. Set it to the command that runs "
            "your agent, e.g. 'my-agent-cli --name {agent_id} --prompt {prompt}'."
        )

    try:
        tokens = shlex.split(template)
    except ValueError as exc:
        raise InvokerConfigError(
            f"A2A_INVOKER_TEMPLATE is not a valid command line: {exc}"
        ) from exc

    if not tokens:
        raise InvokerConfigError("A2A_INVOKER_TEMPLATE produced an empty command.")

    substitutions = {
        "agent_id": agent_id,
        "prompt": prompt,
        "context": context or "",
    }

    # Single-pass substitution. Scanning each token once means a substituted
    # value is never itself rescanned, so a prompt containing the literal text
    # "{context}" is passed through untouched instead of being expanded.
    argv: list[str] = []
    for token in tokens:
        out: list[str] = []
        i = 0
        while i < len(token):
            if token[i] == "{":
                end = token.find("}", i)
                if end != -1:
                    name = token[i + 1 : end]
                    if name in substitutions:
                        out.append(substitutions[name])
                        i = end + 1
                        continue
            out.append(token[i])
            i += 1
        argv.append("".join(out))
    return argv


def template_uses_prompt(template: str) -> bool:
    """Whether ``template`` places the prompt on the command line."""
    return "{prompt}" in template


#: How long to wait for a killed command to be reaped before moving on.
_REAP_TIMEOUT_S = 5

#: Commands that have not been waited for yet, for the shutdown.
_running: set[asyncio.subprocess.Process] = set()


def _kill(proc: asyncio.subprocess.Process) -> None:
    """Kill the command, not what it started. Does nothing once it was reaped."""
    try:
        proc.kill()
    except ProcessLookupError:
        pass


def kill_running_commands() -> None:
    """For the end of the app: uvicorn can exit before a cancelled task runs again."""
    for proc in list(_running):
        logger.warning("gateway stops: killing command (pid %d)", proc.pid)
        _kill(proc)


async def _kill_and_reap(proc: asyncio.subprocess.Process) -> None:
    _kill(proc)
    try:
        # Bounded: a process the command started can still hold the pipes open.
        await asyncio.wait_for(proc.wait(), timeout=_REAP_TIMEOUT_S)
    except asyncio.TimeoutError:
        logger.warning("command (pid %d) was killed but not reaped in time", proc.pid)


async def _invoke_subprocess(
    agent_id: str,
    full_prompt: str,
    context: Optional[str],
    bare_prompt: Optional[str] = None,
) -> InvocationResult:
    template = os.environ.get("A2A_INVOKER_TEMPLATE", "")
    timeout = _timeout_seconds()

    # When the template takes {context} separately, pass the bare prompt so the
    # context is not delivered twice.
    if "{context}" in template and bare_prompt is not None:
        prompt_arg = bare_prompt
    else:
        prompt_arg = full_prompt

    try:
        cmd = build_command(template, agent_id, prompt_arg, context)
        cwd = child_cwd()
    except InvokerConfigError as exc:
        logger.error("invoker misconfigured: %s", exc)
        return InvocationResult(success=False, error=str(exc), return_code=-1)

    # When the template has no {prompt} placeholder, feed the prompt on stdin
    # so line-oriented tools work unmodified.
    stdin_payload: Optional[bytes] = None
    if not template_uses_prompt(template):
        stdin_payload = prompt_arg.encode("utf-8")

    logger.info("Invoking agent %s via %s (timeout %ds)", agent_id, cmd[0], timeout)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            # Never inherit the server's stdin: a child that reads it would
            # block forever waiting on input that will never arrive.
            stdin=(
                asyncio.subprocess.PIPE
                if stdin_payload is not None
                else asyncio.subprocess.DEVNULL
            ),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # The gateway's keys stay in the gateway: see GATEWAY_SECRET_ENV.
            env=child_env(),
            cwd=cwd,
            # No session or group of its own: Ctrl-C and a signal to the gateway's
            # process group must reach the command too.
        )
        _running.add(proc)

        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(input=stdin_payload),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            await _kill_and_reap(proc)
            logger.error("Agent %s timed out after %ds", agent_id, timeout)
            return InvocationResult(
                success=False,
                error=f"Agent invocation timed out after {timeout}s",
                return_code=-1,
            )
        except BaseException:
            # Cancelled (for example a gateway shutdown): the work stops too.
            await _kill_and_reap(proc)
            raise
        finally:
            _running.discard(proc)

        stdout_text = stdout.decode("utf-8", errors="replace").strip() if stdout else ""
        stderr_text = stderr.decode("utf-8", errors="replace").strip() if stderr else ""

        if proc.returncode == 0:
            logger.info("Agent %s completed successfully", agent_id)
            return InvocationResult(success=True, output=stdout_text, return_code=0)

        # The command's stderr can carry paths, upstream errors and other
        # internals, and the result's error reaches the caller (REST job, MCP
        # content). Return a reference id; the stderr stays in the gateway log.
        error_id = uuid.uuid4().hex
        logger.error(
            "Agent %s failed (rc=%s) (reference %s): %s",
            agent_id,
            proc.returncode,
            error_id,
            stderr_text,
        )
        return InvocationResult(
            success=False,
            output=stdout_text or None,
            error=(
                f"agent exited with code {proc.returncode} (reference {error_id}); "
                "the detail is in the gateway log"
            ),
            return_code=proc.returncode,
        )

    except FileNotFoundError:
        logger.error("invoker command not found: %s", cmd[0])
        return InvocationResult(
            success=False,
            error=(
                f"Invoker command '{cmd[0]}' not found in PATH. Check "
                "A2A_INVOKER_TEMPLATE and ensure the executable is installed."
            ),
            return_code=-1,
        )
    except PermissionError:
        logger.error("invoker command not executable: %s", cmd[0])
        return InvocationResult(
            success=False,
            error=f"Invoker command '{cmd[0]}' is not executable.",
            return_code=-1,
        )
    except Exception as exc:  # noqa: BLE001 — surface any runtime failure as a result
        # The exception text can carry paths and other internals, and the
        # result's error reaches the caller (REST job, MCP content). Return a
        # reference id; the detail stays in the gateway log.
        error_id = uuid.uuid4().hex
        logger.error(
            "Unexpected error invoking agent %s (reference %s): %r",
            agent_id,
            error_id,
            exc,
        )
        return InvocationResult(
            success=False,
            error=f"agent invocation failed (reference {error_id}); the detail is in the gateway log",
            return_code=-1,
        )


async def _invoke_echo(
    agent_id: str,
    full_prompt: str,
    _context: Optional[str],
    _bare_prompt: Optional[str] = None,
) -> InvocationResult:
    """No-op executor that echoes what would have been sent."""
    logger.info("echo executor: agent=%s prompt_len=%d", agent_id, len(full_prompt))
    return InvocationResult(
        success=True,
        output=f"[echo executor] agent={agent_id}\n{full_prompt}",
        return_code=0,
    )


#: Executor name -> coroutine. Extend this map to register your own executor.
EXECUTORS = {
    "subprocess": _invoke_subprocess,
    "echo": _invoke_echo,
}

DEFAULT_EXECUTOR = "subprocess"


def _selected_executor_name() -> str:
    name = os.environ.get("A2A_INVOKER_EXECUTOR", DEFAULT_EXECUTOR).strip()
    return name or DEFAULT_EXECUTOR


def _accepts_bare_prompt(executor) -> bool:
    """Whether ``executor`` takes the optional 4th (bare prompt) argument."""
    try:
        params = inspect.signature(executor).parameters
    except (TypeError, ValueError):  # builtins / C callables
        return False
    if any(
        p.kind is inspect.Parameter.VAR_POSITIONAL for p in params.values()
    ):
        return True
    positional = [
        p
        for p in params.values()
        if p.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        )
    ]
    return len(positional) >= 4


async def invoke_agent(
    agent_id: str,
    prompt: str,
    context: Optional[str] = None,
) -> InvocationResult:
    """Invoke an agent through the configured executor.

    Args:
        agent_id: Agent identifier as registered in ``capabilities.yaml``.
        prompt: The prompt to send to the agent.
        context: Optional additional context prepended to the prompt.

    Returns:
        InvocationResult with the executor's stdout captured as output.
    """
    full_prompt = prompt
    if context:
        full_prompt = f"Context:\n{context}\n\nTask:\n{prompt}"

    name = _selected_executor_name()
    executor = EXECUTORS.get(name)
    if executor is None:
        known = ", ".join(sorted(EXECUTORS))
        logger.error("unknown executor %r (known: %s)", name, known)
        return InvocationResult(
            success=False,
            error=f"Unknown A2A_INVOKER_EXECUTOR '{name}'. Known executors: {known}.",
            return_code=-1,
        )

    # Executors may accept an optional 4th argument (the prompt without the
    # context prefix). Custom 3-argument executors keep working unchanged.
    # Arity is inspected rather than caught, so a genuine TypeError raised
    # inside an executor still propagates.
    if _accepts_bare_prompt(executor):
        result = await executor(agent_id, full_prompt, context, prompt)
    else:
        result = await executor(agent_id, full_prompt, context)
    try:
        return checked_result(result)
    except BadResult as exc:
        # A custom executor that returns None (or a dict, or text), a non-text
        # output, a success that is not a bool or a return_code that is not an
        # int, or text that cannot be encoded: each completed the REST job but
        # made every poll of it, or the MCP answer, or the closing audit
        # event, fail. Turn it into a failure with a reference id.
        error_id = uuid.uuid4().hex
        logger.error(
            "executor %r for agent %s %s (reference %s)", name, agent_id, exc.detail, error_id
        )
        return InvocationResult(
            success=False,
            error=f"agent invocation failed (reference {error_id}); the detail is in the gateway log",
            return_code=-1,
        )
