"""Renode: the first substrate that answers for the STM32 generator.

`stm32.py` has generated an embassy-stm32 crate since the day it was written
and it has never run on anything. The ESP path has a virtual device, a browser
and -- for anybody with a board -- silicon; the STM32 path has had a compiler
and a promise. This module is the substrate that turns the promise into an
observation: Renode boots the real ELF, on a description of the real part, and
the same exchange script the other substrates are compared against runs down a
socket into `sysbus.usart2`.

WHAT THIS IS. An external tool, driven from Python, reported honestly -- the
same shape as `k8s.py` and for the same reason. Renode is launched headless
with its Monitor on a TCP port, handed a generated `.resc`, and left running;
the UART becomes a second TCP port that `RenodeLink` speaks `esp_rom.Link`
over, so every caller already written against `Link` works unchanged. Nothing
here reimplements Renode, parses its internals, or pretends its absence is a
pass: with no `renode` on PATH the callers skip and say so, and `install_hint`
names the exact tarball.

WHERE DETERMINISM COMES FROM, AND WHERE IT DOES NOT. Not from Renode. Renode's
virtual time is repeatable in principle, but this drives it over a socket from
a host process on a wall clock, and the interleaving of "when did the host's
byte arrive" against "how far has the emulated CPU got" is not reproducible
from here. The determinism the comparison rests on is the loader's STREAM
CLOCK -- the same `--clock=stream` the virtual device uses, where the model
advances per input frame rather than per second -- so the frame sequence is a
function of the input and nothing else. Renode is asked to be a correct CPU,
not a stopwatch.

THE HONEST LIMIT, SAID OUT LOUD. **Renode does not model flash programming
faithfully.** `flash` in the platform description is a `Memory.MappedMemory`:
it accepts a store to 0x08000000 regardless of what the flash controller's
lock bits say, it never asserts BSY, and it never requires an erase before a
write. So firmware that forgets to unlock the controller, forgets to erase a
sector, or writes without polling BSY runs perfectly here and fails on
silicon. A stored payload surviving `machine Reset` in Renode is evidence that
the code PATH is right -- the right bytes at the right address, read back
after a power cycle -- and it is not evidence that the flash sequence is. That
distinction is the whole reason it is written here rather than discovered on a
bench.

WHAT WAS DELIBERATELY NOT DONE. No Robot Framework: Renode's own test harness
is a second test runner to install, configure and debug, and the thing under
test is a socket conversation that `unittest` can hold perfectly well. No GDB
stub, no `sysbus WriteDoubleWord` pokes and no register inspection -- a
substrate that can reach inside the machine stops being a substitute for one
that cannot, and every other substrate in this project is interrogated only
through its wire. No attempt to install Renode automatically: `install_hint`
prints the commands and a person or a CI job runs them, because a library that
downloads and unpacks a 200 MB tarball behind somebody's back is a library
nobody should trust.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from model_based.device import CHIPS, Chip, DeviceError
from model_based.esp_rom import Link
from model_based.stm32 import DEFAULT_USART

#: Pinned, for the reason every other version in this project is pinned: a
#: platform description that is accepted today and rejected next Tuesday is
#: worse than one that names the simulator it was written against. 1.17.0 is
#: the release whose `platforms/cpus/stm32f4.repl` the `.repl` beside this
#: file overrides, and whose monitor syntax `script_for` emits.
RENODE_VERSION = "1.17.0"

#: The portable build: a self-contained tree with the runtime inside it, so
#: there is no .NET or Mono to install first. `renode-1.17.0.linux.tar.gz`
#: exists too and wants a system runtime; the portable one is what CI uses.
RENODE_TARBALL = f"renode-{RENODE_VERSION}.linux-portable.tar.gz"

RENODE_URL = (
    "https://github.com/renode/renode/releases/download/"
    f"v{RENODE_VERSION}/{RENODE_TARBALL}"
)

#: The part this module stands in for. Looked up in `CHIPS` rather than
#: assumed: at the time of writing it is NOT in the catalogue, because
#: `device.py`'s rule is that listing a part nobody has run is how a catalogue
#: becomes a promise it cannot keep. `target_chip` below is the one place that
#: notices, and it says exactly that rather than computing with zeros.
TARGET_CHIP = "stm32f407vg"

#: The machine's name in the Monitor. It becomes the prompt -- `(stm32f407vg)`
#: rather than `(machine-0)` -- which is the only reason it is worth naming.
MACHINE_NAME = "stm32f407vg"

#: The UART the generated firmware talks over, spelled the way the sysbus
#: names it. Derived from `stm32.DEFAULT_USART` rather than written out, so
#: that moving the firmware to another USART moves the connector with it
#: instead of producing a machine that boots and says nothing.
UART_PERIPHERAL = f"sysbus.{DEFAULT_USART['peripheral'].lower()}"

#: The socket terminal's name inside the emulation. Arbitrary, and referenced
#: twice, so it is a constant rather than a string typed twice.
TERMINAL_NAME = "uart"

#: The last thing the generated script does. Its presence in the log is how
#: `start` knows the script ran to the end, and its ABSENCE is how a broken
#: run is caught.
#:
#: This matters more than it looks. An error inside an included script aborts
#: the rest of that script and leaves Renode running -- so a `sysbus LoadELF`
#: that fails takes `start` down with it while the socket terminal, created a
#: line earlier, is already listening. Waiting only for that socket therefore
#: reports a machine that loaded nothing and never started as a healthy
#: emulation, and every test downstream goes green against it. That happened.
#:
#: The sentinel is this project's own string rather than a pattern matched
#: against Renode's error wording, because detection must not depend on
#: phrasing that can change between releases. Renode's wording is used only to
#: EXPLAIN a failure that the sentinel has already caught.
READY_SENTINEL = "model-based-renode-ready"

#: How Renode's Monitor announces a command it could not run. Used to turn
#: "the script did not finish" into "the script did not finish BECAUSE", and
#: for nothing else.
MONITOR_ERROR = "There was an error executing command"


# --------------------------------------------------------------------------
# Finding the thing
# --------------------------------------------------------------------------


def renode_binary() -> str | None:
    """The launcher, or `None`. `$RENODE` wins over `PATH`.

    Same precedence as `verify.CARGO`: an explicit environment variable beats
    whatever happens to be on `PATH`, because the portable tarball is normally
    unpacked somewhere a person chose and not onto the system path at all.
    """
    return os.environ.get("RENODE") or shutil.which("renode")


def install_hint() -> str:
    """The exact tarball and the exact commands, not a pointer to a website."""
    return (
        f"Renode {RENODE_VERSION} is not on PATH. The portable build carries "
        "its own runtime, so there is nothing else to install:\n"
        f"\n    curl -fL -o /tmp/{RENODE_TARBALL} \\\n"
        f"        {RENODE_URL}\n"
        "    mkdir -p ~/.local/renode ~/.local/bin\n"
        f"    tar -xzf /tmp/{RENODE_TARBALL} -C ~/.local/renode --strip-components=1\n"
        "    ln -sf ~/.local/renode/renode ~/.local/bin/renode\n"
        "\nThen put ~/.local/bin on PATH, or set RENODE to the launcher's full "
        "path -- this module reads $RENODE first for exactly that case. The "
        "version is pinned because the platform description this package ships "
        f"overrides Renode {RENODE_VERSION}'s bundled `platforms/cpus/"
        "stm32f4.repl`, and a different release may bundle different numbers."
    )


def platform_description() -> Path:
    """The `.repl` shipped inside this package.

    Resolved against `__file__` rather than through `importlib.resources.
    as_file`, which is the same choice `service.py` makes for `editor.html`
    and here it is forced: Renode needs a real path on a real filesystem for
    the whole life of the process, and `as_file` hands back a path whose
    lifetime is a context manager's. A path next to the module is present in a
    wheel wherever the package is -- see `test_renode.py`, which asserts it
    lives under the package directory rather than beside the repository.
    """
    return Path(__file__).resolve().parent / "platforms" / "stm32f407vg.repl"


def target_chip() -> Chip:
    """The catalogue entry Renode is standing in for, or a refusal that says so.

    `stm32f407vg` may not be in `CHIPS`. When it is not, every number this
    module would otherwise check an image against -- flash size, RAM size --
    is simply absent, and defaulting them to zero would turn "we do not know
    whether it fits" into "it fits".
    """
    chip = CHIPS.get(TARGET_CHIP)
    if chip is None:
        raise DeviceError(
            f"{TARGET_CHIP!r} is not in `device.CHIPS`, so there is nothing to "
            "check an image against. Renode can still boot an ELF -- it needs "
            "only the platform description -- but the flash and RAM limits "
            "this module compares against come from the catalogue entry, and "
            "without one they would have to be invented. Add the part to "
            f"`device.CHIPS`; known: {', '.join(sorted(CHIPS)) or '(none)'}."
        )
    return chip


# --------------------------------------------------------------------------
# The platform description, read back
# --------------------------------------------------------------------------

#: One `name: value` attribute line inside a `.repl` entry. Enough of the
#: format to read back the three numbers this package overrides, and no more:
#: a general `.repl` parser is Renode's job and duplicating it here would be a
#: second description of the format that could disagree with the first.
_ATTRIBUTE = re.compile(r"^\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*:\s*(?P<value>\S+)\s*$")
_ENTRY = re.compile(r"^(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*:")


def platform_attributes(text: str | None = None) -> dict[str, dict[str, int]]:
    """`{entry: {attribute: number}}` for the numeric attributes in the `.repl`.

    Exists so the tests can assert the NUMBERS rather than grep for a
    substring: `0x100000` appearing somewhere in the file is not the same
    claim as `flash.size` being 1 MiB, and only the second one is what keeps
    an oversized image from passing.
    """
    text = platform_description().read_text(encoding="utf-8") if text is None else text
    entries: dict[str, dict[str, int]] = {}
    current: str | None = None
    for line in text.splitlines():
        stripped = line.split("//")[0].rstrip()
        if not stripped.strip():
            continue
        if not stripped[0].isspace():
            match = _ENTRY.match(stripped)
            current = match.group("name") if match else None
            if current is not None:
                entries.setdefault(current, {})
            continue
        match = _ATTRIBUTE.match(stripped)
        if match is None or current is None:
            continue
        try:
            entries[current][match.group("name")] = int(match.group("value"), 0)
        except ValueError:
            continue    # a string, a reference or a range: not ours to read
    return entries


def platform_disagreements() -> list[str]:
    """Where the `.repl` and the catalogue entry describe different parts.

    Two descriptions of one part's memory map will eventually disagree --
    `device.py` says so about linker scripts and the same is true here -- so
    the disagreement is made a checkable thing rather than left to be found by
    a run that passes on one and fails on the other. Empty means they agree.
    """
    chip = target_chip()
    attributes = platform_attributes()
    out: list[str] = []
    flash = attributes.get("flash", {}).get("size")
    sram = attributes.get("sram", {}).get("size")
    if chip.flash_bytes and flash != chip.flash_bytes:
        out.append(
            f"the platform description gives flash {flash:#x} bytes and "
            f"`CHIPS[{TARGET_CHIP!r}]` gives {chip.flash_bytes:#x}"
        )
    # `memory` when the entry carries a linker layout, `ram_bytes` otherwise --
    # rather than only the first, which would make this check quietly inert
    # against a catalogue entry that has no `MemoryLayout`. An agreement check
    # that does nothing is worse than no check, because it reads as one.
    ram = chip.memory.ram_bytes if chip.memory is not None else chip.ram_bytes
    where = "memory.ram_bytes" if chip.memory is not None else "ram_bytes"
    if sram is not None and ram and sram != ram:
        out.append(
            f"the platform description gives sram {sram:#x} bytes and "
            f"`CHIPS[{TARGET_CHIP!r}].{where}` gives {ram:#x}"
        )
    return out


# --------------------------------------------------------------------------
# Ports
# --------------------------------------------------------------------------

#: How many numbers `free_port` will try before giving up. See the comment in
#: the function: the retry is not what makes the result safe, it is what makes
#: an unlucky result recoverable.
PORT_ATTEMPTS = 8

#: Numbers already handed out in this process. Binding 0 twice in quick
#: succession usually gives two different numbers, but "usually" is not a
#: guarantee, and a UART port that collides with a monitor port is a failure
#: whose symptom is Renode answering monitor commands with firmware output.
_HANDED_OUT: set[int] = set()


def free_port() -> int:
    """A port nothing is listening on, by binding 0 and reading it back.

    This is a race and it is worth being explicit about which one. Between the
    probe socket closing and Renode binding the number, the kernel is free to
    give it to somebody else. That window is microseconds wide, only one
    process here is opening listening sockets, and -- this is the part that
    makes it tolerable -- LOSING is loud: Renode refuses to start and says the
    address is already in use, rather than silently attaching to whatever else
    is there. The alternative, passing `--port 0` and parsing the number back
    out of Renode's log, trades a microsecond race for a log-format
    dependency, which is the worse of the two.

    `SO_REUSEADDR` is deliberately NOT set on the probe. With it, the probe
    would happily bind a port sitting in TIME_WAIT that Renode -- which does
    not set it -- would then be refused.

    The retries cover the other half: a number already handed out in this
    process, and the transient `OSError` a busy machine can produce.
    """
    last: OSError | None = None
    for _ in range(PORT_ATTEMPTS):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
        except OSError as exc:
            last = exc
            continue
        if port in _HANDED_OUT:
            continue
        _HANDED_OUT.add(port)
        return port
    raise RuntimeError(
        f"could not find a free TCP port in {PORT_ATTEMPTS} attempts "
        f"({last if last else 'every number was one already handed out'})"
    )


# --------------------------------------------------------------------------
# The script
# --------------------------------------------------------------------------


def script_for(elf: Path, uart_port: int, *, monitor_port: int) -> str:
    """The `.resc` that builds the machine, wires its UART out, and starts it.

    Generated rather than shipped as a file with placeholders, because two of
    the four things in it -- the two port numbers -- are chosen at runtime, and
    a template with holes in it is a file that can be read as if it were the
    thing that runs.

    `monitor_port` is not a monitor command; it is a command-line option. It
    appears here as a comment so that a saved script says which monitor the run
    it came from was driven through, which is the first question anybody asks
    of a `.resc` found in a temporary directory.
    """
    for path in (elf, platform_description()):
        if re.search(r"\s", str(path)):
            # The Monitor's `@path` form has no quoting: whitespace ends the
            # token. Refusing here beats a Renode error that names a truncated
            # path nobody typed.
            raise ValueError(
                f"{path} contains whitespace, and Renode's `@path` syntax has "
                "no way to quote it. Put the ELF somewhere without spaces."
            )
    repl = platform_description()
    return f"""\
