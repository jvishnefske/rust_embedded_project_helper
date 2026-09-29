# HARDWARE.md — ESP32-C3 bring-up

Four things this project claims and has **never once run against real
silicon**. This session tests all four, in about 20 minutes, on one ESP32-C3
devkit.

Read the two paragraphs below before you start, so nothing here alarms you.

**Two steps are supposed to end in something that looks like failure.**

- **Step 7** (`mbsys verify --port`) will print `NOT COMPARED` and **exit 1**.
  That is the correct, designed answer for a model with a timer. It is not a
  bug and not a regression. `verify.py:uncomparable()` refuses the
  frame-by-frame comparison on purpose, because a board running its own clock
  volunteers timer frames between the ones the harness asked for, and scoring
  that either way would be a confident statement about arithmetic nobody got
  wrong. `NOT COMPARED` and exit 1 is a pass for this model.
- **Step 5** (`mbsys watch --port`) had a predicted failure when this document
  was written — `watch` opened the port the way a flasher does and reset the
  board. That is **fixed**, and step 5 is now a real test of the fix rather
  than of the bug.

**What is being tested**

| Claim | Step | Status before today |
|---|---|---|
| 3. Generated README's flashing advice + two-socket warning | 3, 4 | never flashed a C3 |
| 1. `mbsys watch --port` decodes live telemetry from a board | 5 | never run against hardware |
| 2. The 20 Hz timer keeps its period on the chip's own clock | 6 | simulation only, where the clock *is* the input stream |
| 4. A tuning binding moves a parameter on a running node | 8 | never exercised on hardware |

Claim 3 is tested first because it is how the firmware gets onto the board;
claims 1, 2 and 4 all need a flashed part.

The README records the only hardware run so far: an **ESP32-S3** (Xtensa). The
ESP32-C3 in your hand is a RISC-V part, and those have not been run.

---

## Step 0 — Prerequisites and which port you have

### 0a. The extras `pip install -e .` does not give you

`pyserial` is **not** a base dependency. Neither is the editor's server.

```sh
cd /path/to/model-based
pip install -e '.[hardware,service]'
rustup target add riscv32imc-unknown-none-elf
cargo install espflash
```

Without `[hardware]`, every `--port` command dies with
`error: a real port needs pyserial: pip install 'model-based[hardware]'`.

### 0b. Serial permissions

```sh
groups | grep -q dialout || sudo usermod -aG dialout "$USER"   # then log out and back in
```

Without this you get `Permission denied: '/dev/ttyACM0'` and nothing else.

### 0c. Which port device do you have

```sh
ls -l /dev/serial/by-id/
lsusb | grep -Ei 'espressif|silicon labs|qinheng|ftdi|1a86|10c4|303a|0403'
```

| What you see | What it is | Device |
|---|---|---|
| `303a:1001` "Espressif USB JTAG/serial debug unit" | the chip's **own** USB-serial-JTAG — the socket the model declares | `/dev/ttyACM0` |
| `10c4:ea60` CP2102 / `1a86:7523` CH340 / `0403:6001` FTDI | a USB-to-serial **bridge**, wired to the chip's UART0 | `/dev/ttyUSB0` |

`examples/sensor-node.json` declares `"interface": "usb-serial-jtag"`, so **the
socket you want is the `303a:1001` one**. If your devkit has two USB sockets,
use the one labelled `USB` / `USB-JTAG`, not `UART` / `COM`.

```sh
export DEV=/dev/ttyACM0        # or /dev/ttyUSB0 if that is what you found
```

### 0d. One process at a time

The port is exclusive. An `espflash` monitor, a browser tab holding the port
via Web Serial, and `mbsys watch` cannot coexist. Every "port busy" error in
this session is that. Close the previous thing.

---

## Step 1 — Baseline with no board at all

Establishes what "correct" looks like before hardware is involved.

```sh
mbsys watch examples/sensor-node.json --frames 5
```

**Expected** (real output from this repo, virtual device):

```
# sensor_a  sensor.sample  virtual device
node=2  uptime_ms=50  filtered=0  readings=0  state=nominal  seq=0
node=2  uptime_ms=100  filtered=0  readings=0  state=nominal  seq=1
node=2  uptime_ms=150  filtered=0  readings=0  state=nominal  seq=2
node=2  uptime_ms=200  filtered=0  readings=0  state=nominal  seq=3
node=2  uptime_ms=250  filtered=0  readings=0  state=nominal  seq=4
```

