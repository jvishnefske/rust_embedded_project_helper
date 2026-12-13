"""Fuzz SLIP reassembly and response parsing.

Oracles:
  * SPLIT INVARIANCE: the packets (and the noise) a SlipReader yields do not
    depend on how the stream was cut into reads -- a serial port hands over
    whatever it has, so any other behaviour is a flaky flash;
  * a reader that has eaten arbitrary bytes, then sees END END and an encoded
    packet, yields exactly that packet: nothing earlier leaks into it;
  * slip_encode / feed round-trips any packet;
  * parse_response raises only ValueError, and reads back what
    pack_response wrote.
"""
import sys

import _common
import atheris

_common.setup_environment()

with atheris.instrument_imports(include=["model_based"]):
    from model_based.esp_rom import (
        STATUS_BYTES,
        SlipReader,
        pack_response,
        parse_response,
        slip_encode,
    )


def _feed_in_pieces(stream: bytes, cuts: bytes) -> tuple[list[bytes], bytes]:
    reader = SlipReader()
    packets: list[bytes] = []
    at = 0
    for cut in cuts:
        if at >= len(stream):
            break
        packets += reader.feed(stream[at:at + cut % 17])
        at += cut % 17
    packets += reader.feed(stream[at:])
    return packets, bytes(reader.noise)


def TestOneInput(data: bytes) -> None:
    if len(data) < 2:
        return
    split = 1 + data[0] % max(len(data) - 1, 1)
    stream, cuts = data[1:split], data[split:]

    whole = SlipReader()
    packets = whole.feed(stream)
    assert all(packets), packets
    assert (packets, bytes(whole.noise)) == _feed_in_pieces(stream, cuts)

    payload = cuts or b"\x00"
    after = whole.feed(b"\xc0\xc0" + slip_encode(payload))
    assert after[-1:] == [payload], (stream, payload, after)
    assert SlipReader().feed(slip_encode(payload)) == [payload]

    for packet in packets:
        try:
            response = parse_response(packet)
        except ValueError:
            continue
        assert response.ok == (response.status == 0)
        again = pack_response(response.command, response.value, response.body,
                              response.status, response.error)
        reread = parse_response(SlipReader().feed(again)[0])
        assert (reread.command, reread.value, reread.body, reread.status,
                reread.error) == (response.command, response.value, response.body,
                                  response.status, response.error)
        assert len(packet) >= 8 + STATUS_BYTES


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