:name: {MACHINE_NAME}
:description: The generated firmware on a description of the real F407VG.

# @generated by model_based.renode. The Monitor for this run is on
# 127.0.0.1:{monitor_port} (renode --port {monitor_port}); the firmware's UART
# is on 127.0.0.1:{uart_port}.

mach create "{MACHINE_NAME}"

# Not Renode's bundled `platforms/cpus/stm32f4.repl` directly: that one
# describes the largest part in the family, and an image that fits it and not
# the real F407VG must not pass. This description includes it and cuts the
# flash and the SRAM back to the datasheet's numbers.
machine LoadPlatformDescription @{repl}

# The third argument -- `false` -- is MANDATORY and is the whole reason this
# line is generated rather than copied from a tutorial. Left off, the socket
# terminal greets whoever connects with telnet negotiation: IAC DO BINARY,
# IAC WILL ECHO, IAC WILL SUPPRESS_GO_AHEAD, IAC WONT LINEMODE. Those twelve
# bytes arrive on the same stream the firmware's first frame does, the loader
# reads them as payload, and the first frame is corrupt -- reported as a
# checksum failure on a frame that was never wrong, which is a very expensive
# hour. `false` means "do not emit the configuration bytes".
emulation CreateServerSocketTerminal {uart_port} "{TERMINAL_NAME}" false
connector Connect {UART_PERIPHERAL} {TERMINAL_NAME}

