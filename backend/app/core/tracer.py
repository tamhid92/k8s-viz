from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from ipaddress import ip_address, ip_network

from app.models.graph import (
    Graph,
    GraphNode,
    NetworkPolicyPeer,
    NetworkPolicyPort,
    NetworkPolicyRule,
    NodeType,
)
from app.models.trace import (
    BackendCandidate,
    CandidateVerdict,
    HopStatus,
    HopType,
    TraceHop,
    TraceResult,
    TraceVerdict,
)


@dataclass(frozen=True)
class Match:
    """A three-valued answer. ``result`` None means unknown, and ``why`` says why."""
    result: bool | None
    why: str = ""


YES, NO = Match(True), Match(False)


def _unknown(why: str) -> Match:
    return Match(None, why)


def _any_of(matches: Iterable[Match]) -> Match:
    """OR: one yes settles it, else the first unknown wins."""
    matches = list(matches)
    if YES in matches:
        return YES
    return next((m for m in matches if m.result is None), NO)


def _all_of(matches: Iterable[Match]) -> Match:
    """AND: one no settles it, else the first unknown wins."""
    matches = list(matches)
    if NO in matches:
        return NO
    return next((m for m in matches if m.result is None), YES)


class Direction(str, Enum):
    INGRESS = "ingress"
    EGRESS  = "egress"


class Access(str, Enum):
    """What the policies do to the traffic in one direction."""
    UNRESTRICTED = "unrestricted"
    ALLOWED      = "allowed"
    DENIED       = "denied"


@dataclass(frozen=True)
class RestrictingPolicy:
    """A policy that selects a pod for a direction, or may do so (``selects`` unknown)."""
    node: GraphNode
    selects: Match


@dataclass(frozen=True)
class DirectionResult:
    """Every outcome that is possible; more than one means unknown."""
    outcomes: frozenset[Access]
    reason: str

    @property
    def text(self) -> str:
        return next(iter(self.outcomes)).value if len(self.outcomes) == 1 else "unknown"


@dataclass(frozen=True)
class PodPort:
    """The backend port the traffic arrives on. None means not known."""
    pod: GraphNode
    number: int | None
    protocol: str | None
    text: str
    why_unknown: str = ""


@dataclass(frozen=True)
class CandidateResult:
    verdict: CandidateVerdict
    reason: str
    technical: str


