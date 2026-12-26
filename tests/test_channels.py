"""Pubsub topology, and the transport underneath it.

The topology checks (nobody publishes this, nobody subscribes to that) are
cheap and worth having. The checks that justify the module are the other kind:
a message that does not fit its frame, a QoS the carrier cannot provide, and a
bus asked for more bits than it has. None of those are visible in a diagram of
boxes and arrows, and all three are the reason a finished-looking wiring
diagram does not work.
"""

import unittest

from model_based.channels import (
    Channel,
    ChannelSystem,
    Field,
    MessageType,
    Node,
    bandwidth_bps,
    system_from_dict,
    system_to_dict,
    transports,
    validate_channels,
)


def codes(findings) -> list[str]:
    return [f.code for f in findings]


def twist() -> MessageType:
    return MessageType("Twist", (Field("vx", "f32"), Field("wz", "f32")))


class TestMessageTypes(unittest.TestCase):
    def test_wire_size_counts_arrays(self):
        pose = MessageType("Pose", (Field("xyz", "f32", 3), Field("valid", "bool")))
        self.assertEqual(pose.wire_size, 13)

    def test_a_duplicate_field_is_refused_at_construction(self):
        with self.assertRaises(Exception):
            MessageType("Bad", (Field("a", "f32"), Field("a", "u8")))

    def test_symbol_survives_a_dotted_topic(self):
        self.assertEqual(Channel("cmd.vel", "Twist", "inproc").symbol, "cmd_vel")


class TestTransportFit(unittest.TestCase):
    """The checks that need the transport's capabilities, not just its name."""

    def system(self, **channel_kwargs) -> ChannelSystem:
        return ChannelSystem(
            types=[twist()],
            channels=[Channel("cmd.vel", "Twist", **channel_kwargs)],
            nodes=[Node("a", publishes=("cmd.vel",)), Node("b", subscribes=("cmd.vel",))],
        )

    def test_a_message_larger_than_the_frame_is_an_error(self):
        big = MessageType("Big", (Field("data", "f64", 4),))  # 32 bytes
        system = ChannelSystem(
            types=[big],
            channels=[Channel("telemetry", "Big", "can", {"id": 1}, rate_hz=10)],
            nodes=[Node("a", publishes=("telemetry",)), Node("b", subscribes=("telemetry",))],
        )
        findings = validate_channels(system)
        self.assertIn("payload-too-large", codes(findings))

    def test_a_requirement_the_transport_cannot_meet_is_an_error(self):
        """Reliability is a demand, not a description; UDP cannot supply it."""
        findings = validate_channels(
            self.system(transport="udp", config={"port": 9000}, reliable=True)
        )
        self.assertIn("qos-unsatisfiable", codes(findings))

    def test_a_transport_with_the_capability_reports_nothing(self):
        findings = validate_channels(
            self.system(transport="tcp", config={"port": 9000}, reliable=True, rate_hz=1)
        )
        self.assertNotIn("qos-unsatisfiable", codes(findings))

    def test_required_config_is_checked(self):
        findings = validate_channels(self.system(transport="udp", rate_hz=1))
        self.assertIn("missing-config", codes(findings))

    def test_an_unknown_transport_names_the_catalogue(self):
        findings = validate_channels(self.system(transport="carrier-pigeon"))
        message = next(f.message for f in findings if f.code == "unknown-transport")
        self.assertIn("can", message)


class TestBusLoad(unittest.TestCase):
    def test_offered_load_includes_the_per_message_overhead(self):
        """A CAN frame is mostly not payload, and ignoring that understates load."""
        message, transport = twist(), transports()["can"]
        channel = Channel("c", "Twist", "can", {"id": 1}, rate_hz=1000)
        self.assertEqual(bandwidth_bps(channel, message, transport), (8 + 8) * 8 * 1000)

    def bus(self, rate: float) -> ChannelSystem:
        return ChannelSystem(
            types=[twist()],
            channels=[
                Channel("a", "Twist", "can", {"id": 1, "bitrate": 500000}, rate_hz=rate),
                Channel("b", "Twist", "can", {"id": 2}, rate_hz=rate),
            ],
            nodes=[Node("n", publishes=("a", "b"), subscribes=("a", "b"))],
        )

    def test_a_bus_asked_for_more_than_it_has_is_an_error(self):
        self.assertIn("bus-oversubscribed", codes(validate_channels(self.bus(3000))))

    def test_a_loaded_bus_is_a_warning_well_before_saturation(self):
        findings = validate_channels(self.bus(1500))
        self.assertIn("bus-loaded", codes(findings))
        self.assertNotIn("bus-oversubscribed", codes(findings))

    def test_an_unrated_bus_is_not_guessed_at(self):
        self.assertNotIn("bus-loaded", codes(validate_channels(self.bus(10))))


class TestTopology(unittest.TestCase):
    def test_a_channel_nobody_publishes_is_reported(self):
        system = ChannelSystem(
            types=[twist()],
            channels=[Channel("cmd", "Twist", "inproc")],
            nodes=[Node("listener", subscribes=("cmd",))],
        )
        self.assertIn("no-publisher", codes(validate_channels(system)))

    def test_two_publishers_on_one_channel_are_reported(self):
        system = ChannelSystem(
            types=[twist()],
            channels=[Channel("cmd", "Twist", "inproc")],
            nodes=[Node("a", publishes=("cmd",)), Node("b", publishes=("cmd",)),
                   Node("c", subscribes=("cmd",))],
        )
        self.assertIn("multiple-publishers", codes(validate_channels(system)))

    def test_fan_out_on_a_transport_that_cannot_multicast(self):
        system = ChannelSystem(
            types=[twist()],
            channels=[Channel("cmd", "Twist", "can", {"id": 1}, rate_hz=1)],
            nodes=[Node("a", publishes=("cmd",)), Node("b", subscribes=("cmd",)),
                   Node("c", subscribes=("cmd",))],
        )
        self.assertIn("fan-out-unsupported", codes(validate_channels(system)))

    def test_a_typo_in_a_node_names_an_unknown_channel(self):
        system = ChannelSystem(
            types=[twist()],
            channels=[Channel("cmd.vel", "Twist", "inproc")],
            nodes=[Node("a", publishes=("cmd.velocity",))],
        )
        self.assertIn("unknown-channel", codes(validate_channels(system)))

    def test_an_unused_message_type_is_reported(self):
        system = ChannelSystem(types=[twist(), MessageType("Spare", ())], channels=[])
        self.assertIn("unused-type", codes(validate_channels(system)))


class TestRoundTrip(unittest.TestCase):
    def test_json_survives_a_round_trip(self):
        system = ChannelSystem(
            name="bus",
            types=[twist()],
            channels=[Channel("cmd", "Twist", "can", {"id": 7}, rate_hz=50, ordered=True)],
            nodes=[Node("a", publishes=("cmd",))],
        )
        again = system_from_dict(system_to_dict(system))
        self.assertEqual(system_to_dict(again), system_to_dict(system))

    def test_findings_are_ordered_deterministically(self):
        system = system_from_dict({
            "types": [{"name": "T", "fields": []}],
            "channels": [{"name": "x", "type": "T", "transport": "inproc"}],
            "nodes": [],
        })
        first = [str(f) for f in validate_channels(system)]
        second = [str(f) for f in validate_channels(system)]
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
