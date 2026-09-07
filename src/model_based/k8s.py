"""The pubsub model as a service mesh.

The channel model already records the one fact a mesh policy is made of: which
nodes publish to a channel, and which subscribe. On a device that fact is a
comment. In a cluster it can be ENFORCED -- an Istio `AuthorizationPolicy` that
admits exactly the declared publishers and nothing else -- and the difference
between "documented" and "enforced" is the whole reason to generate the mesh
from the model rather than write it alongside.

That also makes the topology falsifiable in a way a diagram never is. A
declared edge either carries traffic or the test fails; an undeclared edge is
refused by the sidecar, and a test can prove that too. Both directions matter:
a mesh that allows everything passes every positive test ever written.

What is generated:

    Namespace           with sidecar injection enabled
    ServiceAccount      one per node -- the mesh identity the policy names
    Deployment          one per node, running the same generated binary
    Service             the ports a node's subscriptions listen on
    PeerAuthentication  STRICT, so identity is mTLS and not a header
    AuthorizationPolicy one per subscriber, allowing exactly its publishers

Only channels on a network transport can be meshed. A CAN frame does not
become routable by wishing, so a channel on a bus transport is reported and
skipped rather than quietly turned into a TCP port.
"""

from __future__ import annotations

from typing import Any

from model_based.channels import Channel, ChannelSystem, MessageType, Transport, transports
from model_based.findings import Finding, sort_findings
from model_based.project import SystemDocument

#: Transports a mesh can carry. Istio routes L4/L7 over TCP; the rest of the
#: catalogue describes buses and wires that a sidecar has no opinion about.
MESHABLE = ("tcp", "mqtt", "inproc")

#: Istio classifies a port by the prefix of its NAME, not by guessing. A port
#: called `9101` is opaque to it; one called `tcp-9101` is a TCP port.
PORT_PREFIX = "tcp-"

DEFAULT_NAMESPACE = "mbse"
DEFAULT_IMAGE = "mbse-node:latest"
#: Where channels without an explicit port are placed, in declaration order.
BASE_PORT = 9100


# --------------------------------------------------------------------------
# A small YAML writer
# --------------------------------------------------------------------------


def _yaml(value: Any, indent: int = 0) -> str:
    """Enough YAML for manifests, and no dependency.

    Deterministic by construction: dict order is insertion order, which the
    builders below fix. Generated manifests that reorder between runs cannot be
    diffed, and a diff is how anyone reviews generated policy.
    """
    pad = "  " * indent
    if isinstance(value, dict):
        if not value:
            return " {}"
        out = ""
        for key, item in value.items():
            rendered = _yaml(item, indent + 1)
            joiner = "" if rendered.startswith(("\n", " ")) else " "
            out += f"\n{pad}{key}:{joiner}{rendered}"
        return out
    if isinstance(value, list):
        if not value:
            return " []"
        out = ""
        for item in value:
            rendered = _yaml(item, indent + 1).lstrip("\n")
            if isinstance(item, (dict, list)):
                # `- ` then the mapping, with its first key on the same line.
                first, _, rest = rendered.partition("\n")
                out += f"\n{pad}- {first.strip()}"
                if rest:
                    out += "\n" + rest
            else:
                out += f"\n{pad}- {rendered.strip()}"
        return out
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    text = str(value)
    if _needs_quotes(text):
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return text


#: Scalars YAML would read as something other than a string.
_RESERVED = {"true", "false", "null", "yes", "no", "on", "off", "~", ""}


def _needs_quotes(text: str) -> bool:
    """Quote only what would otherwise change meaning.

    Quoting everything is safe and unreadable, and these manifests are meant to
    be reviewed. A dash inside a word is fine; a dash starting one is a list.
    """
    if text.strip() != text or text.lower() in _RESERVED:
        return True
    if text[0] in "-?:,[]{}#&*!|>'\"%@`":
        return True
    if ": " in text or " #" in text:
        return True
    try:
        float(text)
    except ValueError:
        return False
    return True   # a string that would be read back as a number


