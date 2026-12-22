import threading

from app.models.graph import (
    ClusterInfo,
    ClusterNodeData,
    ContainerInfo,
    ContainerPort,
    EdgeData,
    EdgeType,
    Graph,
    GraphDelta,
    GraphEdge,
    GraphNode,
    IngressData,
    IngressPath,
    IngressRule,
    NamespaceData,
    NetworkPolicyData,
    NetworkPolicyPeer,
    NetworkPolicyPort,
    NetworkPolicyRule,
    NodeType,
    PodData,
    PodPhase,
    SelectorExpression,
    ServiceData,
    ServicePort,
    ServiceType,
    WatchEventType,
)


class GraphBuilder:
    def __init__(self, k8s_client):
        self._k8s = k8s_client
        self.graph = Graph()
        self.is_ready = False
        self._lock = threading.RLock()

    def full_sync(self):
        with self._lock:
            self.graph.clear()

            server_version = self._k8s.get_server_version()
            raw_nodes = self._k8s.list_nodes().items
            raw_namespaces = self._k8s.list_namespaces().items

            platform = None
            for n in raw_nodes:
                labels = n.metadata.labels or {}
                if "node.kubernetes.io/instance-type" in labels:
                    platform = "cloud"
                    break
                if any("k3s" in str(v) for v in labels.values()):
                    platform = "k3s"
                    break

            self.graph.cluster_info = ClusterInfo(
                server_version=server_version,
                platform=platform,
                node_count=len(raw_nodes),
                namespace_count=len(raw_namespaces),
            )

            for ns in raw_namespaces:
                self.graph.upsert_node(self._build_namespace_node(ns))
            for n in raw_nodes:
                self.graph.upsert_node(self._build_cluster_node(n))
            for pod in self._k8s.list_pods().items:
                self.graph.upsert_node(self._build_pod_node(pod))
            for svc in self._k8s.list_services().items:
                self.graph.upsert_node(self._build_service_node(svc))
            for ing in self._k8s.list_ingresses().items:
                self.graph.upsert_node(self._build_ingress_node(ing))
            for np in self._k8s.list_network_policies().items:
                self.graph.upsert_node(self._build_network_policy_node(np))

            self.graph.replace_edges(self._derive_edges(self.graph))
            self.is_ready = True

    def handle_event(self, resource_type, event_type, raw_obj) -> GraphDelta:
        with self._lock:
            if event_type == "DELETED":
                meta = raw_obj.metadata
                node_id = self._make_id(resource_type, meta.name, getattr(meta, "namespace", None))
                added, removed = self._delete_node(node_id)
                return GraphDelta(
                    event=WatchEventType.DELETED,
                    node_id=node_id,
                    edges_added=added,
                    edges_removed=removed,
                )

            node = self._build_node(resource_type, raw_obj)
            if node is None:
                return GraphDelta(event=WatchEventType.MODIFIED)

            added, removed = self._store_node(node)
            event = WatchEventType.ADDED if event_type == "ADDED" else WatchEventType.MODIFIED
            return GraphDelta(
                event=event,
                node=node,
                edges_added=added,
                edges_removed=removed,
            )

    # The API and the tracer read the graph without the lock. So the edges are
    # derived from a copy first, and the graph is updated in an order that never
    # leaves an edge pointing at a missing node.

    def _store_node(self, node: GraphNode) -> tuple[list[GraphEdge], list[str]]:
        """Adds or replaces a node. Returns (edges added or changed, edge ids removed)."""
        old = self.graph.get_node(node.id)
        if old is not None and self._edge_inputs(old) == self._edge_inputs(node):
            self.graph.upsert_node(node)
            return [], []
        others = [n for n in self.graph.nodes if n.id != node.id]
        edges, changes = self._edges_after_event(node, Graph(nodes=[*others, node]))
        self.graph.upsert_node(node)
        self.graph.replace_edges(edges)
        return changes

    def _delete_node(self, node_id: str) -> tuple[list[GraphEdge], list[str]]:
        node = self.graph.get_node(node_id)
        if node is None:
            return [], []
        others = [n for n in self.graph.nodes if n.id != node_id]
        edges, changes = self._edges_after_event(node, Graph(nodes=others))
        self.graph.replace_edges(edges)
        self.graph.remove_node(node_id)
        return changes

    def _edges_after_event(self, node: GraphNode, after: Graph):
        """Returns (all edges by id, (edges added or changed, edge ids removed)).

        ``after`` holds the nodes as they are after the event on ``node``. A pod
        can only affect edges that touch it, so the others are kept: pod events
        are too frequent to derive everything. Any other event derives all edges.
        """
        pod_id = node.id if node.type == NodeType.POD else None
        kept: dict[str, GraphEdge] = {}
        old: dict[str, GraphEdge] = {}
        for edge in self.graph.edges:
            affected = pod_id is None or pod_id in (edge.source, edge.target)
            (old if affected else kept)[edge.id] = edge

        new = self._derive_edges(after, pod_id)
        added = [e for e in new.values() if e != old.get(e.id)]
        removed = [edge_id for edge_id in old if edge_id not in new]
        return {**kept, **new}, (added, removed)

    def _make_id(self, resource_type, name, namespace):
        if resource_type == "namespace":
            return f"namespace/{name}"
        if resource_type == "node":
            return f"node/{name}"
        if resource_type == "pod":
            return f"pod/{namespace}/{name}"
        if resource_type == "service":
            return f"svc/{namespace}/{name}"
        if resource_type == "ingress":
            return f"ingress/{namespace}/{name}"
        if resource_type == "network_policy":
            return f"netpol/{namespace}/{name}"
        return f"{resource_type}/{name}"

    def _build_node(self, resource_type, raw_obj):
        if resource_type == "namespace":
            return self._build_namespace_node(raw_obj)
        if resource_type == "node":
            return self._build_cluster_node(raw_obj)
        if resource_type == "pod":
            return self._build_pod_node(raw_obj)
        if resource_type == "service":
            return self._build_service_node(raw_obj)
        if resource_type == "ingress":
            return self._build_ingress_node(raw_obj)
        if resource_type == "network_policy":
            return self._build_network_policy_node(raw_obj)
        return None

    def _build_namespace_node(self, ns_obj) -> GraphNode:
        meta = ns_obj.metadata
        name = meta.name
        labels = dict(meta.labels or {})
        annotations = dict(meta.annotations or {})
        status = ns_obj.status.phase or "Active"
        return GraphNode(
            id=f"namespace/{name}",
            type=NodeType.NAMESPACE,
            label=name,
            namespace=None,
            data=NamespaceData(status=status, labels=labels, annotations=annotations),
        )

    def _build_cluster_node(self, node_obj) -> GraphNode:
        meta = node_obj.metadata
        name = meta.name
        labels = dict(meta.labels or {})

        roles = [
            k.split("/")[1]
            for k in labels
            if k.startswith("node-role.kubernetes.io/")
        ]
        if not roles:
            roles = ["worker"]

        internal_ip = None
        external_ip = None
        for addr in (node_obj.status.addresses or []):
            if addr.type == "InternalIP":
                internal_ip = addr.address
            elif addr.type == "ExternalIP":
                external_ip = addr.address

        ready = False
        for cond in (node_obj.status.conditions or []):
            if cond.type == "Ready":
                ready = cond.status == "True"
                break

        info = node_obj.status.node_info
        taints = []
        for t in (node_obj.spec.taints or []):
            taints.append({"key": t.key, "value": t.value, "effect": t.effect})

        capacity = node_obj.status.capacity or {}

        return GraphNode(
            id=f"node/{name}",
            type=NodeType.CLUSTER_NODE,
            label=name,
            namespace=None,
            data=ClusterNodeData(
                roles=roles,
                internal_ip=internal_ip,
                external_ip=external_ip,
                os_image=info.os_image if info else None,
                kernel_version=info.kernel_version if info else None,
                container_runtime=info.container_runtime_version if info else None,
                ready=ready,
                cpu_capacity=capacity.get("cpu"),
                memory_capacity=capacity.get("memory"),
                labels=labels,
                taints=taints,
            ),
        )

    def _build_pod_node(self, pod_obj) -> GraphNode:
        meta = pod_obj.metadata
        name = meta.name
        namespace = meta.namespace
        labels = dict(meta.labels or {})
        annotations = dict(meta.annotations or {})

        status_map = {}
        for cs in (pod_obj.status.container_statuses or []):
            status_map[cs.name] = cs

        containers = []
        for c in (pod_obj.spec.containers or []):
            cs = status_map.get(c.name)
            ports = [p.container_port for p in (c.ports or [])]
            containers.append(ContainerInfo(
                name=c.name,
                image=c.image,
                ports=ports,
                port_details=[
                    ContainerPort(
                        name=p.name,
                        container_port=p.container_port,
                        protocol=p.protocol or "TCP",
                    )
                    for p in (c.ports or [])
                ],
                ready=cs.ready if cs else False,
                restart_count=cs.restart_count if cs else 0,
            ))

        ready = bool(containers) and all(ci.ready for ci in containers)
        total_restarts = sum(ci.restart_count for ci in containers)

        phase_str = pod_obj.status.phase or "Unknown"
        try:
            phase = PodPhase(phase_str)
        except ValueError:
            phase = PodPhase.UNKNOWN

        return GraphNode(
            id=f"pod/{namespace}/{name}",
            type=NodeType.POD,
            label=name,
            namespace=namespace,
            data=PodData(
                phase=phase,
                pod_ip=pod_obj.status.pod_ip,
                host_ip=pod_obj.status.host_ip,
                node_name=pod_obj.spec.node_name,
                labels=labels,
                annotations=annotations,
                containers=containers,
                ready=ready,
                restart_count=total_restarts,
                host_network=bool(pod_obj.spec.host_network),
            ),
        )

    def _build_service_node(self, svc_obj) -> GraphNode:
        meta = svc_obj.metadata
        name = meta.name
        namespace = meta.namespace
        spec = svc_obj.spec

        try:
            svc_type = ServiceType(spec.type or "ClusterIP")
        except ValueError:
            svc_type = ServiceType.CLUSTER_IP

        ports = []
        for p in (spec.ports or []):
            ports.append(ServicePort(
                name=p.name,
                port=p.port,
                target_port=p.target_port,
                protocol=p.protocol or "TCP",
                node_port=p.node_port,
            ))

        lb_ip = None
        if svc_obj.status.load_balancer and svc_obj.status.load_balancer.ingress:
            first = svc_obj.status.load_balancer.ingress[0]
            lb_ip = first.ip or first.hostname

        return GraphNode(
            id=f"svc/{namespace}/{name}",
            type=NodeType.SERVICE,
            label=name,
            namespace=namespace,
            data=ServiceData(
                service_type=svc_type,
                cluster_ip=spec.cluster_ip,
                external_ips=list(spec.external_i_ps or []),
                selector=dict(spec.selector or {}),
                ports=ports,
                load_balancer_ip=lb_ip,
            ),
        )

    def _build_ingress_node(self, ing_obj) -> GraphNode:
        meta = ing_obj.metadata
        name = meta.name
        namespace = meta.namespace
        annotations = dict(meta.annotations or {})
        spec = ing_obj.spec

        ingress_class = spec.ingress_class_name or annotations.get("kubernetes.io/ingress.class")

        rules = []
        for rule in (spec.rules or []):
            paths = []
            if rule.http:
                for p in (rule.http.paths or []):
                    svc_name = None
                    svc_port = None
                    if p.backend and p.backend.service:
                        svc_name = p.backend.service.name
                        if p.backend.service.port:
                            svc_port = p.backend.service.port.number or p.backend.service.port.name
                    if svc_name:
                        paths.append(IngressPath(
                            path=p.path,
                            path_type=p.path_type,
                            service_name=svc_name,
                            service_port=svc_port or 80,
                        ))
            rules.append(IngressRule(host=rule.host, paths=paths))

        tls_hosts = []
        for tls in (spec.tls or []):
            tls_hosts.extend(tls.hosts or [])

        lb_ip = None
        if ing_obj.status.load_balancer and ing_obj.status.load_balancer.ingress:
            first = ing_obj.status.load_balancer.ingress[0]
            lb_ip = first.ip or first.hostname

        return GraphNode(
            id=f"ingress/{namespace}/{name}",
            type=NodeType.INGRESS,
            label=name,
            namespace=namespace,
            data=IngressData(
                ingress_class=ingress_class,
                rules=rules,
                tls_hosts=tls_hosts,
                load_balancer_ip=lb_ip,
            ),
        )

    def _build_network_policy_node(self, np_obj) -> GraphNode:
        meta = np_obj.metadata
        name = meta.name
        namespace = meta.namespace
        spec = np_obj.spec

        def _map_labels(selector):
            return dict((selector.match_labels or {}) if selector else {})

        def _map_expressions(selector):
            return [
                SelectorExpression(key=e.key, operator=e.operator, values=list(e.values or []))
                for e in ((selector.match_expressions or []) if selector else [])
            ]

        policy_types = list(spec.policy_types or [])

        def _map_peers(peer_list):
            peers = []
            for p in (peer_list or []):
                peers.append(NetworkPolicyPeer(
                    pod_selector=_map_labels(p.pod_selector),
                    pod_selector_expressions=_map_expressions(p.pod_selector),
                    namespace_selector=_map_labels(p.namespace_selector),
                    namespace_selector_expressions=_map_expressions(p.namespace_selector),
                    has_namespace_selector=p.namespace_selector is not None,
                    ip_block=p.ip_block.cidr if p.ip_block else None,
                    ip_block_except=list(p.ip_block._except or []) if p.ip_block else [],
                ))
            return peers

        def _map_ports(port_list):
            return [
                NetworkPolicyPort(protocol=p.protocol or "TCP", port=p.port, end_port=p.end_port)
                for p in (port_list or [])
            ]

        ingress_rules = []
        for rule in (spec.ingress or []):
            from_peers = getattr(rule, "_from", None) or []
            ingress_rules.append(NetworkPolicyRule(
                ports=_map_ports(rule.ports),
                peers=_map_peers(from_peers),
            ))

        egress_rules = []
        for rule in (spec.egress or []):
            egress_rules.append(NetworkPolicyRule(
                ports=_map_ports(rule.ports),
                peers=_map_peers(rule.to or []),
            ))

        return GraphNode(
            id=f"netpol/{namespace}/{name}",
            type=NodeType.NETWORK_POLICY,
            label=name,
            namespace=namespace,
            data=NetworkPolicyData(
                pod_selector=_map_labels(spec.pod_selector),
                pod_selector_expressions=_map_expressions(spec.pod_selector),
                policy_types=policy_types,
                ingress_rules=ingress_rules,
                egress_rules=egress_rules,
            ),
        )

    def _label_selector_matches(self, selector: dict, labels: dict) -> bool:
        if not selector:
            return False
        return all(labels.get(k) == v for k, v in selector.items())

    def _make_edge(self, edge_type, source_id, target_id, data=None) -> GraphEdge:
        return GraphEdge(
            id=f"{source_id}→{target_id}",
            type=edge_type,
            source=source_id,
            target=target_id,
            data=data or EdgeData(),
        )

    @staticmethod
    def _edge_inputs(node: GraphNode):
        """Everything _derive_edges reads from a node besides its id and namespace.

        An event that leaves this unchanged can't change any edge. Most can't: pod
        status updates, and the replay of every object when a watch restarts.
        Keep it in step with _derive_edges.
        """
        data = node.data
        if node.type == NodeType.POD:
            return data.labels, data.node_name
        if node.type == NodeType.NAMESPACE:
            return data.labels
        if node.type == NodeType.SERVICE:
            return data.selector
        if node.type == NodeType.INGRESS:
            return data.rules
        if node.type == NodeType.NETWORK_POLICY:
            return data
        return None  # cluster nodes: only their existence matters

    def _derive_edges(self, graph: Graph, pod_id: str | None = None) -> dict[str, GraphEdge]:
        """All edges for the graph's nodes, by id. The graph's own edges are ignored.

        With ``pod_id``, only the edges that touch that pod. Each edge type is
        derived from one side only, so the result doesn't depend on the order of
        the nodes.
        """
        only_pod = None
        if pod_id is not None:
            only_pod = graph.get_node(pod_id)
            if only_pod is None:
                return {}

        pods = graph.nodes_by_type(NodeType.POD)
        pods_by_namespace: dict[str, list[GraphNode]] = {}
        for pod in pods:
            pods_by_namespace.setdefault(pod.namespace, []).append(pod)

        edges: dict[str, GraphEdge] = {}
        for node in graph.nodes:
            namespace_pods = pods_by_namespace.get(node.namespace, [])
            if node.type == NodeType.POD:
                if only_pod and node.id != pod_id:
                    continue
                new_edges = self._derive_edges_for_pod(node, graph)
            elif node.type == NodeType.SERVICE:
                if only_pod:
                    namespace_pods = [p for p in namespace_pods if p.id == pod_id]
                new_edges = self._derive_edges_for_service(node, namespace_pods)
            elif node.type == NodeType.INGRESS and not only_pod:
                new_edges = self._derive_edges_for_ingress(node, graph)
            elif node.type == NodeType.NETWORK_POLICY:
                new_edges = self._derive_edges_for_network_policy(
                    node, graph, pods, namespace_pods, only_pod)
            else:
                continue
            edges.update((edge.id, edge) for edge in new_edges)
        return edges

    def _derive_edges_for_pod(self, pod_node: GraphNode, graph: Graph) -> list[GraphEdge]:
        edges = []
        ns_node_id = f"namespace/{pod_node.namespace}"
        if graph.get_node(ns_node_id):
            edges.append(self._make_edge(EdgeType.POD_TO_NAMESPACE, pod_node.id, ns_node_id))

        if pod_node.data.node_name:
            cluster_node_id = f"node/{pod_node.data.node_name}"
            if graph.get_node(cluster_node_id):
                edges.append(self._make_edge(EdgeType.POD_TO_NODE, pod_node.id, cluster_node_id))

        return edges

    def _derive_edges_for_service(
        self, svc_node: GraphNode, namespace_pods: list[GraphNode],
    ) -> list[GraphEdge]:
        return [
            self._make_edge(EdgeType.SERVICE_SELECTS_POD, svc_node.id, pod_node.id)
            for pod_node in namespace_pods
            if self._label_selector_matches(svc_node.data.selector, pod_node.data.labels)
        ]

    def _derive_edges_for_ingress(self, ing_node: GraphNode, graph: Graph) -> list[GraphEdge]:
        edges = []
        ns = ing_node.namespace
        seen: dict[str, list] = {}

        for rule in ing_node.data.rules:
            for path in rule.paths:
                svc_id = f"svc/{ns}/{path.service_name}"
                if graph.get_node(svc_id):
                    port = path.service_port if isinstance(path.service_port, int) else None
                    if svc_id not in seen:
                        seen[svc_id] = []
                    if port:
                        seen[svc_id].append(port)

        for svc_id, ports in seen.items():
            edges.append(self._make_edge(
                EdgeType.INGRESS_TO_SERVICE,
                ing_node.id,
                svc_id,
                EdgeData(ports=ports),
            ))

        return edges

    def _allowed_pairs(
        self, peer: NetworkPolicyPeer, np_node: GraphNode, graph: Graph,
        pods: list[GraphNode], selected_pods: list[GraphNode], only_pod: GraphNode | None,
    ) -> list[tuple[GraphNode, GraphNode]]:
        """(selected pod, peer pod) for each pod the peer certainly matches.

        A pod that can't be evaluated gets no pair. With ``only_pod``, only the
        pairs that include it.
        """
        if only_pod is None:
            groups = [(selected_pods, pods)]
        else:
            groups = [([p for p in selected_pods if p.id == only_pod.id], pods),
                      (selected_pods, [only_pod])]
        return [
            (selected, candidate)
            for selected_group, candidates in groups if selected_group
            for candidate in candidates
            if peer.matches_pod(
                candidate, np_node.namespace, graph.namespace_labels(candidate.namespace))
            for selected in selected_group
            if selected.id != candidate.id
        ]

    def _derive_edges_for_network_policy(
        self, np_node: GraphNode, graph: Graph, pods: list[GraphNode],
        namespace_pods: list[GraphNode], only_pod: GraphNode | None,
    ) -> list[GraphEdge]:
        np_data: NetworkPolicyData = np_node.data
        edges = []

        selected_pods = [n for n in namespace_pods if np_data.selects_labels(n.data.labels)]

        for selected_pod in selected_pods:
            if only_pod and selected_pod.id != only_pod.id:
                continue
            edges.append(GraphEdge(
                id=f"{np_node.id}\u2192{selected_pod.id}",
                type=EdgeType.NETPOL_SELECTS_POD,
                source=np_node.id,
                target=selected_pod.id,
            ))

        for rule in np_data.ingress_rules:
            ports = [p.port for p in rule.ports if p.port is not None]
            protocols = [p.protocol for p in rule.ports]
            edge_data = EdgeData(
                ports=[p for p in ports if isinstance(p, int)],
                protocols=protocols,
            )

            for peer in rule.peers:
                if peer.ip_block:
                    continue

                for selected_pod, peer_pod in self._allowed_pairs(
                        peer, np_node, graph, pods, selected_pods, only_pod):
                    edges.append(GraphEdge(
                        id=f"{peer_pod.id}\u2192{selected_pod.id}__netpol_ingress__{np_node.id}",
                        type=EdgeType.NETPOL_ALLOWS_INGRESS,
                        source=peer_pod.id,
                        target=selected_pod.id,
                        data=edge_data,
                    ))

        for rule in np_data.egress_rules:
            ports = [p.port for p in rule.ports if p.port is not None]
            protocols = [p.protocol for p in rule.ports]
            edge_data = EdgeData(
                ports=[p for p in ports if isinstance(p, int)],
                protocols=protocols,
            )

            for peer in rule.peers:
                if peer.ip_block:
                    continue

                for selected_pod, peer_pod in self._allowed_pairs(
                        peer, np_node, graph, pods, selected_pods, only_pod):
                    edges.append(GraphEdge(
                        id=f"{selected_pod.id}\u2192{peer_pod.id}__netpol_egress__{np_node.id}",
                        type=EdgeType.NETPOL_ALLOWS_EGRESS,
                        source=selected_pod.id,
                        target=peer_pod.id,
                        data=edge_data,
                    ))

        return edges
