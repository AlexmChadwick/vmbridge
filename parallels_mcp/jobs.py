"""Long-running guest commands that outlive a single tool call.

``vm_run`` waits for its command; builds, servers, test suites and installers
often should not. A job is started detached inside the guest (``nohup`` in its own
session on Linux/macOS, a hidden PowerShell process on Windows), writes its combined output
and exit status to a per-job folder in the guest, and is polled later. Jobs keep
running if the agent disconnects, and survive until the guest reboots.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import secrets
import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from .files import GuestFileService
from .guest import TOOLS_INSTALLING_MESSAGE, GuestService, isolation_before_tools_hint_for, ps_quote, shell_argv
from .limits import FOREGROUND_LIMIT_S, HANDOFF_AFTER_S, JOB_LIST_BUDGET_S
from .paths import jobs_dir, write_private
from .prl import PrlTimeoutError


class JobError(RuntimeError):
    """A background job operation failed."""


class JobStartTimeout(JobError):
    """The guest did not answer before the foreground call's time limit."""

    def __init__(self, message: str, info: JobInfo) -> None:
        super().__init__(message)
        self.info = info


class JobInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    vm: str
    uuid: str
    command: str
    started_at: str
    guest_dir: str
    pid: int | None = None
    ran_as: str | None = None
    state: str | None = None
    state_reason: str | None = None
    # The guest folder is still there. vm_job_prune retries the delete and only
    # drops this Mac record after that succeeds.
    cleanup_pending: bool = False


class JobStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    vm: str
    command: str
    state: Literal["running", "exited", "unknown"]
    exit_code: int | None = None
    output: str
    output_offset: int
    next_offset: int
    output_size: int
    more: bool
    started_at: str | None = None
    reason: str | None = None
    # The command finished, but its output file could not be read.
    output_unreadable: bool = False


# The guest exec keeps the last 8,000 characters. The marker has to sit after a
# short tail, or a fast command that prints more than that loses the marker and
# the Mac never sees the result.
_INLINE_TAIL = 7000

# Output first, then the marker and the exit code. Do not delete the folder here:
# the Mac deletes it only after this text parses, and keeps it when the tail was cut.
_EMIT_INLINE = r"""
bytes=$(wc -c < "$d/out" | tr -d '[:space:]')
flag=0
if [ "${bytes:-0}" -gt 7000 ]; then
  flag=1
  tail -c 7000 "$d/out"
else
  cat "$d/out"
fi
printf '\nPMCP_INLINE\n'
tr -d ' \n\r' < "$d/exit"
printf '\n%s\nPMCP_END\n' "$flag"
"""

_START_POSIX = r"""
# prlctl's umask is often 0077. 022 is what a login shell uses, for the
# folder and for the detached command (user and admin runs share this script).
umask 022
# zsh -s -c leaves $0 as the shell path and the command name in $1, so $3 is
# the script text and the poll count is never read. sh, dash, bash, and
# zsh -c put that name in $0, and $1 is already the directory. Shift only in
# the zsh -s case. A check of $1 alone is wrong when the job directory is the
# relative path pmcp-job: that value is the directory, and shifting it makes
# the script text the directory.
if [ "${0-}" != "pmcp-job" ] && [ "${1-}" = "pmcp-job" ]; then
  shift
fi
# Plain zsh lowers the priority of a background job (BG_NICE) and hangs it up
# when this shell exits. sh does neither. A niced job can still be running
# when the poll count is spent, and this script then prints only the pid.
# ZSH_VERSION can be exported into a non-zsh shell. setopt is a zsh builtin,
# and sh, dash, and bash would write "setopt: not found" to stderr. ZSH_NAME
# is set by zsh itself.
if [ -n "${ZSH_NAME-}" ]; then
  setopt NO_BG_NICE NO_HUP
fi
d=$1; script=$2; polls=$3
mkdir -p "$d" || exit 5
printf '%s' "$script" > "$d/script"
: > "$d/out"
# Parallels Tools ignores SIGPIPE. Reset it for the job so a closed pipe is a
# signal again, not a "Broken pipe" error on stdout. BSD env has no
# --default-signal; that probe fails and the shell runs without it.
# The interpreter flag is one quoted word, or it is omitted. An unquoted
# empty expansion is not portable: zsh does not word-split, and quoting the
# empty word would pass it to the interpreter as an argument.
runner='
  umask 022
  # Always /bin/sh -c, so the name is $0 and the directory is $1 even when
  # that directory is the relative path pmcp-job.
  d=$1
  if command -v bash >/dev/null 2>&1; then
    interp=bash
    interp_flag=-l
  else
    interp=sh
    interp_flag=
  fi
  if [ -n "$interp_flag" ]; then
    set -- "$interp" "$interp_flag" "$d/script"
  else
    set -- "$interp" "$d/script"
  fi
  if env --default-signal=PIPE true >/dev/null 2>&1; then
    env --default-signal=PIPE "$@" > "$d/out" 2>&1 < /dev/null
  else
    "$@" > "$d/out" 2>&1 < /dev/null
  fi
  echo $? > "$d/exit"
'
# Give the job its own session (and process group, so stop reaches its children).
# macOS has no setsid(1); its bundled perl can make the same call.
if command -v setsid >/dev/null 2>&1; then
  nohup setsid /bin/sh -c "$runner" pmcp-job "$d" > /dev/null 2>&1 < /dev/null &
elif command -v perl >/dev/null 2>&1; then
  nohup perl -MPOSIX -e 'POSIX::setsid(); exec @ARGV or exit 127' /bin/sh -c "$runner" pmcp-job "$d" > /dev/null 2>&1 < /dev/null &
else
  nohup /bin/sh -c "$runner" pmcp-job "$d" > /dev/null 2>&1 < /dev/null &
fi
printf '%s\n' "$!" > "$d/pid"
# A short command finishes inside this wait. Print a bounded tail with the
# marker at the end. The folder stays until the Mac has parsed that text.
if [ -n "$polls" ]; then
  i=0
  while [ ! -f "$d/exit" ]; do
    i=$((i + 1))
    [ "$i" -gt "$polls" ] && break
    sleep 0.2
  done
  if [ -f "$d/exit" ]; then
""" + _EMIT_INLINE + r"""
    exit 0
  fi
fi
cat "$d/pid"
"""

