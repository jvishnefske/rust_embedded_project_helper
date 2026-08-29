"""The topology, on a real mesh.

The parallel to `test_verify` is deliberate. There, a model is flashed to a
part and then interrogated; here it is deployed to a cluster and interrogated
the same way, with the same oracle and the same frame-by-frame comparison. The
substrate changes; the question does not.

What only a mesh can answer is the second half. A device cannot tell you that
an *undeclared* publisher is refused, because on a wire there is nothing to
refuse it. Here the model's `publishes` lists become an `AuthorizationPolicy`,
and a node that the model never authorised is denied by the sidecar -- checked
against the proxy's own counter, because a refused L4 connection is accepted
and then closed in silence, which from the client looks like a quiet peer.

Skipped unless a cluster is already prepared, because bringing one up is
minutes of pulling images and is not this suite's job. To prepare one:

    kind create cluster --name mbse            # or k3d, or any cluster
    istioctl install --set profile=minimal -y
    mbsys mesh sources  src/model_based/example-mesh.json -o /tmp/mesh
    # build /tmp/mesh into an image called mbse-node:latest, load it, then:
    mbsys mesh manifests src/model_based/example-mesh.json | kubectl apply -f -
"""

import json
import os
import shutil
import unittest
from pathlib import Path

from model_based.k8s import DEFAULT_NAMESPACE, Kubectl, verify_mesh
from model_based.project import document_from_dict

MESH = Path(__file__).resolve().parents[1] / "src" / "model_based" / "example-mesh.json"
KUBECTL = os.environ.get("KUBECTL") or shutil.which("kubectl")
NAMESPACE = os.environ.get("MBSE_NAMESPACE", DEFAULT_NAMESPACE)


def example():
    return document_from_dict(json.loads(MESH.read_text(encoding="utf-8")))


def cluster() -> Kubectl | None:
    if KUBECTL is None:
        return None
    client = Kubectl(binary=KUBECTL, namespace=NAMESPACE)
    return client if client.reachable() else None


@unittest.skipIf(cluster() is None,
                 "no cluster with the mesh deployed; see this module's docstring")
class TestMeshCarriesTheModel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = verify_mesh(example(), namespace=NAMESPACE, kubectl=cluster())

    def stage(self, name):
        return next(s for s in self.report.stages if s.name == name)

    def test_every_stage_passes(self):
        failed = [(s.name, s.detail) for s in self.report.stages if not s.ok]
        self.assertEqual(failed, [])

    def test_every_node_runs_with_a_sidecar(self):
        """Two containers per pod. One is the policy; without it there is none."""
        stage = self.stage("pods")
        self.assertEqual(stage.evidence["ready"], stage.evidence["total"])
        self.assertGreater(stage.evidence["total"], 0)

    def test_the_declared_path_carries_the_modelled_telemetry(self):
        """Publisher to subscriber to sink, over two authorised hops, and what
        comes out the far end is compared frame by frame against the model."""
        rows = self.stage("declared").evidence["rows"]
        self.assertTrue(rows, "the sink received nothing at all")
        self.assertTrue(all(row["match"] for row in rows),
                        [row for row in rows if not row["match"]][:3])

    def test_the_undeclared_path_is_refused_by_the_sidecar(self):
        """The half a diagram cannot state and a positive test cannot see."""
        evidence = self.stage("undeclared").evidence
        before, after = evidence["rbac_denied"]
        self.assertGreater(after, before, "the sidecar counted no denial")

    def test_the_refusal_produced_no_telemetry(self):
        """A denial that still delivered the message would be a green light on
        a policy that does nothing."""
        self.assertIn("0 further telemetry bytes", self.stage("undeclared").detail)

    def test_the_report_says_what_kind_of_thing_answered(self):
        self.assertEqual(self.report.device_kind, "mesh")


if __name__ == "__main__":
    unittest.main()