def manifest(document: dict[str, Any]) -> str:
    return _yaml(document).lstrip("\n") + "\n"


def documents_to_yaml(documents: list[dict[str, Any]]) -> str:
    return "---\n".join(manifest(d) for d in documents)


# --------------------------------------------------------------------------
# The model, read as a topology
# --------------------------------------------------------------------------


def meshed_channels(
    system: ChannelSystem, catalogue: dict[str, Transport] | None = None
) -> tuple[dict[str, int], list[Finding]]:
    """Channel name -> TCP port, plus what had to be left out and why."""
    catalogue = catalogue or transports()
    ports: dict[str, int] = {}
    findings: list[Finding] = []
    taken: set[int] = set()

    for index, channel in enumerate(system.channels):
        transport = catalogue.get(channel.transport)
        if transport is None or channel.transport not in MESHABLE:
            findings.append(Finding(
                "WARNING", "not-meshable", channel.name,
                f"transport {channel.transport!r} is not something a sidecar can "
                f"carry; meshable: {', '.join(MESHABLE)}",
            ))
            continue
        port = channel.config.get("port")
        if port is None:
            port = BASE_PORT + index
        port = int(port)
        if port in taken:
            findings.append(Finding(
                "ERROR", "duplicate-port", channel.name,
                f"port {port} is already used by another channel; a subscriber "
                "cannot tell two channels apart on one port",
            ))
            continue
        taken.add(port)
        ports[channel.name] = port
    return ports, findings


def publishers_of(system: ChannelSystem, channel: str) -> list[str]:
    return sorted(n.name for n in system.nodes if channel in n.publishes)


def subscribers_of(system: ChannelSystem, channel: str) -> list[str]:
    return sorted(n.name for n in system.nodes if channel in n.subscribes)


def validate_mesh(
    system: ChannelSystem, namespace: str = DEFAULT_NAMESPACE
) -> list[Finding]:
    findings: list[Finding] = []
    ports, port_findings = meshed_channels(system)
    findings += port_findings

    for node in system.nodes:
        if not node.name.replace("-", "").isalnum() or not node.name.islower():
            findings.append(Finding(
                "ERROR", "bad-node-name", node.name,
                "a node becomes a Kubernetes object, so it has to be a lowercase "
                "DNS label",
            ))

    for name, _port in sorted(ports.items()):
        if not publishers_of(system, name):
            findings.append(Finding(
                "WARNING", "no-publisher", name,
                "no node publishes it, so its policy would admit nobody",
            ))
        if not subscribers_of(system, name):
            findings.append(Finding(
                "WARNING", "no-subscriber", name,
                "no node subscribes to it, so nothing listens on its port",
            ))
        elif len(subscribers_of(system, name)) > 1:
            findings.append(Finding(
                "WARNING", "fan-out-not-generated", name,
                f"{len(subscribers_of(system, name))} subscribers, but a node "
                "publishes to one destination; only the first is wired, and the "
                "others are authorised but never sent to",
            ))
    if not ports:
        findings.append(Finding(
            "ERROR", "nothing-to-mesh", namespace,
            "no channel in this model is on a transport a sidecar can carry",
        ))
    return sort_findings(findings)


# --------------------------------------------------------------------------
# Manifests
# --------------------------------------------------------------------------


def principal(namespace: str, node: str) -> str:
    """The SPIFFE identity Istio gives a pod, derived from its ServiceAccount.

    This is why each node gets its own account: with a shared one, every pod
    presents the same certificate and the policy below cannot distinguish a
    declared publisher from anything else in the namespace.
    """
    return f"cluster.local/ns/{namespace}/sa/{node}"