# Is $1 still this job's process (and not a recycled pid)? Uses $d.
_ALIVE_POSIX = r"""
alive() {
  kill -0 "$1" 2>/dev/null || return 1
  args=$(ps -ww -o args= -p "$1" 2>/dev/null) || return 0  # -ww: never truncated; no usable ps: trust kill -0
  case "$args" in *"$d"*) return 0;; *) return 1;; esac
}
"""

# One exec for the slow path: state, and when the job has exited, the same
# bounded tail the inline path prints. The folder is still not deleted here.
_COLLECT_POSIX = _ALIVE_POSIX + r"""
d=$1
[ -d "$d" ] || { echo missing; exit 0; }
if [ ! -f "$d/exit" ]; then
  if [ -f "$d/pid" ] && alive "$(tr -d ' \n\r' < "$d/pid")"; then echo running; else echo unknown; fi
  exit 0
fi
""" + _EMIT_INLINE

_STATUS_POSIX = _ALIVE_POSIX + r"""
d=$1
[ -d "$d" ] || { echo "missing"; exit 0; }
if [ -f "$d/exit" ]; then echo "exited $(cat "$d/exit")"
elif [ -f "$d/pid" ] && alive "$(cat "$d/pid")"; then echo "running"
else echo "unknown"; fi
"""

# One guest exec for many jobs. Each line is "<id> running|exited N|missing|unknown".
_BATCH_POSIX = _ALIVE_POSIX + r"""
for d in "$@"; do
  id=$(basename -- "$d")
  if [ ! -d "$d" ]; then echo "$id missing"; continue; fi
  if [ -f "$d/exit" ]; then echo "$id exited $(tr -d ' \n\r' < "$d/exit")"; continue; fi
  pid=$(tr -d ' \n\r' < "$d/pid" 2>/dev/null || true)
  if [ -n "$pid" ] && alive "$pid"; then echo "$id running"; else echo "$id unknown"; fi
done
"""

_BATCH_LIMIT = 40
_PROBE_TIMEOUT_S = 8.0

_STOP_POSIX = _ALIVE_POSIX + r"""
d=$1; sig=$2
pid=$(cat "$d/pid" 2>/dev/null) || { echo "no such job" >&2; exit 2; }
if [ -f "$d/exit" ]; then echo "already exited ($(cat "$d/exit"))"; exit 0; fi
alive "$pid" || { echo "not running"; exit 0; }
# The whole process group (the job's children too). dash rejects "kill -SIG -- -PGID",
# so use the POSIX "-s SIG --" form, then "-SIG -PGID", then the leader alone.
kill -s "$sig" -- "-$pid" 2>/dev/null || kill "-$sig" "-$pid" 2>/dev/null || kill -s "$sig" "$pid" 2>/dev/null
sleep 0.5
if alive "$pid"; then echo running; else echo stopped; [ -f "$d/exit" ] || echo 143 > "$d/exit"; fi
"""

# -- Windows ----------------------------------------------------------------------------------
# Windows PowerShell 5.1 (powershell.exe), run as SYSTEM. Each script is one line of
# ';'-separated statements that uses single quotes only, like the other Windows scripts in this
# project (it travels as a -Command argument): no newline, no double quote.
#
# A pid alone is not an identity. After a guest reboot the recorded pid can belong to any other
# process (explorer.exe, an svchost); status would call that "running" and stop would kill its
# process tree. So start also records the process's creation time next to the pid
# (<job>\started, UTC ticks), and a job counts as running only while a process with the recorded
# pid exists AND was created at the recorded time (the counterpart of _ALIVE_POSIX). Whatever
# cannot be read or checked means "not this job", never "kill it anyway".

# Get-JobStartTicks: when process $procId was created, as UTC ticks (digits), or '' when there is
# no such process, $procId is not a number, or the time cannot be read (a protected process).
_PS_START_TICKS = (
    "function Get-JobStartTicks($procId) { "
    "if ([string]$procId -notmatch '^[0-9]+$') { return '' }; "
    "try { $t = (Get-Process -Id ([int]$procId) -ErrorAction Stop).StartTime.ToUniversalTime().Ticks; return [string]$t } "
    "catch { return '' } }; "
)

# Get-JobFile: the trimmed text of a file in the job folder $d, or '' when it is missing or unreadable.
_PS_JOB_FILE = (
    "function Get-JobFile($name) { "
    "try { return ([string](Get-Content -LiteralPath (Join-Path $d $name) -Raw -ErrorAction Stop)).Trim() } "
    "catch { return '' } }; "
)

# Test-JobAlive: is the process in $d\pid still the one that was started? Uses $d. A job that has
# no recorded start time cannot be checked, so it is not alive.
_PS_ALIVE = (
    "function Test-JobAlive { "
    "$want = Get-JobFile 'started'; if ($want.Length -eq 0) { return $false }; "
    "return ((Get-JobStartTicks (Get-JobFile 'pid')) -eq $want) }; "
)

# Wait-JobGone: wait up to $sec seconds for the job's process to be gone.
_PS_WAIT_GONE = (
    "function Wait-JobGone($sec) { "
    "$until = (Get-Date).AddSeconds($sec); "
    "while ((Test-JobAlive) -and ((Get-Date) -lt $until)) { Start-Sleep -Milliseconds 100 } }; "
)


def _status_windows(guest_dir: str) -> str:
    """Prints "exited N", "running" or "unknown" (the exit file wins; then the pid AND its start time)."""

    return (
        f"$d = {ps_quote(guest_dir)}; "
        + _PS_JOB_FILE
        + _PS_START_TICKS
        + _PS_ALIVE
        + "if (Test-Path -LiteralPath (Join-Path $d 'exit')) { 'exited ' + (Get-JobFile 'exit') } "
        "elseif (Test-JobAlive) { 'running' } else { 'unknown' }"
    )