class PolicyEvaluator:
    """Applies the NetworkPolicy rules in the graph to traffic between two pods."""

    def __init__(self, graph: Graph):
        self._graph = graph
        self._policies = graph.nodes_by_type(NodeType.NETWORK_POLICY)

    def restricting(self, pod: GraphNode, direction: Direction) -> list[RestrictingPolicy]:
        found = []
        for node in self._policies:
            if node.namespace != pod.namespace or direction not in _policy_directions(node):
                continue
            selects = node.data.selects_labels(pod.data.labels)
            if selects is None:
                found.append(RestrictingPolicy(node, _unknown(
                    f"the pod selector of NetworkPolicy {_name(node)} couldn't be evaluated "
                    f"for pod {pod.label}"
                )))
            elif selects:
                found.append(RestrictingPolicy(node, YES))
        return found

    def evaluate(self, source: GraphNode, backend: GraphNode, service: GraphNode) -> CandidateResult:
        port = _pod_port(service, backend)
        egress = self._evaluate_direction(Direction.EGRESS, source, backend, port)
        ingress = self._evaluate_direction(Direction.INGRESS, backend, source, port)

        # A direction that isn't settled matters only if it changes the verdict.
        verdicts = {_combine(e, i) for e in egress.outcomes for i in ingress.outcomes}
        verdict = verdicts.pop() if len(verdicts) == 1 else "unknown"
        return CandidateResult(
            verdict=verdict,
            reason=_candidate_reason(verdict, egress, ingress),
            technical=f"→ {backend.label}  {verdict}  "
                      f"(egress {egress.text}, ingress {ingress.text}, {port.text})",
        )

    def _evaluate_direction(
        self, direction: Direction, pod: GraphNode, other: GraphNode, port: PodPort,
    ) -> DirectionResult:
        """``pod`` is the one the policies select, ``other`` the one their peers name."""
        traffic = f"{direction.value} {'from' if direction is Direction.EGRESS else 'to'} pod {pod.label}"
        policies = self.restricting(pod, direction)
        if not policies:
            return DirectionResult(
                frozenset({Access.UNRESTRICTED}), f"no NetworkPolicy restricts {traffic}",
            )

        checked = [(p, self._policy_allows(p.node, direction, other, port)) for p in policies]
        definite = [(p, allows) for p, allows in checked if p.selects.result]
        possible = [(p, allows) for p, allows in checked if not p.selects.result]

        allowing = [p for p, allows in definite if allows.result]
        if allowing:
            return DirectionResult(
                frozenset({Access.ALLOWED}),
                f"NetworkPolicy {' and '.join(_name(p.node) for p in allowing)} "
                f"{'allow' if len(allowing) > 1 else 'allows'} {traffic} on {port.text}",
            )

        # Policies that may not select the pod count both as absent and as present.
        outcomes = {Access.DENIED if definite else Access.UNRESTRICTED}
        if any(allows.result is not False for _, allows in checked):
            outcomes.add(Access.ALLOWED)
        if any(not allows.result for _, allows in possible):
            outcomes.add(Access.DENIED)

        if outcomes == {Access.DENIED}:
            doubt = _doubt_about_denial(pod, other)
            if doubt:
                return DirectionResult(frozenset({Access.DENIED, Access.ALLOWED}), doubt)
            return DirectionResult(
                frozenset(outcomes),
                f"no {direction.value} rule in NetworkPolicy {' or '.join(_name(p.node) for p in policies)} "
                f"allows traffic from pod {(pod if direction is Direction.EGRESS else other).label} "
                f"on {port.text}",
            )

        unknowns = [allows for _, allows in definite] + [p.selects for p, _ in possible]
        return DirectionResult(frozenset(outcomes), _any_of(unknowns).why)

    def _policy_allows(
        self, policy: GraphNode, direction: Direction, other: GraphNode, port: PodPort,
    ) -> Match:
        rules = policy.data.ingress_rules if direction is Direction.INGRESS else policy.data.egress_rules
        return _any_of(self._rule_allows(policy, rule, other, port) for rule in rules)

    def _rule_allows(
        self, policy: GraphNode, rule: NetworkPolicyRule, other: GraphNode, port: PodPort,
    ) -> Match:
        """Peers and ports must both match; a missing list matches everything."""
        return _all_of([
            _any_of(self._peer_matches(policy, p, other) for p in rule.peers) if rule.peers else YES,
            _any_of(_port_matches(policy, p, port) for p in rule.ports) if rule.ports else YES,
        ])

    def _peer_matches(self, policy: GraphNode, peer: NetworkPolicyPeer, other: GraphNode) -> Match:
        if peer.ip_block:
            return _ip_block_matches(policy, peer, other)
        result = peer.matches_pod(
            other, policy.namespace, self._graph.namespace_labels(other.namespace),
        )
        if result is None:
            return _unknown(f"a peer selector in NetworkPolicy {_name(policy)} couldn't be "
                            f"evaluated for pod {other.label}")
        if result and other.data.host_network is not False:
            return _unknown(_host_network_doubt(other))
        return YES if result else NO


def _policy_directions(policy: GraphNode) -> set[str]:
    if policy.data.policy_types:
        return {t.lower() for t in policy.data.policy_types}
    # policyTypes missing: always Ingress, and Egress only with egress rules.
    return {"ingress", "egress"} if policy.data.egress_rules else {"ingress"}


def _name(policy: GraphNode) -> str:
    # With the namespace: both sides often have a policy of the same name.
    return f"{policy.namespace}/{policy.label}"


def _host_network_doubt(pod: GraphNode) -> str:
    if pod.data.host_network is None:
        return f"it isn't recorded whether pod {pod.label} uses the host network"
    return (f"pod {pod.label} uses the host network, and how policies apply to such pods "
            f"depends on the CNI")


def _doubt_about_denial(pod: GraphNode, other: GraphNode) -> str | None:
    """Why a denial by the rules may not be enforced, or None if there's no doubt."""
    for p in (pod, other):
        if p.data.host_network is not False:
            return _host_network_doubt(p)
    if pod.id == other.id:
        return (f"pod {pod.label} reaches itself through the Service, and whether policies "
                f"apply to that depends on the CNI")
    return None


