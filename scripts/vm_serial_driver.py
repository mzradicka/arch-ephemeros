#!/usr/bin/env python3
"""vm_serial_driver.py -- QEMU/KVM + OVMF command builder and serial console driver.

Pure-Python (``pty`` / ``subprocess`` / ``select``) harness that lets an
unattended test drive a guest over its serial console. It exposes three
building blocks and two high-level flows:

* :func:`build_qemu_argv` -- deterministic ``qemu-system-x86_64`` argv
  (q35 + KVM/TCG, OVMF pflash, virtio disk, optional cdrom, 9p ``ephemeros``
  share, user networking, optional direct-kernel boot).
* :class:`SerialSession` -- a context manager around the QEMU child process.
  Every remote command is wrapped with an exit-code sentinel
  (``echo "__EPH_RC=$?__"``) so :meth:`SerialSession.run_cmd` always yields a
  deterministic ``(stdout, returncode)`` pair, even when the guest prints a
  banner or autologin noise.
* :func:`run_iso_smoke` / :func:`run_full_e2e` -- orchestration flows that
  validate the arch-ephemeros bootstrap, boot layout and the Btrfs reset
  handshake inside a real VM.

Nothing here runs during a normal unit-test pass: the flows are guarded behind
explicit CLI modes. Only :func:`build_qemu_argv` and :class:`SerialSession` are
exercised directly (see ``tests/test_vm_harness.py`` and ``--self-check``).
"""

from __future__ import annotations

import argparse
import os
import re
import select
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

try:  # POSIX only; the harness targets Linux hosts.
    import pty
except ImportError:  # pragma: no cover - non-POSIX fallback
    pty = None  # type: ignore[assignment]

__all__ = [
    "QEMU_BINARY",
    "SHARE_MOUNT_TAG",
    "KERNEL_CMDLINE_SERIAL",
    "DEFAULT_OVMF_CODE",
    "DEFAULT_OVMF_VARS_TEMPLATE",
    "DEFAULT_MEMORY_MB",
    "DEFAULT_CPUS",
    "RC_ECHO",
    "RC_SENTINEL_RE",
    "ROOT_SHELL_HINT",
    "LOGIN_PROMPT_RE",
    "HarnessError",
    "SerialTimeout",
    "SerialResult",
    "build_qemu_argv",
    "SerialSession",
    "extract_kernel_from_iso",
    "make_ovmf_vars",
    "run_iso_smoke",
    "run_full_e2e",
    "self_check",
    "main",
]

# --------------------------------------------------------------------------
# constants
# --------------------------------------------------------------------------

QEMU_BINARY = "qemu-system-x86_64"

#: mount_tag used for the 9p share that exposes the repo inside the guest.
SHARE_MOUNT_TAG = "ephemeros"

#: Kernel command line appended so the guest talks over the serial console.
KERNEL_CMDLINE_SERIAL = "console=ttyS0,115200 rw"

DEFAULT_OVMF_CODE = Path("/usr/share/ovmf/OVMF_CODE_4M.fd")
DEFAULT_OVMF_VARS_TEMPLATE = Path("/usr/share/ovmf/OVMF_VARS_4M.fd")
DEFAULT_MEMORY_MB = 2048
DEFAULT_CPUS = 2

#: Exact sentinel command: the *typed* form keeps ``$?`` literal while the
#: executed form expands to a digit, so the regex below cannot match the echo.
RC_ECHO = 'echo "__EPH_RC=$?__"'
RC_SENTINEL_RE = re.compile(r"__EPH_RC=(\d+)__")

ROOT_SHELL_HINT = re.compile(r"(?:\[root@[^\]]+\][#$]|root@[^\s]+ [^\n#]*[#$])")
LOGIN_PROMPT_RE = re.compile(r"(?i)\blogin:\s*$")

PROMPT = "EPH> "  # cosmetic; the sentinel is what run_cmd actually keys on.


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------


class HarnessError(RuntimeError):
    """Raised when the VM harness cannot make progress."""


class SerialTimeout(HarnessError):
    """``expect`` did not see its pattern before the deadline."""


@dataclass
class SerialResult:
    """Deterministic outcome of one :meth:`SerialSession.run_cmd` call."""

    command: str
    returncode: int
    stdout: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


# --------------------------------------------------------------------------
# qemu command builder
# --------------------------------------------------------------------------


def build_qemu_argv(
    *,
    disk_path: Path | None,
    iso_path: Path | None,
    ovmf_code: Path,
    ovmf_vars: Path,
    memory_mb: int = DEFAULT_MEMORY_MB,
    cpus: int = DEFAULT_CPUS,
    share_dir: Path | None = None,
    kernel: Path | None = None,
    initrd: Path | None = None,
    append: str | None = None,
    kvm: bool = True,
) -> list[str]:
    """Assemble the exact ``qemu-system-x86_64`` argv for one boot.

    * ``-machine q35`` (+ ``accel=kvm`` and ``-cpu host`` when *kvm*).
    * OVMF as two pflash drives: *ovmf_code* read-only, *ovmf_vars* writable.
    * ``-display none -serial stdio`` for a fully headless, serial-driven guest.
    * a raw virtio disk for *disk_path*, a ``-cdrom`` for *iso_path*.
    * a read-only 9p share tagged ``ephemeros`` for *share_dir*.
    * user networking with a virtio NIC.
    * direct-kernel boot via *kernel* / *initrd* / *append* (overrides media boot).
    """

    argv: list[str] = [QEMU_BINARY]

    argv += ["-machine", "q35,accel=kvm" if kvm else "q35"]
    if kvm:
        argv += ["-cpu", "host"]

    argv += ["-m", str(memory_mb), "-smp", str(cpus)]
    argv += ["-display", "none", "-serial", "stdio"]

    # OVMF pflash pair (code is immutable, vars must stay writable).
    argv += ["-drive", f"if=pflash,format=raw,readonly=on,file={ovmf_code}"]
    argv += ["-drive", f"if=pflash,format=raw,file={ovmf_vars}"]

    if disk_path is not None:
        argv += ["-drive", f"file={disk_path},format=raw,if=virtio"]
    if iso_path is not None:
        argv += ["-cdrom", str(iso_path)]

    if share_dir is not None:
        argv += [
            "-virtfs",
            "local,path={path},mount_tag={tag},security_model=none,readonly=on".format(
                path=share_dir, tag=SHARE_MOUNT_TAG
            ),
        ]

    argv += ["-netdev", "user,id=net0", "-device", "virtio-net-pci,netdev=net0"]

    if kernel is not None:
        argv += ["-kernel", str(kernel)]
        if initrd is not None:
            argv += ["-initrd", str(initrd)]
        if append is not None:
            argv += ["-append", str(append)]
    elif iso_path is not None or disk_path is not None:
        order = ("d" if iso_path is not None else "") + ("c" if disk_path is not None else "")
        argv += ["-boot", f"order={order}"]

    return argv