def _stop_windows(guest_dir: str, *, force: bool) -> str:
    """Prints "already exited (N)", "not running", "stopped" or "running", like _STOP_POSIX.

    Only a process that is verifiably the job (see _PS_ALIVE) is ever killed. Without ``force``
    the process tree is first asked to close (taskkill without /F) and given ~3 seconds; what is
    still there after that is killed. With ``force`` it is killed at once. The 143 exit code is
    written only if the job did not write an exit file itself.
    """

    kill = "taskkill.exe /PID $id /T /F | Out-Null; Wait-JobGone 2; "
    if force:
        stop = kill
    else:
        stop = "taskkill.exe /PID $id /T | Out-Null; Wait-JobGone 3; if (Test-JobAlive) { " + kill + "}; "
    return "".join(
        (
            f"$d = {ps_quote(guest_dir)}; ",
            _PS_JOB_FILE,
            _PS_START_TICKS,
            _PS_ALIVE,
            _PS_WAIT_GONE,
            "$id = Get-JobFile 'pid'; ",
            "if ($id -notmatch '^[0-9]+$') { [Console]::Error.WriteLine('no such job'); exit 2 } ",
            "elseif (Test-Path -LiteralPath (Join-Path $d 'exit')) { 'already exited (' + (Get-JobFile 'exit') + ')' } ",
            "elseif (-not (Test-JobAlive)) { 'not running' } ",
            "else { ",
            stop,
            "if (Test-JobAlive) { 'running' } ",
            "else { if (-not (Test-Path -LiteralPath (Join-Path $d 'exit'))) { Set-Content -LiteralPath (Join-Path $d 'exit') -Value 143 }; 'stopped' } }",
        )
    )


def _batch_windows(dirs: list[str]) -> str:
    """One PowerShell loop. Same words as ``_BATCH_POSIX``."""

    quoted = ",".join(ps_quote(path) for path in dirs)
    return (
        f"$dirs = @({quoted}); "
        + _PS_JOB_FILE
        + _PS_START_TICKS
        + _PS_ALIVE
        + "foreach ($d in $dirs) { "
        "$id = Split-Path -Leaf $d; "
        "if (-not (Test-Path -LiteralPath $d)) { Write-Output ($id + ' missing') } "
        "elseif (Test-Path -LiteralPath (Join-Path $d 'exit')) { Write-Output ($id + ' exited ' + (Get-JobFile 'exit')) } "
        "elseif (Test-JobAlive) { Write-Output ($id + ' running') } "
        "else { Write-Output ($id + ' unknown') } }"
    )


def _interpret_state(text: str) -> tuple[str, int | None, str | None]:
    """``running`` / ``exited N`` / ``missing`` from one status script."""

    words = (text or "").strip().split()
    if words and words[0] == "missing":
        return "unknown", None, "job data no longer exists in the guest"
    if words and words[0] == "running":
        return "running", None, None
    if words and words[0] == "exited":
        code = None
        if len(words) > 1:
            try:
                code = int(words[1])
            except ValueError:
                code = None
        return "exited", code, None
    return "unknown", None, None


def _interpret_batch_line(line: str) -> tuple[str, str, int | None, str | None] | None:
    parts = line.split()
    if len(parts) < 2:
        return None
    job_id, kind, *rest = parts
    state, code, reason = _interpret_state(" ".join([kind, *rest]))
    return job_id, state, code, reason


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _job_dir_ok(path: str) -> bool:
    """True only for a folder this service created for one job."""

    norm = (path or "").replace("\\", "/").rstrip("/")
    name = norm.rsplit("/", 1)[-1]
    if not name.startswith("job-") or not all(character.isalnum() or character == "-" for character in name):
        return False
    padded = f"/{norm}/"
    return "/.cache/pmcp-jobs/" in padded or "/var/tmp/pmcp-jobs/" in padded or "/VMBridge/jobs/" in padded


def _unknown_note(jobs: list[JobInfo]) -> str | None:
    """Why a page has unknown jobs, using the reasons already on each row."""

    reasons = [(job.state_reason or "") for job in jobs if job.state == "unknown"]
    if not reasons:
        return None
    stopped = missing = slow = False
    for reason in reasons:
        low = reason.lower()
        if "not running" in low:
            stopped = True
        elif "no longer exists" in low:
            missing = True
        else:
            slow = True
    parts: list[str] = []
    if stopped:
        parts.append("the VM is not running")
    if missing:
        parts.append("the job data is gone from the guest")
    if slow:
        parts.append("the guest did not answer in time")
    why = "; ".join(parts) or "the guest did not answer in time"
    return f"Some jobs are state unknown because {why}. Each job's state_reason says which."


def _parse_inline(stdout: str) -> tuple[str, int, bool] | None:
    """``(output, exit code, start_was_cut)`` or None when the job is still running.

    The script prints the output first and ``PMCP_INLINE`` last, so a capture that
    keeps the final 8,000 characters still contains the marker. ``start_was_cut``
    is true when only the last 7,000 bytes of the output were sent.
    """

    if "PMCP_INLINE\n" not in stdout or "PMCP_END" not in stdout:
        return None
    try:
        head, rest = stdout.rsplit("PMCP_INLINE\n", 1)
        body, _tail = rest.split("PMCP_END", 1)
        lines = [line.strip() for line in body.splitlines() if line.strip()]
        code = int(lines[0])
        truncated = len(lines) > 1 and lines[1] == "1"
    except (ValueError, IndexError):
        return None
    if head.endswith("\n"):
        head = head[:-1]
    return head, code, truncated