def build_manifests(
    document: SystemDocument,
    *,
    namespace: str = DEFAULT_NAMESPACE,
    image: str = DEFAULT_IMAGE,
    pull_policy: str = "Never",
) -> list[dict[str, Any]]:
    """Every object the topology implies, in apply order."""
    system = document.channels
    if system is None:
        raise ValueError("a mesh needs channels; the document declares none")
    ports, _ = meshed_channels(system)

    out: list[dict[str, Any]] = [{
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {
            "name": namespace,
            # The label the sidecar injector watches. Without it the pods run
            # bare and every policy below is inert -- which looks like a pass.
            "labels": {"istio-injection": "enabled"},
        },
    }]

    for node in system.nodes:
        listens = sorted(ports[c] for c in node.subscribes if c in ports)
        # Where this node's own output goes: the declared subscriber of the
        # channel it publishes, reached by its Service name. The binary carries
        # one destination, so a channel with several subscribers is served to
        # the first; `validate_mesh` reports that rather than hiding it.
        publish: list[str] = []
        for channel in sorted(c for c in node.publishes if c in ports):
            targets = subscribers_of(system, channel)
            if targets:
                publish = ["--publish", f"{targets[0]}.{namespace}.svc.cluster.local:{ports[channel]}"]
                break

        out.append({
            "apiVersion": "v1",
            "kind": "ServiceAccount",
            "metadata": {"name": node.name, "namespace": namespace},
        })
        out.append({
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": node.name, "namespace": namespace},
            "spec": {
                "replicas": 1,
                "selector": {"matchLabels": {"app": node.name}},
                "template": {
                    "metadata": {"labels": {"app": node.name}},
                    "spec": {
                        "serviceAccountName": node.name,
                        "containers": [{
                            "name": "node",
                            "image": image,
                            "imagePullPolicy": pull_policy,
                            "args": ["serve", *[str(p) for p in listens], *publish],
                            "ports": [
                                {"containerPort": p, "name": f"{PORT_PREFIX}{p}"}
                                for p in listens
                            ],
                            "readinessProbe": (
                                {"tcpSocket": {"port": listens[0]},
                                 "initialDelaySeconds": 1, "periodSeconds": 2}
                                if listens else
                                {"exec": {"command": ["/mbse-node", "ready"]},
                                 "initialDelaySeconds": 1, "periodSeconds": 5}
                            ),
                        }],
                    },
                },
            },
        })
        if listens:
            out.append({
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {"name": node.name, "namespace": namespace},
                "spec": {
                    "selector": {"app": node.name},
                    "ports": [
                        {"name": f"{PORT_PREFIX}{p}", "port": p, "targetPort": p}
                        for p in listens
                    ],
                },
            })

    out.append({
        "apiVersion": "security.istio.io/v1",
        "kind": "PeerAuthentication",
        "metadata": {"name": "default", "namespace": namespace},
        # Without STRICT, a caller can simply not present a certificate and the
        # policy below has no principal to match -- so the identities the whole
        # scheme rests on would be optional.
        "spec": {"mtls": {"mode": "STRICT"}},
    })

    for node in system.nodes:
        listens = [c for c in node.subscribes if c in ports]
        if not listens:
            continue
        rules = []
        for channel in sorted(listens):
            allowed = [principal(namespace, p) for p in publishers_of(system, channel)]
            if not allowed:
                continue
            rules.append({
                "from": [{"source": {"principals": allowed}}],
                "to": [{"operation": {"ports": [str(ports[channel])]}}],
            })
        out.append({
            "apiVersion": "security.istio.io/v1",
            "kind": "AuthorizationPolicy",
            "metadata": {
                "name": f"{node.name}-declared-publishers",
                "namespace": namespace,
            },
            # An ALLOW policy is deny-by-default for everything it selects, so
            # this both permits the model's edges and refuses every other one.
            "spec": {
                "selector": {"matchLabels": {"app": node.name}},
                "action": "ALLOW",
                "rules": rules,
            },
        })

    return out


def generate_yaml(document: SystemDocument, **kwargs) -> str:
    return documents_to_yaml(build_manifests(document, **kwargs))


# --------------------------------------------------------------------------
# The binary a node runs
# --------------------------------------------------------------------------

