"""
Selection engines: LFNS (Proposed), Nearest-Node (Baseline), and Round-Robin (Baseline).
"""

import time
from typing import Dict, List, Optional
from .models import FogNode, HealthTask, NodeEstimate, SelectionResult


class LFNSEngine:
    """
    Latency-Aware Fog Node Selection (LFNS) Engine with Congestion-Guarded TTL Cache.
    Filters eligible nodes, calculates Estimatenode = Tnetwork + Tqueue + Tprocessing,
    resolves ties with communication cost, caches the optimal node per task type
    within a short TTL lease (bypassed instantly on queue growth/disconnect),
    and updates workload state immediately.
    """

    def __init__(
        self,
        overhead_ms: float = 5.0,
        cache_ttl_ms: float = 1500.0,
        cache_queue_drift_limit_ms: float = 15.0,
        cache_hit_overhead_ms: float = 1.2,
    ):
        self.overhead_ms = overhead_ms
        self.cache_ttl_ms = cache_ttl_ms
        self.cache_queue_drift_limit_ms = cache_queue_drift_limit_ms
        self.cache_hit_overhead_ms = cache_hit_overhead_ms
        # Per-task-type cache entry: task_type -> {node_id, expires_at_ms, baseline_queue_ms, baseline_rtt_ms}
        self._node_cache: Dict[str, Dict[str, float | str]] = {}
        self.cache_hits: int = 0
        self.cache_misses: int = 0

    def invalidate_cache(self) -> None:
        """Clears cached fog node leases (e.g. when scenario or heartbeat changes)."""
        self._node_cache.clear()

    def select_node(self, task: HealthTask, nodes: Dict[str, FogNode]) -> SelectionResult:
        start_time = time.perf_counter()
        now_ms = task.created_at_ms if task.created_at_ms > 0 else (time.time() * 1000.0)
        task_key = task.task_type.value

        # 0. Fast-path Congestion-Guarded Lease Cache Check
        cached = self._node_cache.get(task_key)
        if self.cache_ttl_ms > 0 and cached is not None:
            c_nid = str(cached["node_id"])
            c_exp = float(cached["expires_at_ms"])
            c_base_q = float(cached["baseline_queue_ms"])
            c_base_rtt = float(cached["baseline_rtt_ms"])
            c_node = nodes.get(c_nid)

            if (
                now_ms <= c_exp
                and c_node is not None
                and c_node.is_eligible(task)
                and (c_node.current_queue_wait_ms - c_base_q) <= self.cache_queue_drift_limit_ms
                and (c_node.base_network_rtt_ms - c_base_rtt) <= 10.0
            ):
                # Valid lease & node remains uncongested -> O(1) fast dispatch
                t_net = c_node.base_network_rtt_ms
                t_queue = c_node.current_queue_wait_ms
                t_proc = c_node.calculate_processing_time(task)
                t_est = t_net + t_queue + t_proc

                estimates: Dict[str, NodeEstimate] = {
                    n.node_id: NodeEstimate(
                        node_id=n.node_id,
                        t_network=n.base_network_rtt_ms,
                        t_queue=n.current_queue_wait_ms,
                        t_processing=n.calculate_processing_time(task),
                        t_total_estimated=(
                            n.base_network_rtt_ms
                            + n.current_queue_wait_ms
                            + n.calculate_processing_time(task)
                        ),
                        communication_cost=n.communication_cost_score,
                    )
                    for n in nodes.values()
                    if n.is_eligible(task)
                }

                # Still guard against another node suddenly becoming significantly faster
                fastest_now = min(
                    estimates.keys(),
                    key=lambda nid: (estimates[nid].t_total_estimated, estimates[nid].communication_cost),
                )
                if estimates[c_nid].t_total_estimated <= estimates[fastest_now].t_total_estimated + 2.0:
                    c_node.current_queue_wait_ms += t_proc
                    self.cache_hits += 1
                    selection_time = (time.perf_counter() - start_time) * 1000.0 + self.cache_hit_overhead_ms
                    return SelectionResult(
                        selected_node_id=c_nid,
                        estimates=estimates,
                        selection_overhead_ms=selection_time,
                        algorithm="LFNS",
                        is_successful=True,
                        cache_hit=True,
                    )

        # 1. Full LFNS Evaluation (Cache Miss or Congestion Guard Triggered)
        self.cache_misses += 1
        estimates = {}
        eligible_nodes: List[FogNode] = []

        for node in nodes.values():
            if node.is_eligible(task):
                eligible_nodes.append(node)
                t_net = node.base_network_rtt_ms
                t_queue = node.current_queue_wait_ms
                t_proc = node.calculate_processing_time(task)
                t_est = t_net + t_queue + t_proc

                estimates[node.node_id] = NodeEstimate(
                    node_id=node.node_id,
                    t_network=t_net,
                    t_queue=t_queue,
                    t_processing=t_proc,
                    t_total_estimated=t_est,
                    communication_cost=node.communication_cost_score,
                )

        if not eligible_nodes:
            self._node_cache.pop(task_key, None)
            selection_time = (time.perf_counter() - start_time) * 1000.0 + self.overhead_ms
            return SelectionResult(
                selected_node_id=None,
                estimates=estimates,
                selection_overhead_ms=selection_time,
                algorithm="LFNS",
                is_successful=False,
                failure_reason="No connected, authorized, or capable fog nodes available.",
                cache_hit=False,
            )

        # 2. Select node with smallest estimate, tiebreaker: lower communication cost
        best_node_id = min(
            estimates.keys(),
            key=lambda nid: (estimates[nid].t_total_estimated, estimates[nid].communication_cost),
        )

        # Save chosen node lease before mutating queue
        assigned_node = nodes[best_node_id]
        if self.cache_ttl_ms > 0:
            self._node_cache[task_key] = {
                "node_id": best_node_id,
                "expires_at_ms": now_ms + self.cache_ttl_ms,
                "baseline_queue_ms": assigned_node.current_queue_wait_ms,
                "baseline_rtt_ms": assigned_node.base_network_rtt_ms,
            }

        # 3. Workload update: immediately reflect assigned task execution in selected node queue
        assigned_proc_time = assigned_node.calculate_processing_time(task)
        assigned_node.current_queue_wait_ms += assigned_proc_time

        selection_time = (time.perf_counter() - start_time) * 1000.0 + self.overhead_ms

        return SelectionResult(
            selected_node_id=best_node_id,
            estimates=estimates,
            selection_overhead_ms=selection_time,
            algorithm="LFNS",
            is_successful=True,
            cache_hit=False,
        )