class JobService:
    def __init__(self, guest: GuestService, files: GuestFileService) -> None:
        self._guest = guest
        self._files = files
        # job id -> (monotonic time, state, reason). Exited states live longer than running ones.
        self._state_cache: dict[str, tuple[float, str, str | None]] = {}
        # Inline results parsed from the start script, consumed once by run_bounded.
        # (output, exit code, start_was_cut)
        self._finished_inline: dict[str, tuple[str, int, bool]] = {}
        # Guest notes from the start exec (session recovery, isolation reapply). Kept
        # off JobInfo so they are not written to the Mac job file.
        self._start_notes: dict[str, str] = {}

    # -- registry (host side, so jobs can be listed after a server restart) -------

    def _record(self, info: JobInfo) -> None:
        write_private(jobs_dir() / f"{info.id}.json", info.model_dump_json(indent=2))

    def get(self, job_id: str) -> JobInfo:
        return self._load(job_id)

    def _load(self, job_id: str) -> JobInfo:
        clean = "".join(c for c in job_id if c.isalnum() or c in "-_")
        path = jobs_dir() / f"{clean}.json"
        try:
            return JobInfo.model_validate_json(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise JobError(f"No background job {job_id!r}. List jobs with vm_job_list.") from exc

    def _load_all(self, uuid: str | None = None) -> list[JobInfo]:
        jobs: list[JobInfo] = []
        for path in jobs_dir().glob("*.json"):
            try:
                info = JobInfo.model_validate_json(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if uuid is None or info.uuid == uuid:
                jobs.append(info)
        jobs.sort(key=lambda job: job.started_at)  # newest last
        return jobs

    def list(self, uuid: str | None = None) -> list[JobInfo]:
        return self._load_all(uuid)[-100:]

    def forget(self, job_id: str) -> bool:
        """Drop the Mac record. The guest folder, if it is still there, is left alone."""

        clean = "".join(c for c in job_id if c.isalnum() or c in "-_")
        self._state_cache.pop(clean, None)
        try:
            (jobs_dir() / f"{clean}.json").unlink()
        except FileNotFoundError:
            return False
        return True

    async def _discard_guest(self, info: JobInfo) -> bool:
        """Remove one job's guest folder. True only when that delete succeeded.

        Only paths this service created are deleted. A path that is not one of
        those is not removed, and the caller may drop the Mac record. A failed
        delete is retried; the caller keeps the Mac record so vm_job_prune can
        try again.
        """

        if not _job_dir_ok(info.guest_dir):
            return True
        if hasattr(self._guest.vms, "status"):
            try:
                status = await self._guest.vms.status(info.uuid)
                if (status.status or "").lower() != "running":
                    return True
            except Exception:
                pass
        admin = info.ran_as in {"root", "SYSTEM"}
        try:
            family = await self._guest.vms.os_family(info.uuid)
        except Exception:
            family = "linux"
        for attempt in range(3):
            try:
                if family == "windows":
                    script = (
                        f"Remove-Item -LiteralPath {ps_quote(info.guest_dir)} -Recurse -Force "
                        "-ErrorAction SilentlyContinue"
                    )
                    result = await self._guest.run_shell(info.uuid, script, admin=admin, timeout=15, retries=2)
                else:
                    result = await self._guest.execute(
                        info.uuid, ["rm", "-rf", "--", info.guest_dir], admin=admin, timeout=15, retries=2
                    )
                if result.ok:
                    return True
            except AssertionError:
                raise
            except Exception:
                pass
            if attempt < 2:
                await asyncio.sleep(0.3 * (attempt + 1))
        return False

    def _keep_for_prune(self, info: JobInfo) -> None:
        """The guest folder is still there. Leave a Mac record vm_job_prune can find."""

        self._record(info.model_copy(update={"cleanup_pending": True}))

    async def _release(self, info: JobInfo) -> bool:
        """Delete the guest folder, and the Mac record only when that worked."""

        if await self._discard_guest(info):
            self.forget(info.id)
            return True
        self._keep_for_prune(info)
        return False

    # -- operations -----------------------------------------------------------------

    async def start(
        self,
        vm: str,
        command: str,
        *,
        admin: bool = False,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        settle_s: float = 0.0,
        budget_s: float | None = None,
    ) -> JobInfo:
        if not command.strip():
            raise ValueError("command must not be empty")
        loop = asyncio.get_running_loop()
        opened = loop.time()
        cap = FOREGROUND_LIMIT_S if budget_s is None else max(0.5, float(budget_s))
        uuid = await self._guest.vms.resolve(vm)
        # Before the signed-in user lookup. That lookup is itself a guest exec, and on a
        # paused VM it sits until the timeout; on a stopped VM it returns a raw Parallels error.
        await self._guest._require_commandable(uuid)
        family = await self._guest.vms.os_family(uuid)
        job_id = "job-" + secrets.token_hex(4)
        # Chosen once, before any Tools-installing hint. Isolated, then unverified, then Tools.
        install_refusal: str | None = None
        ask_pending = getattr(self._guest, "tools_install_pending", None)
        if callable(ask_pending) and ask_pending(uuid):
            ahead = await isolation_before_tools_hint_for(self._guest.vms, uuid)
            install_refusal = ahead or TOOLS_INSTALLING_MESSAGE

        def remaining() -> float:
            return cap - (loop.time() - opened)

        def plan() -> tuple[float, int]:
            left = remaining()
            if left < 0.5:
                raise self._start_unanswered(uuid, vm, command, f"/var/tmp/pmcp-jobs/{job_id}", None, install_refusal)
            if left >= 24:
                return left / 3, 2
            if left >= 12:
                return left / 2, 1
            return left, 0

        if family == "windows":
            guest_dir = rf"C:\ProgramData\VMBridge\jobs\{job_id}"
            inner = shell_argv(command, family=family, shell="powershell", cwd=cwd, env=env)[-1]
            runner = (
                f"$d = {ps_quote(guest_dir)}; "
                f"try {{ & {{ {inner} }} *>&1 | Out-File -FilePath (Join-Path $d 'out') -Encoding utf8 -Append; $code = $LASTEXITCODE; if ($null -eq $code) {{ $code = $(if ($?) {{ 0 }} else {{ 1 }}) }} }} "
                "catch { $_ | Out-File -FilePath (Join-Path $d 'out') -Encoding utf8 -Append; $code = 1 }; "
                "Set-Content -LiteralPath (Join-Path $d 'exit') -Value $code"
            )
            encoded = __import__("base64").b64encode(runner.encode("utf-16-le")).decode("ascii")
            script = "".join(
                (
                    f"$d = {ps_quote(guest_dir)}; ",
                    _PS_START_TICKS,
                    "New-Item -ItemType Directory -Force -Path $d | Out-Null; ",
                    f"Set-Content -LiteralPath (Join-Path $d 'script') -Value {ps_quote(command)}; ",
                    "New-Item -ItemType File -Force -Path (Join-Path $d 'out') | Out-Null; ",
                    f"$p = Start-Process -FilePath powershell.exe -WindowStyle Hidden -PassThru -ArgumentList '-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-EncodedCommand','{encoded}'; ",
                    # Record when the process was created, before the pid: status and stop only
                    # trust a pid whose process still has this creation time (see _PS_ALIVE).
                    "$t = Get-JobStartTicks $p.Id; if ($t.Length -gt 0) { Set-Content -LiteralPath (Join-Path $d 'started') -Value $t }; ",
                    "Set-Content -LiteralPath (Join-Path $d 'pid') -Value $p.Id; $p.Id",
                )
            )
            timeout_s, retries = plan()
            try:
                result = await self._guest.run_shell(uuid, script, admin=admin, timeout=timeout_s, retries=retries)
            except (PrlTimeoutError, asyncio.TimeoutError) as exc:
                raise self._start_unanswered(
                    uuid, vm, command, guest_dir, "SYSTEM" if admin else None, install_refusal
                ) from exc
        else:
            session = None
            if not admin:
                timeout_s, _retries = plan()
                try:
                    # The whole lookup, a session recovery included, leaves time for the start exec.
                    session = await self._guest.session(
                        uuid,
                        timeout=min(15.0, timeout_s),
                        attempts=1 if timeout_s < 20 else 2,
                        budget_s=max(0.5, remaining() - min(5.0, remaining() / 3)),
                    )
                except (PrlTimeoutError, asyncio.TimeoutError) as exc:
                    raise self._start_unanswered(
                        uuid, vm, command, f"/var/tmp/pmcp-jobs/{job_id}", None, install_refusal
                    ) from exc
            # Per-identity locations, so root and user jobs never fight over one
            # shared parent directory's permissions.
            guest_dir = (
                f"{session.home.rstrip('/')}/.cache/pmcp-jobs/{job_id}"
                if session is not None and session.home not in {"", "/"}
                else f"/var/tmp/pmcp-jobs/{job_id}"
            )
            prefix_lines = []
            for key, value in (env or {}).items():
                if not key or not key.replace("_", "").isalnum() or key[0].isdigit() or not key.isascii():
                    raise ValueError(f"invalid environment variable name {key!r}")
                prefix_lines.append(f"export {key}={_sh_quote(value)}")
            prefix_lines.append(f"cd -- {_sh_quote(cwd)} || exit 1" if cwd else 'cd -- "$HOME" 2>/dev/null')
            body = "\n".join([*prefix_lines, command])
            # An empty polls argument is rejected by execute() ("at least one non-empty
            # string"). Omit it: the script treats an unset $3 as "do not wait".
            # The launch stays sh -c with the name pmcp-job. zsh -s leaves that
            # name in $1 and the shell path in $0. Every other shell puts the
            # name in $0. The script shifts only in the zsh -s case, so a
            # directory whose relative path is pmcp-job is kept.
            argv = ["sh", "-c", _START_POSIX, "pmcp-job", guest_dir, body]
            if settle_s > 0:
                argv.append(str(max(1, min(15, int(float(settle_s) / 0.2)))))
            timeout_s, retries = plan()
            try:
                result = await self._guest.execute(uuid, argv, admin=admin, timeout=timeout_s, retries=retries)
            except (PrlTimeoutError, asyncio.TimeoutError) as exc:
                raise self._start_unanswered(
                    uuid, vm, command, guest_dir, "root" if admin else None, install_refusal
                ) from exc

        if not result.ok:
            raise JobError(result.stderr or f"could not start the job (exit {result.returncode})")
        inline = _parse_inline(result.stdout) if family != "windows" else None
        # A capture that lost the marker (the start of a huge inline result) must
        # not be treated as a pid. The folder is still in the guest.
        captured_cut = bool(getattr(result, "stdout_truncated", False)) and inline is None
        try:
            pid = None if inline is not None or captured_cut else int(result.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            pid = None
        info = JobInfo(
            id=job_id,
            vm=vm,
            uuid=uuid,
            command=command[:2000],
            started_at=_now(),
            guest_dir=guest_dir,
            pid=pid,
            ran_as=result.ran_as,
        )
        repaired = getattr(result, "note", None)
        if repaired:
            self._start_notes[info.id] = repaired
        if inline is not None:
            output, code, truncated = inline
            self._finished_inline[info.id] = (output, code, truncated or captured_cut)
            # Keep a Mac record until run_bounded deletes the folder, or for good
            # when the tail was cut and the full output has to stay in the guest.
            self._record(info)
            return info
        self._record(info)
        return info

    def _start_unanswered(
        self,
        uuid: str,
        vm: str,
        command: str,
        guest_dir: str,
        ran_as: str | None,
        install_refusal: str | None = None,
    ) -> JobStartTimeout:
        """The start exec hit the foreground budget. Record a job id and stop waiting."""

        if install_refusal:
            raise RuntimeError(install_refusal)
        info = JobInfo(
            id=guest_dir.rstrip("/\\").rsplit("/", 1)[-1].rsplit("\\", 1)[-1],
            vm=vm,
            uuid=uuid,
            command=command[:2000],
            started_at=_now(),
            guest_dir=guest_dir,
            pid=None,
            ran_as=ran_as,
        )
        self._record(info)
        return JobStartTimeout(
            "The guest did not answer before this call's time limit. Poll vm_job_status with the job id.",
            info,
        )

    async def status(self, job_id: str, *, offset: int | None = None, max_bytes: int = 32 * 1024, admin: bool = False) -> JobStatus:
        info = self._load(job_id)
        family = await self._guest.vms.os_family(info.uuid)
        as_admin = admin or info.ran_as in {"root", "SYSTEM"}
        if family == "windows":
            state_result = await self._guest.run_shell(info.uuid, _status_windows(info.guest_dir), admin=as_admin)
            out_path = info.guest_dir + r"\out"
        else:
            state_result = await self._guest.execute(info.uuid, ["sh", "-c", _STATUS_POSIX, "pmcp-job", info.guest_dir], admin=as_admin)
            out_path = info.guest_dir + "/out"
        words = state_result.stdout.strip().split()
        state: Literal["running", "exited", "unknown"] = "unknown"
        exit_code: int | None = None
        reason: str | None = None
        if words and words[0] == "missing":
            reason = "job data no longer exists in the guest"
        elif words and words[0] in {"running", "exited"}:
            state = words[0]  # type: ignore[assignment]
            if state == "exited" and len(words) > 1:
                try:
                    exit_code = int(words[1])
                except ValueError:
                    exit_code = None

        # Without an explicit offset, return the tail of the output.
        output_unreadable = False
        try:
            probe = await self._files.read(info.uuid, out_path, offset=0, max_bytes=1, admin=as_admin)
            size = probe.size
        except Exception:
            size = 0
            # An exited command with no readable output is not an empty success.
            output_unreadable = state == "exited"
        start = max(0, size - max_bytes) if offset is None else max(0, int(offset))
        if size and start < size:
            chunk = await self._files.read(info.uuid, out_path, offset=start, max_bytes=max_bytes, admin=as_admin)
            if chunk.encoding == "utf-8":
                text = chunk.content
            else:
                # Offsets are byte positions and often split a UTF-8 character;
                # decode leniently rather than calling ordinary text binary.
                import base64 as _b64

                raw = _b64.b64decode(chunk.content)
                decoded = raw.decode("utf-8", errors="replace")
                printable = sum(1 for c in decoded if (c.isprintable() and c != "\ufffd") or c in "\n\r\t")
                text = decoded if decoded and printable / len(decoded) > 0.9 else "[binary output omitted]"
            read = chunk.bytes_read
            if offset is None and start > 0 and chunk.encoding == "utf-8" and "\n" in text:
                head, _, rest = text.partition("\n")
                dropped = len(head.encode("utf-8")) + 1
                text = rest
                start += dropped
                read = len(text.encode("utf-8"))
        else:
            text, read = "", 0
        if reason and not text:
            text = reason
        return JobStatus(
            id=info.id,
            vm=info.vm,
            command=info.command,
            state=state,
            exit_code=exit_code,
            output=text,
            output_offset=start,
            next_offset=start + read,
            output_size=size,
            more=start + read < size,
            started_at=info.started_at,
            reason=reason,
            output_unreadable=output_unreadable,
        )

    def _remember_state(self, job_id: str, state: str, reason: str | None) -> None:
        if state == "unknown" and not reason:
            self._state_cache.pop(job_id, None)
            return
        self._state_cache[job_id] = (time.monotonic(), state, reason)

    def _cached_state(self, job_id: str) -> tuple[str, str | None] | None:
        item = self._state_cache.get(job_id)
        if item is None:
            return None
        seen, state, reason = item
        if state == "running":
            ttl = 8.0
        elif state == "exited" or reason:
            ttl = 60.0
        else:
            return None
        if time.monotonic() - seen > ttl:
            return None
        return state, reason

    async def probe(
        self, info: JobInfo, *, timeout: float = _PROBE_TIMEOUT_S, retries: int = 0
    ) -> tuple[str, int | None, str | None]:
        """One job's state, without reading its output. ``timeout`` bounds the guest exec."""

        family = await self._guest.vms.os_family(info.uuid)
        as_admin = info.ran_as in {"root", "SYSTEM"}
        if family == "windows":
            result = await self._guest.run_shell(
                info.uuid, _status_windows(info.guest_dir), admin=as_admin, timeout=timeout, retries=retries
            )
        else:
            result = await self._guest.execute(
                info.uuid,
                ["sh", "-c", _STATUS_POSIX, "pmcp-job", info.guest_dir],
                admin=as_admin,
                timeout=timeout,
                retries=retries,
            )
        return _interpret_state(result.stdout)

    async def _probe_group(self, group: list[JobInfo], *, timeout: float) -> dict[str, tuple[str, int | None, str | None]]:
        family = await self._guest.vms.os_family(group[0].uuid)
        as_admin = group[0].ran_as in {"root", "SYSTEM"}
        dirs = [info.guest_dir for info in group]
        if family == "windows":
            result = await self._guest.run_shell(group[0].uuid, _batch_windows(dirs), admin=as_admin, timeout=timeout, retries=0)
        else:
            result = await self._guest.execute(
                group[0].uuid, ["sh", "-c", _BATCH_POSIX, "pmcp-jobs", *dirs], admin=as_admin, timeout=timeout, retries=0
            )
        found: dict[str, tuple[str, int | None, str | None]] = {}
        for line in (result.stdout or "").splitlines():
            parsed = _interpret_batch_line(line.strip())
            if parsed is None:
                continue
            job_id, state, code, reason = parsed
            found[job_id] = (state, code, reason)
        return found

    async def annotate(self, jobs: list[JobInfo], *, budget_s: float = JOB_LIST_BUDGET_S) -> tuple[list[JobInfo], bool]:
        """Fill ``state`` for a listing.

        One guest command covers a batch of jobs, and the whole call stops inside
        ``budget_s``. Jobs that were not checked come back as ``unknown`` instead of
        blocking the list. Returns the described jobs and whether any were skipped.
        """

        described: dict[str, JobInfo] = {}
        pending: list[JobInfo] = []
        for info in jobs:
            cached = self._cached_state(info.id)
            if cached is not None:
                state, reason = cached
                described[info.id] = info.model_copy(update={"state": state, "state_reason": reason})
            else:
                pending.append(info)
        partial = False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, float(budget_s))
        groups: list[list[JobInfo]] = []
        buckets: dict[tuple[str, bool], list[JobInfo]] = {}
        for info in pending:
            key = (info.uuid, info.ran_as in {"root", "SYSTEM"})
            buckets.setdefault(key, []).append(info)
        for chunk in buckets.values():
            for start in range(0, len(chunk), _BATCH_LIMIT):
                groups.append(chunk[start : start + _BATCH_LIMIT])
        early = "not checked; the list stopped early so this call stays under the time budget"
        for group in groups:
            remaining = deadline - loop.time()
            if remaining <= 0.5:
                partial = True
                for info in group:
                    described[info.id] = info.model_copy(update={"state": "unknown", "state_reason": early})
                continue
            timeout = min(_PROBE_TIMEOUT_S, remaining)
            try:
                found = await asyncio.wait_for(self._probe_group(group, timeout=timeout), timeout=timeout + 1.0)
            except Exception as exc:
                text = str(exc)
                # A stopped VM answers for every job: the state is known, so the
                # page is not partial.
                if "not running" in text.lower():
                    reason = text[:300]
                    for info in group:
                        self._remember_state(info.id, "unknown", reason)
                        described[info.id] = info.model_copy(update={"state": "unknown", "state_reason": reason})
                    continue
                partial = True
                reason = "the guest did not answer in time" if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) else text[:300]
                for info in group:
                    described[info.id] = info.model_copy(update={"state": "unknown", "state_reason": reason})
                continue
            for info in group:
                # A line from the guest is a real answer, including "unknown" and
                # "missing". partial is only for jobs this call did not check.
                if info.id not in found:
                    partial = True
                    state, reason = "unknown", "the guest did not answer in time"
                else:
                    state, _code, reason = found[info.id]
                self._remember_state(info.id, state, reason)
                described[info.id] = info.model_copy(update={"state": state, "state_reason": reason})
        return [described[info.id] for info in jobs if info.id in described], partial

    async def summarize(
        self,
        uuid: str | None = None,
        *,
        limit: int = 50,
        offset: int = 0,
        budget_s: float = JOB_LIST_BUDGET_S,
    ) -> dict[str, Any]:
        """A page of jobs, newest last within the page. Offset skips that many newest jobs."""

        all_jobs = self._load_all(uuid)
        total = len(all_jobs)
        size = max(1, min(int(limit), 100))
        skip = max(0, int(offset))
        newest_first = list(reversed(all_jobs))
        page = list(reversed(newest_first[skip : skip + size]))
        described, partial = await self.annotate(page, budget_s=budget_s)
        payload: dict[str, Any] = {
            "jobs": described,
            "total": total,
            "limit": size,
            "offset": skip,
            "partial": partial,
            "more": skip + len(page) < total,
        }
        note = _unknown_note(described)
        if note:
            payload["note"] = note
        return payload

    async def run_bounded(
        self,
        vm: str,
        command: str,
        *,
        admin: bool = False,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        shell: str = "auto",
        timeout_s: float = 50.0,
        handoff_after_s: float = HANDOFF_AFTER_S,
        poll_s: float = 0.4,
    ) -> dict[str, Any]:
        """Start the command detached, wait, and hand it off if it is still running.

        The work is not killed when the wait ends and the caller allowed a longer
        timeout. A command that finishes inside the wait is returned inline and its
        Mac job record is removed. The guest folder is removed too, so command
        output does not stay in the guest after an inline result.
        """

        uuid = await self._guest.vms.resolve(vm)
        await self._guest._require_commandable(uuid)
        timeout_s = max(5.0, float(timeout_s))
        budget = min(FOREGROUND_LIMIT_S, timeout_s)
        loop = asyncio.get_running_loop()
        # The wait below counts from here, so time the start spent (for example
        # recovering a guest session after a snapshot revert) is charged against it.
        opened = loop.time()
        try:
            info = await self.start(
                vm,
                _as_job_script(command, shell),
                admin=admin,
                cwd=cwd,
                env=env,
                settle_s=min(2.4, max(0.0, float(timeout_s))),
                budget_s=budget,
            )
        except JobStartTimeout as exc:
            note = str(exc)
            return {
                "ok": False,
                "returncode": None,
                "stdout": "",
                "stderr": note,
                "stdout_truncated": False,
                "background": True,
                "job": exc.info.model_dump(),
                "next": f"vm_job_status(job_id={exc.info.id!r})",
                "note": note,
                "vm": vm,
            }
        inline = self._finished_inline.pop(info.id, None)
        if inline is not None:
            return await self._inline_result(vm, info, inline)
        if command != info.command and shell not in {"", "auto"}:
            info = info.model_copy(update={"command": command[:2000]})
            self._record(info)
        asked = max(0.0, float(timeout_s))
        wait_for = min(asked, max(0.0, float(handoff_after_s)))
        deadline = opened + wait_for
        observed_running = False
        checked = False
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0 and checked:
                break
            # A slow start still gets one short look at the job before the wait ends.
            remaining = max(remaining, 1.0) if not checked else remaining
            checked = True
            retries = 1 if remaining >= 10 else 0
            try:
                collected = await self._collect(
                    info, timeout=min(_PROBE_TIMEOUT_S, max(0.2, remaining / (retries + 1))), retries=retries
                )
            except Exception:
                collected = ("unknown", None, None, None, False)
            state, code, reason, output, truncated = collected
            if state == "running":
                observed_running = True
            if state == "exited" and output is not None:
                return await self._finished_result(vm, info, output, code, truncated)
            if state == "exited":
                output, more, code, readable = await self._read_finished(info, code)
                if not readable:
                    note = (
                        "The command finished, but its output could not be read. "
                        f"It is still in the guest as {info.id}. Poll vm_job_status."
                    )
                    return {
                        "ok": False,
                        "returncode": code,
                        "stdout": "",
                        "stderr": note,
                        "stdout_truncated": False,
                        "background": True,
                        "job": info.model_dump(),
                        "next": f"vm_job_status(job_id={info.id!r})",
                        "note": note,
                        "vm": vm,
                    }
                return await self._finished_result(vm, info, output, code, more)
            await asyncio.sleep(min(poll_s, max(0.0, deadline - loop.time())))
        # Background handoff: the start note is no longer tied to a finished result.
        self._start_notes.pop(info.id, None)
        if asked > handoff_after_s and not observed_running:
            try:
                state, code, reason, output, truncated = await self._collect(info, timeout=1.0)
                if state == "exited" and output is not None:
                    return await self._finished_result(vm, info, output, code, truncated)
            except Exception:
                pass
            note = (
                "The guest did not confirm the command was still running, so this is not a successful empty result. "
                f"Poll vm_job_status with {info.id}."
            )
            return {
                "ok": False,
                "returncode": None,
                "stdout": "",
                "stderr": note,
                "stdout_truncated": False,
                "background": True,
                "auto_background": True,
                "job": info.model_dump(),
                "next": f"vm_job_status(job_id={info.id!r})",
                "note": note,
                "vm": vm,
            }
        if asked > handoff_after_s:
            note = (
                f"This command was still running after {handoff_after_s:.0f}s, so it continues in the background "
                f"(the work was not stopped). Poll vm_job_status. You asked for {asked:.0f}s."
            )
            return {
                "background": True,
                "auto_background": True,
                "ok": True,
                "job": info.model_dump(),
                "next": f"vm_job_status(job_id={info.id!r})",
                "note": note,
                "vm": vm,
            }
        try:
            await self.stop(info.id, force=True)
        except Exception:
            pass
        output, more, _code, _readable = await self._read_finished(info, None)
        await self._release(info)
        message = (
            f"The command was still running after {asked:.0f}s, so it was stopped. "
            f"Pass background=true, or a timeout above {handoff_after_s:.0f}s, to keep it running and get a job id."
        )
        return {
            "ok": False,
            "returncode": None,
            "stdout": output,
            "stderr": message,
            "stdout_truncated": more,
            "background": False,
            "note": message,
            "vm": vm,
        }

    async def prune(
        self,
        *,
        older_than_hours: float = 24.0,
        uuid: str | None = None,
        job_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Drop registry records.

        With ``job_ids``, those records are removed unless a probe says the job is
        still running. A probe that times out still drops the Mac record. Without
        ids, records older than ``older_than_hours`` are removed the same way.
        """

        if job_ids:
            return await self._prune_ids(job_ids, uuid=uuid)
        from datetime import timedelta

        cutoff = datetime.now(timezone.utc) - timedelta(hours=max(0.0, float(older_than_hours)))
        removed: list[str] = []
        kept: list[str] = []
        old: list[JobInfo] = []
        for info in self._load_all():
            if uuid is not None and info.uuid != uuid:
                continue
            try:
                started = datetime.fromisoformat(info.started_at.replace("Z", "+00:00"))
            except ValueError:
                started = datetime.fromtimestamp(0, tz=timezone.utc)
            if started >= cutoff:
                kept.append(info.id)
                continue
            old.append(info)
        described, _partial = await self.annotate(old, budget_s=JOB_LIST_BUDGET_S)
        for info in described:
            if info.state == "running":
                kept.append(info.id)
                continue
            if info.cleanup_pending:
                if await self._release(info):
                    removed.append(info.id)
                else:
                    kept.append(info.id)
                continue
            await self._discard_guest(info)
            if self.forget(info.id):
                removed.append(info.id)
            else:
                kept.append(info.id)
        return {"removed": removed, "kept": kept, "older_than_hours": older_than_hours}

    async def _prune_ids(self, job_ids: list[str], *, uuid: str | None) -> dict[str, Any]:
        removed: list[str] = []
        kept: list[str] = []
        missing: list[str] = []
        for raw in job_ids:
            try:
                info = self.get(raw)
            except JobError:
                missing.append(raw)
                continue
            if uuid is not None and info.uuid != uuid:
                kept.append(info.id)
                continue
            try:
                state, _code, _reason = await asyncio.wait_for(self.probe(info, timeout=_PROBE_TIMEOUT_S), timeout=_PROBE_TIMEOUT_S + 1)
            except Exception:
                state = "unknown"
            if state == "running":
                kept.append(info.id)
                continue
            if info.cleanup_pending:
                if await self._release(info):
                    removed.append(info.id)
                else:
                    kept.append(info.id)
                continue
            await self._discard_guest(info)
            if self.forget(info.id):
                removed.append(info.id)
            else:
                kept.append(info.id)
        return {"removed": removed, "kept": kept, "missing": missing}

    async def _collect(
        self, info: JobInfo, *, timeout: float, retries: int = 0
    ) -> tuple[str, int | None, str | None, str | None, bool]:
        """State, and the output when the job has already exited, in one guest exec."""

        family = await self._guest.vms.os_family(info.uuid)
        as_admin = info.ran_as in {"root", "SYSTEM"}
        if family == "windows":
            state, code, reason = await self.probe(info, timeout=timeout, retries=retries)
            return state, code, reason, None, False
        result = await self._guest.execute(
            info.uuid,
            ["sh", "-c", _COLLECT_POSIX, "pmcp-job", info.guest_dir],
            admin=as_admin,
            timeout=timeout,
            retries=retries,
        )
        parsed = _parse_inline(result.stdout)
        if parsed is not None:
            output, code, truncated = parsed
            if result.stdout_truncated:
                truncated = True
            return "exited", code, None, output, truncated
        state, code, reason = _interpret_state(result.stdout)
        return state, code, reason, None, False

    async def _inline_result(self, vm: str, info: JobInfo, inline: tuple[str, int, bool]) -> dict[str, Any]:
        output, code, truncated = inline
        return await self._finished_result(vm, info, output, code, truncated)

    async def _finished_result(
        self, vm: str, info: JobInfo, output: str, code: int | None, truncated: bool
    ) -> dict[str, Any]:
        """Return a finished command. Delete the guest folder only after a full parse."""

        note = self._start_notes.pop(info.id, None)
        if truncated:
            cut = (
                "The start of the output was cut. The full output is still in the guest. "
                f"Poll vm_job_status(job_id={info.id!r})."
            )
            note = f"{note}; {cut}" if note else cut
            self._record(info)
        else:
            await self._release(info)
        # A finished command whose output was lost is not ok. An empty file that
        # was actually read (truncated is false) is a real empty success.
        ok = code == 0 and not (truncated and output == "")
        payload: dict[str, Any] = {
            "ok": ok,
            "returncode": code,
            "stdout": output,
            "stderr": "",
            "stdout_truncated": truncated,
            "background": False,
            "vm": vm,
        }
        if note:
            payload["note"] = note
        if truncated:
            payload["job"] = info.model_dump()
            payload["next"] = f"vm_job_status(job_id={info.id!r})"
        return payload

    async def _read_finished(self, info: JobInfo, code: int | None) -> tuple[str, bool, int | None, bool]:
        """Read a finished job's output, retrying when the read itself fails.

        The second value is true when the returned text is not the whole output,
        including when the start was cut and only the tail was returned.
        """

        last_unreadable = False
        for attempt in range(3):
            try:
                full = await self.status(info.id, max_bytes=8000)
            except Exception:
                last_unreadable = True
            else:
                exit_code = full.exit_code if full.exit_code is not None else code
                if not full.output_unreadable:
                    cut = full.output_offset > 0 or full.more
                    return full.output, cut, exit_code, True
                last_unreadable = True
                code = exit_code
            if attempt < 2:
                await asyncio.sleep(0.3 * (attempt + 1))
        return "", False, code, not last_unreadable

    async def stop(self, job_id: str, *, force: bool = False) -> dict[str, Any]:
        info = self._load(job_id)
        family = await self._guest.vms.os_family(info.uuid)
        as_admin = info.ran_as in {"root", "SYSTEM"}
        if family == "windows":
            result = await self._guest.run_shell(info.uuid, _stop_windows(info.guest_dir, force=force), admin=True)
        else:
            result = await self._guest.execute(
                info.uuid, ["sh", "-c", _STOP_POSIX, "pmcp-job", info.guest_dir, "KILL" if force else "TERM"], admin=as_admin
            )
        if not result.ok:
            raise JobError(result.stderr or "could not stop the job")
        return {"id": info.id, "result": result.stdout.strip() or "stopped"}


def _sh_quote(value: str) -> str:
    import shlex

    return shlex.quote(value)


def _as_job_script(command: str, shell: str) -> str:
    """Keep a requested shell when the command is started as a detached job."""

    if shell in {"", "auto", "bash", "sh", "powershell"}:
        return command
    if shell == "zsh":
        return (
            'if [ ! -x /bin/zsh ] && ! command -v zsh >/dev/null 2>&1; then '
            'echo "zsh is not installed in the guest. Use shell=bash or shell=sh." >&2; exit 127; fi\n'
            f"exec /bin/zsh -lc {_sh_quote(command)}\n"
        )
    if shell == "cmd":
        return f"cmd.exe /d /s /c {_sh_quote(command)}"
    return command


def jobs_json(jobs: list[JobInfo]) -> list[dict[str, Any]]:
    return [json.loads(job.model_dump_json()) for job in jobs]