# After the connector, so that nothing the firmware says before the host
# connects is written into a terminal that does not exist yet.
sysbus LoadELF @{elf}

start

# The last line, and load-bearing. An error anywhere above aborts the rest of
# this script and leaves Renode running with a socket terminal already
# listening, so "the port accepted a connection" is NOT evidence that the
# machine was built, that the image loaded, or that anything is executing.
# This is: it can only be reached by getting through every line above it.
log "{READY_SENTINEL}"
"""


# --------------------------------------------------------------------------
# The link
# --------------------------------------------------------------------------


class RenodeLink(Link):
    """`esp_rom.Link` over the socket terminal Renode opened for the UART.

    The point of implementing the existing interface rather than a new one is
    that `verify`'s exchange loop, the comparison against the model and every
    test written against a `Link` work here unchanged -- the only thing this
    substrate changes is which socket the bytes go down.
    """

    #: A cap on one drain, for the same reason `esp_rom.Application` has one:
    #: a peer that talks forever must not be able to make `read_available`
    #: never return.
    DRAIN_LIMIT = 1 << 16

    #: How long one `sendall` may block. The emulated UART's buffer is small
    #: and the emulation drains it at the modelled baud rate, so a large write
    #: genuinely does have to wait -- but not forever, and not silently.
    WRITE_TIMEOUT = 5.0

    def __init__(self, sock: socket.socket, owner: "Renode | None" = None) -> None:
        self.socket = sock
        #: The emulation this link belongs to, when there is one. `reset` is a
        #: Monitor command, not something that can be done to a socket, so a
        #: link handed a bare socket can be read and written and not reset --
        #: and says so rather than pretending the reset happened.
        self.owner = owner
        self.closed = False

    @classmethod
    def connect(
        cls, port: int, *, timeout: float = 10.0, owner: "Renode | None" = None
    ) -> "RenodeLink":
        """Waits for the socket terminal to accept, then holds the connection.

        Retried rather than attempted once: Renode opens the listening socket
        somewhere inside the script, and a host that connects the instant the
        process exists is connecting before there is anything to connect to.
        """
        deadline = time.monotonic() + timeout
        last: OSError | None = None
        while time.monotonic() < deadline:
            try:
                sock = socket.create_connection(("127.0.0.1", port), 0.5)
            except OSError as exc:
                last = exc
                time.sleep(0.05)
                continue
            # Non-blocking is the resting state, because `read_available`
            # promises never to wait. `write` borrows a timeout for the
            # duration of one `sendall` and hands it straight back.
            sock.settimeout(0.0)
            return cls(sock, owner=owner)
        raise RuntimeError(
            f"nothing accepted on 127.0.0.1:{port} within {timeout:g}s ({last}). "
            "Renode opens the UART socket from the generated script, so this "
            "usually means the script failed; the log says why."
        )

    def write(self, data: bytes) -> None:
        if self.closed:
            raise RuntimeError("this link is closed")
        try:
            self.socket.settimeout(self.WRITE_TIMEOUT)
            self.socket.sendall(data)
        except OSError as exc:
            raise RuntimeError(
                f"the emulated UART stopped accepting bytes ({exc}). Renode "
                "closes the socket terminal when the emulation is torn down."
            ) from None
        finally:
            try:
                self.socket.settimeout(0.0)
            except OSError:     # pragma: no cover - the socket already went
                pass

    def read_available(self) -> bytes:
        """Everything that has arrived, and no waiting for anything that has not.

        A short read is normal and is not an error: the emulated UART delivers
        a byte at a time at the modelled baud rate, so a caller that wants a
        whole frame loops on this until the frame is there. That is what the
        interface already promised and what every other `Link` does.
        """
        if self.closed:
            return b""
        out = bytearray()
        while len(out) < self.DRAIN_LIMIT:
            try:
                chunk = self.socket.recv(4096)
            except (BlockingIOError, InterruptedError):
                break
            except OSError:
                # A reset connection is the emulation going away, which is a
                # thing a caller polling for telemetry should see as "no more
                # bytes" and then discover properly from the log.
                self.closed = True
                break
            if not chunk:
                self.closed = True
                break
            out += chunk
        return bytes(out)

    def reset(self, into_bootloader: bool) -> None:
        """`machine Reset`, and a refusal for the thing that does not exist.

        There is no ROM serial loader on an STM32F407VG, and there is certainly
        not one in Renode. `into_bootloader=True` is an ESP-shaped request, and
        answering it with a plain reset would hand the caller a running
        application while it waited for a loader to say hello.
        """
        if into_bootloader:
            raise RuntimeError(
                "there is no ROM serial loader to reset into: this is an "
                "STM32F407VG under Renode, not an ESP part. Reset it into the "
                "application with `reset(into_bootloader=False)`."
            )
        if self.owner is None:
            raise RuntimeError(
                "this link was not opened by a `Renode`, so there is no "
                "Monitor to issue `machine Reset` on."
            )
        self.owner.reset()

    def close(self) -> None:
        self.closed = True
        try:
            self.socket.close()
        except OSError:      # pragma: no cover - closing a gone socket
            pass


# --------------------------------------------------------------------------
# The emulation
# --------------------------------------------------------------------------

#: Trailing prompt from Renode's Monitor. It is the machine name once a
#: machine exists and `monitor` before that, so it is matched by shape.
_PROMPT = re.compile(r"\(([^()\n]*)\)\s*$")

#: ANSI colour and telnet IAC noise, stripped from monitor replies. `--plain`
#: removes the first on Renode's side; the pattern stays because a reply that
#: is compared against an expected string must not depend on that flag.
_ANSI = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]")
_IAC = re.compile(rb"\xff[\xfb-\xfe].|\xff\xfa.*?\xff\xf0", re.DOTALL)


def _clean(data: bytes) -> str:
    return _ANSI.sub(b"", _IAC.sub(b"", data)).decode("utf-8", "replace")


@dataclass
class Renode:
    """A running headless Renode, its Monitor, its UART and its log.

    Constructed by `start`. The fields are public because a failure here is
    almost always diagnosed by looking at exactly them -- which script was
    written, which ports it used, what the log said.
    """

    binary: str
    elf: Path
    workdir: Path
    script: Path
    uart_port: int
    monitor_port: int
    process: subprocess.Popen
    #: Where Renode's stdout and stderr go. A FILE rather than a pipe: nothing
    #: drains a pipe while the emulation runs, and a full pipe buffer stops
    #: the simulator dead -- a hang whose cause is invisible, which is the
    #: worst kind. See `log`.
    log_path: Path
    #: The log, captured before the working directory is removed, so that a
    #: report assembled after `stop` still has it.
    _log_text: str | None = None
    _link: RenodeLink | None = None
    _monitor: socket.socket | None = None

    #: How long `start` waits for the script to get as far as opening the UART
    #: socket. Generous: on a cold machine the portable build unpacks its
    #: runtime on first use.
    DEFAULT_TIMEOUT = 60.0

    @classmethod
    def start(cls, elf: Path | str, *, timeout: float = DEFAULT_TIMEOUT) -> "Renode":
        """Launches Renode headless on `elf` and waits for its UART socket.

        Headless is `--disable-xwt` (an alias for the newer `--disable-gui`;
        both are accepted, and the alias is used because every CI recipe in
        the wild spells it that way). `--port` puts the Monitor on a TCP
        socket, and `--plain` takes the ANSI colour codes out of both the
        Monitor and the log.

        The generated script is then sent over that Monitor rather than given
        as `-e include @script`, because in telnet mode Renode's report of a
        command it could not run goes to the Monitor connection and not to
        stdout: with `-e`, a script that failed leaves no reason anywhere this
        process can read.

        `--console` is NOT passed, and that is the one option choice here
        worth a sentence. It puts the Monitor on the same stdout the log goes
        to, so a parsed reply and a log line become the same bytes and telling
        them apart means guessing. The TCP Monitor keeps them separate, which
        is what makes `monitor()` able to return an answer rather than a
        plausible substring of one.
        """
        binary = renode_binary()
        if binary is None:
            raise RuntimeError(install_hint())
        elf = Path(elf).resolve()
        if not elf.is_file():
            raise FileNotFoundError(f"no ELF at {elf}")

        workdir = Path(tempfile.mkdtemp(prefix="mbsys-renode-"))
        uart_port = free_port()
        monitor_port = free_port()
        script = workdir / "run.resc"
        script.write_text(
            script_for(elf, uart_port, monitor_port=monitor_port), encoding="utf-8"
        )
        log_path = workdir / "renode.log"
        handle = log_path.open("wb")
        try:
            process = subprocess.Popen(
                [binary, "--disable-xwt", "--plain",
                 "--port", str(monitor_port)],
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                cwd=workdir,
            )
        finally:
            # The child holds its own descriptor; keeping ours open only makes
            # the file look busy to whoever tries to clean up after a crash.
            handle.close()

        emulation = cls(
            binary=binary, elf=elf, workdir=workdir, script=script,
            uart_port=uart_port, monitor_port=monitor_port,
            process=process, log_path=log_path,
        )
        try:
            # The script goes over the MONITOR rather than through `-e ...`,
            # and that is not a stylistic choice. In telnet mode Renode sends
            # its complaint about a command it could not run to the Monitor
            # connection, not to stdout -- so with `-e` the reason a script
            # failed is simply absent from the log, and a bad ELF is reported
            # as "the script did not finish" with nothing after it.
            reply = emulation.monitor(f"include @{script}", timeout=timeout)
            # The script FIRST, the socket second. A socket that accepts is
            # not evidence the emulation is healthy -- the terminal is opened
            # before the ELF is loaded, so a failed load leaves it listening in
            # front of a machine that never started.
            emulation._await_script(timeout, reply)
            emulation._link = RenodeLink.connect(
                uart_port, timeout=timeout, owner=emulation
            )
        except Exception as exc:
            # The log is the only thing that says WHY, and it is about to be
            # deleted with the working directory. Carrying it into the message
            # is the difference between a report somebody can act on and
            # "Renode did not start".
            tail = "\n".join(emulation.log().splitlines()[-40:])
            emulation.stop()
            raise RuntimeError(f"{exc}\n\nRenode's log said:\n{tail}") from None
        return emulation

    def _await_script(self, timeout: float, reply: str = "") -> None:
        """Confirms the generated script reached its last line, or explains.

        The rule this enforces is that a substrate which did not answer is
        never reported as success. Renode is perfectly happy to keep running
        after a command in an included script fails: it says so, abandons the
        rest of the script, and sits there with the socket terminal it had
        already opened still listening. Without this, that is indistinguishable
        from a healthy emulation for as long as nobody looks -- and every test
        downstream goes green against a machine executing nothing.

        `reply` is what the Monitor said while running the script, which is
        where the reason lives.
        """
        deadline = time.monotonic() + timeout
        while True:
            if READY_SENTINEL in self.log():
                return
            failed = self._script_errors(reply) or self._script_errors(self.log())
            if failed:
                raise RuntimeError(
                    "Renode ran the generated script and it did not finish: "
                    + failed[0]
                )
            if self.process.poll() is not None:
                raise RuntimeError(
                    f"Renode exited with status {self.process.returncode} "
                    "before the script finished"
                )
            if time.monotonic() >= deadline:
                break
            # The sentinel is a log message, and the log is flushed by Renode
            # on its own schedule; a short poll covers the gap between the
            # Monitor answering and the line appearing.
            time.sleep(0.05)
        raise RuntimeError(
            f"the generated script did not reach its last line within "
            f"{timeout:g}s and Renode reported no error. The script is at "
            f"{self.script}; the Monitor said: {reply.strip() or '(nothing)'}"
        )

    @staticmethod
    def _script_errors(log: str) -> list[str]:
        """Renode's own account of what it refused, for the message only.

        Matched loosely on purpose: the point is to put the reason in front of
        a person, and a reason that is one release out of date still names the
        command that failed. Detection is `READY_SENTINEL`'s job.
        """
        lines = log.splitlines()
        out: list[str] = []
        for index, line in enumerate(lines):
            if MONITOR_ERROR in line or "[ERROR]" in line:
                # The Monitor puts the cause on the following line or two,
                # after the command it was given, and a message that stopped
                # at "there was an error" would be the thing it replaces.
                out.append(" ".join(
                    part.strip() for part in lines[index:index + 3] if part.strip()
                ))
        return out

    # -- the running machine ----------------------------------------------

    def link(self) -> Link:
        """The firmware's UART as a `Link`."""
        if self._link is None:
            raise RuntimeError("this emulation has been stopped")
        return self._link

    def reset(self) -> None:
        """`machine Reset` -- which KEEPS what is in flash.

        That is the whole point of using it rather than tearing the machine
        down and building another one: a payload written into flash by the
        running firmware is still there afterwards, so "does this survive a
        power cycle" becomes a question this substrate can actually answer.

        The emulation is not restarted afterwards. `Reset` puts the CPU back
        at the vector table while the emulation clock keeps running, so a
        second `start` here would be Renode complaining about a machine that
        is already going.
        """
        self.monitor("machine Reset")

    def monitor(self, command: str, timeout: float = 15.0) -> str:
        """Sends one Monitor command and returns what came back.

        The reply is whatever arrives before the next prompt, with the echoed
        command and the prompt itself removed. Renode's Monitor is a REPL for
        humans first, so this is parsing a prompt and is honest about it: a
        command whose output happens to end in something shaped like `(...)`
        will be cut short, and the fix for that is not to ask this for output
        it was never designed to frame.
        """
        sock = self._monitor_socket()
        sock.sendall(command.encode("utf-8") + b"\n")
        deadline = time.monotonic() + timeout
        buffer = bytearray()
        while time.monotonic() < deadline:
            try:
                chunk = sock.recv(4096)
            except (BlockingIOError, InterruptedError, TimeoutError):
                # Nothing yet. Not an error: the Monitor answers when the
                # command it was given has finished, and `machine Reset` on a
                # cold emulation takes a moment.
                continue
            except OSError as exc:
                raise RuntimeError(f"the Monitor connection went away ({exc})") from None
            if not chunk:
                # The peer closed. `quit` does exactly this, so it is the
                # normal end of the last command rather than a failure.
                break
            buffer += chunk
            if _PROMPT.search(_clean(bytes(buffer)).rstrip()):
                break
        text = _clean(bytes(buffer))
        lines = [line.rstrip() for line in text.splitlines()]
        if lines and command.strip() in lines[0]:
            lines = lines[1:]           # the Monitor echoes what it was sent
        if lines and _PROMPT.search(lines[-1]):
            lines[-1] = _PROMPT.sub("", lines[-1]).rstrip()
        return "\n".join(line for line in lines if line).strip()

    def _monitor_socket(self) -> socket.socket:
        if self._monitor is not None:
            return self._monitor
        deadline = time.monotonic() + 30.0
        last: OSError | None = None
        while time.monotonic() < deadline:
            try:
                sock = socket.create_connection(("127.0.0.1", self.monitor_port), 1.0)
            except OSError as exc:
                last = exc
                time.sleep(0.05)
                continue
            sock.settimeout(0.2)
            # Renode greets a new Monitor connection with a version banner and
            # a prompt. Drained here -- to silence, not to a prompt, because
            # the banner's exact shape is not something to depend on -- so the
            # first `monitor()` call reads its own answer rather than the
            # welcome message.
            quiet = time.monotonic() + 1.0
            while time.monotonic() < quiet:
                try:
                    if not sock.recv(4096):
                        break
                except (TimeoutError, BlockingIOError):
                    break
                except OSError:
                    break
            self._monitor = sock
            return sock
        raise RuntimeError(
            f"the Monitor never accepted on 127.0.0.1:{self.monitor_port} ({last})"
        )

    def log(self) -> str:
        """Everything Renode has printed. Kept, and printed on failure.

        A Renode failure is almost always explained in its own log -- an
        unparsable platform description, a port already in use, an ELF for
        another architecture -- and a wrapper that discards it turns every one
        of those into the same unhelpful "it did not start".
        """
        if self._log_text is not None:
            return self._log_text
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    # -- shutting down -----------------------------------------------------

    def stop(self) -> None:
        """Quits the emulation, keeps the log, removes the working directory."""
        self._log_text = self.log()
        if self._link is not None:
            self._link.close()
            self._link = None
        if self.process.poll() is None:
            try:
                # `quit` rather than a signal, so Renode tears the emulation
                # down and releases both sockets rather than leaving them for
                # the kernel to reap after this process has moved on.
                self.monitor("quit", timeout=3.0)
            except (OSError, RuntimeError):
                pass
        if self._monitor is not None:
            try:
                self._monitor.close()
            except OSError:     # pragma: no cover
                pass
            self._monitor = None
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=10)
        shutil.rmtree(self.workdir, ignore_errors=True)

    def __enter__(self) -> "Renode":
        return self

    def __exit__(self, *_exception) -> None:
        self.stop()