NODE_BINARY = '''// @generated by model-based. Do not edit; regenerate from the model.

//! The model on a network, instead of on a wire.
//!
//! The same `App`, the same generated state machine and the same COBS frames
//! as the firmware; a TCP socket where the UART was. That is the point of the
//! split: what a mesh test exercises is the code the part runs, not a
//! reimplementation of it that happens to agree today.
//!
//!     node serve <port>... [--publish host:port]
//!     node send  <host:port> <hex>
//!     node ready
//!
//! `serve` runs the machine. Frames it publishes go to `--publish` when one is
//! given -- the modelled subscriber, reached over the mesh like any other
//! traffic -- and back down the incoming connection when it is not.

use std::env;
use std::io::{{Read, Write}};
use std::net::{{TcpListener, TcpStream}};
use std::thread;
use std::time::{{Duration, Instant}};

use {crate_name}::app::{{App, Sink}};

/// Where a node's own output goes.
enum Out {{
    /// Back down the connection the request arrived on.
    Reply(TcpStream),
    /// On to the modelled subscriber, as a publish. The connection is opened
    /// once and held: a publisher that reconnects per message makes the
    /// subscriber handle each one on a separate connection, and their arrival
    /// order stops being the order they were sent in.
    Publish(String, Option<TcpStream>),
}}

impl Sink for Out {{
    fn write(&mut self, bytes: &[u8]) {{
        println!("TX {{}}", hex(bytes));
        match self {{
            Out::Reply(stream) => {{
                let _ = stream.write_all(bytes);
                let _ = stream.flush();
            }}
            Out::Publish(target, held) => {{
                if held.is_none() {{
                    match TcpStream::connect(target.as_str()) {{
                        Ok(stream) => *held = Some(stream),
                        // Logged, not fatal. A publisher whose subscriber is
                        // refusing it is exactly what the mesh is being asked
                        // about, and a node that exits on the first refusal
                        // cannot be interrogated afterwards.
                        Err(error) => {{
                            println!("PUBLISH-FAILED {{}} {{}}", target, error);
                            return;
                        }}
                    }}
                }}
                if let Some(stream) = held {{
                    if stream.write_all(bytes).is_err() || stream.flush().is_err() {{
                        println!("PUBLISH-FAILED {{}} connection lost", target);
                        *held = None;
                    }}
                }}
            }}
        }}
    }}
}}

fn hex(bytes: &[u8]) -> String {{
    bytes.iter().map(|b| format!("{{:02x}}", b)).collect()
}}

fn unhex(text: &str) -> Vec<u8> {{
    (0..text.len() / 2)
        .map(|i| u8::from_str_radix(&text[i * 2..i * 2 + 2], 16).unwrap_or(0))
        .collect()
}}

fn serve(ports: Vec<u16>, publish: Option<String>) {{
    let mut threads = Vec::new();
    for port in ports {{
        let publish = publish.clone();
        threads.push(thread::spawn(move || {{
            let listener = match TcpListener::bind(("0.0.0.0", port)) {{
                Ok(listener) => listener,
                Err(error) => {{
                    println!("BIND-FAILED {{}} {{}}", port, error);
                    return;
                }}
            }};
            println!("LISTENING {{}}", port);
            for incoming in listener.incoming() {{
                let Ok(mut stream) = incoming else {{ continue }};
                let publish = publish.clone();
                thread::spawn(move || {{
                    // One machine per connection. A connection is one
                    // conversation, and sharing state across them would make a
                    // node's behaviour depend on who else happened to be
                    // talking to it.
                    let mut app = App::new();
                    let mut out = match publish {{
                        Some(target) => Out::Publish(target, None),
                        None => match stream.try_clone() {{
                            Ok(reply) => Out::Reply(reply),
                            Err(_) => return,
                        }},
                    }};
                    let mut byte = [0u8; 1];
                    while let Ok(1) = stream.read(&mut byte) {{
                        println!("RX {{:02x}}", byte[0]);
                        app.push(byte[0], &mut out);
                    }}
                }});
            }}
        }}));
    }}
    if threads.is_empty() {{
        // A node that subscribes to nothing has no port to serve -- and it is
        // still a node. It holds a mesh identity, which is what lets it be an
        // authorised publisher, and something has to keep the container alive
        // for that identity to exist. Exiting here reads as a crash loop.
        println!("IDLE no subscriptions; holding a mesh identity only");
        loop {{
            thread::sleep(Duration::from_secs(3600));
        }}
    }}
    for thread in threads {{
        let _ = thread.join();
    }}
}}

fn send(target: &str, frames: &str) -> i32 {{
    let mut stream = match TcpStream::connect(target) {{
        Ok(stream) => stream,
        // The refusal a sidecar gives an undeclared publisher. Distinguishing
        // it from a crash is the whole content of the negative test.
        Err(error) => {{
            println!("REFUSED {{}}", error);
            return 2;
        }}
    }};
    if stream.write_all(&unhex(frames)).is_err() {{
        println!("REFUSED write failed");
        return 2;
    }}
    let _ = stream.flush();
    let _ = stream.set_read_timeout(Some(Duration::from_millis(300)));

    let deadline = Instant::now() + Duration::from_millis(2500);
    let mut received = Vec::new();
    let mut buffer = [0u8; 512];
    let mut closed_by_peer = false;
    while Instant::now() < deadline {{
        match stream.read(&mut buffer) {{
            Ok(0) => {{
                closed_by_peer = true;
                break;
            }}
            Ok(n) => received.extend_from_slice(&buffer[..n]),
            Err(_) => {{
                if !received.is_empty() {{
                    break;
                }}
            }}
        }}
    }}
    // A sidecar refusing an undeclared publisher does not refuse the CONNECT --
    // it accepts and then closes with nothing said. From here that is
    // indistinguishable from a silent peer except by this: the connection went
    // away without a byte, immediately. Reported rather than judged, because
    // the authoritative answer is the sidecar's own RBAC counter and this is
    // only the shape it has from the client's end.
    if closed_by_peer && received.is_empty() {{
        println!("CLOSED-BY-PEER nothing received; this is what a denial looks like");
        return 3;
    }}
    println!("GOT {{}}", hex(&received));
    0
}}

fn main() {{
    let args: Vec<String> = env::args().collect();
    let code = match args.get(1).map(String::as_str) {{
        Some("serve") => {{
            let mut ports = Vec::new();
            let mut publish = None;
            let mut rest = args[2..].iter();
            while let Some(argument) = rest.next() {{
                if argument == "--publish" {{
                    publish = rest.next().cloned();
                }} else if let Ok(port) = argument.parse::<u16>() {{
                    ports.push(port);
                }}
            }}
            serve(ports, publish);
            0
        }}
        Some("send") => match (args.get(2), args.get(3)) {{
            (Some(target), Some(frames)) => send(target, frames),
            _ => {{
                println!("usage: node send <host:port> <hex>");
                2
            }}
        }},
        Some("ready") => 0,
        _ => {{
            println!("usage: node serve <port>... | node send <host:port> <hex> | node ready");
            2
        }}
    }};
    std::process::exit(code);
}}
'''


