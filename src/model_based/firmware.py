"""Which family's generator writes the crate.

One function, and it exists so that "which part is this for" is asked in one
place rather than assumed everywhere. Before it, every caller imported
`esp32.firmware_sources` directly, which was correct while there was one
family and became a silent assumption the moment there were two.

The dispatch is on `chip.family` and it is EXHAUSTIVE: an unknown family
raises rather than falling back to the ESP path, because a fallback here would
generate an esp-hal manifest for a Cortex-M part and the first sign of it
would be a wall of cargo output about a crate nobody asked for.
"""

from __future__ import annotations

from model_based.device import DeviceBinding, DeviceError
from model_based.project import SystemDocument


def firmware_sources(document: SystemDocument, binding: DeviceBinding) -> dict[str, str]:
    """The whole firmware project for this binding's part, as path -> contents."""
    family = binding.chip_spec.family
    if family == "esp":
        from model_based.esp32 import firmware_sources as generate
    elif family == "stm32":
        from model_based.stm32 import firmware_sources as generate
    else:
        raise DeviceError(
            f"{binding.chip} declares family {family!r}, which no generator "
            "handles. Add one deliberately; there is no default, because the "
            "default would be somebody else's chip."
        )
    return generate(document, binding)