Then:

```sh
mbsys verify examples/sensor-node.json ; echo "exit=$?"
```

**Expected** — a ledger ending:

```
ok   behaviour         0.52s  Device agrees with the model
                            16/16 telemetry frames match the model

VERIFIED (virtual device)
exit=0
```

**What it proves.** The toolchain works and the model is sound. Note the two
admissions the tool volunteers in that ledger — *"the flashed RISC-V image is
verified by digest, not executed here"* and *"their PERIOD is not tested"*.
Those are claims 2 and 3, and the rest of this document closes them.

**If it differs.** Stop; this is broken before hardware. The first run takes
~30 s because it compiles an esp-hal project; after that ~1 s.

---

## Step 2 — CLAIM 3, part one: what the generated README says

```sh
mbsys firmware examples/sensor-node.json -o /tmp/sensor-node-fw
```

**Expected** — twelve file paths on stdout, and on stderr:

```
  /tmp/sensor-node-fw/README.md says how to build and flash it

  mbsys verify examples/sensor-node.json --port DEV   flash a part and check it
  mbsys watch  examples/sensor-node.json --port DEV   decode what it then says
  mbsys watch  examples/sensor-node.json              the same, with no board
```

The two claims under test, verbatim from that generated README:

> ```sh
> rustup target add riscv32imc-unknown-none-elf
> cargo install espflash
> cargo run --release --bin firmware --target riscv32imc-unknown-none-elf
> ```
> The last line builds, flashes and opens a monitor, through the `runner` in
> `.cargo/config.toml`.

> **Development boards often have two USB sockets.** Use the one wired to the
> chip's own USB pins, not the one behind a USB-to-serial bridge. Picking
> wrong fails in the worst way: the board **flashes successfully**, so you
> believe you are fine, and then the port is silent forever because the
> telemetry is leaving by the connector you did not plug into.

**Disk warning.** `cargo` in this crate produces several hundred MB. Check
`df -h /tmp` first and delete `/tmp/sensor-node-fw` when done.

---

## Step 3 — CLAIM 3, part two: flash it the way the README says

Plug into the **`303a:1001`** socket.

```sh
cd /tmp/sensor-node-fw
cargo run --release --bin firmware --target riscv32imc-unknown-none-elf
```

**Expected.** A cargo build (first time: minutes), then espflash's progress —
`Chip type: esp32c3`, a bootloader and partition-table write, the app at
**0x10000**, `Flashing has completed!`, and the monitor opens. The telemetry
is COBS-framed little-endian binary, so **the monitor shows unreadable
garbage — that is correct**, and it is exactly why `mbsys watch` exists.

Leave with **Ctrl-C**, then confirm the port is free:

```sh
fuser -v "$DEV" 2>&1 || echo "port is free"
```

**What it proves.** That the README's three lines are sufficient on a C3, and
that the `runner = "espflash flash --monitor"` line turns `cargo run --target`
into a flash rather than an attempt to execute a cross-compiled ELF.

**If it differs.**
- `cannot find module or crate esp_hal`, or `unwinding panics are not
  supported without std` → you dropped `--target`. Both errors are the same
  cause. Do **not** run `cargo add esp_hal`; it breaks the manifest.
- `espflash: command not found` → step 0.
- Build succeeds but `cargo run` tries to execute the ELF on your host → the
  `runner` line is not being picked up. That is a claim-3 failure; report it.
- Flash succeeds but the monitor shows **nothing at all, not even garbage** →
  the two-socket failure. Go to step 4.

---

## Step 4 — CLAIM 3, part three: the two-socket warning

Only if your devkit has two sockets. Move the cable to the **other** one and
repeat step 3.

**Expected** if the warning is accurate: the flash **succeeds** — full
progress bar, `Flashing has completed!` — and the monitor is **silent
forever**.

**What it proves.** That the failure mode is the nasty one the README
describes: success followed by silence, because the ROM loader is reachable
over the bridge's UART0 while telemetry leaves by the chip's own USB pins.

**If it differs** — if the wrong socket *fails* to flash, or telemetry appears
on both — the warning is wrong and should be rewritten. Record which socket,
which USB ID, and what happened.

Put the cable back in the `303a:1001` socket.

---

## Step 5 — CLAIM 1: `mbsys watch --port` against the real board

```sh
cd /path/to/model-based
mbsys watch examples/sensor-node.json --port "$DEV" --frames 10 ; echo "exit=$?"
```

