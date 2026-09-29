"""``mbsys`` -- the editor's document, from a terminal.

Every command here does exactly what the corresponding pane of the editor
does, over the same file. That is not duplication for its own sake: an editor
that is the only way to check a model cannot run in CI, and a CI check that
reads a different format from the editor is a check people learn to distrust.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from model_based import expr
from model_based.blocks import BlockError
from model_based.device import architecture, CHIPS
from model_based.firmware import firmware_sources
from model_based.project import (
    document_from_dict,
    document_to_dict,
    generate_sources,
    validate_document,
    write_project,
)
from model_based.render import all_renderings

EXAMPLE = Path(__file__).with_name("example-system.json")


def _load(path: Path):
    return document_from_dict(json.loads(path.read_text(encoding="utf-8")))


#: Subjects listed in full before the rest are summarised. Enough to see the
#: shape of a problem without printing a screen of it.
SUBJECTS_SHOWN = 6


def _report(findings) -> tuple[int, int]:
    """Grouped by code, because a flat list does not survive a real model.

    A twenty-state machine emits thirty-three copies of the same advice about
    guarded rows, and printed flat they bury nine unreachable states -- the
    findings that are actually bugs. Grouping is presentation only: the list
    itself, and the exit code, are unchanged.
    """
    from model_based.findings import group_findings

    for group in group_findings(findings):
        shared = group.shared_message
        head = f"{group.severity}: {group.code}"
        if group.count > 1:
            head += f" ({group.count})"
        print(head)
        if shared is not None:
            print(f"    {shared}")
            shown = list(group.subjects[:SUBJECTS_SHOWN])
            rest = group.count - len(shown)
            print(f"    {', '.join(shown)}"
                  + (f", and {rest} more" if rest else ""))
        else:
            for finding in group.findings:
                print(f"    {finding.subject}: {finding.message}")

    errors = sum(1 for f in findings if f.severity == "ERROR")
    return errors, len(findings) - errors


def cmd_validate(args) -> int:
    findings = validate_document(_load(args.path))
    errors, warnings = _report(findings)
    print(f"\n{errors} error(s), {warnings} warning(s)")
    if errors:
        return 1
    return 1 if (args.strict and warnings) else 0


def cmd_check(args) -> int:
    """Run every scenario and verify every requirement. The CI gate.

    Everything else `mbsys` does answers "does the code match the model". This
    is the one that answers "is the model right", and it is the one that
    belongs in a pipeline, because its whole output is an exit code.

    `--against-generated` makes it answer both at once, over the same
    scenarios. That flag lives here rather than in a subcommand of its own
    because the two questions share their inputs and, more to the point,
    because the failure it catches is invisible from either side alone: the
    requirements can pass against a model whose generated control law does
    something else entirely, which is what `mbsys verify` was letting through.
    """
    from model_based.checks import validate_checks, verify
    from model_based.project import _verified_machine

    document = _load(args.path)
    if not document.checks:
        print("error: this document has no checks, so there is nothing to "
              "verify. A build that verifies nothing should say so rather "
              "than pass.", file=sys.stderr)
        return 1
    if document.blocks is None or not document.blocks.blocks:
        print("error: checks run over a trace, and this document has no block "
              "diagram to trace", file=sys.stderr)
        return 1
    if not document.scenarios:
        print("error: this document has no scenarios, so there are no "
              "conditions to check anything under", file=sys.stderr)
        return 1

    machine = _verified_machine(document)
    structural = [f for f in validate_checks(
        document.requirements, document.checks, document.blocks,
        document.scenarios, machine) if f.severity == "ERROR"]
    if structural:
        for finding in structural:
            print(f"error: {finding.subject}: {finding.message}", file=sys.stderr)
        return 1

    scenarios = document.scenarios
    if args.scenario:
        chosen = [s for s in scenarios if s.id in args.scenario]
        missing = set(args.scenario) - {s.id for s in scenarios}
        if missing:
            print(f"error: no such scenario: {', '.join(sorted(missing))}. "
                  f"There is {', '.join(s.id for s in scenarios)}",
                  file=sys.stderr)
            return 1
        scenarios = chosen

    result = verify(document.blocks, scenarios, document.checks,
                    known={s.id for s in document.scenarios}, machine=machine,
                    period=document.control_period(), document=document)
    text = {r.id: r.text for r in document.requirements}

    for scenario_id, results in result.by_scenario.items():
        print(f"\n{scenario_id}")
        for entry in results:
            print(f"  {'PASS' if entry.ok else 'FAIL'}  {entry.id}")
            if entry.verifies:
                print(f"        verifies {entry.verifies}: "
                      f"{text.get(entry.verifies, '?')}")
            print(f"        {entry.message}")

    for finding in result.findings:
        print(f"\n{finding.severity.lower()}: {finding.subject}: "
              f"{finding.message}")

    unverified = [r.id for r in document.requirements
                  if r.id not in {c.verifies for c in document.checks}]
    for requirement in unverified:
        print(f"\nnote: {requirement} is not verified by any check")

    failed = result.failures
    print(f"\n{result.total - len(failed)}/{result.total} judgement(s) passed "
          f"across {len(result.by_scenario)} scenario(s)"
          f"{f', {len(unverified)} requirement(s) unverified' if unverified else ''}")
    code = 1 if (failed or any(f.severity == "ERROR" for f in result.findings)) else 0
    if getattr(args, "against_generated", False):
        code = _against_generated(document, scenarios) or code
    return code


def _against_generated(document, scenarios) -> int:
    """The same scenarios, through the compiled crate, compared bit for bit.

    Printed after the requirement judgements rather than before, because the
    judgements are what somebody ran `check` for and this is the answer to a
    question they did not ask until it says no.
    """
    from model_based.differential import (
        DifferentialError,
        compare,
        default_root,
        report,
    )
    from model_based.graph import GraphError

    root = default_root(document)
    print(f"\nAgainst the generated crate ({root}):")
    try:
        result = compare(document, root, scenarios=scenarios)
    except DifferentialError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except GraphError as error:
        # A block written as raw Rust has no arithmetic the interpreter can
        # predict, so there is no model side to compare against. Reported as
        # an error and not a pass: the crate is then trusted, which is the
        # thing this flag exists to stop happening silently.
        print(f"error: this graph cannot be interpreted, so the generated "
              f"code cannot be checked against it: {error}", file=sys.stderr)
        return 1
    sys.stdout.write(report(result))
    if result.divergences:
        print(f"\n{len(result.divergences)} step(s) where the compiled control "
              f"law computed something the model does not predict",
              file=sys.stderr)
    return 0 if result.ok else 1


def cmd_review(args) -> int:
    """What a change to the model did. The pull-request gate.

    `check` answers "is this model right"; this answers "is this CHANGE
    right", which is a different question and the one a reviewer is actually
    asking. It is the half of model-based development that Simulink cannot do
    at all -- a `.slx` is a binary blob, so the model becomes the one file in
    the repository nobody reviews -- and it is the reason for storing a model
    as text in the first place.

    Exits non-zero when a requirement is worse off than it was, so it can sit
    in a pipeline beside the tests. A change that alters behaviour without
    breaking a requirement is reported and passes: that is a judgement for the
    reviewer, not for the exit code.
    """
    from model_based.review import render, review

    result = review(_load(args.before), _load(args.after))
    sys.stdout.write(render(result))
    sys.stdout.flush()
    if result.regressions:
        print(f"\n{len(result.regressions)} requirement judgement(s) worse "
              "than before", file=sys.stderr)
    elif result.unwatched:
        print(f"\nnote: {len(result.unwatched)} signal(s) changed that no "
              "check watches", file=sys.stderr)
    return 0 if result.ok else 1


def cmd_simulate(args) -> int:
    """Run the model and print the trace, as CSV.

    The same numbers the editor plots and the same numbers the part will
    compute, so a regression in a control law can be a diff in CI rather than
    something noticed on a bench.
    """
    from model_based.expr import ExprError
    from model_based.graph import GraphError
    from model_based.simulate import run as run_trace

    document = _load(args.path)
    if document.blocks is None or not document.blocks.blocks:
        print("error: this document has no block diagram to run", file=sys.stderr)
        return 1

    stimulus = {}
    for binding in args.stimulus:
        name, _, source = binding.partition("=")
        if not source:
            print(f"error: --stimulus wants NAME=EXPRESSION, got {binding!r}",
                  file=sys.stderr)
            return 1
        stimulus[name.strip()] = source

    # No --stimulus means a scenario the document carries, so a saved trace is
    # reproducible by whoever reads the document next.
    if not stimulus:
        chosen = None
        for scenario in document.scenarios:
            if args.scenario is None or scenario.id == args.scenario:
                chosen = scenario
                break
        if chosen is None:
            names = ", ".join(s.id for s in document.scenarios) or "none"
            print(f"error: no scenario {args.scenario!r}; there is {names}",
                  file=sys.stderr)
            return 1
        stimulus = dict(chosen.stimulus)
        if args.steps == 200:
            args.steps = chosen.steps
        if args.dt is None:
            args.dt = chosen.dt if chosen.dt is not None else document.control_period()

    try:
        trace = run_trace(document.blocks, stimulus,
                          steps=args.steps, dt=args.dt,
                          kinds=document.catalogue())
    except (ExprError, GraphError, BlockError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    for finding in trace.findings:
        print(f"warning: {finding.subject}: {finding.message}", file=sys.stderr)

    names = args.signal or sorted(trace.series)
    unknown = [n for n in names if n not in trace.series]
    if unknown:
        print(f"error: no such signal: {', '.join(unknown)}. Available: "
              f"{', '.join(sorted(trace.series))}", file=sys.stderr)
        return 1

    writer = csv.writer(sys.stdout)
    writer.writerow(["t", *names])
    for index, now in enumerate(trace.t):
        writer.writerow([repr(now), *(repr(trace.series[n][index]) for n in names)])
    return 0


def cmd_generate(args) -> int:
    document = _load(args.path)
    try:
        sources = generate_sources(document)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.out is None:
        for name in sorted(sources):
            print(f"===== {name} =====")
            print(sources[name])
        return 0
    root = write_project(document, args.out)
    for name in sorted(sources):
        print(root / name)
    return 0


def cmd_build(args) -> int:
    """Generate, then hand the answer to rustc.

    A generator with no compiler behind it cannot be wrong until someone else
    builds the output, which is the wrong person at the wrong time.
    """
    document = _load(args.path)
    try:
        root = write_project(document, args.out)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    cargo = os.environ.get("CARGO") or shutil.which("cargo")
    if cargo is None:
        print(f"wrote {root}; cargo is not on PATH, so it was not built", file=sys.stderr)
        return 1
    proc = subprocess.run(
        [cargo, "build", "--release", "--manifest-path", str(root / "Cargo.toml")]
    )
    return proc.returncode


def cmd_expr(args) -> int:
    """One expression, in all three languages, with a value if it is bound."""
    bindings: dict[str, float] = {}
    for pair in args.bind:
        name, _, value = pair.partition("=")
        try:
            bindings[name.strip()] = float(value)
        except ValueError:
            print(f"error: {pair!r} is not name=number", file=sys.stderr)
            return 2
    try:
        node = expr.parse(args.expression)
        kind = expr.typecheck(node, list(bindings) or None)
    except expr.ExprError as exc:
        print(f"error: {exc}", file=sys.stderr)
        if exc.position is not None:
            print("  " + args.expression, file=sys.stderr)
            print("  " + " " * exc.position + "^", file=sys.stderr)
        return 1
    renderings = all_renderings(node)
    print(f"type       {kind}")
    print(f"variables  {', '.join(expr.variables(node)) or '(none)'}")
    print(f"rust       {renderings['rust']}")
    print(f"c          {renderings['c']}")
    print(f"python     {renderings['python']}")
    free = expr.variables(node)
    if all(name in bindings for name in free):
        print(f"value      {expr.evaluate(node, bindings)}")
    return 0


def cmd_firmware(args) -> int:
    """Writes the firmware crate: the model, the app, and three binaries."""
    document = _load(args.path)
    if document.device is None:
        print("error: the document has no `device` section", file=sys.stderr)
        return 1
    sources = firmware_sources(document, document.device)
    if args.out is None:
        for name in sorted(sources):
            print(f"===== {name} =====")
            print(sources[name])
        return 0
    for name, text in sources.items():
        path = args.out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(path)
    print(file=sys.stderr)
    print(f"  {args.out / 'README.md'} says how to build and flash it",
          file=sys.stderr)
    print(file=sys.stderr)
    print(f"  mbsys verify {args.path} --port DEV   flash a part and check it",
          file=sys.stderr)
    print(f"  mbsys watch  {args.path} --port DEV   decode what it then says",
          file=sys.stderr)
    print(f"  mbsys watch  {args.path}              the same, with no board",
          file=sys.stderr)
    return 0


def cmd_wasm(args) -> int:
    """Compiles the document straight to a WebAssembly module. No cargo.

    The counterpart of `mbsys firmware`: same document, same semantics, and
    the artefact comes out in milliseconds rather than a minute because
    nothing here shells out to a compiler. That is what makes it usable from a
    slider in the editor, and it is why this command reports the IMPORTS as
    well as the size -- a module that imports nothing is byte-identical to the
    model's own interpreter and to the Rust build, and one that imports `sinf`
    is bit-identical to the interpreter and within a couple of ulps of the
    build. Which of those a model is in is a fact about the model, so the tool
    that emits it is the right place to say so.
    """
    from model_based.wasm_emit import WasmEmitError, emit_module, imported_functions

    document = _load(args.path)
    if document.device is None:
        print("error: the document has no `device` section", file=sys.stderr)
        return 1
    try:
        module = emit_module(document)
    except WasmEmitError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_bytes(module)
        print(args.out)
    print(f"{len(module):,} bytes", file=sys.stderr)
    timers = document.device.timers
    print("  timers      "
          + (", ".join(f"{t.event} ({t.hz:g} Hz)" for t in timers) or "none"),
          file=sys.stderr)
    imports = imported_functions(document)
    print("  imports     " + (", ".join(f"env.{n}" for n in imports) or "none"),
          file=sys.stderr)
    print("  precision   " + (
        "bit-identical to the model's interpreter; within a few ulps of a "
        "libm build" if imports else
        "byte-identical to the model's interpreter and to the Rust build"),
        file=sys.stderr)
    return 0


def cmd_host_firmware(args) -> int:
    """Builds the model-independent host firmware for a part, and measures it.

    Model-independent is the whole claim, and it is why this command takes a
    CHIP and not a document. One build serves every model that part will ever
    run; a second model is a payload, not a rebuild. The digests printed are
    what makes that checkable -- two people on two machines should get the
    same `sources` digest for the same chip, and a HELLO from a deployed part
    reports the firmware it is running.

    The sizes are printed because they are the question nobody can answer from
    the source: whether the image fits under the slot it reserves, on the real
    part rather than on an emulator that is generous about memory.
    """
    from model_based.wasm_host import HOST_CHIPS, HostError, build_host

    if args.chip not in HOST_CHIPS:
        print(f"error: no host firmware for {args.chip!r}; "
              f"there is one for {', '.join(HOST_CHIPS)}", file=sys.stderr)
        return 1
    try:
        built = build_host(args.chip, interface=args.interface) if args.interface \
            else build_host(args.chip)
    except HostError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    chip = CHIPS[args.chip]
    slot = built.slot
    print(built.elf)
    print(f"  target      {built.target}", file=sys.stderr)
    print(f"  flash       {built.flash:,} bytes"
          f" of {chip.flash_bytes:,}", file=sys.stderr)
    print(f"  ram         {built.ram:,} bytes"
          f" of {chip.ram_bytes:,} (heap {built.heap:,})", file=sys.stderr)
    print(f"  slot        0x{slot.offset:06x}, {slot.size:,} bytes, "
          f"payload up to {slot.max_payload:,}", file=sys.stderr)
    print(f"  sources     {built.sources_sha256[:16]}", file=sys.stderr)
    print(f"  elf         {built.elf_sha256[:16]}", file=sys.stderr)
    room = slot.offset - built.flash
    if room < 0:
        print(f"  OVERLAP     the image is {-room:,} bytes into its own "
              "payload slot", file=sys.stderr)
        return 1
    print(f"  room        {room:,} bytes between the image and the slot",
          file=sys.stderr)
    return 0


def cmd_host_flash(args) -> int:
    """Writes the host firmware to a part, once, over the ESP ROM loader.

    The one command in this path that still needs the old route, and only for
    ESP parts: the host firmware is an ordinary image and has to arrive the
    ordinary way. After this, models arrive as payloads over `mbsys deploy`
    and nothing resets the part again.
    """
    from model_based.esp_image import build_image
    from model_based.esp_rom import Flasher, SerialLink
    from model_based.wasm_host import HOST_CHIPS, HostError, build_host

    if args.chip not in HOST_CHIPS:
        print(f"error: no host firmware for {args.chip!r}; "
              f"there is one for {', '.join(HOST_CHIPS)}", file=sys.stderr)
        return 1
    chip = CHIPS[args.chip]
    if chip.family != "esp":
        print(f"error: {args.chip} is a {chip.family} part; this project does "
              f"not write its flash. Use its own route -- "
              f"`probe-rs download --chip {chip.requires_stm32().probe_target}` "
              "-- on the ELF that `mbsys host-firmware` prints.", file=sys.stderr)
        return 1
    try:
        built = build_host(args.chip)
    except HostError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    image = build_image(built.elf.read_bytes(), chip)
    link = SerialLink(args.port, chip=chip)
    flasher = Flasher(link)
    try:
        link.reset(into_bootloader=True)
        flasher.sync()
        flasher.attach_spi()
        flasher.write_image(image.data, chip.flash_offset)
        digest = flasher.flash_md5(chip.flash_offset, len(image.data))
    finally:
        link.close()
    import hashlib
    expected = hashlib.md5(image.data).hexdigest()
    print(f"wrote {len(image.data):,} bytes at 0x{chip.flash_offset:x}")
    print(f"  device md5  {digest}", file=sys.stderr)
    print(f"  image md5   {expected}", file=sys.stderr)
    if digest != expected:
        print("  MISMATCH    the part does not hold what was sent",
              file=sys.stderr)
        return 1
    print(file=sys.stderr)
    print(f"  mbsys deploy DOC.json --port {args.port}   send it a model",
          file=sys.stderr)
    return 0


def cmd_deploy(args) -> int:
    """A model into a RUNNING part, as a payload, and then the comparison.

    The ledger is `verify.Report`'s, and deliberately: this is the same claim
    `mbsys verify` makes -- the thing on the part is the thing in the document,
    and here is the evidence -- reached a different way. The stage that carries
    it is `verify-payload`, where the part hashes its own flash.
    """
    import hashlib

    from model_based.payload import pack_payload
    from model_based.payload_loader import LoaderLink, PayloadLoader
    from model_based.verify import (
        Report, Stage, compare_observed, default_script, document_digest,
        exchange,
    )
    from model_based.wasm_emit import emit_module

    document = _load(args.path)
    if document.device is None:
        print("error: the document has no `device` section", file=sys.stderr)
        return 1
    binding = document.device
    report = Report()

    def stage(name, title, ok, detail, **evidence):
        report.add(Stage(name, title, ok, detail, evidence, 0.0))
        return ok

    stage("model", "The model validates", True, document.name,
          document_sha256=document_digest(document))
    module = emit_module(document, binding)
    stage("wasm", "Module emitted", True, f"{len(module):,} bytes, no compiler")
    blob = pack_payload(document, binding, module)
    stage("payload", "Payload built", True, f"{len(blob):,} bytes")

    if args.virtual:
        from model_based.payload_loader import VirtualHost, VirtualHostLink
        base = VirtualHostLink(VirtualHost(chip=args.chip))
        where = f"a virtual host for {args.chip}"
    elif args.port:
        from model_based.esp_rom import SerialLink
        base = SerialLink(args.port, chip=CHIPS[args.chip])
        where = args.port
    else:
        print("error: give --port DEV, or --virtual for a host in this process",
              file=sys.stderr)
        return 1

    link = LoaderLink(base)
    loader = PayloadLoader(link)
    try:
        stage("connect", "Port open", True, where)
        started = time.monotonic()
        hello = loader.wait_until_ready()
        stage("hello", "Loader answered", True,
              f"{hello.chip}, protocol {hello.protocol}, slot "
              f"{hello.payload_status}",
              firmware_sha256=hello.firmware_sha256,
              seconds=round(time.monotonic() - started, 2))
        attested = loader.deploy(blob, clock="stream")
        stage("write", "Payload written", True, f"{len(blob):,} bytes")
        mine = hashlib.sha256(module).hexdigest()
        ok = attested.payload_sha256 == mine
        stage("verify-payload", "Device digest matches the payload", ok,
              "the part hashed its own flash and it is this module" if ok
              else f"the part holds {attested.payload_sha256}, this is {mine}",
              device_sha256=attested.payload_sha256, module_sha256=mine)
        if not ok:
            return _print_deploy(report)
        # The timer count is re-read from the part, not taken from the HELLO
        # above: that one was sent BEFORE the deploy and reports the stored
        # payload, so on an empty slot it says zero and the ledger would
        # cheerfully print "0 timer(s)" next to a model that has two.
        running = loader.hello()
        agreed_timers = running.timer_count == len(binding.timers)
        stage("boot", "Payload running", agreed_timers,
              f"instantiated, {running.timer_count} timer(s)" if agreed_timers
              else f"the part reports {running.timer_count} timer(s) and this "
                   f"binding declares {len(binding.timers)}",
              timers=running.timer_count)
        if not agreed_timers:
            return _print_deploy(report)
        steps = default_script(document, binding)
        said = exchange(link, steps)
        agreed, rows = compare_observed(document, binding, steps, said)
        stage("behaviour", "Telemetry agrees with the model", agreed,
              f"{sum(1 for r in rows if r['match'])}/{len(rows)} frames match",
              rows=rows)
    finally:
        base.close()
    return _print_deploy(report)


def _print_deploy(report) -> int:
    for item in report.stages:
        print(f"{'ok  ' if item.ok else 'FAIL'} {item.name:<15} {item.title}")
        for line in item.detail.splitlines():
            print(f"                     {line}")
    print()
    print("DEPLOYED" if report.ok else "NOT DEPLOYED")
    return 0 if report.ok else 1


def cmd_verify(args) -> int:
    """The whole chain, against a virtual device.

    Prints a ledger rather than a pass/fail, because which stage failed is the
    entire content of the answer.
    """
    from model_based.verify import verify as run_verify

    document = _load(args.path)
    if document.device is None:
        print("error: the document has no `device` section", file=sys.stderr)
        return 1
    report = run_verify(document, build=not args.no_build, port=args.port)
    for stage in report.stages:
        mark = "ok  " if stage.ok else "FAIL"
        print(f"{mark} {stage.name:<15} {stage.seconds:6.2f}s  {stage.title}")
        for line in stage.detail.splitlines():
            print(f"                            {line}")
        for key, value in stage.evidence.items():
            if key in ("rows", "steps", "findings", "files", "segments"):
                continue
            print(f"       {key:<22} {value}")
    print()
    # A run that never reached a device compared nothing, whatever the
    # stages that did run say. `--no-build` against an unreachable port used
    # to print VERIFIED and exit 0, two lines above "Nothing was connected,
    # so nothing ran" -- which is the vacuity this project refuses everywhere
    # else, in the one command whose whole job is to be believed.
    nothing_ran = report.device_kind == "none"
    if report.uncompared or nothing_ran:
        print("NOT COMPARED", f"({report.device_kind} device)")
        for stage in report.uncompared:
            print(f"{stage.detail}.")
            if stage.evidence.get("note"):
                print(f"{stage.evidence['note']}.")
    else:
        print("VERIFIED" if report.ok else "NOT VERIFIED",
              f"({report.device_kind} device)")
    if report.device_kind == "virtual":
        chip = document.device.chip_spec
        if chip.family == "esp":
            print(
                "The image was built and written and its digest checked, but what ran\n"
                "is a host build of the same generated firmware. Only a board runs the\n"
                f"{architecture(chip)} image itself."
            )
        else:
            # Nothing was written and no digest was taken -- there is no
            # mechanism on this part to take one with. Saying the ESP sentence
            # here would claim two checks that did not happen.
            print(
                "The image was built and measured. Nothing wrote it and nothing\n"
                "read it back, and what ran is a host build of the same generated\n"
                f"firmware. Only a board runs the {architecture(chip)} image itself."
            )
    elif report.device_kind == "none":
        # Nothing was connected. Saying the part executed the image here was
        # the confident half of a sentence whose other half had already
        # failed, two lines up.
        print("Nothing was connected, so nothing ran.")
    else:
        print("The image was executed by the part itself.")
    if report.uncompared or not report.ok:
        print()
        print(f"To see what it is actually saying: mbsys watch {args.path}"
              + (f" --port {args.port}" if args.port else ""))
    # A stage nobody could score is not a stage that passed. Exiting zero here
    # would put a green tick in somebody's CI for a comparison that never ran,
    # which is the failure `checks.py` refuses on the model side.
    return 0 if report.ok and not report.uncompared and not nothing_ran else 1


def cmd_watch(args) -> int:
    """What the part is doing, decoded through the model.

    The last mile, and it was missing. A board can be flashed, its digest
    checked and its behaviour compared -- and then the only handle on it is
    closed and the process exits, leaving somebody with a node publishing at
    20 Hz into nothing. `screen /dev/ttyUSB0` shows COBS-framed little-endian
    binary, which is to say nothing, while the decoder for exactly those
    frames sat behind an HTTP route the command line never called.

    `state = 1` is a number to go and look up. `state = alarm` is the answer.
    That difference is the entire reason to watch a device through its model.
    """
    from model_based.verify import watched

    document = _load(args.path)
    if document.device is None:
        print("error: the document has no `device` section, so there is "
              "nothing to listen to. `mbsys example` prints one that has.",
              file=sys.stderr)
        return 1
    binding = document.device
    if binding.telemetry is None:
        print("error: this device publishes no telemetry, so a running part "
              "would say nothing. Give `device` a `telemetry` binding.",
              file=sys.stderr)
        return 1

    link, kind = _watch_link(document, binding, args)
    if link is None:
        return 1
    fields = watched(document, binding, b"")
    where = args.port or f"{kind} device"
    print(f"# {binding.node or document.name}  {fields['channel']}  {where}",
          file=sys.stderr)
    if args.format == "csv":
        print(",".join(fields["fields"]))

    seen = 0
    buffer = bytearray()
    deadline = None if args.seconds is None else time.monotonic() + args.seconds
    try:
        while deadline is None or time.monotonic() < deadline:
            buffer += link.read_available()
            # Whole frames only: a decoder handed half of one reports a
            # corrupt reading, which is worse than reporting nothing.
            if 0 not in buffer:
                time.sleep(0.02)
                continue
            end = buffer.rfind(0)
            body, buffer = bytes(buffer[:end + 1]), buffer[end + 1:]
            result = watched(document, binding, body)
            for sample in result["samples"]:
                seen += 1
                print(_watch_row(sample, result, args.format), flush=True)
                if args.frames is not None and seen >= args.frames:
                    return 0
    except KeyboardInterrupt:
        pass
    finally:
        link.close()
    if not seen:
        reason = ("a part flashed over UART0 does not speak on its own USB "
                  "socket -- check which connector the cable is in"
                  if binding.interface == "uart0" else
                  "the cable may be in the bridge socket rather than the "
                  "chip's own USB one")
        if not binding.timers:
            reason += ("; and this model declares no timer, so the part only "
                       "answers when something is sent to it")
        print(f"# nothing arrived. {reason}.", file=sys.stderr)
        return 1
    return 0


def _watch_row(sample: dict, result: dict, form: str) -> str:
    """One frame, with the indices the model can name turned back into names."""
    named = dict(sample)
    for field, names in result["states"].items():
        index = sample.get(field)
        if index is not None and 0 <= int(index) < len(names):
            named[field] = names[int(index)]
    if form == "json":
        return json.dumps(named)
    values = [named.get(f, "") for f in result["fields"]]
    if form == "csv":
        return ",".join(f"{v:g}" if isinstance(v, float) else str(v)
                        for v in values)
    return "  ".join(
        f"{f}={v:g}" if isinstance(v, float) else f"{f}={v}"
        for f, v in zip(result["fields"], values))


def _watch_link(document, binding, args):
    """A real port, or a host build of the same firmware.

    Without a board this still works, which is what makes the command
    demonstrable and testable: the virtual device runs the generated
    simulator on its own wall clock, exactly as a flashed part does.
    """
    from model_based.esp_rom import Application, VirtualLink, VirtualDevice
    from model_based.verify import CARGO, artifact, build_root, write_firmware

    if args.port:
        from model_based.esp_rom import SerialLink
        try:
            # Not a flasher: no reset at all, and the control lines left
            # alone. `verify` resets because it is about to write an image;
            # this is about to listen to an image that is already running,
            # and resetting it would restart the thing being observed -- or,
            # on a native USB-serial-JTAG part, re-enumerate the device and
            # kill the handle we are holding.
            link = SerialLink(args.port, binding.baud, control_lines=False)
        except (RuntimeError, OSError) as error:
            print(f"error: {error}", file=sys.stderr)
            return None, ""
        return link, "real"

    if CARGO is None:
        print("error: without --port this listens to a host build of the "
              "generated firmware, and cargo is not on PATH", file=sys.stderr)
        return None, ""
    write_firmware(document, binding)
    simulator = artifact(build_root(document, binding), "sim")
    if not simulator.exists():
        from model_based.verify import build_pipeline
        build_pipeline(document)
        simulator = artifact(build_root(document, binding), "sim")
    if not simulator.exists():
        print("error: the host simulator was not built", file=sys.stderr)
        return None, ""
    device = VirtualDevice(chip=binding.chip, application=Application(simulator))
    device.reset(into_bootloader=False)
    return VirtualLink(device), "virtual"


def cmd_mutate(args) -> int:
    """Which of this model's requirements are actually load-bearing.

    Every other gate here asks whether the model is right. This asks whether
    the checks would notice if it were not, which is the question a team has
    once they have decided to trust the green tick in their pipeline.
    """
    from model_based.mutate import run as run_mutations

    raw = json.loads(args.path.read_text(encoding="utf-8"))
    document = _load(args.path)
    findings = validate_document(document)
    if any(f.severity == "ERROR" for f in findings):
        print("error: the model does not validate, so there is nothing to "
              "mutate. `mbsys validate` says what is wrong.", file=sys.stderr)
        return 2

    report = run_mutations(raw, jobs=max(1, args.jobs))
    total = len(report.outcomes)
    if not total:
        print("nothing to mutate: this model has no block parameters, no "
              "machine variables and no guards", file=sys.stderr)
        return 0

    print(f"{total} mutants over {args.path.name}")
    print()
    print(f"  killed         {len(report.killed):4}   a check noticed")
    print(f"  survived       {len(report.survived):4}   the model behaves "
          f"differently and every check stayed green")
    print(f"  not exercised  {len(report.unexercised):4}   no scenario tells "
          f"this mutant from the model")
    print()
    if report.score is not None:
        moved = len(report.killed) + len(report.survived)
        print(f"  {report.score:.0%} of the {moved} mutants that changed "
              f"behaviour were caught")
    print()

    verifies = {c.id: c.verifies for c in document.checks}
    text = {r.id: r.text for r in document.requirements}

    if report.survived:
        print("SURVIVED -- nothing verifies these")
        print("-" * 62)
        for outcome in report.survived:
            print(f"  {outcome.mutant.describe()}   ({outcome.mutant.how})")
        print()
    if report.unexercised:
        print("NOT EXERCISED -- add a scenario, not a check")
        print("-" * 62)
        print("  No run distinguishes these from the model, so no check could")
        print("  have caught them. The gap is in the scenarios.")
        for outcome in report.unexercised:
            print(f"  {outcome.mutant.describe()}   ({outcome.mutant.how})")
        print()

    inert = report.never_failed(document.checks)
    if inert:
        print("CHECKS THAT NEVER WENT RED")
        print("-" * 62)
        for check in inert:
            requirement = verifies.get(check.id)
            print(f"  {check.id}")
            if requirement:
                print(f"      verifies {requirement}: "
                      f"{text.get(requirement, '')}")
        print()

    if args.fail_under is not None and report.score is not None:
        if report.score * 100 < args.fail_under:
            print(f"below --fail-under {args.fail_under:g}%", file=sys.stderr)
            return 1
    return 0


def cmd_mesh(args) -> int:
    """The pubsub topology as a service mesh: manifests, sources, or a verdict."""
    from model_based.k8s import (
        Kubectl,
        generate_yaml,
        mesh_sources,
        validate_mesh,
        verify_mesh,
    )

    document = _load(args.path)
    if document.channels is None:
        print("error: the document has no `channels` section", file=sys.stderr)
        return 1

    if args.what == "manifests":
        for finding in validate_mesh(document.channels, args.namespace):
            print(finding, file=sys.stderr)
        print(generate_yaml(document, namespace=args.namespace, image=args.image), end="")
        return 0

    if args.what == "sources":
        sources = mesh_sources(document)
        if args.out is None:
            for name in sorted(sources):
                print(f"===== {name} =====")
                print(sources[name])
            return 0
        for name, text in sources.items():
            path = args.out / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            print(path)
        return 0

    report = verify_mesh(
        document, namespace=args.namespace,
        kubectl=Kubectl(binary=args.kubectl, namespace=args.namespace),
    )
    for stage in report.stages:
        print(f"{'ok  ' if stage.ok else 'FAIL'} {stage.name:<12} "
              f"{stage.seconds:6.2f}s  {stage.title}")
        for line in stage.detail.splitlines():
            print(f"                            {line}")
    print()
    print("VERIFIED" if report.ok else "NOT VERIFIED", "(mesh)")
    if report.ok:
        print(
            "The declared edge carried the model's telemetry and the undeclared\n"
            "one was refused by the sidecar. Both directions: a mesh that permits\n"
            "everything passes the first on its own."
        )
    return 0 if report.ok else 1


def cmd_equivalence(args) -> int:
    """One document, every realisation available, and whether they agree."""
    from model_based.equivalence import SUBSTRATES, equivalence

    document = _load(args.path)
    chosen = tuple(args.substrate) if args.substrate else SUBSTRATES
    unknown = [s for s in chosen if s not in SUBSTRATES]
    if unknown:
        print(f"error: unknown substrate(s): {', '.join(unknown)}; "
              f"known: {', '.join(SUBSTRATES)}", file=sys.stderr)
        return 2

    result = equivalence(
        document, substrates=chosen, port=args.port,
        namespace=args.namespace, base_url=args.url,
    )
    print(f"document {result.document_sha256}")
    print()
    print(result.table())
    print()
    if result.vacuous:
        print("NOT COMPARED")
        print(
            f"only {len(result.ran)} realisation(s) answered, so there is nothing\n"
            "to compare. A matrix with one row agrees with itself."
        )
        return 1
    if result.agree:
        print(f"AGREE across {len(result.ran)}: {', '.join(o.substrate for o in result.ran)}")
        print(
            "The same document produced the same telemetry on every realisation\n"
            "that answered. Each already checks itself against the model; what\n"
            "this adds is that they were all built from THIS document."
        )
        return 0
    print("DISAGREE")
    for substrate, digest in result.disagreements():
        print(f"  {substrate} produced {digest}, the others did not")
    return 1


def cmd_demo(args) -> int:
    """Model to verified Rust, in one command and about fifteen seconds.

    This exists for the first ninety seconds of somebody's evaluation. The
    audience is a team on Simulink who has heard a claim and wants to know
    whether it is real before reading anything. What has to land in that window
    is not a feature list -- it is that the model is text they could review,
    that the generated code is legible, and that something CHECKED it. Anything
    that does not serve those three is left out on purpose.
    """
    import json as _json

    from model_based.equivalence import equivalence
    from model_based.verify import CARGO

    document = _load(EXAMPLE)
    machine = document.machines[0]
    rule = "-" * 62

    print(f"MODEL  {EXAMPLE.name}  --  plain text, one file, reviewable in a diff")
    print(rule)
    print(f"  machine {machine.name!r}: {len(machine.states)} states, "
          f"{len(machine.events)} events, {len(machine.transitions)} rows")
    for row in machine.transitions[:3]:
        guard = f"  [{row.guard}]" if row.guard else ""
        print(f"    {row.state:<9} --{row.event:<11}--> {row.target}{guard}")
    print(f"    ... and {len(machine.transitions) - 3} more")

    print()
    print("VALIDATE")
    print(rule)
    findings = validate_document(document)
    errors = sum(1 for f in findings if f.severity == "ERROR")
    print(f"  {errors} error(s), {len(findings) - errors} warning(s)")
    for finding in findings[:2]:
        print(f"    {finding.severity}: {finding.code}: {finding.message[:64]}")
    print("  (warnings are the normal state of a model under design; they do")
    print("   not block generation, and every one names what is incomplete)")

    print()
    print("GENERATE  no_std Rust: no allocation, no dyn, no runtime")
    print(rule)
    equation = document.equations[0]
    renderings = all_renderings(equation.ast)
    print(f"  the equation {equation.name!r} is one expression, three languages:")
    for language in ("rust", "c", "python"):
        print(f"    {language:<7} {renderings[language]}")
    print()
    sources = generate_sources(document)
    dispatch = sources[f"src/{machine.name}.rs"]
    start = dispatch.index("pub static INDEX")
    for line in dispatch[start:].splitlines()[:6]:
        print(f"  {line}")
    print("  (the transition table is DATA; dispatch is a lookup, not a search)")

    print()
    print("VERIFY  the part nobody else does")
    print(rule)
    if CARGO is None:
        print("  cargo is not on PATH, so this stops at generating.")
        print("  Install Rust and re-run to see the generated code compiled and")
        print("  its behaviour compared, frame by frame, against the model.")
        return 0
    print("  compiling the generated crate and running it against the model's")
    print("  own interpreter, comparing every telemetry frame ...")
    result = equivalence(document, substrates=("oracle", "host"))
    print()
    for line in result.table().splitlines():
        print(f"  {line}")
    print()
    if result.vacuous:
        print("  NOT COMPARED -- fewer than two realisations answered.")
    elif result.agree:
        print("  The generated Rust and the model agree, frame for frame.")
    else:
        print("  They DISAGREE. That is the tool working: something is wrong,")
        print("  and it was found before a board was involved.")

    print()
    print("NOW TRY THIS")
    print(rule)
    print(f"  1. edit a guard in {EXAMPLE.name} -- say `pos < 1` to `pos < 0.9`")
    print("  2. `git diff` it. One line. That is the whole point: your model")
    print("     is text your team can review, not a binary somebody merges by")
    print("     opening two copies of a desktop application side by side.")
    print("  3. re-run this command; the generated code and the comparison")
    print("     both move with it.")
    print()
    print("  mbsys serve                 the editor, in a browser")
    print("  mbsys verify  <doc> --port  flash a real part and interrogate it")
    print("  mbsys watch   <doc>         decode what a running part is saying")
    print("  mbsys equivalence <doc>     every realisation, one table")
    _ = _json
    return 0


def cmd_warm(args) -> int:
    """Pays the dependency build once, so the first visitor does not.

    A deployment step, not a user-facing one. The first model built on a fresh
    server compiles esp-hal and its graph -- measured at 21 seconds against 3
    for every model after it, because the target directory is shared. Run this
    at deploy time and nobody waits for it.
    """

    from model_based.verify import build_pipeline, prune_build_roots, shared_target

    document = _load(args.path) if args.path else _load(EXAMPLE)
    print(f"warming {shared_target()}")
    start = time.monotonic()
    report, image, _ = build_pipeline(document)
    elapsed = time.monotonic() - start
    failed = [s for s in report.stages if not s.ok]
    for stage in failed:
        print(f"FAIL {stage.name}: {stage.detail[:300]}", file=sys.stderr)
    if failed or image is None:
        return 1
    dropped = prune_build_roots()
    print(f"warmed in {elapsed:.1f}s; models built from now on skip the "
          "dependency graph")
    if dropped:
        print(f"pruned {len(dropped)} stale per-model build director"
              f"{'y' if len(dropped) == 1 else 'ies'}")
    return 0


#: The smallest document that is a whole model: a one-pole filter, a
#: requirement about what it must do, a run to judge it under, and a check
#: that does the judging.
#:
#: Built from stock blocks rather than a kind the document defines, for three
#: reasons. It puts seven connections in front of the reader, and the shape of
#: a connection is the one thing that actually stops people. The `UnitDelay`
#: closing the loop shows direct feedthrough, which is this project's
#: signature idea and cannot be shown in a straight line. And a mistyped stock
#: kind is met by a finding that lists the nine that exist, where a mistyped
#: document-defined one is met by two findings, the second misleading.
STARTER = {
    "name": "filtered-sensor",
    "blocks": {
        "name": "one_pole",
        "inputs": ["reading"],
        "outputs": ["filtered"],
        "blocks": [
            {"id": "prev", "kind": "UnitDelay", "params": {"initial": 0.0}},
            {"id": "err", "kind": "Sub"},
            {"id": "k", "kind": "Gain", "params": {"k": 0.2}},
            {"id": "acc", "kind": "Sum"},
        ],
        "connections": [
            {"source": {"block": None, "port": "reading"},
             "target": {"block": "err", "port": "a"}},
            {"source": {"block": "prev", "port": "y"},
             "target": {"block": "err", "port": "b"}},
            {"source": {"block": "err", "port": "y"},
             "target": {"block": "k", "port": "u"}},
            {"source": {"block": "prev", "port": "y"},
             "target": {"block": "acc", "port": "a"}},
            {"source": {"block": "k", "port": "y"},
             "target": {"block": "acc", "port": "b"}},
            {"source": {"block": "acc", "port": "y"},
             "target": {"block": "prev", "port": "u"}},
            {"source": {"block": "acc", "port": "y"},
             "target": {"block": None, "port": "filtered"}},
        ],
    },
    "requirements": [
        {"id": "REQ-SETTLE",
         "text": "The filtered reading reaches 95% of a unit step within 0.2 s."},
    ],
    "scenarios": [
        {"id": "step",
         "stimulus": {"reading": "t < 0.05 ? 0.0 : 1.0"},
         "steps": 100,
         "dt": 0.01,
         "doc": "the reading jumps from 0 to 1 at t = 0.05 s"},
    ],
    # `eventually`, not `always`: an `always` check on a settling filter is
    # green before the step even arrives, having tested nothing.
    "checks": [
        {"id": "settles-within-200ms", "signal": "filtered",
         "expect": "x >= 0.95", "verifies": "REQ-SETTLE",
         "end": 0.25, "mode": "eventually"},
    ],
}

#: Everything a person needs that the document itself cannot say. On stderr,
#: so `mbsys new > model.json` gets clean JSON and `mbsys new` alone still
#: reads like an introduction.
TOUR = """\
A one-pole filter: acc = prev + k * (reading - prev), written as four stock
blocks. `prev` is a UnitDelay, which is what closes the loop -- it returns
last tick's value, so the cycle has somewhere to break and the schedule
exists. That is the one thing a block diagram cannot usually show you.