def node_binary(document: SystemDocument) -> str:
    return NODE_BINARY.format(crate_name=document.crate_name)


DOCKERFILE = """# @generated by model-based.
# A statically linked binary on nothing at all: the image is the program. There
# is no shell in here to debug with, which is the trade -- but a node whose
# image contains a package manager is a node whose image needs patching.
FROM scratch
COPY mbse-node /mbse-node
ENTRYPOINT ["/mbse-node"]
"""


def mesh_sources(document: SystemDocument) -> dict[str, str]:
    """The firmware crate, plus the binary a pod runs and its Dockerfile."""
    from model_based.firmware import firmware_sources

    if document.device is None:
        raise ValueError("a mesh node runs the device's machine; none is bound")
    sources = firmware_sources(document, document.device)
    sources["src/bin/node.rs"] = node_binary(document)
    sources["Dockerfile"] = DOCKERFILE
    sources["Cargo.toml"] = sources["Cargo.toml"].replace(
        '[[bin]]\nname = "sim"',
        '[[bin]]\nname = "node"\npath = "src/bin/node.rs"\n\n[[bin]]\nname = "sim"',
    )
    return sources


# --------------------------------------------------------------------------
# Verifying a running mesh
# --------------------------------------------------------------------------

import json as _json  # noqa: E402
import subprocess  # noqa: E402
import time as _time  # noqa: E402