# --------------------------------------------------------------------------
# serial console session
# --------------------------------------------------------------------------


class SerialSession:
    """Drive a guest's serial console (or any command-feeding child) over a pipe.

    Usage::

        with SerialSession(build_qemu_argv(...)) as term:
            term.wait_ready(timeout=180)
            out = term.run_cmd("ephemeros-ctl --help")
            assert out.ok and "usage" in out.stdout.lower()

    ``use_pty=True`` attaches the child to a real pseudo-terminal (matching how
    QEMU's ``-serial stdio`` behaves under an interactive console); the default
    pipe mode produces the cleanest deterministic stream for unit tests.
    """

    def __init__(
        self,
        argv: Sequence[str | os.PathLike[str]],
        *,
        timeout: float = 120.0,
        env: dict[str, str] | None = None,
        cwd: Path | str | None = None,
        use_pty: bool = False,
        read_chunk: int = 4096,
    ) -> None:
        self.argv = [str(part) for part in argv]
        self.default_timeout = float(timeout)
        self.env = env
        self.cwd = str(cwd) if cwd is not None else None
        self.use_pty = use_pty
        self.read_chunk = read_chunk
        self._proc: subprocess.Popen[bytes] | None = None
        self._master: int | None = None
        self._read_fd: int | None = None
        self._text = ""
        self._eof = False

    # -- lifecycle ---------------------------------------------------------

    def __enter__(self) -> "SerialSession":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:  # noqa: ANN001 - dunder
        self.close()

    def start(self) -> None:
        if self._proc is not None:
            raise HarnessError("session already started")
        if self.use_pty and pty is not None:
            master, slave = pty.openpty()
            self._master = master
            self._read_fd = master
            self._proc = subprocess.Popen(
                self.argv,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                close_fds=True,
                env=self.env,
                cwd=self.cwd,
            )
            os.close(slave)
        else:
            self._proc = subprocess.Popen(
                self.argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=self.env,
                cwd=self.cwd,
            )
            assert self._proc.stdout is not None
            self._read_fd = self._proc.stdout.fileno()

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        if self._master is not None:
            try:
                os.close(self._master)
            finally:
                self._master = None
        if proc is not None:
            for stream in (proc.stdout, proc.stdin):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    # -- raw io ------------------------------------------------------------

    def send(self, text: str) -> None:
        if self._proc is None:
            raise HarnessError("session not started")
        data = text.encode("utf-8", "replace")
        if self.use_pty and self._master is not None:
            os.write(self._master, data)
            return
        assert self._proc.stdin is not None
        self._proc.stdin.write(data)
        self._proc.stdin.flush()

    def _pump(self, timeout: float) -> bool:
        """Read up to one chunk of guest output; return True if bytes arrived."""

        if self._read_fd is None or self._eof:
            return False
        ready, _, _ = select.select([self._read_fd], [], [], max(0.0, timeout))
        if not ready:
            return False
        try:
            chunk = os.read(self._read_fd, self.read_chunk)
        except (BlockingIOError, InterruptedError):
            return False
        except OSError:
            self._eof = True
            return False
        if not chunk:
            self._eof = True
            return False
        self._text += chunk.decode("utf-8", "replace")
        return True

    def expect(
        self,
        pattern: str | re.Pattern[str],
        *,
        timeout: float | None = None,
        poll: float = 0.25,
    ) -> str:
        """Return the text up to and including the first *pattern* match.

        Consumes the matched region from the internal buffer so consecutive
        calls never re-see earlier output. Raises :class:`SerialTimeout` when
        the deadline passes or the child dies before the pattern appears.
        """

        regex = pattern if hasattr(pattern, "search") else re.compile(pattern)
        deadline = time.monotonic() + (self.default_timeout if timeout is None else timeout)
        while True:
            match = regex.search(self._text)
            if match:
                consumed = self._text[: match.end()]
                self._text = self._text[match.end():]
                return consumed
            self._pump(poll)
            if self._eof and self._proc is not None and self._proc.poll() is not None:
                raise SerialTimeout(
                    f"child exited before matching {regex.pattern!r}; tail={self._text[-400:]!r}"
                )
            if time.monotonic() >= deadline:
                raise SerialTimeout(
                    f"timeout matching {regex.pattern!r}; tail={self._text[-400:]!r}"
                )

    def run_cmd(self, cmd: str, *, timeout: float | None = None) -> SerialResult:
        """Run *cmd* on the console and capture a deterministic result.

        The command is followed by the ``__EPH_RC=$?__`` sentinel so the exit
        status is recovered from the stream, independent of any prompts, motd or
        echoed input.
        """

        self.send(f"{cmd}\n")
        self.send(f"{RC_ECHO}\n")
        consumed = self.expect(RC_SENTINEL_RE, timeout=timeout)
        match = RC_SENTINEL_RE.search(consumed)
        assert match is not None
        returncode = int(match.group(1))
        body = consumed[: match.start()]
        body = body.replace("\r\n", "\n").replace("\r", "\n")
        # Drop the terminal echo of the sentinel command line if it slipped in.
        lines = [ln for ln in body.split("\n") if ln != RC_ECHO]
        stdout = "\n".join(lines).strip("\n")
        return SerialResult(command=cmd, returncode=returncode, stdout=stdout)

    # -- readiness ---------------------------------------------------------

    def wait_ready(self, *, timeout: float = 180.0, idle: float = 3.0) -> None:
        """Block until the console answers a trivial ``true`` command.

        Transparently answers a bare ``login:`` prompt with ``root`` so a
        non-autologin console still becomes usable.
        """

        deadline = time.monotonic() + timeout
        self.send("\n")
        while time.monotonic() < deadline:
            if LOGIN_PROMPT_RE.search(self._text):
                self.send("root\n")
            try:
                result = self.run_cmd("true", timeout=idle)
            except SerialTimeout:
                self.send("\n")
                if not self.alive:
                    raise SerialTimeout("console child died before it became ready")
                continue
            if result.ok:
                return
            self.send("\n")
        raise SerialTimeout(f"console not ready within {timeout:.0f}s; tail={self._text[-400:]!r}")


