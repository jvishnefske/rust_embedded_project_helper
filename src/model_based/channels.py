"""Pubsub channels, and the transports they are carried over.

A pubsub topology is easy to draw and easy to get wrong, and the ways it goes
wrong are not about the topology at all -- they are about the TRANSPORT
underneath it. A 24-byte message does not fit a classic CAN frame. A channel
declared reliable does not become reliable by riding UDP. Four channels at
1 kHz do not fit a 500 kbit/s bus. Every one of those is invisible in a diagram
of boxes and arrows, and every one of them is a wiring diagram that looks
finished and does not work.

So a transport here is not a string naming a library. It is a set of DECLARED
CAPABILITIES -- maximum payload, ordering, reliability, addressing, per-frame
overhead -- and validation is the question of whether each channel's demands
fit inside the capabilities of the transport it was assigned to. That is the
whole reason this module exists rather than a dict of topic names.

The topology checks (a channel nobody publishes, a message type nobody uses)
are the cheap half. They are still worth having, because a subscriber to a
topic no publisher writes is a component that will wait forever, and nothing
at runtime will tell you which of the two names was misspelled.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from model_based.findings import Finding, sort_findings


class ChannelError(ValueError):
    """Raised for a malformed channel system the model refuses to hold."""


#: Wire size of each scalar, little-endian. Fixed rather than
#: platform-dependent: a wire format that changes with the compiler is not a
#: wire format, and the two ends of a channel are frequently not the same
#: compiler.
SCALARS: dict[str, int] = {
    "bool": 1,
    "u8": 1, "i8": 1,
    "u16": 2, "i16": 2,
    "u32": 4, "i32": 4,
    "u64": 8, "i64": 8,
    "f32": 4, "f64": 8,
}


@dataclass(frozen=True, slots=True)
class Field:
    """One field. ``count`` above 1 makes it a fixed-length array."""

    name: str
    ty: str
    count: int = 1
    doc: str = ""

    def __post_init__(self) -> None:
        if not self.name.isidentifier():
            raise ChannelError(f"field name {self.name!r} is not an identifier")
        if self.ty not in SCALARS:
            raise ChannelError(
                f"field {self.name!r} has unknown type {self.ty!r}; "
                f"known: {', '.join(sorted(SCALARS))}"
            )
        if self.count < 1:
            raise ChannelError(f"field {self.name!r} has count {self.count} < 1")

    @property
    def wire_size(self) -> int:
        return SCALARS[self.ty] * self.count


@dataclass(frozen=True, slots=True)
class MessageType:
    """A fixed-size record. No variable-length fields, deliberately.

    Every message is a known number of bytes, which is what lets the transport
    fit-check happen at model time instead of at the first oversized send.
    """

    name: str
    fields: tuple[Field, ...] = ()
    doc: str = ""

    def __post_init__(self) -> None:
        if not self.name.isidentifier():
            raise ChannelError(f"message type {self.name!r} is not an identifier")
        seen: set[str] = set()
        for f in self.fields:
            if f.name in seen:
                raise ChannelError(f"message type {self.name!r} repeats field {f.name!r}")
            seen.add(f.name)

    @property
    def wire_size(self) -> int:
        return sum(f.wire_size for f in self.fields)


@dataclass(frozen=True, slots=True)
class Transport:
    """What a carrier can and cannot do.

    ``max_payload`` of ``None`` means the transport frames for you (a stream,
    or an in-process queue) and imposes no per-message ceiling.
    """

    name: str
    doc: str = ""
    max_payload: int | None = None
    ordered: bool = True
    reliable: bool = True
    multicast: bool = False
    addressing: str = "topic"          # topic | port | id | none
    required_config: tuple[str, ...] = ()
    overhead_bytes: int = 0            # per message, for the bandwidth estimate
    framing: str = "none"

    def capability_summary(self) -> dict[str, Any]:
        return {
            "max_payload": self.max_payload,
            "ordered": self.ordered,
            "reliable": self.reliable,
            "multicast": self.multicast,
            "addressing": self.addressing,
            "overhead_bytes": self.overhead_bytes,
            "framing": self.framing,
            "required_config": list(self.required_config),
        }


BUILTIN_TRANSPORTS: dict[str, Transport] = {
    t.name: t
    for t in (
        Transport(
            name="inproc",
            doc="single-writer ring buffer in the same address space",
            max_payload=None, ordered=True, reliable=True,
            addressing="none", framing="none",
        ),
        Transport(
            name="udp",
            doc="UDP datagram; unordered and lossy, and the only one that multicasts",
            max_payload=1472,          # 1500 MTU less 20 IP + 8 UDP
            ordered=False, reliable=False, multicast=True,
            addressing="port", required_config=("port",),
            overhead_bytes=42, framing="datagram",
        ),
        Transport(
            name="tcp",
            doc="TCP stream with a length prefix; ordered and reliable",
            max_payload=None, ordered=True, reliable=True,
            addressing="port", required_config=("port",),
            overhead_bytes=54, framing="length-prefixed",
        ),
        Transport(
            name="mqtt",
            doc="MQTT broker topic; reliability depends on the QoS level",
            max_payload=65535, ordered=True, reliable=True,
            addressing="topic", required_config=("broker",),
            overhead_bytes=64, framing="mqtt",
        ),
        Transport(
            name="can",
            doc="classic CAN 2.0 frame: eight bytes, and hardware-acknowledged",
            max_payload=8, ordered=True, reliable=True,
            addressing="id", required_config=("id",),
            overhead_bytes=8, framing="can2.0",
        ),
        Transport(
            name="canfd",
            doc="CAN FD frame: sixty-four bytes",
            max_payload=64, ordered=True, reliable=True,
            addressing="id", required_config=("id",),
            overhead_bytes=10, framing="can-fd",
        ),
        Transport(
            name="uart",
            doc="COBS-framed serial; ordered, and nothing acknowledges it",
            max_payload=254, ordered=True, reliable=False,
            addressing="none", required_config=("baud",),
            overhead_bytes=3, framing="cobs",
        ),
        Transport(
            name="shm",
            doc="shared-memory slot with a sequence counter",
            max_payload=None, ordered=True, reliable=True,
            addressing="topic", required_config=("key",),
            framing="none",
        ),
    )
}


def transports(extra: dict[str, Transport] | None = None) -> dict[str, Transport]:
    """The builtin transports, optionally extended. Extras win on a name clash."""
    merged = dict(BUILTIN_TRANSPORTS)
    if extra:
        merged.update(extra)
    return merged


@dataclass(frozen=True, slots=True)
class Channel:
    """One topic: a message type, a transport, and what the channel demands.

    ``reliable`` and ``ordered`` are REQUIREMENTS, not descriptions. They are
    what the channel needs; the transport either provides it or is reported.
    """

    name: str
    type: str
    transport: str
    config: dict[str, Any] = field(default_factory=dict)
    rate_hz: float | None = None
    depth: int = 1
    reliable: bool = False
    ordered: bool = False
    doc: str = ""

    def __post_init__(self) -> None:
        if not self.name:
            raise ChannelError("a channel needs a name")
        if self.depth < 1:
            raise ChannelError(f"channel {self.name!r} has depth {self.depth} < 1")

    @property
    def symbol(self) -> str:
        """A Rust-safe identifier: ``cmd.velocity`` -> ``cmd_velocity``."""
        out = "".join(c if c.isalnum() else "_" for c in self.name).strip("_")
        return out if out and not out[0].isdigit() else f"c_{out}"


@dataclass(frozen=True, slots=True)
class Node:
    """A participant. What it publishes and subscribes to, and nothing else."""

    name: str
    publishes: tuple[str, ...] = ()
    subscribes: tuple[str, ...] = ()
    doc: str = ""


@dataclass
class ChannelSystem:
    name: str = "channels"
    types: list[MessageType] = field(default_factory=list)
    channels: list[Channel] = field(default_factory=list)
    nodes: list[Node] = field(default_factory=list)

    def types_by_name(self) -> dict[str, MessageType]:
        out: dict[str, MessageType] = {}
        for t in self.types:
            if t.name in out:
                raise ChannelError(f"duplicate message type {t.name!r}")
            out[t.name] = t
        return out

    def channels_by_name(self) -> dict[str, Channel]:
        out: dict[str, Channel] = {}
        for c in self.channels:
            if c.name in out:
                raise ChannelError(f"duplicate channel {c.name!r}")
            out[c.name] = c
        return out


def _bus_of(channel: Channel, transport: Transport) -> str:
    """The physical link a channel shares with others.

    Channels on the same bus contend for the same bits. ``bus`` in the config
    names it explicitly; otherwise everything on one transport is assumed to
    share one link, which is the conservative reading.
    """
    return str(channel.config.get("bus", transport.name))


def bandwidth_bps(channel: Channel, msg: MessageType, transport: Transport) -> float | None:
    """Offered load in bits per second, or None when no rate was declared."""
    if channel.rate_hz is None:
        return None
    return (msg.wire_size + transport.overhead_bytes) * 8 * channel.rate_hz


def validate_channels(
    system: ChannelSystem, catalogue: dict[str, Transport] | None = None,
    identified: frozenset[str] = frozenset(),
) -> list[Finding]:
    """Every check worth running over a pubsub topology and its transports.

    ``identified`` names channels whose message says which node sent it. Many
    sensors reporting on one topic is the ordinary shape of a sensor network,
    and it is only a problem while a subscriber cannot tell them apart.
    """
    catalogue = catalogue or transports()
    findings: list[Finding] = []
    try:
        types = system.types_by_name()
        channels = system.channels_by_name()
    except ChannelError as exc:
        return [Finding("ERROR", "duplicate", "system", str(exc))]

    # --- Each channel against the transport it was assigned ----------------
    load: dict[str, list[tuple[Channel, float]]] = {}
    for channel in system.channels:
        msg = types.get(channel.type)
        transport = catalogue.get(channel.transport)
        if msg is None:
            findings.append(Finding(
                "ERROR", "unknown-type", channel.name,
                f"message type {channel.type!r} is not defined",
            ))
        if transport is None:
            findings.append(Finding(
                "ERROR", "unknown-transport", channel.name,
                f"transport {channel.transport!r} is not in the catalogue; "
                f"known: {', '.join(sorted(catalogue))}",
            ))
        if msg is None or transport is None:
            continue

        if transport.max_payload is not None and msg.wire_size > transport.max_payload:
            findings.append(Finding(
                "ERROR", "payload-too-large", channel.name,
                f"{channel.type} is {msg.wire_size} bytes on the wire, and "
                f"{transport.name} carries at most {transport.max_payload}",
            ))
        missing = [k for k in transport.required_config if k not in channel.config]
        if missing:
            findings.append(Finding(
                "ERROR", "missing-config", channel.name,
                f"transport {transport.name} requires {', '.join(missing)}",
            ))
        if channel.reliable and not transport.reliable:
            findings.append(Finding(
                "ERROR", "qos-unsatisfiable", channel.name,
                f"the channel requires reliable delivery and {transport.name} "
                "does not provide it; acknowledge above it or change transport",
            ))
        if channel.ordered and not transport.ordered:
            findings.append(Finding(
                "ERROR", "qos-unsatisfiable", channel.name,
                f"the channel requires ordering and {transport.name} does not "
                "provide it; sequence-number above it or change transport",
            ))
        if msg.wire_size == 0:
            findings.append(Finding(
                "WARNING", "empty-message", channel.name,
                f"{channel.type} has no fields, so the channel carries only its "
                "own arrival as information",
            ))
        # A rate that is not a rate feeds the bus-load arithmetic directly and
        # sizes the mesh. `device.timers[].hz` refused this and its siblings
        # did not.
        if channel.rate_hz is not None and channel.rate_hz <= 0:
            findings.append(Finding(
                "ERROR", "bad-rate", channel.name,
                f"{channel.rate_hz:g} Hz is not a rate, and it is what the "
                f"bus-load figures are computed from",
            ))
        offered = bandwidth_bps(channel, msg, transport)
        if offered is not None:
            load.setdefault(_bus_of(channel, transport), []).append((channel, offered))
        elif channel.rate_hz is None and transport.max_payload is not None:
            findings.append(Finding(
                "WARNING", "no-rate", channel.name,
                "no rate_hz, so its share of the bus cannot be checked",
            ))

    # --- Bus load, where a bitrate was declared ---------------------------
    for bus, entries in sorted(load.items()):
        bitrate = next(
            (float(c.config["bitrate"]) for c, _ in entries if "bitrate" in c.config),
            None,
        )
        if bitrate is None or bitrate <= 0:
            continue
        total = sum(bps for _, bps in entries)
        share = total / bitrate
        if share > 1.0:
            findings.append(Finding(
                "ERROR", "bus-oversubscribed", bus,
                f"{len(entries)} channel(s) offer {total:,.0f} bit/s to a "
                f"{bitrate:,.0f} bit/s bus ({share:.0%})",
            ))
        elif share > 0.7:
            findings.append(Finding(
                "WARNING", "bus-loaded", bus,
                f"{len(entries)} channel(s) offer {total:,.0f} bit/s to a "
                f"{bitrate:,.0f} bit/s bus ({share:.0%}); latency degrades well "
                "before saturation",
            ))

    # --- Topology ---------------------------------------------------------
    publishers: dict[str, list[str]] = {name: [] for name in channels}
    subscribers: dict[str, list[str]] = {name: [] for name in channels}
    for node in system.nodes:
        for topic in node.publishes:
            if topic not in channels:
                findings.append(Finding(
                    "ERROR", "unknown-channel", node.name,
                    f"publishes to {topic!r}, which is not a declared channel",
                ))
            else:
                publishers[topic].append(node.name)
        for topic in node.subscribes:
            if topic not in channels:
                findings.append(Finding(
                    "ERROR", "unknown-channel", node.name,
                    f"subscribes to {topic!r}, which is not a declared channel",
                ))
            else:
                subscribers[topic].append(node.name)
        both = sorted(set(node.publishes) & set(node.subscribes))
        for topic in both:
            findings.append(Finding(
                "WARNING", "self-subscribe", node.name,
                f"both publishes and subscribes to {topic!r}",
            ))

    for name, channel in sorted(channels.items()):
        if not publishers[name]:
            findings.append(Finding(
                "WARNING", "no-publisher", name,
                "no node publishes it, so every subscriber waits forever",
            ))
        if not subscribers[name]:
            findings.append(Finding(
                "WARNING", "no-subscriber", name,
                "no node subscribes to it; the traffic is generated and dropped",
            ))
        transport = catalogue.get(channel.transport)
        if (len(publishers[name]) > 1 and transport is not None
                and name not in identified):
            findings.append(Finding(
                "WARNING", "multiple-publishers", name,
                f"{len(publishers[name])} publishers ({', '.join(sorted(publishers[name]))}) "
                f"interleave on one {transport.name} channel; a subscriber cannot "
                "tell them apart. Carry `node` in the message and it can",
            ))
        if len(subscribers[name]) > 1 and transport is not None and not transport.multicast:
            findings.append(Finding(
                "WARNING", "fan-out-unsupported", name,
                f"{len(subscribers[name])} subscribers, but {transport.name} does "
                "not multicast; the sender must send once per subscriber",
            ))

    # One value on several transports is expressible -- declare a channel per
    # transport -- but it is N independent channels, not one signal, and no
    # generator here fans a value out to all of them. Said out loud, because
    # the model accepting it looks like the model supporting it.
    by_name = {c.name: c for c in system.channels}
    for node in system.nodes:
        carried: dict[str, list[str]] = {}
        for topic in node.publishes:
            channel = by_name.get(topic)
            if channel is not None:
                carried.setdefault(channel.type, []).append(topic)
        for message, topics in sorted(carried.items()):
            if len(topics) < 2:
                continue
            transports_used = sorted({by_name[t].transport for t in topics})
            findings.append(Finding(
                "WARNING", "fan-out-is-not-one-signal", node.name,
                f"publishes {message} on {len(topics)} channels "
                f"({', '.join(sorted(topics))}) over {', '.join(transports_used)}. "
                "These are independent channels that happen to share a type; "
                "nothing generated here sends one value to all of them, and "
                "nothing checks that they stay in step.",
            ))

    used = {c.type for c in system.channels}
    for msg in system.types:
        if msg.name not in used:
            findings.append(Finding(
                "WARNING", "unused-type", msg.name,
                "no channel carries it",
            ))

    return sort_findings(findings)


# --------------------------------------------------------------------------
# JSON
# --------------------------------------------------------------------------


def system_from_dict(doc: dict[str, Any]) -> ChannelSystem:
    return ChannelSystem(
        name=doc.get("name", "channels"),
        types=[
            MessageType(
                name=t["name"],
                fields=tuple(
                    Field(f["name"], f["ty"], int(f.get("count", 1)), f.get("doc", ""))
                    for f in t.get("fields", [])
                ),
                doc=t.get("doc", ""),
            )
            for t in doc.get("types", [])
        ],
        channels=[
            Channel(
                name=c["name"],
                type=c["type"],
                transport=c["transport"],
                config=dict(c.get("config", {})),
                rate_hz=c.get("rate_hz"),
                depth=int(c.get("depth", 1)),
                reliable=bool(c.get("reliable", False)),
                ordered=bool(c.get("ordered", False)),
                doc=c.get("doc", ""),
            )
            for c in doc.get("channels", [])
        ],
        nodes=[
            Node(
                name=n["name"],
                publishes=tuple(n.get("publishes", [])),
                subscribes=tuple(n.get("subscribes", [])),
                doc=n.get("doc", ""),
            )
            for n in doc.get("nodes", [])
        ],
    )


def system_to_dict(system: ChannelSystem) -> dict[str, Any]:
    """Only what somebody wrote. See `_without_defaults` in `statemachine`."""
    from model_based.statemachine import _without_defaults

    return {
        "name": system.name,
        "types": [
            {
                "name": t.name,
                **_without_defaults(doc=(t.doc, "")),
                "fields": [
                    {"name": f.name, "ty": f.ty,
                     **_without_defaults(count=(f.count, 1), doc=(f.doc, ""))}
                    for f in t.fields
                ],
            }
            for t in system.types
        ],
        "channels": [
            {
                "name": c.name, "type": c.type, "transport": c.transport,
                "config": c.config,
                **_without_defaults(rate_hz=(c.rate_hz, None), depth=(c.depth, 1),
                                    reliable=(c.reliable, False),
                                    ordered=(c.ordered, False), doc=(c.doc, "")),
            }
            for c in system.channels
        ],
        "nodes": [
            {
                "name": n.name,
                **_without_defaults(publishes=(list(n.publishes), []),
                                    subscribes=(list(n.subscribes), []),
                                    doc=(n.doc, "")),
            }
            for n in system.nodes
        ],
    }
