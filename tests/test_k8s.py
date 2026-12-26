"""Turning a pubsub topology into mesh policy.

These run offline: the interesting content of a policy is decidable from the
model, and a test that needs a cluster to check the shape of a YAML document
is a test nobody runs. The live half is in `test_istio_e2e`.

The assertion that matters most is the negative one. An `AuthorizationPolicy`
that lists the right publishers is only half of what the model says; the other
half is that it lists NOBODY else, and a policy generator with an off-by-one in
its ALLOW rules produces something that passes every positive test.
"""

import json
import unittest
from pathlib import Path

from model_based.k8s import (
    DEFAULT_NAMESPACE,
    MESHABLE,
    build_manifests,
    generate_yaml,
    manifest,
    meshed_channels,
    principal,
    validate_mesh,
)
from model_based.project import document_from_dict

MESH = Path(__file__).resolve().parents[1] / "src" / "model_based" / "example-mesh.json"


def example():
    return document_from_dict(json.loads(MESH.read_text(encoding="utf-8")))


def of_kind(manifests, kind):
    return [m for m in manifests if m["kind"] == kind]


class TestYaml(unittest.TestCase):
    def test_scalars_that_would_change_meaning_are_quoted(self):
        text = manifest({"a": "yes", "b": "9101", "c": "tcp-9101", "d": 9101, "e": True})
        self.assertIn('a: "yes"', text)       # would parse as a boolean
        self.assertIn('b: "9101"', text)      # would parse as a number
        self.assertIn("c: tcp-9101", text)    # a dash inside a word is fine
        self.assertIn("d: 9101", text)
        self.assertIn("e: true", text)

    def test_output_is_deterministic(self):
        first, second = generate_yaml(example()), generate_yaml(example())
        self.assertEqual(first, second)


class TestPorts(unittest.TestCase):
    def test_only_transports_a_sidecar_can_carry(self):
        """A CAN frame does not become routable by wishing."""
        document = example()
        document.channels.channels[0] = type(document.channels.channels[0])(
            name="hatch.command", type="Command", transport="can", config={"id": 1},
        )
        ports, findings = meshed_channels(document.channels)
        self.assertNotIn("hatch.command", ports)
        self.assertIn("not-meshable", [f.code for f in findings])
        self.assertNotIn("can", MESHABLE)

    def test_two_channels_may_not_share_a_port(self):
        document = example()
        document.channels.channels[1].config["port"] = 9101
        self.assertIn("duplicate-port", [f.code for f in meshed_channels(document.channels)[1]])

    def test_the_example_meshes_cleanly(self):
        self.assertEqual(validate_mesh(example().channels), [])


class TestManifests(unittest.TestCase):
    def setUp(self):
        self.manifests = build_manifests(example())
        self.system = example().channels

    def test_the_namespace_asks_for_sidecars(self):
        """Without the label the pods run bare and every policy below is inert
        -- which looks exactly like a pass."""
        namespace = of_kind(self.manifests, "Namespace")[0]
        self.assertEqual(namespace["metadata"]["labels"]["istio-injection"], "enabled")

    def test_each_node_gets_its_own_identity(self):
        """A shared ServiceAccount makes every pod present the same certificate,
        and the policy could not tell a declared publisher from anything else."""
        accounts = {m["metadata"]["name"] for m in of_kind(self.manifests, "ServiceAccount")}
        self.assertEqual(accounts, {n.name for n in self.system.nodes})

    def test_mtls_is_strict(self):
        peer = of_kind(self.manifests, "PeerAuthentication")[0]
        self.assertEqual(peer["spec"]["mtls"]["mode"], "STRICT")

    def test_a_policy_admits_the_declared_publishers(self):
        policies = {m["metadata"]["name"]: m for m in of_kind(self.manifests, "AuthorizationPolicy")}
        rules = policies["controller-declared-publishers"]["spec"]["rules"]
        principals = rules[0]["from"][0]["source"]["principals"]
        self.assertEqual(principals, [principal(DEFAULT_NAMESPACE, "supervisor")])

    def test_a_policy_admits_nobody_else(self):
        """The half a positive test cannot see."""
        policies = of_kind(self.manifests, "AuthorizationPolicy")
        allowed = {
            p for policy in policies for rule in policy["spec"]["rules"]
            for source in rule["from"] for p in source["source"]["principals"]
        }
        self.assertNotIn(principal(DEFAULT_NAMESPACE, "observer"), allowed)
        for policy in policies:
            self.assertEqual(policy["spec"]["action"], "ALLOW")

    def test_a_subscriber_listens_on_its_channel_port(self):
        service = {m["metadata"]["name"]: m for m in of_kind(self.manifests, "Service")}
        self.assertEqual(service["controller"]["spec"]["ports"][0]["port"], 9101)
        self.assertEqual(service["observer"]["spec"]["ports"][0]["port"], 9102)

    def test_port_names_carry_the_protocol(self):
        """Istio classifies a port by the prefix of its NAME. Unprefixed, it is
        opaque and the L4 policy never applies."""
        for service in of_kind(self.manifests, "Service"):
            for port in service["spec"]["ports"]:
                self.assertTrue(port["name"].startswith("tcp-"), port)

    def test_a_publisher_is_pointed_at_the_declared_subscriber(self):
        deployments = {m["metadata"]["name"]: m for m in of_kind(self.manifests, "Deployment")}
        args = deployments["controller"]["spec"]["template"]["spec"]["containers"][0]["args"]
        self.assertIn("--publish", args)
        self.assertIn(f"observer.{DEFAULT_NAMESPACE}.svc.cluster.local:9102", args)

    def test_a_node_with_no_subscriptions_has_no_service(self):
        """The supervisor only publishes; it still needs a pod, to have an
        identity, but nothing listens on it."""
        services = {m["metadata"]["name"] for m in of_kind(self.manifests, "Service")}
        self.assertNotIn("supervisor", services)
        deployments = {m["metadata"]["name"] for m in of_kind(self.manifests, "Deployment")}
        self.assertIn("supervisor", deployments)


if __name__ == "__main__":
    unittest.main()
