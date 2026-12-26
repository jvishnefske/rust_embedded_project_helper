# Fuzzing model-based

Coverage-guided fuzzing of the Python side with [atheris](https://github.com/google/atheris)
(libFuzzer for Python). Each target checks properties, not just "did not raise".

| Target | Entry points | Oracles |
| --- | --- | --- |
| `expr` | `expr.tokenize`, `expr.parse`, `render.to_python/to_c/to_rust`, `statemachine.parse_action` | only `ExprError` escapes; tokens sit at their positions; trees are at most `MAX_DEPTH` deep with identifier names; Python's own parser reads the Python rendering back as the same tree, and this parser reads the C rendering back as the same tree |
| `esp_image` | `esp_image.read_elf`, `parse_image`, `build_image` | raw bytes raise only `ImageError`; an image built from a fuzzed ELF reads back with good checksum and digest, the same entry and chip, every loaded byte, and every flash-mapped segment aligned to its address modulo the 64 KiB MMU page |
| `slip` | `esp_rom.SlipReader.feed`, `slip_encode`, `parse_response` | packets and noise do not depend on how the stream is cut into reads; nothing leaks from earlier bytes into the next frame; encode/feed round-trips; responses re-pack to themselves |
| `virtual_device` | `esp_rom.VirtualDevice.feed` (one device, reset between inputs) | never raises; flash stays 4 MiB; every reply is a well-formed response; a write inside the flash reads back through `SPI_FLASH_MD5` |
| `io` | `io.loads`, `io.dumps` | only `ValueError` escapes (what `mbse` catches); `dumps` → `loads` → `dumps` is stable |
| `path` | `io.load`'s root check (what `mbse PATH` reads through) | a path resolving anywhere but below the root is refused and never opened, and one below it is never refused (judged by `pathlib`'s `is_relative_to`), across `..`, absolute paths, prefix-sharing siblings and symlinks; only `OSError`/`ValueError` escape |

`expr`, `io`, `path` read the input as UTF-8 text. `esp_image` uses the first byte to pick raw bytes (odd) or a
structured ELF (even). `slip` uses the first byte to split the input into a stream and the read sizes.
`virtual_device` takes a cut size, then `command, value, length, payload` records.

## Run locally

```sh
python3.12 -m venv .venv   # atheris 3.1.0 ships wheels for Python 3.12 and 3.13
.venv/bin/pip install --only-binary ':all:' --require-hashes -r requirements/fuzz.txt
.venv/bin/pip install --no-deps -e .
make py-fuzz FUZZ_SECONDS=60 PYTHON=.venv/bin/python   # or, one target:
mkdir -p fuzz/work/expr
.venv/bin/python fuzz/fuzz_expr.py -max_total_time=60 fuzz/work/expr fuzz/corpus/expr
```

The first directory collects new inputs (git-ignored); `fuzz/corpus/<target>/` holds the checked-in
seeds and is only read. Reproduce a crash with `.venv/bin/python fuzz/fuzz_<target>.py <crash-file>`.
Every crash found so far is a test in `tests/test_fuzz_regressions.py`.

## CI

`.github/workflows/fuzz.yml` runs every target for 60 s on pull requests and pushes to `main`, for
10 minutes on the daily schedule, and for a chosen number of seconds via `workflow_dispatch`. The
generated corpus is carried between runs with `actions/cache`; crashing inputs are uploaded as artifacts.