A connection joins two ports. `"block": null` means the port is one of the
model's own inputs or outputs rather than a block's:

  { "source": { "block": "err", "port": "y" },
    "target": { "block": "k",   "port": "u" } }

The stock kinds are Constant, Gain, Integrator, Product, Saturate, Sub, Sum,
UnitDelay and ZeroOrderHold. Sum and Sub take `a` and `b`; the rest take `u`;
all of them emit `y`. Name one wrong and the error lists them.

A supervisor goes in `machines`, and three things about it are worth knowing
before you write one, because nothing else will tell you:

  * a machine steps only when a scenario fires an event it handles. Give the
    scenario an `"event": "sample"` and the transitions the same name. Without
    it the machine is inert and every state stays as it started;
  * its states become signals called `state:quiet`, `state:alarm`, and that is
    how a check watches one: `"signal": "state:alarm"`;
  * it reads this graph by naming one of the graph's OUTPUTS in its `inputs`,
    and the guards then use that name as a plain variable.

Beyond that, the errors are the reference. Put a key the document does not
have anywhere in it and `validate` prints every key that position accepts;
name a signal wrong in a check and it prints every signal the model has, the
`state:` ones included. Guessing and reading the complaint is a faster way
through this schema than any document would be.

Then:

  mbsys validate model.json     what is wrong with it, if anything
  mbsys check    model.json     run it and judge the requirement
  mbsys generate model.json     the no_std Rust it compiles to