def _ip_block_matches(policy: GraphNode, peer: NetworkPolicyPeer, pod: GraphNode) -> Match:
    """Outside the block is a definite no. Inside is unknown: CNIs differ on pod IPs."""
    block = f"ipBlock {peer.ip_block} in NetworkPolicy {_name(policy)}"
    if not pod.data.pod_ip:
        return _unknown(f"pod {pod.label} has no IP to compare with {block}")
    try:
        address = ip_address(pod.data.pod_ip)
        if not _in_cidr(address, peer.ip_block):
            return NO
        if any(_in_cidr(address, cidr) for cidr in peer.ip_block_except or []):
            return NO
    except ValueError:
        return _unknown(f"{block} or the IP of pod {pod.label} isn't valid")
    return _unknown(f"{block} covers the IP of pod {pod.label}, and CNIs differ on "
                    f"applying ipBlock to pod IPs")


def _in_cidr(address, cidr: str) -> bool:
    if "/" not in cidr:
        raise ValueError(f"not a CIDR: {cidr}")
    return address in ip_network(cidr, strict=False)


def _container_port(pod: GraphNode, name: str, protocol: str) -> tuple[Match, int | None]:
    """Looks up a named container port: whether it's declared, and its number."""
    if any(c.port_details is None for c in pod.data.containers):
        return _unknown(f"the port names of pod {pod.label} aren't recorded"), None
    for container in pod.data.containers:
        for p in container.port_details:
            if p.name == name and p.protocol == protocol:
                return YES, p.container_port
    return NO, None


def _pod_port(service: GraphNode, backend: GraphNode) -> PodPort:
    """Resolves the first Service port on the backend, as the other hops do."""
    if not service.data.ports:
        return PodPort(backend, None, None, "an unknown pod port",
                       f"Service {service.label} has no ports")
    port = service.data.ports[0]
    target = port.target_port or port.port
    if isinstance(target, int):
        return PodPort(backend, target, port.protocol, f"pod port {target}/{port.protocol}")
    declared, number = _container_port(backend, target, port.protocol)
    if number is not None:
        return PodPort(backend, number, port.protocol, f"pod port {number}/{port.protocol}")
    return PodPort(
        backend, None, port.protocol, f"pod port {target}/{port.protocol}",
        declared.why or f"targetPort {target}/{port.protocol} isn't declared on pod {backend.label}",
    )


def _port_matches(policy: GraphNode, rule_port: NetworkPolicyPort, port: PodPort) -> Match:
    if port.protocol is None:
        return _unknown(port.why_unknown)
    if rule_port.protocol != port.protocol:
        return NO
    if rule_port.port is None:
        return YES

    first = rule_port.port
    if isinstance(first, str):
        # A named rule port always refers to the destination pod.
        declared, first = _container_port(port.pod, first, rule_port.protocol)
        if first is None:
            return declared
    if port.number is None:
        return _unknown(port.why_unknown)
    if port.number == first or first < port.number <= (rule_port.end_port or first):
        return YES
    # Older snapshots have no endPort and no selector expressions; only the latter shows as None.
    range_lost = policy.data.pod_selector_expressions is None and rule_port.end_port is None
    if range_lost and isinstance(rule_port.port, int) and port.number > first:
        return _unknown(f"it isn't recorded whether NetworkPolicy {_name(policy)} has a port range")
    return NO


def _combine(egress: Access, ingress: Access) -> CandidateVerdict:
    if Access.DENIED in (egress, ingress):
        return "blocked"
    if egress is ingress is Access.UNRESTRICTED:
        return "implicit"
    return "allowed"


def _candidate_reason(
    verdict: CandidateVerdict, egress: DirectionResult, ingress: DirectionResult,
) -> str:
    """The reasons of the directions that led to the verdict."""
    both = [egress, ingress]
    if verdict == "blocked":
        relevant = [d for d in both if d.outcomes == {Access.DENIED}]
    elif verdict == "unknown":
        relevant = [d for d in both if len(d.outcomes) > 1]
    elif verdict == "allowed":
        relevant = [d for d in both if d.outcomes == {Access.ALLOWED}]
    else:
        relevant = both
    return " and ".join(dict.fromkeys(d.reason for d in relevant))


def _overall_verdict(service: GraphNode, results: list[CandidateResult]) -> tuple[TraceVerdict, str]:
    """The verdict all backends share, or mixed, with a one-sentence reason."""
    if not results:
        return "unknown", f"Service {service.label} has no backend pods to evaluate policies for."
    counts = Counter(r.verdict for r in results)
    if len(counts) > 1:
        parts = ", ".join(f"{count} {verdict}" for verdict, count in sorted(counts.items()))
        return "mixed", f"The {len(results)} backend pods get different verdicts: {parts}."

    reasons = list(dict.fromkeys(r.reason for r in results))
    text = reasons[0]
    if len(reasons) > 1:
        others = len(results) - 1
        text += f", and {others} other backend pod{'s get' if others > 1 else ' gets'} the same verdict"
    if results[0].verdict == "unknown":
        return "unknown", f"The verdict can't be determined because {text}."
    return results[0].verdict, f"{text[0].upper()}{text[1:]}."