**Expected:**

```
# sensor_a  sensor.sample  /dev/ttyACM0
node=2  uptime_ms=50  filtered=0  readings=0  state=nominal  seq=0
node=2  uptime_ms=100  filtered=0  readings=0  state=nominal  seq=1
...
exit=0
```

`filtered=0` and `readings=0` are **correct** with nothing publishing
`sensor.reading` — the board has no probe attached. `state=nominal`, not
`state=0`, is the point of watching a device through its model.

**What it proves.** That the decoder — the same `cobs_decode` +
`decode_message` the verification uses — reads frames off real silicon, and
that state indices come back as names.

**A bug this step already caught, by reading.** `watch` used to build its
`SerialLink` exactly as the flasher does and then call
`reset(into_bootloader=False)`. Opening a serial port asserts DTR and RTS by
default; on a bridge board that pair is wired to IO0 and EN so opening it *is*
a reset, and on a native USB-serial-JTAG part the reset takes the whole USB
device down and kills the handle `watch` is holding. A listener must do
neither — the board is already running. It now opens with the control lines
deasserted and resets nothing. **Step 5 is the test of that fix.**

**If it differs.**
- A traceback ending in `FlashError: ... stopped responding` → the fix is
  incomplete. Send the whole traceback; this is the most useful thing the
  session can find.
- `# nothing arrived.` → check the socket first (step 4), then whether
  something else holds the port (step 0d).

---

## Step 6 — CLAIM 2: is the 20 Hz timer real?

This is the claim the tool is loudest about not having tested: *"the timers
fire on the input stream, so their frames are exact and their PERIOD is not
tested."* Here we test the period, by counting the board's frames against your
laptop's clock.

```sh
time mbsys watch examples/sensor-node.json --port "$DEV" --frames 200 --format csv > /tmp/tele.csv
```

**Expected.** `real` between **9.8 s and 10.2 s** — 200 frames at 20 Hz is 10
seconds. For reference the same command against the virtual device took
**10.069 s** on the machine this was written on, so that is a fair control.

Then check the board's own idea of time:

```sh
head -3 /tmp/tele.csv
tail -2 /tmp/tele.csv
awk -F, 'NR>2 { d = $2 - p; if (d != 50) printf "gap: %g ms after uptime_ms=%s\n", d, p } NR>1 { p = $2 }' /tmp/tele.csv | head
```

**Expected:**

```
node,uptime_ms,filtered,readings,state,seq
2,50,0,0,nominal,0
2,100,0,0,nominal,1
...
2,9950,0,0,nominal,198
2,10000,0,0,nominal,199
```

and **no gap lines at all** from the `awk`. `uptime_ms` advances by exactly 50
every frame; `seq` advances by 1 and wraps 255→0 (it is a `u8`).

**What it proves.** Two independent things: the chip's timer keeps its period
against a clock that is not its own, within ±2%; and no frames are being
dropped by the USB path, which is what the unbroken `seq` shows.

**If it differs.**
- `real` longer than 10 s but `uptime_ms` deltas all exactly 50 → the **board**
  is fine and self-consistent; the extra time is host-side. Report both
  numbers; the ratio is the answer.
- `uptime_ms` deltas that are not 50 → the chip's timer is not keeping its
  period. Claim 2 failing, and the whole reason for the step.
- `seq` skipping → frames lost between chip and host. A link failure, not a
  timer failure. Report the skip pattern.

---

## Step 7 — `mbsys verify --port`: `NOT COMPARED` is the right answer

**Expect exit 1. That is correct. Do not report it as a failure.**

```sh
mbsys verify examples/sensor-node.json --port "$DEV" ; echo "exit=$?"
```

This one **reflashes the board** — it drives the ROM loader itself rather than
shelling out to espflash — so it is also an independent test of step 3.

**Expected:**

```
ok   connect           0.0Xs  Port open
       interface              usb-serial-jtag
       reset                  usb-jtag
ok   identify          0.XXs  Chip identified
                            esp32c3, magic 0x6921506f
ok   flash             X.XXs  Image written
                            75,984 bytes in 75 blocks at 0x10000
ok   verify-flash      X.XXs  Device digest matches the image
ok   boot              X.XXs  Device booted
                            running the image that was just written
ok   behaviour         X.XXs  Device agrees with the model
                            NOT COMPARED: this model declares a timer and the part is
                            running its own clock, so the frames it volunteers between
                            the ones we asked for are not ours to predict

NOT COMPARED (hardware device)
The image was executed by the part itself.
exit=1
```