Change `k` from 0.2 to 0.01 and run `check` again: the filter is too slow, the
requirement fails, and `mbsys review` will tell you which one and why.
"""


def cmd_new(args) -> int:
    """A document that works, to start from.

    `example` prints a finished system -- equations, a machine, channels, a
    device -- which is what somebody is working TOWARD and reads like a list
    of things they must have. This is the other end of that road: the
    smallest document that validates clean and passes its own check.
    """
    document = dict(STARTER)
    if args.name:
        document["name"] = args.name
    text = json.dumps(document_to_dict(document_from_dict(document)),
                      indent=2) + "\n"
    if args.out:
        path = Path(args.out)
        if path.exists():
            print(f"error: {path} already exists; nothing was written",
                  file=sys.stderr)
            return 2
        path.write_text(text, encoding="utf-8")
        print(f"wrote {path}", file=sys.stderr)
    else:
        print(text, end="")
    print(TOUR, file=sys.stderr)
    return 0


def cmd_example(args) -> int:
    print(EXAMPLE.read_text(encoding="utf-8"), end="")
    return 0


def cmd_serve(args) -> int:
    try:
        import uvicorn
    except ImportError:
        print(
            "error: the editor needs the service extra: "
            "pip install 'model-based[service]'",
            file=sys.stderr,
        )
        return 2
    print(f"editor: http://{args.host}:{args.port}/editor")
    uvicorn.run("model_based.service:app", host=args.host, port=args.port,
                reload=args.reload)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mbsys",
        description="Channels, state machines and equations: validate, generate, serve.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("validate", help="report every finding in a document")
    p.add_argument("path", type=Path)
    p.add_argument("--strict", action="store_true",
                   help="exit non-zero on warnings too, not just errors")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("generate", help="emit the Rust crate")
    p.add_argument("path", type=Path)
    p.add_argument("-o", "--out", type=Path, help="write a crate here (default: stdout)")
    p.set_defaults(func=cmd_generate)

    p = sub.add_parser("build", help="emit the crate and run cargo build over it")
    p.add_argument("path", type=Path)
    p.add_argument("-o", "--out", type=Path, default=Path("target-model"),
                   help="where to write the crate (default: ./target-model)")
    p.set_defaults(func=cmd_build)

    p = sub.add_parser(
        "check", help="run the model and verify its requirements (the CI gate)")
    p.add_argument("path", type=Path)
    p.add_argument("--scenario", action="append", default=[], metavar="ID",
                   help="only this scenario; repeatable (default: all of them)")
    p.add_argument("--against-generated", action="store_true",
                   help="also compile the generated crate, drive it with these "
                        "same scenarios, and compare every output against the "
                        "model on f32 bit patterns. Needs cargo")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser(
        "review", help="what a change to the model did (the pull-request gate)")
    p.add_argument("before", type=Path, help="the document as it was, e.g. "
                                             "`git show main:model.json > /tmp/before.json`")
    p.add_argument("after", type=Path, help="the document as proposed")
    p.set_defaults(func=cmd_review)

    p = sub.add_parser(
        "simulate", help="run the block diagram and print the trace as CSV")
    p.add_argument("path", type=Path)
    p.add_argument("--stimulus", action="append", default=[], metavar="NAME=EXPR",
                   help="drive an input, e.g. --stimulus 'sp=t < 0.05 ? 0.0 : 1.0'; "
                        "`t` is the time in seconds. An input with no stimulus is "
                        "held at zero")
    p.add_argument("--steps", type=int, default=200)
    p.add_argument("--dt", type=float, default=None,
                   help="seconds per step (default: the model's base clock)")
    p.add_argument("--signal", action="append", default=[], metavar="NAME",
                   help="only this signal; repeatable (default: all of them)")
    p.add_argument("--scenario", default=None, metavar="ID",
                   help="which scenario to run (default: the first)")
    p.set_defaults(func=cmd_simulate)

    p = sub.add_parser("expr", help="render one expression in Rust, C and Python")
    p.add_argument("expression")
    p.add_argument("-b", "--bind", action="append", default=[], metavar="NAME=VALUE",
                   help="bind a variable so the expression is also evaluated")
    p.set_defaults(func=cmd_expr)

    p = sub.add_parser("firmware", help="emit the ESP32 firmware crate")
    p.add_argument("path", type=Path)
    p.add_argument("-o", "--out", type=Path, help="write the crate here (default: stdout)")
    p.set_defaults(func=cmd_firmware)

    p = sub.add_parser(
        "wasm", help="emit a WebAssembly module from the document, without cargo")
    p.add_argument("path", type=Path)
    p.add_argument("-o", "--out", type=Path,
                   help="write the module here (default: report only)")
    p.set_defaults(func=cmd_wasm)

    p = sub.add_parser(
        "host-firmware",
        help="build the model-independent host firmware for a part")
    p.add_argument("--chip", required=True, help="which part")
    p.add_argument("--interface", help="override the byte-stream interface")
    p.set_defaults(func=cmd_host_firmware)

    p = sub.add_parser(
        "host-flash", help="write the host firmware to a part, once")
    p.add_argument("--chip", required=True, help="which part")
    p.add_argument("--port", required=True, metavar="DEV", help="a serial port")
    p.set_defaults(func=cmd_host_flash)

    p = sub.add_parser(
        "deploy", help="send a model to a running part as a wasm payload")
    p.add_argument("path", type=Path)
    p.add_argument("--port", metavar="DEV", help="a real serial port")
    p.add_argument("--virtual", action="store_true",
                   help="a host in this process instead of a board")
    p.add_argument("--chip", default="esp32c3",
                   help="which part, for --virtual and for the serial reset")
    p.set_defaults(func=cmd_deploy)

    p = sub.add_parser(
        "verify", help="build, flash and interrogate a virtual device end to end"
    )
    p.add_argument("path", type=Path)
    p.add_argument("--no-build", action="store_true",
                   help="stop after generating sources; do not invoke cargo")
    p.add_argument("--port", metavar="DEV",
                   help="a real serial port (/dev/ttyUSB0). Without it the "
                        "device is virtual and the flashed image is not executed")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("mesh", help="the pubsub topology as an Istio service mesh")
    p.add_argument("what", choices=("manifests", "sources", "verify"))
    p.add_argument("path", type=Path)
    p.add_argument("-o", "--out", type=Path, help="for `sources`: write the crate here")
    p.add_argument("--namespace", default="mbse")
    p.add_argument("--image", default="mbse-node:latest")
    p.add_argument("--kubectl", default="kubectl")
    p.set_defaults(func=cmd_mesh)

    p = sub.add_parser(
        "equivalence",
        help="run one document on every available realisation and compare them",
    )
    p.add_argument("path", type=Path)
    p.add_argument("--substrate", action="append",
                   help="restrict to these (repeatable): oracle host wasm "
                        "wasm-direct virtual browser mesh mcu")
    p.add_argument("--port", help="serial port of a real part, for the mcu row")
    p.add_argument("--namespace", default="mbse", help="for the mesh row")
    p.add_argument("--url", help="an already-running editor, for the browser row")
    p.set_defaults(func=cmd_equivalence)

    p = sub.add_parser(
        "demo", help="model to verified Rust in one command; start here")
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser(
        "warm", help="pre-build the dependency graph so the first user does not wait")
    p.add_argument("path", type=Path, nargs="?",
                   help="document to warm from (default: the worked example)")
    p.set_defaults(func=cmd_warm)

    p = sub.add_parser(
        "new", help="print a small model that works, to start from")
    p.add_argument("-o", "--out", metavar="PATH",
                   help="write it here instead of printing it")
    p.add_argument("--name", metavar="NAME", help="the model's name")
    p.set_defaults(func=cmd_new)

    p = sub.add_parser("example", help="print the worked example document")
    p.set_defaults(func=cmd_example)

    p = sub.add_parser(
        "watch", help="decode what a running part is saying, through the model")
    p.add_argument("path", type=Path)
    p.add_argument("--port", metavar="DEV",
                   help="a real serial port (/dev/ttyUSB0). Without it this "
                        "listens to a host build of the same firmware, which "
                        "needs no board")
    p.add_argument("--seconds", type=float, metavar="N",
                   help="stop after this long; otherwise until interrupted")
    p.add_argument("--frames", type=int, metavar="N",
                   help="stop after this many frames")
    p.add_argument("--format", choices=("fields", "csv", "json"),
                   default="fields",
                   help="fields (default), csv to pipe somewhere, or json")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser(
        "mutate",
        help="change the model on purpose and see which checks notice")
    p.add_argument("path", type=Path)
    p.add_argument("--jobs", type=int, default=1, metavar="N",
                   help="run this many mutants at once")
    p.add_argument("--fail-under", type=float, metavar="PCT",
                   help="exit non-zero if fewer than this percent of the "
                        "mutants that changed behaviour were caught")
    p.set_defaults(func=cmd_mutate)

    p = sub.add_parser("serve", help="run the editor")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--reload", action="store_true")
    p.set_defaults(func=cmd_serve)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