from model_based.verify import Report, Stage, compare_observed, default_script  # noqa: E402


class Kubectl:
    """A thin wrapper, so the tests can see what was run and swap it out."""

    def __init__(self, binary: str = "kubectl", namespace: str = DEFAULT_NAMESPACE) -> None:
        self.binary = binary
        self.namespace = namespace

    def run(self, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
        # The namespace goes straight after the verb, NOT at the end: an `exec`
        # has a `--` in it, and everything after that belongs to the command
        # running in the pod. Appending there sends `-n mbse` to the program
        # being exec'd, which then does something else entirely.
        command = [self.binary, args[0], "-n", self.namespace, *args[1:]]
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout)

    def reachable(self) -> bool:
        try:
            return self.run("get", "namespace", self.namespace, timeout=30).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def logs(self, node: str) -> str:
        return self.run("logs", f"deploy/{node}", "-c", "node").stdout

    def send(self, node: str, target: str, frames_hex: str) -> subprocess.CompletedProcess:
        return self.run("exec", f"deploy/{node}", "-c", "node", "--",
                        "/mbse-node", "send", target, frames_hex, timeout=180)

    def rbac(self, node: str) -> dict[str, int]:
        """The sidecar's own count of what it allowed and refused.

        The authoritative signal. A denied L4 connection is ACCEPTED and then
        closed with nothing said, so from the client's end it is very hard to
        tell from a peer that simply had nothing to say. The proxy knows.
        """
        out = self.run("exec", f"deploy/{node}", "-c", "istio-proxy", "--",
                       "curl", "-s", "localhost:15000/stats").stdout
        counts = {"allowed": 0, "denied": 0}
        for line in out.splitlines():
            for key in counts:
                if line.startswith(f"tcp.rbac.{key}:"):
                    counts[key] = int(line.split(":")[1])
        return counts


def _received_bytes(logs: str) -> bytes:
    return bytes(int(l.split()[1], 16) for l in logs.splitlines() if l.startswith("RX "))


def _roles(document: SystemDocument, ports: dict[str, int]) -> dict[str, str]:
    """Which node plays which part, read off the model rather than configured."""
    system, binding = document.channels, document.device
    assert system is not None and binding is not None
    command = binding.inputs[0].channel if binding.inputs else None
    telemetry = binding.telemetry.channel if binding.telemetry else None
    if command not in ports or telemetry not in ports:
        raise ValueError("the device's channels are not both on the mesh")

    publishers = publishers_of(system, command)
    runners = subscribers_of(system, command)
    sinks = subscribers_of(system, telemetry)
    if not publishers or not runners or not sinks:
        raise ValueError(f"{command} or {telemetry} has no publisher or subscriber")

    # Not a publisher of this channel, and not the node under test: a runner
    # connecting to itself proves nothing about what the mesh permits.
    intruders = [
        n.name for n in system.nodes
        if n.name not in publishers and n.name != runners[0]
    ]
    return {
        "command": command,
        "telemetry": telemetry,
        "publisher": publishers[0],
        "runner": runners[0],
        "sink": sinks[0],
        "intruder": intruders[0] if intruders else "",
    }