**What it proves.** Everything up to and including `boot` is hardware evidence
never collected for a RISC-V part: the ROM protocol round-trips against a C3,
the write lands, and **the chip computes the digest of its own flash and it
matches**. The final line — *"The image was executed by the part itself"* — is
the sentence step 1 could not say.

**If it differs.**
- `FAIL identify ... not an esp32c3` → a different Espressif chip; change
  `device.chip` in the model.
- `FAIL identify` with a timeout → hold **BOOT**, tap **EN/RESET**, release
  BOOT, rerun. There are no auto-reset transistors on the native USB path.
- `FAIL verify-flash` → the digest of what the flash holds does not match what
  was written. A genuine, serious finding.
- **`VERIFIED (hardware device)` with exit 0** → a bug in the opposite
  direction: the refusal did not fire. Report it.

---

## Step 8 — CLAIM 4: does a tuning binding move a parameter?

The model binds message field `alpha` → `lp.a` and `gain` → `trim.k`. The
generated `app.rs` handles it directly:

```rust
2 => {
    if let Ok(message) = channels::Tune::decode(payload) {
        self.blocks.set_lp_a(message.alpha);
        self.blocks.set_trim_k(message.gain);
    }
}
```

**There is no `mbsys tune` command.** The only shipped interface is the
editor's Device pane, so that is 8a — but 8a cannot show a parameter *moving*,
for the reason below, so 8b is the real test.

### 8a — the browser path (the shipped interface)

```sh
mbsys serve
```

prints `editor: http://127.0.0.1:8000/editor`.

**Use Chrome, Edge or Opera.** Firefox and Safari have no Web Serial and the
editor will say so in the button's tooltip. `127.0.0.1` is a secure context,
so plain http is fine.

1. Header → **Open** → `examples/sensor-node.json`.
2. Tab bar → **Device**.
3. Find the card headed **"Watch it run"**.
4. Press **"Watch a board"** — not "Watch the virtual device", which runs a
   host build and proves nothing about hardware.
5. Pick the Espressif USB JTAG/serial device in the port chooser.
6. A live **Field / Now / Range seen** table appears, with `state` shown as
   `nominal` rather than `0`.
7. Below it: number boxes **`alpha → lp.a`** and **`gain → trim.k`**, and a
   **Send** button, disabled until frames arrive.
8. Type **alpha = `0.2`**, **gain = `3.0`**, press **Send**.

**Two warnings that would otherwise waste your time:**

- **Both boxes default to `0`.** Sending without typing writes `lp.a = 0` and
  `trim.k = 0`, freezing the filter — and since `filtered` already reads 0 you
  cannot tell anything happened. Always type both values.
- **With nothing publishing `sensor.reading`, `raw` is 0 forever**, so
  `filtered` is 0 whatever `alpha` and `gain` are. **The Device pane has no
  control that sends a Reading.** So 8a can show only that the node accepts a
  tuning frame and keeps running. That is a gap in the editor, not a firmware
  failure.

**What 8a proves.** That browser → `/device/tune` → Web Serial delivers a
well-formed frame and the node does not stall. Watch `seq` keep incrementing
across the Send. **If the node goes silent after Send, that is a real
finding.**

### 8b — the actual test of claim 4

Stop the browser (press **Stop** in the card) so the port is free. Save as
`/tmp/mbtune.py`:

```python
#!/usr/bin/env python3
"""Send a reading and two tuning frames to a running node; decode what it says.

Uses the project's own encoder and decoder — there is no second
implementation of the wire format here.
"""
import json, sys, time, serial
from model_based.project import document_from_dict
from model_based.verify import cobs_encode, encode_message, watched

MODEL, PORT = sys.argv[1], sys.argv[2]
doc = document_from_dict(json.load(open(MODEL)))
dev, chans = doc.device, doc.channels
types = {t.name: t for t in chans.types}
kind = {c.name: c.type for c in chans.channels}
index = [c.name for c in chans.channels]

def frame(channel, values):
    return cobs_encode(bytes([index.index(channel)])
                       + encode_message(types[kind[channel]], values))

port = serial.Serial()
port.port, port.baudrate, port.timeout = PORT, dev.baud, 0.05
port.dtr = False     # the application answers a host that does NOT assert DTR
port.rts = False     # asserting RTS pulls EN low on a native USB-serial-JTAG part
port.open()
time.sleep(0.3)
port.reset_input_buffer()

def show(label, seconds=1.0):
    buf, end = bytearray(), time.monotonic() + seconds
    while time.monotonic() < end:
        buf += port.read(port.in_waiting or 1)
    result = watched(doc, dev, bytes(buf))
    if not result["samples"]:
        print(f"  [{label}] NOTHING ARRIVED")
        return
    for sample in result["samples"][-2:]:
        row = dict(sample)
        for field, names in result["states"].items():
            if 0 <= int(row.get(field, -1)) < len(names):
                row[field] = names[int(row[field])]
        print(f"  [{label}] " + "  ".join(f"{k}={v}" for k, v in row.items()))

show("baseline, no reading yet")
port.write(frame("sensor.reading", {"raw": 25.0}))
show("after raw=25.0")
port.write(frame("sensor.tune", {"alpha": 0.2, "gain": 3.0}))
show("after gain=3.0   <-- CLAIM 4")
port.write(frame("sensor.tune", {"alpha": 0.2, "gain": 1.0}))
show("after gain=1.0   <-- CLAIM 4")
port.close()
```

```sh
python3 /tmp/mbtune.py examples/sensor-node.json "$DEV"
```

**Expected** — these are the real numbers from the generated firmware's host
build driven through exactly this sequence. `uptime_ms` and `seq` will differ;
`filtered`, `readings` and `state` should not:

```
  [baseline, no reading yet]     ... filtered=0.0    readings=0  state=nominal
  [after raw=25.0]               ... filtered=24.64  readings=1  state=nominal
  [after gain=3.0   <-- CLAIM 4] ... filtered=74.99  readings=1  state=alarm
  [after gain=1.0   <-- CLAIM 4] ... filtered=24.95  readings=1  state=nominal
```

**What it proves — all at once:**

- `readings` 0 → 1: the **input** binding works; a `sensor.reading` frame
  raised the `arrived` event on the real chip.
- `filtered` 0 → ~25: the low-pass runs on the chip's own timer.
- `filtered` ~25 → **~75** after `gain=3.0`: **claim 4.** A parameter on a
  running node moved, with nothing regenerated, recompiled or reflashed.
- `state` `nominal` → **`alarm`**: the change propagated through the block
  diagram into the state machine, whose guard is `filtered > 30.0`. The
  strongest available evidence that the parameter is genuinely live.
- Back to ~25 and `nominal` after `gain=1.0`: reversible, so it was a
  parameter write and not a one-way corruption.

**If it differs.**
- `readings` stays 0 → the input binding is the problem; everything after is
  meaningless until that is fixed.
- `readings` reaches 1 and `filtered` rises, but `gain=3.0` changes nothing →
  **claim 4 is false**: the frame is accepted or dropped without writing
  `trim.k`. This is the headline finding. Send the whole transcript.
- `NOTHING ARRIVED` on the baseline → go back to step 5.
- The node goes silent *after* a tune frame → a crash on the tuning path.
  Serious. Power-cycle and report the exact frame that killed it.

---

## Step 9 — The wasm payload path: flash the host once, deploy for ever

Everything above reflashes a whole firmware image for every change: a cargo
build on the server, a reset into the ROM loader, ~75 KiB over the wire, about
a minute. This step is the other shape. The part gets a **model-independent
host firmware** once, and after that a new model reaches it as a **wasm
payload** written into a flash slot on a *running* board, over the same link
the telemetry comes out of. No reset, no rebuild, no toolchain — and in the
browser, no cargo anywhere at all.

This is the step with the least evidence behind it. The chain runs in CI under
Renode on an emulated STM32F407, which executes real instructions and is still
an emulator: **Renode's flash accepts a write whatever the controller's lock
bits say and never asserts BSY**, so a missing-unlock or missing-erase bug
passes there and fails here. That is precisely what this step is for.

### 9a — Flash the host firmware, once

```sh
mbsys host-firmware --chip esp32c3        # build it; prints sizes and digests
mbsys host-flash --chip esp32c3 --port /dev/ttyACM0
```

`host-firmware` prints the flash and RAM figures and the slot it reserves.
**Record them**: whether the image actually fits alongside the slot is a
number this project has only ever computed, never observed.

### 9b — Deploy a model into the running part

```sh
mbsys deploy examples/sensor-node.json --port /dev/ttyACM0
```