class NearestNodeEngine:
    """
    Baseline 1: Nearest-Node Selection.
    Selects the eligible node with the lowest network latency.
    """

    def __init__(self, overhead_ms: float = 5.0):
        self.overhead_ms = overhead_ms

    def select_node(self, task: HealthTask, nodes: Dict[str, FogNode]) -> SelectionResult:
        start_time = time.perf_counter()

        eligible_nodes = [node for node in nodes.values() if node.is_eligible(task)]

        if not eligible_nodes:
            selection_time = (time.perf_counter() - start_time) * 1000.0 + self.overhead_ms
            return SelectionResult(
                selected_node_id=None,
                estimates={},
                selection_overhead_ms=selection_time,
                algorithm="NEAREST_NODE",
                is_successful=False,
                failure_reason="No eligible fog nodes found.",
            )

        # Pick node with minimum network RTT
        best_node = min(eligible_nodes, key=lambda n: n.base_network_rtt_ms)

        # Update queue
        assigned_proc_time = best_node.calculate_processing_time(task)
        best_node.current_queue_wait_ms += assigned_proc_time

        selection_time = (time.perf_counter() - start_time) * 1000.0 + self.overhead_ms

        return SelectionResult(
            selected_node_id=best_node.node_id,
            estimates={},
            selection_overhead_ms=selection_time,
            algorithm="NEAREST_NODE",
            is_successful=True,
        )


class RoundRobinEngine:
    """
    Baseline 2: Round-Robin Selection.
    Distributes requests sequentially among eligible nodes.
    """

    def __init__(self, overhead_ms: float = 5.0):
        self.overhead_ms = overhead_ms
        self.last_index = 0

    def select_node(self, task: HealthTask, nodes: Dict[str, FogNode]) -> SelectionResult:
        start_time = time.perf_counter()

        sorted_node_keys = sorted(nodes.keys())
        eligible_nodes = [nodes[k] for k in sorted_node_keys if nodes[k].is_eligible(task)]

        if not eligible_nodes:
            selection_time = (time.perf_counter() - start_time) * 1000.0 + self.overhead_ms
            return SelectionResult(
                selected_node_id=None,
                estimates={},
                selection_overhead_ms=selection_time,
                algorithm="ROUND_ROBIN",
                is_successful=False,
                failure_reason="No eligible fog nodes found.",
            )

        selected_node = eligible_nodes[self.last_index % len(eligible_nodes)]
        self.last_index = (self.last_index + 1) % len(eligible_nodes)

        # Update queue
        assigned_proc_time = selected_node.calculate_processing_time(task)
        selected_node.current_queue_wait_ms += assigned_proc_time

        selection_time = (time.perf_counter() - start_time) * 1000.0 + self.overhead_ms

        return SelectionResult(
            selected_node_id=selected_node.node_id,
            estimates={},
            selection_overhead_ms=selection_time,
            algorithm="ROUND_ROBIN",
            is_successful=True,
        )