class PacketTracer:
    def __init__(self, k8s_client, graph_builder):
        self._k8s = k8s_client
        self._graph = graph_builder.graph

    def trace(self, from_pod_id: str, to_service_id: str) -> TraceResult:
        try:
            source_pod   = self._graph.get_node(from_pod_id)
            dest_service = self._graph.get_node(to_service_id)
            if not source_pod or not dest_service:
                raise ValueError(f"Node not found: {from_pod_id} or {to_service_id}")

            cni_type          = self._detect_cni()
            kube_proxy_mode   = self._detect_kube_proxy_mode()
            coredns_ids, domain = self._get_coredns_info()
            candidates        = self._get_backend_candidates(source_pod, dest_service)
            backends          = [self._graph.get_node(c.pod_id) for c in candidates]
            policies          = PolicyEvaluator(self._graph)
            results           = [policies.evaluate(source_pod, b, dest_service) for b in backends]
            for candidate, policy_result in zip(candidates, results):
                candidate.verdict = policy_result.verdict
            verdict, verdict_reason = _overall_verdict(dest_service, results)
            policy_names      = self._restricting_policy_names(policies, source_pod, backends)
            has_netpol        = bool(policy_names)
            cross_node        = any(not c.same_node for c in candidates)
            kube_proxy_pod    = self._find_kube_proxy_pod_id()

            step = 0
            hops = []

            step += 1; hops.append(self._hop_source(source_pod, step))
            step += 1; hops.append(self._hop_dns(dest_service, coredns_ids, domain, step))
            step += 1; hops.append(self._hop_kube_proxy(source_pod, dest_service, kube_proxy_mode, kube_proxy_pod, step))
            step += 1; hops.append(self._hop_load_balance(candidates, step))
            step += 1; hops.append(self._hop_cni(source_pod, candidates, cni_type, step))

            if has_netpol:
                step += 1; hops.append(self._hop_netpol_check(policy_names, verdict, verdict_reason, results, step))

            step += 1; hops.append(self._hop_destination(candidates, dest_service, step))

            fqdn = f"{dest_service.label}.{dest_service.namespace}.svc.{domain}"

            return TraceResult(
                from_pod_id=from_pod_id,
                to_service_id=to_service_id,
                hops=hops,
                candidates=candidates,
                cni_type=cni_type,
                kube_proxy_mode=kube_proxy_mode,
                dns_fqdn=fqdn,
                cross_node=cross_node,
                has_netpol=has_netpol,
                verdict=verdict,
                verdict_reason=verdict_reason,
            )

        except Exception as e:
            return TraceResult(
                from_pod_id=from_pod_id,
                to_service_id=to_service_id,
                hops=[], candidates=[],
                cni_type=None, kube_proxy_mode=None,
                dns_fqdn=None, cross_node=False,
                has_netpol=False,
                verdict="unknown",
                verdict_reason="The trace failed, so no NetworkPolicy was evaluated.",
                error=str(e),
            )

    def _detect_cni(self) -> str | None:
        for n in self._graph.nodes:
            if n.type == "pod":
                labels = n.data.labels or {}
                name = n.label or ""
                ns = n.namespace or ""
                if labels.get("k8s-app") == "flannel" or "flannel" in name or "flannel" in ns:
                    return "flannel (VXLAN)"
                if labels.get("k8s-app") == "calico-node" or "calico" in name or "calico" in ns:
                    return "calico"
                if "cilium" in name or "cilium" in ns:
                    return "cilium (eBPF)"
                if "weave" in name or "weave" in ns:
                    return "weave"
                if "kindnet" in name:
                    return "kindnet (bridge)"
                if "canal" in name:
                    return "canal"
        return None

    def _find_kube_proxy_pod_id(self) -> str | None:
        # Check the type before the labels: Services, Ingresses and NetworkPolicies have none.
        return next(
            (n.id for n in self._graph.nodes
             if n.namespace == "kube-system" and n.type == "pod"
             and n.data.labels.get("k8s-app") == "kube-proxy"),
            None
        )

    def _detect_kube_proxy_mode(self) -> str | None:
        if self._find_kube_proxy_pod_id() is None:
            return "ebpf"
        
        try:
            cm = self._k8s.read_namespaced_config_map("kube-proxy", "kube-system")
            if cm and cm.data:
                config_data = cm.data.get("config.conf", "") or cm.data.get("kubeconfig.conf", "")
                if "ipvs" in config_data.lower(): return "ipvs"
                if "iptables" in config_data.lower(): return "iptables"
        except Exception:
            pass
            
        return "iptables"

    def _get_coredns_info(self) -> tuple[list[str], str]:
        coredns_pod_ids = [
            n.id for n in self._graph.nodes 
            if n.namespace == "kube-system" and n.type == "pod" and n.data.labels.get("k8s-app") == "kube-dns"
        ]
        
        domain = "cluster.local"
        try:
            cm = self._k8s.read_namespaced_config_map("coredns", "kube-system")
            if cm and cm.data:
                corefile = cm.data.get("Corefile", "")
                for line in corefile.split('\n'):
                    if line.strip().startswith("kubernetes"):
                        parts = line.strip().split()
                        if len(parts) > 1 and parts[1] != '{':
                            domain = parts[1]
                            break
        except Exception:
            pass
            
        return coredns_pod_ids, domain

    def _get_backend_candidates(self, source_pod, service_node) -> list[BackendCandidate]:
        source_node = source_pod.data.node_name
        candidates = []
        for e in self._graph.edges:
            if e.type == "service_selects_pod" and e.source == service_node.id:
                pod = self._graph.get_node(e.target)
                if pod:
                    candidates.append(BackendCandidate(
                        pod_id=pod.id,
                        pod_name=pod.label,
                        pod_ip=pod.data.pod_ip,
                        node_name=pod.data.node_name,
                        # A missing node name is unknown, so it never counts as the same node.
                        same_node=bool(source_node) and pod.data.node_name == source_node,
                        ready=pod.data.ready
                    ))
        
        ready_candidates = [c for c in candidates if c.ready]
        return ready_candidates if ready_candidates else candidates

    def _restricting_policy_names(self, policies, source_pod, backends) -> list[str]:
        """Policies that restrict, or may restrict, the source or a backend on this path."""
        found = policies.restricting(source_pod, Direction.EGRESS)
        for backend in backends:
            found += policies.restricting(backend, Direction.INGRESS)
        return list(dict.fromkeys(_name(p.node) for p in found))

    def _hop_source(self, source_pod, step) -> TraceHop:
        return TraceHop(
            step=step,
            hop_type=HopType.SOURCE,
            title="Source Pod",
            subtitle=f"{source_pod.namespace} / {source_pod.label}",
            detail=f"Pod IP: {source_pod.data.pod_ip or 'pending'} · Node: {source_pod.data.node_name or 'unknown'}",
            technical=f"src_ip={source_pod.data.pod_ip}",
            node_id=source_pod.id,
            status=HopStatus.THEORETICAL
        )

    def _hop_dns(self, service_node, coredns_pod_ids, cluster_domain, step) -> TraceHop:
        fqdn = f"{service_node.label}.{service_node.namespace}.svc.{cluster_domain}"
        return TraceHop(
            step=step,
            hop_type=HopType.DNS,
            title="CoreDNS Resolution",
            subtitle=f"kube-system / coredns  ({len(coredns_pod_ids)} replicas)",
            detail=f"Resolves {fqdn} → {service_node.data.cluster_ip or 'ClusterIP'}",
            technical=f"query: A {fqdn}\nresponse: {service_node.data.cluster_ip}",
            node_id=coredns_pod_ids[0] if coredns_pod_ids else None,
            status=HopStatus.THEORETICAL
        )

    def _hop_kube_proxy(self, source_pod, service_node, kube_proxy_mode, kube_proxy_pod_id, step) -> TraceHop:
        first_port = service_node.data.ports[0].port if service_node.data.ports else "<port>"
        target_port = service_node.data.ports[0].target_port if service_node.data.ports else "<target_port>"
        
        candidate_count = len([e for e in self._graph.edges if e.type == "service_selects_pod" and e.source == service_node.id])
        
        if kube_proxy_mode == "iptables":
            tech = (f"iptables -t nat KUBE-SERVICES → KUBE-SVC-XXXX → KUBE-SEP-XXXX\n"
                    f"DNAT --to-destination <endpoint_ip>:{target_port}")
        elif kube_proxy_mode == "ipvs":
            tech = f"ipvsadm: {service_node.data.cluster_ip}:{first_port} rr → <endpoint>"
        else:
            tech = "eBPF XDP/TC hook performs DNAT at kernel bypass layer"
            
        return TraceHop(
            step=step,
            hop_type=HopType.KUBE_PROXY,
            title="Service Routing",
            subtitle=f"kube-proxy ({kube_proxy_mode}) on {source_pod.data.node_name}",
            detail=f"DNAT: {service_node.data.cluster_ip}:{first_port} → one of {candidate_count} endpoints",
            technical=tech,
            node_id=kube_proxy_pod_id,
            status=HopStatus.THEORETICAL
        )

    def _hop_load_balance(self, candidates, step) -> TraceHop:
        tech = "\n".join(
            f"→ {c.pod_name}  {c.pod_ip}  {c.node_name}  {'(same node)' if c.same_node else '(cross-node)'}"
            for c in candidates
        )
        return TraceHop(
            step=step,
            hop_type=HopType.LOAD_BALANCE,
            title="Load Balance Decision",
            subtitle=f"{len(candidates)} healthy endpoint(s)",
            detail="One backend is selected. All candidates listed below.",
            technical=tech,
            node_id=None,
            status=HopStatus.THEORETICAL
        )

    def _hop_cni(self, source_pod, candidates, cni_type, step) -> TraceHop:
        has_same_node = any(c.same_node for c in candidates)
        has_cross_node = any(not c.same_node for c in candidates)
        
        if has_same_node and not has_cross_node:
            return TraceHop(
                step=step,
                hop_type=HopType.CNI_SAME_NODE,
                title="CNI: Same-Node Routing",
                subtitle=cni_type or "CNI bridge",
                detail="Packet stays on the node. Routed through CNI bridge to veth pair.",
                technical="cbr0 bridge → veth<xxxxx> → pod network namespace",
                node_id=None,
                status=HopStatus.THEORETICAL
            )
        elif has_cross_node and not has_same_node:
            if cni_type == "flannel (VXLAN)": tech = "VXLAN encap: UDP port 8472 · inner IP unchanged · outer dst = node IP"
            elif cni_type == "calico": tech = "BGP route: no encap if same subnet · IPIP if cross-subnet"
            elif cni_type == "cilium (eBPF)": tech = "eBPF: VXLAN or native routing depending on config"
            else: tech = "Overlay tunnel to destination node"
            
            return TraceHop(
                step=step,
                hop_type=HopType.CNI_CROSS_NODE,
                title="CNI: Cross-Node Overlay",
                subtitle=cni_type or "CNI overlay",
                detail="Packet encapsulated and tunnelled to destination node.",
                technical=tech,
                node_id=None,
                status=HopStatus.THEORETICAL
            )
        else:
            return TraceHop(
                step=step,
                hop_type=HopType.CNI_CROSS_NODE,
                title="CNI: Routing (Mixed)",
                subtitle=cni_type or "CNI",
                detail="Path depends on selected endpoint (same-node or cross-node).",
                technical="Mixed routing paths available.",
                node_id=None,
                status=HopStatus.THEORETICAL
            )

    def _hop_netpol_check(self, policy_names, verdict, reason, results, step) -> TraceHop:
        status = {"allowed": HopStatus.ALLOWED, "blocked": HopStatus.BLOCKED}
        return TraceHop(
            step=step,
            hop_type=HopType.NETPOL_CHECK,
            title="NetworkPolicy Check",
            subtitle=f"{verdict}: {', '.join(policy_names)}",
            detail=reason,
            technical="\n".join(r.technical for r in results) or "no backend pods to evaluate",
            node_id=None,
            status=status.get(verdict, HopStatus.UNKNOWN)
        )

    def _hop_destination(self, dest_pod_candidates, service_node, step) -> TraceHop:
        first = dest_pod_candidates[0] if dest_pod_candidates else None
        target_port = service_node.data.ports[0].target_port if service_node.data.ports else "<target_port>"
        
        if first:
            return TraceHop(
                step=step,
                hop_type=HopType.DESTINATION,
                title="Destination Pod",
                subtitle=f"{service_node.namespace} / {first.pod_name}",
                detail=f"Receives packet on port {target_port}. Pod IP: {first.pod_ip}",
                technical=f"dst={first.pod_ip}:{target_port}  (after DNAT)",
                node_id=first.pod_id,
                status=HopStatus.THEORETICAL
            )
        else:
            return TraceHop(
                step=step,
                hop_type=HopType.DESTINATION,
                title="Destination Pod",
                subtitle="Unknown",
                detail="No healthy endpoints available.",
                technical="Connection refused",
                node_id=None,
                status=HopStatus.THEORETICAL
            )