Expect a ledger with stages `model, wasm, payload, connect, hello, write,
verify-payload, boot, behaviour`. The one that matters is **`verify-payload`**:
the part hashes the bytes *in its own flash* and they must equal the module
the host packed. That is an attestation, not a transfer receipt.

### 9c — The things an emulator cannot answer

Do these in order and report each, because each is a different failure:

1. **Deploy a second, different model with no power cycle.** Change a gain in
   the document first, so the telemetry visibly differs. The point is that the
   erase happened and the new bytes took.
2. **Corrupt one deliberately.** Deploy, and while it is running, deploy a
   payload you have truncated by a few bytes. Expected: refused with a CRC
   error, **and the previous model keeps running** — the node must not go
   dark because a deploy was bad.
3. **Power-cycle the board.** Unplug it, plug it back in. The stored payload
   must come back by itself, with no host involved.
4. **Deploy from the browser.** `mbsys serve`, open the Device pane, and use
   the Deploy card: *Build payload in this page*, then *Deploy to a board*.
   The module is emitted by Python running in the tab under Pyodide — no
   server-side build. No test can answer a Web Serial port chooser, which is
   why this one is here and not in CI.

### What to send back for step 9

- The full output of `mbsys host-firmware --chip esp32c3` — the size figures
  especially.
- The whole `mbsys deploy` ledger, both digests from `verify-payload`.
- For each of 9c.1–9c.4: what happened, in one line, and the ledger if it
  failed.
- **9c.2 is the one to be most careful about.** "The node went dark after a
  bad deploy" is a serious finding and the emulator would never show it.
- Roughly how long a redeploy takes, against the ~1 minute of a full reflash.
  If it is not dramatically faster, the whole feature is not worth its
  complexity and that is worth knowing.

---

## Step 10 — Tidy up

```sh
rm -rf /tmp/sensor-node-fw /tmp/tele.csv
df -h /tmp
```

---

## What to send back

Paste these, in order. Say which board and which USB socket for each.

1. **The board.** Exact devkit name, and the `lsusb` line plus `/dev/...` path
   for **each** USB socket it has.
2. **Step 3** — the last ~15 lines of the `cargo run` output, and whether the
   monitor then showed binary garbage or nothing.
3. **Step 4** — if two sockets: what the *wrong* one did. "Flashed then
   silent" confirms the warning; anything else means it needs rewriting.
4. **Step 5** — the first three telemetry lines, or the full traceback.
5. **Step 6** — the `real` time, `head -3` and `tail -2` of `/tmp/tele.csv`,
   and any `awk` gap output. **Silence is the good answer — say so
   explicitly**, because an empty paste is ambiguous.
6. **Step 7** — the **whole** ledger from `ok connect` to `exit=1`. The
   `identify` magic, the `flash` byte count and the `verify-flash` digest are
   the first hardware evidence this project has for a RISC-V part.
7. **Step 8a** — whether the port enumerated, whether Send was enabled, and
   whether `seq` kept incrementing across the Send. Also: was it obvious from
   the UI that both boxes default to `0`?
8. **Step 8b** — all four lines of the transcript.
9. **Step 9** — the `host-firmware` size figures, the `deploy` ledger with both
   `verify-payload` digests, and one line for each of 9c.1–9c.4. This is the
   first time the payload loader will have touched real flash; everything
   known about it so far comes from an emulator that does not model a flash
   controller.
10. **Anything that surprised you**, and roughly how long it took. Anything you
    had to work out that this document did not tell you is a defect in this
    document.

### Known gaps, so you do not report them twice

- The Device pane has no control that publishes a `sensor.reading`, so tuning
  cannot be demonstrated from the browser alone on a bare board (step 8a).
- The tuning number boxes default to `0`, and sending those defaults silently
  zeroes both `lp.a` and `trim.k`.
- Nothing in CI can check the flash PROGRAMMING SEQUENCE. Renode's flash is a
  `MappedMemory`: it accepts writes regardless of the controller's lock state
  and never sets `BSY`. A missing unlock, a missing erase, or a write that
  races the busy flag all pass there. The Rust unit tests use a slot that
  refuses writes to unerased bytes, which catches the missing erase and
  nothing else. Step 9c exists because of this paragraph.
- `stm32f407vg` is in the catalogue having run under Renode only. If you have
  an F407 board, that is a gap worth closing and this document does not yet
  describe how — say so rather than improvising, and it will get a step.