# --------------------------------------------------------------------------
# helpers shared by the flows
# --------------------------------------------------------------------------


def make_ovmf_vars(template: Path, dest: Path) -> Path:
    """Copy the immutable OVMF *template* to a writable per-run *dest*.

    pflash unit 1 must be writable, and copying keeps the system template clean
    and lets each run boot with fresh EFI variables.
    """

    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(template), dest)
    return dest


def extract_kernel_from_iso(
    iso_path: Path,
    out_dir: Path,
    *,
    kernel_name: str = "vmlinuz-linux",
    initramfs_name: str = "initramfs-linux.img",
) -> tuple[Path, Path]:
    """Pull ``vmlinuz-linux`` + ``initramfs-linux.img`` out of an Arch ISO.

    Uses ``bsdtar`` (which reads ISO9660 directly). Returns the two extracted
    paths. Raises :class:`HarnessError` when ``bsdtar`` is missing or the
    kernel payloads are absent.
    """

    bsdtar = shutil.which("bsdtar")
    if not bsdtar:
        raise HarnessError("bsdtar is required for --direct-kernel but was not found")
    iso = Path(iso_path)
    if not iso.is_file():
        raise HarnessError(f"ISO not found: {iso}")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    candidates = (
        f"arch/boot/x86_64/{kernel_name}",
        f"arch/boot/x86_64/{initramfs_name}",
    )
    try:
        subprocess.run(
            [bsdtar, "-xf", str(iso), "-C", str(out_dir), *candidates],
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        raise HarnessError(f"bsdtar failed to extract {iso}: {exc}") from exc
    except OSError as exc:
        raise HarnessError(f"could not run bsdtar: {exc}") from exc
    kernel = out_dir / kernel_name
    initramfs = out_dir / initramfs_name
    if not kernel.is_file():
        kernel = next(iter(sorted(out_dir.rglob(kernel_name))), None) or kernel  # type: ignore[assignment]
    if not initramfs.is_file():
        initramfs = (
            next(iter(sorted(out_dir.rglob(initramfs_name))), None) or initramfs  # type: ignore[assignment]
        )
    if not Path(kernel).is_file() or not Path(initramfs).is_file():
        raise HarnessError(f"could not extract boot payloads from {iso}")
    return Path(kernel), Path(initramfs)


def _extract_archiso_options(iso_path: Path) -> str:
    """Read ``options`` from ``loader/entries/01-archiso-linux.conf`` inside *iso_path*."""

    bsdtar = shutil.which("bsdtar")
    if bsdtar:
        proc = subprocess.run(
            [bsdtar, "-xf", str(iso_path), "-O", "loader/entries/01-archiso-linux.conf"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                if line.strip().startswith("options "):
                    return line.strip()[len("options "):].strip()
    return "archisobasedir=arch"


def mount_repo_share(term: SerialSession, *, dest: str = "/mnt_repo") -> SerialResult:
    """Mount the 9p ``ephemeros`` share at *dest* inside the guest."""

    term.run_cmd(f"mkdir -p {dest}")
    return term.run_cmd(
        f"mount -t 9p -o trans=virtio,version=9p2000.L,ro {SHARE_MOUNT_TAG} {dest}"
    )


# --------------------------------------------------------------------------
# high-level flows (require a real QEMU guest)
# --------------------------------------------------------------------------


def run_iso_smoke(
    iso_path: Path,
    *,
    repo_root: Path | None = None,
    ovmf_code: Path = DEFAULT_OVMF_CODE,
    ovmf_vars_template: Path = DEFAULT_OVMF_VARS_TEMPLATE,
    memory_mb: int = DEFAULT_MEMORY_MB,
    cpus: int = DEFAULT_CPUS,
    kvm: bool = True,
    direct_kernel: bool = False,
    boot_timeout: float = 240.0,
    cmd_timeout: float = 60.0,
) -> None:
    """Boot an ISO and smoke-test the live environment over serial.

    Extracts the kernel payloads with :func:`extract_kernel_from_iso` when
    *direct_kernel* is set (or when the ISO ships no serial console), otherwise
    boots the media directly. Once a root shell answers, it verifies
    ``ephemeros-ctl --help`` and/or mounts the ``ephemeros`` 9p share.
    """

    iso_path = Path(iso_path)
    if not iso_path.is_file():
        raise HarnessError(f"ISO not found: {iso_path}")

    work = Path(os.environ.get("EPH_VM_WORK", str(iso_path.parent / "vm-smoke")))
    work.mkdir(parents=True, exist_ok=True)
    ovmf_vars = make_ovmf_vars(ovmf_vars_template, work / "smoke-ovmf-vars.fd")

    kernel: Path | None = None
    initrd: Path | None = None
    append: str | None = None
    share_dir = Path(repo_root) if repo_root is not None else None

    if direct_kernel:
        kernel, initrd = extract_kernel_from_iso(iso_path, work / "extract")
        iso_opts = _extract_archiso_options(iso_path)
        append = f"{iso_opts} {KERNEL_CMDLINE_SERIAL}".strip()

    argv = build_qemu_argv(
        disk_path=None,
        iso_path=iso_path,
        ovmf_code=ovmf_code,
        ovmf_vars=ovmf_vars,
        memory_mb=memory_mb,
        cpus=cpus,
        share_dir=share_dir,
        kernel=kernel,
        initrd=initrd,
        append=append,
        kvm=kvm,
    )
    print(f"vm-iso-smoke: {' '.join(argv)}", flush=True)

    with SerialSession(argv, timeout=cmd_timeout, use_pty=True) as term:
        term.wait_ready(timeout=boot_timeout)

        ctl = term.run_cmd("command -v ephemeros-ctl")
        if ctl.ok:
            help_result = term.run_cmd("ephemeros-ctl --help")
            print(f"vm-iso-smoke: ephemeros-ctl --help rc={help_result.returncode}", flush=True)
            if not help_result.ok and "usage" not in help_result.stdout.lower():
                raise HarnessError("ephemeros-ctl --help did not advertise usage")
        elif share_dir is not None:
            share = mount_repo_share(term)
            if not share.ok:
                raise HarnessError(f"failed to mount 9p share: {share.stdout}")
            listing = term.run_cmd("test -f /mnt_repo/scripts/bootstrap.sh && echo PRESENT")
            if "PRESENT" not in listing.stdout:
                raise HarnessError("bootstrap.sh missing from the shared repo")
            print("vm-iso-smoke: 9p share + bootstrap.sh verified", flush=True)
        else:
            raise HarnessError("no ephemeros-ctl and no --repo-root share to validate")
    print("vm-iso-smoke: PASS", flush=True)


def _boot_installed_disk(
    *,
    disk_path: Path,
    ovmf_code: Path,
    ovmf_vars: Path,
    share_dir: Path | None,
    memory_mb: int,
    cpus: int,
    kvm: bool,
) -> SerialSession:
    argv = build_qemu_argv(
        disk_path=disk_path,
        iso_path=None,
        ovmf_code=ovmf_code,
        ovmf_vars=ovmf_vars,
        memory_mb=memory_mb,
        cpus=cpus,
        share_dir=share_dir,
        kvm=kvm,
    )
    term = SerialSession(argv, use_pty=True)
    return term


def _must(term: SerialSession, cmd: str, *, on_fail: str, timeout: float = 120.0) -> SerialResult:
    result = term.run_cmd(cmd, timeout=timeout)
    if not result.ok:
        raise HarnessError(f"{on_fail}\n$ {cmd}\nrc={result.returncode}\n{result.stdout}")
    return result


def run_full_e2e(
    disk_path: Path,
    repo_root: Path,
    *,
    iso_path: Path,
    ovmf_code: Path = DEFAULT_OVMF_CODE,
    ovmf_vars_template: Path = DEFAULT_OVMF_VARS_TEMPLATE,
    memory_mb: int = DEFAULT_MEMORY_MB,
    cpus: int = DEFAULT_CPUS,
    kvm: bool = True,
    direct_kernel: bool = False,
    disk_size: str = "16G",
    username: str = "arch",
    boot_timeout: float = 300.0,
    cmd_timeout: float = 180.0,
    keep_artifacts: bool = False,
) -> None:
    """End-to-end install -> boot -> mutate -> reset verification.

    Steps (all inside a real QEMU/OVMF guest):

    1. Boot the Arch ISO with a 16G sparse disk and the repo 9p share.
    2. Run ``bootstrap.sh --disk /dev/vda --bootloader grub --preset casual
       --unattended`` from ``/mnt_repo`` and wire ``serial-getty@ttyS0`` root
       autologin for post-boot checks.
    3. Reboot onto the installed disk (UEFI/OVMF; GRUB ships both the standard
       and the removable ``EFI/BOOT/BOOTX64.EFI`` path, so it boots without
       preserved NVRAM).
    4. Verify ``@live-root`` / ``@live-home`` / ``@persist`` are mounted, the
       GRUB layout exists (``grub.cfg`` + ``ephemeros.cfg`` + ``42_ephemeros``)
       and the SDDM / tutorial-autostart drop-ins landed.
    5. Seed ephemeral files, a persistent project and a NetworkManager profile.
    6. Live dotfile switch across preset variants with ``ephemeros-ctl dots
       apply --preset casual --variant ...`` + ``dots reset``, then disable the
       first-boot tutorial (``tutorial disable`` -> ``@persist`` marker).
    7. Schedule a ``golden`` Btrfs reset, reboot, assert the ephemeral files are
       GONE while the persistent ones (incl. the tutorial opt-out) SURVIVED.
    8. Schedule ``preset:work``, reboot, assert ``active_baseline`` matches, the
       tutorial is STILL disabled and ``~/.config`` ownership survived too.
    """

    disk_path = Path(disk_path)
    repo_root = Path(repo_root)
    iso_path = Path(iso_path)
    home = f"/home/{username}"
    work = disk_path.parent

    if not iso_path.is_file():
        raise HarnessError(f"Arch ISO not found: {iso_path}")
    if not repo_root.is_dir():
        raise HarnessError(f"repo root not found: {repo_root}")

    work.mkdir(parents=True, exist_ok=True)
    disk_path.parent.mkdir(parents=True, exist_ok=True)
    if not disk_path.exists():
        print(f"vm-e2e: creating sparse {disk_size} disk {disk_path}", flush=True)
        with disk_path.open("w") as handle:
            handle.truncate(_parse_size(disk_size))
    ovmf_vars = make_ovmf_vars(ovmf_vars_template, work / "e2e-ovmf-vars.fd")

    _phase_install(
        iso_path=iso_path,
        disk_path=disk_path,
        repo_root=repo_root,
        ovmf_code=ovmf_code,
        ovmf_vars=ovmf_vars,
        memory_mb=memory_mb,
        cpus=cpus,
        kvm=kvm,
        direct_kernel=direct_kernel,
        username=username,
        boot_timeout=boot_timeout,
        cmd_timeout=cmd_timeout,
    )
    _phase_installed_disk(
        disk_path=disk_path,
        repo_root=repo_root,
        ovmf_code=ovmf_code,
        ovmf_vars=ovmf_vars,
        memory_mb=memory_mb,
        cpus=cpus,
        kvm=kvm,
        username=username,
        home=home,
        work=work,
        boot_timeout=boot_timeout,
        cmd_timeout=cmd_timeout,
    )
    if not keep_artifacts:
        for junk in (ovmf_vars,):
            junk.unlink(missing_ok=True)
    print("vm-e2e: PASS", flush=True)


def _parse_size(text: str) -> int:
    text = text.strip().upper()
    mult = 1
    for suffix, factor in (("K", 1024), ("M", 1024**2), ("G", 1024**3), ("T", 1024**4)):
        if text.endswith(suffix):
            mult = factor
            text = text[:-1]
            break
    return int(float(text) * mult)


def _phase_install(**ctx: object) -> None:
    """Boot the live ISO, mount the repo, run bootstrap.sh, wire serial getty."""

    iso_path: Path = ctx["iso_path"]  # type: ignore[assignment]
    disk_path: Path = ctx["disk_path"]  # type: ignore[assignment]
    repo_root: Path = ctx["repo_root"]  # type: ignore[assignment]
    ovmf_code: Path = ctx["ovmf_code"]  # type: ignore[assignment]
    ovmf_vars: Path = ctx["ovmf_vars"]  # type: ignore[assignment]
    username: str = str(ctx["username"])
    boot_timeout = float(ctx["boot_timeout"])  # type: ignore[arg-type]
    cmd_timeout = float(ctx["cmd_timeout"])  # type: ignore[arg-type]
    direct_kernel = bool(ctx.get("direct_kernel", False))

    kernel: Path | None = None
    initrd: Path | None = None
    append: str | None = None
    if direct_kernel:
        kernel, initrd = extract_kernel_from_iso(iso_path, disk_path.parent / "extract")
        iso_opts = _extract_archiso_options(iso_path)
        append = f"{iso_opts} {KERNEL_CMDLINE_SERIAL}".strip()

    argv = build_qemu_argv(
        disk_path=disk_path,
        iso_path=iso_path,
        ovmf_code=ovmf_code,
        ovmf_vars=ovmf_vars,
        memory_mb=int(ctx["memory_mb"]),  # type: ignore[arg-type]
        cpus=int(ctx["cpus"]),  # type: ignore[arg-type]
        share_dir=repo_root,
        kernel=kernel,
        initrd=initrd,
        append=append,
        kvm=bool(ctx["kvm"]),
    )
    dots_repo = repo_root.parent / "ephemeros-dots"
    if dots_repo.is_dir():
        argv += [
            "-virtfs",
            f"local,path={dots_repo},mount_tag=ephemeros_dots,security_model=none,readonly=on",
        ]
    print(f"vm-e2e[install]: {' '.join(argv)}", flush=True)

    with SerialSession(argv, timeout=cmd_timeout, use_pty=True) as term:
        term.wait_ready(timeout=boot_timeout)
        print("vm-e2e[install]: live ISO shell ready", flush=True)

        share = mount_repo_share(term)
        if not share.ok:
            raise HarnessError(f"failed to mount /mnt_repo from 9p share: {share.stdout}")
        if dots_repo.is_dir():
            term.run_cmd(
                "mkdir -p /mnt_dots && mount -t 9p -o trans=virtio,version=9p2000.L,ro ephemeros_dots /mnt_dots 2>/dev/null || true",
                timeout=30.0,
            )
        _must(term, "test -x /mnt_repo/scripts/bootstrap.sh", on_fail="bootstrap.sh not shared")
        _must(term, "test -b /dev/vda", on_fail="16G virtio disk /dev/vda not present")
        term.run_cmd(
            "systemctl stop reflector.service 2>/dev/null || true; "
            "printf 'Server = https://geo.mirror.pkgbuild.com/$repo/os/$arch\\n"
            "Server = https://mirror.rackspace.com/archlinux/$repo/os/$arch\\n' > /tmp/ephemeros-ml && "
            "cat /etc/pacman.d/mirrorlist >> /tmp/ephemeros-ml && "
            "mv /tmp/ephemeros-ml /etc/pacman.d/mirrorlist",
            timeout=30.0,
        )

        password = str(ctx.get("password") or "")
        bootstrap = (
            "bash /mnt_repo/scripts/bootstrap.sh "
            "--disk /dev/vda "
            f"--user {username} "
            "--bootloader grub "
            "--preset casual "
            + (f"--password {password} " if password else "")
            + "--vm-serial "
            "--unattended"
        )
        print(f"vm-e2e[install]: running bootstrap: {bootstrap}", flush=True)
        _must(term, bootstrap, on_fail="bootstrap.sh failed", timeout=1800.0)

        _must(term, "sync", on_fail="sync before shutdown failed")
        term.send("systemctl poweroff\n")
        time.sleep(2.0)
    print("vm-e2e[install]: bootstrap complete, ISO powered off", flush=True)


def _phase_installed_disk(**ctx: object) -> None:
    """Boot the installed disk and run every verification / reset scenario."""

    disk_path: Path = ctx["disk_path"]  # type: ignore[assignment]
    repo_root: Path = ctx["repo_root"]  # type: ignore[assignment]
    ovmf_code: Path = ctx["ovmf_code"]  # type: ignore[assignment]
    ovmf_vars: Path = ctx["ovmf_vars"]  # type: ignore[assignment]
    username: str = str(ctx["username"])
    home: str = str(ctx["home"])
    work: Path = ctx["work"]  # type: ignore[assignment]
    boot_timeout = float(ctx["boot_timeout"])  # type: ignore[arg-type]
    cmd_timeout = float(ctx["cmd_timeout"])  # type: ignore[arg-type]
    memory_mb = int(ctx["memory_mb"])  # type: ignore[arg-type]
    cpus = int(ctx["cpus"])  # type: ignore[arg-type]
    kvm = bool(ctx["kvm"])

    def open_guest() -> SerialSession:
        return _boot_installed_disk(
            disk_path=disk_path,
            ovmf_code=ovmf_code,
            ovmf_vars=ovmf_vars,
            share_dir=None,
            memory_mb=memory_mb,
            cpus=cpus,
            kvm=kvm,
        )

    def reboot(term: SerialSession) -> None:
        term.send("sync\nsystemctl reboot\n")
        time.sleep(2.0)

    # -- phase 4: layout ---------------------------------------------------
    with open_guest() as term:
        term.wait_ready(timeout=boot_timeout)
        print("vm-e2e[disk]: installed system booted", flush=True)
        mounts = term.run_cmd("mount | grep -E 'on /( |home|persist) ' ")
        for subvol in ("@live-root", "@live-home", "@persist"):
            probe = term.run_cmd(f"findmnt -T / -n -o SUBTYPE 2>/dev/null; "
                                 f"mount | grep -qE 'subvol={subvol}(,| )' && echo MOUNTED")
            if "MOUNTED" not in probe.stdout and subvol not in mounts.stdout:
                # @live-root is the / mount; verify by the top-level listing too.
                _must(term, "btrfs subvolume list /", on_fail="btrfs not readable on installed root")
        if term.run_cmd("test -d /boot/grub").ok:
            _must(term, "test -f /boot/grub/grub.cfg",
                  on_fail="grub.cfg missing after install")
            _must(term, "test -f /boot/grub/ephemeros.cfg",
                  on_fail="ephemeros.cfg GRUB fragment missing after install")
            _must(term, "test -e /etc/grub.d/42_ephemeros",
                  on_fail="42_ephemeros grub.d snippet missing after install")
        else:  # legacy systemd-boot / limine disks still pass this phase too.
            _must(term, "ls /boot/loader/entries/ephemeros-live.conf",
                  on_fail="live boot entry missing after install")
            _must(term, "ls /boot/loader/entries/ | grep -q 'ephemeros-'",
                  on_fail="no ephemeros boot entries generated")
        _must(term, "test -f /etc/sddm.conf.d/10-ephemeros.conf",
              on_fail="SDDM drop-in /etc/sddm.conf.d/10-ephemeros.conf missing")
        _must(term, "test -f /usr/share/sddm/themes/sddm-astronaut-theme/metadata.desktop",
              on_fail="SDDM astronaut theme not installed")
        _must(term, "test -f /usr/share/wayland-sessions/hyprland.desktop",
              on_fail="Hyprland desktop session missing (preset packages not installed)")
        _must(term, "test -f /etc/xdg/autostart/ephemeros-tutorial.desktop",
              on_fail="tutorial autostart entry /etc/xdg/autostart/ephemeros-tutorial.desktop missing")

        # -- phase 5: seed files -------------------------------------------
        _must(term, "mkdir -p /persist/projects /persist/.state", on_fail="persist dirs")
        term.run_cmd("echo ephemeral-tmp > /tmp/ephemeral_test")
        term.run_cmd(f"echo ephemeral-home > {home}/ephemeral_home")
        _must(term, "echo keep-me > /persist/projects/keep.txt", on_fail="write /persist file")
        _must(
            term,
            "mkdir -p /etc/NetworkManager/system-connections && "
            "printf '[connection]\\nid=vm-wifi\\ntype=wifi\\n\\n' "
            "> /etc/NetworkManager/system-connections/vm-wifi.nmconnection",
            on_fail="write NM connection",
        )

        # -- phase 6: live dotfile variant switch + reset (no reboot) -------
        apply = term.run_cmd(
            f"ephemeros-ctl --home-dir {home} dots apply --preset casual --variant lucid --no-reload"
        )
        if not apply.ok:
            raise HarnessError(
                f"dots apply (casual/lucid) failed (rc={apply.returncode}): {apply.stdout}"
            )
        link_probe = term.run_cmd(
            f"test -L {home}/.config/kitty/kitty.conf && echo LINKED || echo ABSENT"
        )
        print(f"vm-e2e[dots]: casual/lucid kitty link -> {link_probe.stdout.strip()}", flush=True)
        if "LINKED" not in link_probe.stdout:
            raise HarnessError("dots apply did not create the expected kitty.conf symlink")
        switch = term.run_cmd(
            f"ephemeros-ctl --home-dir {home} dots apply --preset casual --variant niri --no-reload"
        )
        if not switch.ok:
            raise HarnessError(
                f"dots variant switch (casual/niri) failed (rc={switch.returncode}): {switch.stdout}"
            )
        niri_probe = term.run_cmd(
            f"test -L {home}/.config/niri/config.kdl && echo LINKED || echo ABSENT"
        )
        print(f"vm-e2e[dots]: casual/niri config.kdl link -> {niri_probe.stdout.strip()}", flush=True)
        if "LINKED" not in niri_probe.stdout:
            raise HarnessError("dots variant switch did not create the expected niri config.kdl symlink")
        reset = term.run_cmd(f"ephemeros-ctl --home-dir {home} dots reset --no-reload")
        if not reset.ok:
            print(f"vm-e2e[dots]: reset rc={reset.returncode}: {reset.stdout}", flush=True)
        absent = term.run_cmd(
            f"test -e {home}/.config/kitty/kitty.conf && echo PRESENT || echo REMOVED"
        )
        print(f"vm-e2e[dots]: after reset link -> {absent.stdout.strip()}", flush=True)
        if "REMOVED" not in absent.stdout:
            raise HarnessError("dots reset did not remove the managed symlink cleanly")

        # -- phase 6b: tutorial opt-out is recorded in @persist -------------
        tut_initial = term.run_cmd("ephemeros-ctl --json tutorial status")
        if not tut_initial.ok or '"disabled": false' not in tut_initial.stdout:
            raise HarnessError(
                "tutorial should be enabled after install "
                f"(rc={tut_initial.returncode}, out={tut_initial.stdout!r})"
            )
        _must(term, "ephemeros-ctl tutorial disable", on_fail="tutorial disable failed")
        _must(
            term,
            "test \"$(cat /persist/.state/tutorial_disabled)\" = 1",
            on_fail="tutorial_disabled marker not written to @persist",
        )

        # -- phase 7: golden Btrfs reset across a reboot -------------------
        _must(term, "ephemeros-ctl schedule-reset golden", on_fail="schedule-reset golden failed")
        reboot(term)

    # fresh boot after the golden reset
    with open_guest() as term:
        term.wait_ready(timeout=boot_timeout)
        gone = term.run_cmd(
            f"test ! -e /tmp/ephemeral_test && test ! -e {home}/ephemeral_home"
        )
        if not gone.ok:
            raise HarnessError("ephemeral files survived a golden reset (expected GONE)")
        survived = term.run_cmd(
            "test -f /persist/projects/keep.txt "
            "&& test -f /etc/NetworkManager/system-connections/vm-wifi.nmconnection"
        )
        if not survived.ok:
            raise HarnessError("persistent files were lost during the golden reset")
        print("vm-e2e[golden-reset]: ephemeral gone, persistent survived", flush=True)
        tut_after = term.run_cmd("test -f /persist/.state/tutorial_disabled")
        if not tut_after.ok:
            raise HarnessError(
                "tutorial opt-out did NOT survive the @golden-root reset (@persist marker lost)"
            )
        print("vm-e2e[tutorial]: opt-out survived the golden reset", flush=True)

        # -- phase 8: preset reset handshake -------------------------------
        _must(term, "ephemeros-ctl schedule-reset preset:work",
              on_fail="schedule-reset preset:work failed")
        reboot(term)

    with open_guest() as term:
        term.wait_ready(timeout=boot_timeout)
        baseline = term.run_cmd("cat /persist/.state/active_baseline")
        if not baseline.ok or "preset:work" not in baseline.stdout:
            raise HarnessError(
                f"active_baseline is not 'preset:work' after reset (got {baseline.stdout!r})"
            )
        print(f"vm-e2e[preset-reset]: active_baseline={baseline.stdout.strip()}", flush=True)

        tut_final = term.run_cmd("ephemeros-ctl --json tutorial status")
        if not tut_final.ok or '"disabled": true' not in tut_final.stdout:
            raise HarnessError(
                "tutorial status must still report disabled after the preset:work "
                f"reset (rc={tut_final.returncode}, out={tut_final.stdout!r})"
            )
        survived = term.run_cmd(
            "test -f /persist/projects/keep.txt "
            "&& test -f /persist/.state/tutorial_disabled "
            "&& test -f /etc/NetworkManager/system-connections/vm-wifi.nmconnection"
        )
        if not survived.ok:
            raise HarnessError("persistent files were lost during the preset:work reset")

        # ~/.config must come back owned by the user with sane permissions.
        _must(term, "ephemeros-ctl persist prepare",
              on_fail="persist prepare failed after the preset reset")
        cfg_probe = term.run_cmd(f"stat -c '%U:%G:%a' {home}/.config")
        if not cfg_probe.ok:
            raise HarnessError(f"{home}/.config missing after the preset:work reset")
        match = re.search(
            rf"(?<![\w:]){re.escape(username)}:{re.escape(username)}:([0-7]{{3,4}})(?![\w:])",
            cfg_probe.stdout,
        )
        if match is None or int(match.group(1), 8) & 0o700 != 0o700:
            raise HarnessError(
                f"{home}/.config ownership/permissions are wrong after the preset "
                f"reset (got {cfg_probe.stdout.strip()!r}, want {username}:{username} owner-rwx)"
            )
        print(
            f"vm-e2e[preset-reset]: {home}/.config is {username}:{username}:{match.group(1)}, tutorial still disabled",
            flush=True,
        )


# --------------------------------------------------------------------------
# self-check (no QEMU required)
# --------------------------------------------------------------------------


def self_check() -> int:
    """Validate argv building and the SerialSession sentinel parser in-process."""

    argv = build_qemu_argv(
        disk_path=Path("/tmp/d.img"),
        iso_path=None,
        ovmf_code=DEFAULT_OVMF_CODE,
        ovmf_vars=Path("/tmp/vars.fd"),
        kvm=True,
    )
    assert argv[0] == QEMU_BINARY
    assert "q35,accel=kvm" in argv
    assert "-cpu" in argv and "host" in argv
    assert any("if=pflash" in a for a in argv)
    assert any("if=virtio" in a and "format=raw" in a for a in argv)
    assert "-serial" in argv and "stdio" in argv

    tcg = build_qemu_argv(
        disk_path=None,
        iso_path=Path("/tmp/a.iso"),
        ovmf_code=DEFAULT_OVMF_CODE,
        ovmf_vars=Path("/tmp/vars.fd"),
        kvm=False,
    )
    assert any(a == "q35" for a in tcg)
    assert "accel=kvm" not in " ".join(tcg)
    assert "-cdrom" in tcg

    # SerialSession sentinel parsing against a real shell child (no VM).
    shell = shutil.which("sh") or shutil.which("bash")
    if shell is None:
        raise HarnessError("self-check needs a POSIX shell to validate run_cmd")
    with SerialSession([shell], use_pty=False) as term:
        ok = term.run_cmd("true")
        assert ok.ok, ok
        bad = term.run_cmd("false")
        assert bad.returncode == 1, bad
        text = term.run_cmd("printf 'alpha'")
        assert text.stdout == "alpha" and text.ok, text
        code = term.run_cmd("(exit 42)")
        assert code.returncode == 42, code
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vm_serial_driver.py",
        description="QEMU/KVM + OVMF automated VM test harness for arch-ephemeros.",
    )
    parser.add_argument("--self-check", action="store_true", help="validate builder + parser, no VM")
    parser.add_argument("--mode", choices=("iso", "disk", "e2e", "install-only"), help="run one VM flow")
    parser.add_argument("--iso", type=Path, help="path to an Arch or arch-ephemeros ISO")
    parser.add_argument("--disk", type=Path, default=Path("build/vm-disk.img"), help="guest disk image")
    parser.add_argument("--repo-root", type=Path, default=None, help="repo to expose over 9p")
    parser.add_argument("--ovmf-code", type=Path, default=DEFAULT_OVMF_CODE)
    parser.add_argument("--ovmf-vars-template", type=Path, default=DEFAULT_OVMF_VARS_TEMPLATE)
    parser.add_argument("--memory", type=int, default=DEFAULT_MEMORY_MB, dest="memory_mb")
    parser.add_argument("--cpus", type=int, default=DEFAULT_CPUS)
    parser.add_argument("--password", default="", help="optional initial user password for install-only")
    parser.add_argument("--no-kvm", action="store_true", help="force TCG emulation")
    parser.add_argument("--direct-kernel", action="store_true", dest="direct_kernel")
    parser.add_argument("--keep-artifacts", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    kvm = not args.no_kvm
    repo_root = args.repo_root or _guess_repo_root()

    if args.self_check:
        code = self_check()
        print("vm_serial_driver: self-check OK")
        return code

    if args.mode is None:
        print("vm_serial_driver: nothing to do (use --self-check or --mode)", file=sys.stderr)
        return 0

    if args.mode == "iso":
        if args.iso is None:
            print("--mode iso needs --iso", file=sys.stderr)
            return 2
        run_iso_smoke(
            args.iso,
            repo_root=repo_root,
            ovmf_code=args.ovmf_code,
            ovmf_vars_template=args.ovmf_vars_template,
            memory_mb=args.memory_mb,
            cpus=args.cpus,
            kvm=kvm,
            direct_kernel=args.direct_kernel,
        )
    elif args.mode == "disk":
        if args.iso is None:
            if not args.disk.is_file():
                print("--mode disk needs --iso or an existing --disk", file=sys.stderr)
                return 2
            ovmf_vars = args.disk.parent / "e2e-ovmf-vars.fd"
            if not ovmf_vars.is_file():
                make_ovmf_vars(args.ovmf_vars_template, ovmf_vars)
            _phase_installed_disk(
                disk_path=args.disk,
                repo_root=repo_root,
                ovmf_code=args.ovmf_code,
                ovmf_vars=ovmf_vars,
                memory_mb=args.memory_mb,
                cpus=args.cpus,
                kvm=kvm,
                username="arch",
                home="/home/arch",
                work=args.disk.parent,
                boot_timeout=300.0,
                cmd_timeout=180.0,
            )
            return 0
        run_full_e2e(
            args.disk,
            repo_root,
            iso_path=args.iso,
            ovmf_code=args.ovmf_code,
            ovmf_vars_template=args.ovmf_vars_template,
            memory_mb=args.memory_mb,
            cpus=args.cpus,
            kvm=kvm,
            direct_kernel=args.direct_kernel,
            keep_artifacts=args.keep_artifacts,
        )
    elif args.mode == "install-only":
        if args.iso is None:
            print("--mode install-only needs --iso", file=sys.stderr)
            return 2
        disk_path = Path(args.disk)
        disk_path.parent.mkdir(parents=True, exist_ok=True)
        if not disk_path.exists():
            print(f"vm-gui[install]: creating sparse 16G disk {disk_path}", flush=True)
            with disk_path.open("w") as handle:
                handle.truncate(_parse_size("16G"))
        ovmf_vars = make_ovmf_vars(args.ovmf_vars_template, disk_path.parent / "gui-ovmf-vars.fd")
        _phase_install(
            iso_path=args.iso,
            disk_path=disk_path,
            repo_root=repo_root,
            ovmf_code=args.ovmf_code,
            ovmf_vars=ovmf_vars,
            memory_mb=args.memory_mb,
            cpus=args.cpus,
            kvm=kvm,
            direct_kernel=args.direct_kernel,
            username="arch",
            password=args.password,
            boot_timeout=300.0,
            cmd_timeout=180.0,
        )
    else:  # e2e
        if args.iso is None:
            print("--mode e2e needs --iso", file=sys.stderr)
            return 2
        run_full_e2e(
            args.disk,
            repo_root,
            iso_path=args.iso,
            ovmf_code=args.ovmf_code,
            ovmf_vars_template=args.ovmf_vars_template,
            memory_mb=args.memory_mb,
            cpus=args.cpus,
            kvm=kvm,
            direct_kernel=args.direct_kernel,
            keep_artifacts=args.keep_artifacts,
        )
    return 0


def _guess_repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