def verify_mesh(
    document: SystemDocument,
    *,
    namespace: str = DEFAULT_NAMESPACE,
    kubectl: Kubectl | None = None,
    settle: float = 4.0,
) -> Report:
    """Asks a running mesh the two questions the model implies.

    A topology is a claim in two directions and most tests only check one. That
    the declared edge carries traffic is the easy half; a mesh that permits
    everything passes it. The half that matters is that the UNDECLARED edge is
    refused -- and it is checked here against the sidecar's own counter, not
    against a client's guess, because a refused L4 connection is accepted and
    then closed in silence.
    """
    kubectl = kubectl or Kubectl(namespace=namespace)
    report = Report()
    report.device_kind = "mesh"
    system = document.channels
    if system is None or document.device is None:
        report.add(Stage("model", "The model describes a mesh", False,
                         "the document needs both channels and a device binding"))
        return report

    ports, mesh_findings = meshed_channels(system)
    roles = _roles(document, ports)
    steps = default_script(document, document.device)
    frames = "".join(s.frame.hex() for s in steps)
    target = f"{roles['runner']}.{namespace}.svc.cluster.local:{ports[roles['command']]}"

    start = _time.monotonic()
    if not kubectl.reachable():
        report.add(Stage("cluster", "Cluster reachable", False,
                         f"no namespace {namespace!r}; apply the manifests first"))
        return report
    report.add(Stage("cluster", "Cluster reachable", True, f"namespace {namespace}",
                     {"roles": roles, "findings": [f.as_dict() for f in mesh_findings]},
                     _time.monotonic() - start))

    start = _time.monotonic()
    pods = kubectl.run("get", "pods", "-o", "json", timeout=60)
    ready = 0
    total = 0
    for item in _json.loads(pods.stdout or "{}").get("items", []):
        total += 1
        statuses = item.get("status", {}).get("containerStatuses", [])
        if statuses and all(c.get("ready") for c in statuses):
            ready += 1
    report.add(Stage("pods", "Every node is running with a sidecar", ready == total and total > 0,
                     f"{ready}/{total} pods ready", {"ready": ready, "total": total},
                     _time.monotonic() - start))
    if ready != total or total == 0:
        return report

    before = _received_bytes(kubectl.logs(roles["sink"]))
    counters_before = kubectl.rbac(roles["runner"])

    start = _time.monotonic()
    sent = kubectl.send(roles["publisher"], target, frames)
    _time.sleep(settle)
    observed = _received_bytes(kubectl.logs(roles["sink"]))[len(before):]
    ok, rows = compare_observed(document, document.device, steps, observed)
    matched = sum(1 for row in rows if row["match"])
    counters_after = kubectl.rbac(roles["runner"])
    report.add(Stage(
        "declared", "The declared publisher reaches the subscriber", ok and matched > 0,
        f"{roles['publisher']} -> {roles['runner']} -> {roles['sink']}: "
        f"{matched}/{len(rows)} telemetry frames match the model",
        {"rows": rows, "exit": sent.returncode,
         "rbac_allowed": [counters_before["allowed"], counters_after["allowed"]]},
        _time.monotonic() - start,
    ))

    if not roles["intruder"]:
        report.add(Stage("undeclared", "An undeclared publisher is refused", False,
                         "every node in this model publishes the command channel, "
                         "so there is nobody to refuse"))
        return report

    start = _time.monotonic()
    counters_before = kubectl.rbac(roles["runner"])
    settled = _received_bytes(kubectl.logs(roles["sink"]))
    intruded = kubectl.send(roles["intruder"], target, frames)
    _time.sleep(settle)
    after_intrusion = _received_bytes(kubectl.logs(roles["sink"]))
    counters_after = kubectl.rbac(roles["runner"])
    denied = counters_after["denied"] > counters_before["denied"]
    silent = len(after_intrusion) == len(settled)
    report.add(Stage(
        "undeclared", "An undeclared publisher is refused", denied and silent,
        f"{roles['intruder']} -> {roles['runner']}: sidecar denials "
        f"{counters_before['denied']} -> {counters_after['denied']}, and "
        f"{len(after_intrusion) - len(settled)} further telemetry bytes",
        {"rbac_denied": [counters_before["denied"], counters_after["denied"]],
         "exit": intruded.returncode, "client_saw": intruded.stdout.strip()[:120]},
        _time.monotonic() - start,
    ))
    return report
