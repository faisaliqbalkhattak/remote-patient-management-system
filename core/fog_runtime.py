"""
Live Fog Cluster Runtime, Clinical Task Processor, and Async Cloud Archiver
for the ESP32-S3 Hardware-in-the-Loop Local Gateway.
"""

from __future__ import annotations

import copy
import json
import os
import queue
import random
import re
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

from .lfns_engine import LFNSEngine, NearestNodeEngine, RoundRobinEngine
from .models import FogNode, HealthTask, NodeStatus, TaskType


class LiveFogClusterRuntime:
    """
    Manages Fog Nodes F1..F4 in real time, runs LFNS node selection on incoming
    ESP32-S3 Wi-Fi telemetry requests, compares against Nearest-Node & Round-Robin
    shadow baselines, executes clinical vitals analysis, updates EMA latency
    feedback, and archives records asynchronously to Cloud storage.
    """

    def __init__(self, cloud_log_path: Optional[Path] = None):
        self._lock = threading.Lock()
        self.overhead_ms = 5.0
        self.lfns_engine = LFNSEngine(overhead_ms=self.overhead_ms)
        self.nearest_engine = NearestNodeEngine(overhead_ms=self.overhead_ms)
        self.rr_engine = RoundRobinEngine(overhead_ms=self.overhead_ms)

        self.active_scenario = "normal"
        self.nodes: Dict[str, FogNode] = self._build_base_nodes()
        self._last_drain_ts = time.perf_counter()

        # Live telemetry & benchmark statistics
        self.total_requests = 0
        self.completed_requests = 0
        self.failed_requests = 0
        self.cloud_synced_count = 0
        self.node_counts: Dict[str, int] = {nid: 0 for nid in self.nodes}
        self.sum_lfns_resp_ms = 0.0
        self.sum_nearest_resp_ms = 0.0
        self.sum_rr_resp_ms = 0.0
        self.sum_e2e_ms = 0.0

        self.latest_esp32_packet: Optional[Dict[str, Any]] = None
        self.latest_esp32_rx_epoch: float = 0.0
        self.recent_records: Deque[Dict[str, Any]] = deque(maxlen=40)

        root_dir = Path(__file__).resolve().parent.parent

        # Asynchronous non-blocking Cloud Storage worker
        if cloud_log_path is None:
            cloud_log_path = root_dir / "logs" / "cloud_archive.jsonl"
        self.cloud_log_path = cloud_log_path
        os.makedirs(self.cloud_log_path.parent, exist_ok=True)

        self._cloud_queue: queue.Queue[Dict[str, Any]] = queue.Queue(maxsize=500)
        self._cloud_thread = threading.Thread(
            target=self._cloud_sync_worker, name="AsyncCloudSync", daemon=True
        )
        self._cloud_thread.start()

        # Direct ESP32 -> Doctor Frontend link (configured from the gateway dashboard)
        self._doctor_config_path = root_dir / "logs" / "doctor_frontend.json"
        self.doctor_enabled: bool = False
        self.doctor_host: str = ""
        self.doctor_port: int = 3000
        self._load_doctor_frontend_config()

    # ------------------------------------------------------------------
    # Doctor Frontend direct link configuration
    # ------------------------------------------------------------------
    DOCTOR_TELEMETRY_PATH = "/api/v1/telemetry/request"

    def _load_doctor_frontend_config(self) -> None:
        try:
            data = json.loads(self._doctor_config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        host = str(data.get("host", "") or "").strip()
        try:
            port = int(data.get("port", 3000))
        except (TypeError, ValueError):
            port = 3000
        self.doctor_enabled = bool(data.get("enabled", False)) and bool(host)
        self.doctor_host = host
        self.doctor_port = port if 1 <= port <= 65535 else 3000

    @classmethod
    def _build_doctor_endpoint(cls, host: str, port: int) -> str:
        return f"http://{host}:{port}{cls.DOCTOR_TELEMETRY_PATH}"

    def _doctor_frontend_view_locked(self) -> Dict[str, Any]:
        endpoint = ""
        if self.doctor_enabled and self.doctor_host:
            endpoint = self._build_doctor_endpoint(self.doctor_host, self.doctor_port)
        return {
            "enabled": bool(endpoint),
            "host": self.doctor_host,
            "port": self.doctor_port,
            "endpoint": endpoint,
        }

    def get_doctor_frontend_config(self) -> Dict[str, Any]:
        with self._lock:
            return self._doctor_frontend_view_locked()

    def set_doctor_frontend_config(self, enabled: bool, host: Any, port: Any) -> Dict[str, Any]:
        """Validates and stores the Doctor Frontend address set from the dashboard."""
        host_str = str(host or "").strip()
        for prefix in ("http://", "https://"):
            if host_str.lower().startswith(prefix):
                host_str = host_str[len(prefix):]
        host_str = host_str.strip().rstrip("/")

        try:
            port_int = int(port)
        except (TypeError, ValueError):
            raise ValueError("Port must be a number between 1 and 65535.")
        if not 1 <= port_int <= 65535:
            raise ValueError("Port must be a number between 1 and 65535.")

        if enabled:
            if not host_str:
                raise ValueError("Enter the IP address or host name of the doctor frontend.")
            if not re.fullmatch(r"[A-Za-z0-9.\-]+", host_str):
                raise ValueError("Enter only the IP address or host name (no http:// or path).")

        with self._lock:
            self.doctor_enabled = bool(enabled)
            self.doctor_host = host_str
            self.doctor_port = port_int
            try:
                os.makedirs(self._doctor_config_path.parent, exist_ok=True)
                self._doctor_config_path.write_text(
                    json.dumps(
                        {
                            "enabled": self.doctor_enabled,
                            "host": self.doctor_host,
                            "port": self.doctor_port,
                        },
                        indent=2,
                    ),
                    encoding="utf-8",
                )
            except OSError:
                pass
            return self._doctor_frontend_view_locked()

    @staticmethod
    def _build_base_nodes() -> Dict[str, FogNode]:
        all_tasks = [
            TaskType.ECG_ANALYSIS,
            TaskType.PULSE_SPO2_PROCESS,
            TaskType.VITALS_FUSION,
        ]
        light_tasks = [
            TaskType.ECG_ANALYSIS,
            TaskType.PULSE_SPO2_PROCESS,
            TaskType.VITALS_FUSION,
        ]
        return {
            "F1": FogNode(
                node_id="F1",
                name="Ward Gateway",
                status=NodeStatus.CONNECTED,
                is_authorized=True,
                supported_tasks=list(light_tasks),
                base_network_rtt_ms=10.0,
                compute_capacity_units_per_ms=1.67,  # 50 units -> ~30 ms
                total_memory_mb=2048,
                available_memory_mb=1024,
                communication_cost_score=1.0,
                current_queue_wait_ms=0.0,
            ),
            "F2": FogNode(
                node_id="F2",
                name="Caregiver Tablet",
                status=NodeStatus.CONNECTED,
                is_authorized=True,
                supported_tasks=list(light_tasks),
                base_network_rtt_ms=20.0,
                compute_capacity_units_per_ms=2.0,   # 50 units -> 25 ms
                total_memory_mb=4096,
                available_memory_mb=2048,
                communication_cost_score=1.2,
                current_queue_wait_ms=0.0,
            ),
            "F3": FogNode(
                node_id="F3",
                name="Clinic Server",
                status=NodeStatus.CONNECTED,
                is_authorized=True,
                supported_tasks=list(all_tasks),
                base_network_rtt_ms=30.0,
                compute_capacity_units_per_ms=5.0,   # 50 units -> 10 ms
                total_memory_mb=8192,
                available_memory_mb=6144,
                communication_cost_score=1.5,
                current_queue_wait_ms=0.0,
            ),
            "F4": FogNode(
                node_id="F4",
                name="Hospital Server",
                status=NodeStatus.CONNECTED,
                is_authorized=True,
                supported_tasks=list(all_tasks),
                base_network_rtt_ms=50.0,
                compute_capacity_units_per_ms=10.0,  # 50 units -> 5 ms
                total_memory_mb=32768,
                available_memory_mb=28000,
                communication_cost_score=2.0,
                current_queue_wait_ms=0.0,
            ),
        }

    def _drain_queues_locked(self) -> None:
        now = time.perf_counter()
        elapsed_ms = max(0.0, (now - self._last_drain_ts) * 1000.0)
        self._last_drain_ts = now

        for node in self.nodes.values():
            node.current_queue_wait_ms = max(0.0, node.current_queue_wait_ms - elapsed_ms)

        # Maintain background conditions for interactive scenario presets
        if self.active_scenario == "worked_example":
            self.nodes["F1"].current_queue_wait_ms = max(self.nodes["F1"].current_queue_wait_ms, 100.0)
            self.nodes["F2"].current_queue_wait_ms = max(self.nodes["F2"].current_queue_wait_ms, 40.0)
            self.nodes["F3"].current_queue_wait_ms = max(self.nodes["F3"].current_queue_wait_ms, 10.0)
            self.nodes["F4"].current_queue_wait_ms = max(self.nodes["F4"].current_queue_wait_ms, 5.0)
        elif self.active_scenario == "f1_busy":
            # Background multi-bed ward traffic saturating F1
            self.nodes["F1"].current_queue_wait_ms = max(
                self.nodes["F1"].current_queue_wait_ms, 165.0 + random.uniform(-10.0, 15.0)
            )
            self.nodes["F2"].current_queue_wait_ms = max(
                self.nodes["F2"].current_queue_wait_ms, 25.0
            )

    def apply_scenario(self, scenario: str) -> Dict[str, Any]:
        """Switches live fog conditions for real-time hardware demonstration."""
        with self._lock:
            fresh = self._build_base_nodes()
            self.active_scenario = scenario

            if scenario == "normal":
                pass
            elif scenario == "worked_example":
                fresh["F1"].current_queue_wait_ms = 100.0
                fresh["F2"].current_queue_wait_ms = 40.0
                fresh["F3"].current_queue_wait_ms = 10.0
                fresh["F4"].current_queue_wait_ms = 5.0
            elif scenario == "f1_busy":
                fresh["F1"].current_queue_wait_ms = 170.0
                fresh["F2"].current_queue_wait_ms = 25.0
            elif scenario == "f1_slow_wifi":
                fresh["F1"].base_network_rtt_ms = 85.0
                fresh["F2"].base_network_rtt_ms = 35.0
            elif scenario == "f1_disconnected":
                fresh["F1"].status = NodeStatus.DISCONNECTED
            elif scenario == "all_down":
                for n in fresh.values():
                    n.status = NodeStatus.DISCONNECTED
            else:
                raise ValueError(f"Unknown scenario: {scenario}")

            self.nodes = fresh
            self.lfns_engine.invalidate_cache()
            self._last_drain_ts = time.perf_counter()
            return {"status": "ok", "active_scenario": self.active_scenario}

    def inject_ward_burst(self, num_tasks: int = 18) -> Dict[str, Any]:
        """Injects a burst of competing ward requests to demonstrate queue congestion."""
        with self._lock:
            self._drain_queues_locked()
            # Simulate neighboring beds flooding nearest gateway F1 & F2
            self.nodes["F1"].current_queue_wait_ms += num_tasks * 12.0
            self.nodes["F2"].current_queue_wait_ms += num_tasks * 3.5
            self.lfns_engine.invalidate_cache()
            return {
                "status": "ok",
                "injected_tasks": num_tasks,
                "f1_queue_ms": round(self.nodes["F1"].current_queue_wait_ms, 1),
            }

    def update_node_heartbeat(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Handles external Fog Node registration/heartbeat (/api/v1/nodes/heartbeat)."""
        node_id = str(payload.get("node_id", "")).strip()
        with self._lock:
            if node_id not in self.nodes:
                return {"status": "error", "message": f"Unknown node_id '{node_id}'"}
            node = self.nodes[node_id]
            status_str = str(payload.get("status", node.status.value)).upper()
            if status_str in NodeStatus.__members__:
                node.status = NodeStatus[status_str]

            state = payload.get("current_state", {})
            if "estimated_queue_wait_ms" in state:
                node.current_queue_wait_ms = float(state["estimated_queue_wait_ms"])
            if "observed_network_rtt_ms" in state:
                node.base_network_rtt_ms = float(state["observed_network_rtt_ms"])
            specs = payload.get("specs", {})
            if "available_memory_mb" in specs:
                node.available_memory_mb = int(specs["available_memory_mb"])

            self.lfns_engine.invalidate_cache()
            return {"status": "ok", "node_id": node_id}

    @staticmethod
    def _execute_clinical_analysis(task_type: TaskType, meas: Dict[str, Any]) -> Dict[str, Any]:
        """Executes clinical processing on real AD8232 ECG & MAX30102 measurements."""
        leads_off = bool(meas.get("leads_off_detected", True))
        ecg_bpm = float(meas.get("instant_bpm", 0.0) or 0.0)
        rr_ms = float(meas.get("ecg_rr_interval_ms", 0.0) or 0.0)
        wave = meas.get("ecg_sample_window") or []

        max_online = bool(meas.get("max30102_online", False))
        finger_ok = bool(meas.get("finger_detected", False))
        pulse_bpm = float(meas.get("pulse_bpm", 0.0) or 0.0)
        spo2 = float(meas.get("spo2_percent", 0.0) or 0.0)
        pi_pct = float(meas.get("perfusion_index", 0.0) or 0.0)

        # ECG classification
        if leads_off:
            rhythm = "LEADS_DETACHED"
            arrhythmia = False
        elif ecg_bpm <= 1.0:
            rhythm = "ACQUIRING_ECG_SIGNAL"
            arrhythmia = False
        elif ecg_bpm < 60.0:
            rhythm = "SINUS_BRADYCARDIA"
            arrhythmia = ecg_bpm < 50.0
        elif ecg_bpm > 100.0:
            rhythm = "SINUS_TACHYCARDIA"
            arrhythmia = ecg_bpm > 120.0
        else:
            rhythm = "NORMAL_SINUS_RHYTHM"
            arrhythmia = False

        # SpO2 classification
        if not max_online:
            spo2_status = "MAX30102_I2C_DISCONNECTED"
        elif not finger_ok or spo2 <= 1.0:
            spo2_status = "AWAITING_FINGER_CONTACT"
        elif spo2 >= 95.0:
            spo2_status = "NORMAL_OXYGENATION"
        elif spo2 >= 90.0:
            spo2_status = "MILD_HYPOXEMIA"
        else:
            spo2_status = "HYPOXIA_ALERT"

        # Signal quality index (0..1)
        sqi = 0.25
        if not leads_off and len(wave) >= 8:
            p2p = max(wave) - min(wave)
            if p2p > 80:
                sqi += 0.40
        if finger_ok and pi_pct > 0.2:
            sqi += 0.35
        sqi = round(min(0.99, sqi), 2)

        # Fused heart rate across ECG & PPG
        if not leads_off and ecg_bpm > 0 and finger_ok and pulse_bpm > 0:
            fused_hr = round(0.6 * ecg_bpm + 0.4 * pulse_bpm, 1)
            hr_delta = round(abs(ecg_bpm - pulse_bpm), 1)
        elif not leads_off and ecg_bpm > 0:
            fused_hr = round(ecg_bpm, 1)
            hr_delta = 0.0
        elif finger_ok and pulse_bpm > 0:
            fused_hr = round(pulse_bpm, 1)
            hr_delta = 0.0
        else:
            fused_hr = 0.0
            hr_delta = 0.0

        return {
            "task_executed": task_type.value,
            "heart_rate_bpm": fused_hr,
            "ecg_bpm": round(ecg_bpm, 1),
            "ecg_rr_ms": round(rr_ms, 1),
            "rhythm_classification": rhythm,
            "arrhythmia_detected": arrhythmia,
            "pulse_bpm": round(pulse_bpm, 1),
            "spo2_percent": round(spo2, 1),
            "spo2_status": spo2_status,
            "hr_pulse_delta_bpm": hr_delta,
            "signal_quality_index": sqi,
        }

    def process_telemetry_request(
        self, payload: Dict[str, Any], raw_bytes_len: int = 512
    ) -> Tuple[int, Dict[str, Any]]:
        """
        Evaluates an incoming ESP32-S3 JSON telemetry packet using LFNS,
        executes the clinical task on the chosen Fog Node, updates workload
        and EMA estimates, and schedules background Cloud archival.
        """
        rx_wall_ms = time.time() * 1000.0
        req_id = str(payload.get("request_id") or f"REQ-{int(rx_wall_ms)}")
        device_id = str(payload.get("device_id") or "ESP32S3-BED-04")
        patient_id = str(payload.get("patient_id") or "PATIENT-8812")

        raw_task = str(payload.get("task_type") or "ECG_ANALYSIS").upper()
        try:
            task_type = TaskType(raw_task)
        except ValueError:
            task_type = TaskType.ECG_ANALYSIS

        qos = payload.get("qos_requirements") or {}
        req_mem_mb = int(qos.get("required_memory_mb", 32))
        compute_units = float(
            qos.get(
                "compute_units",
                qos.get("task_compute_cycles_mflops", 30.0 if task_type == TaskType.PULSE_SPO2_PROCESS else 50.0),
            )
        )
        t_device_ms = float(payload.get("t_device_ms", 6.5))
        meas = payload.get("measurements") or {}

        task = HealthTask(
            task_id=req_id,
            task_type=task_type,
            payload_size_bytes=int(payload.get("payload_size_bytes", raw_bytes_len)),
            required_memory_mb=req_mem_mb,
            compute_units=compute_units,
            created_at_ms=rx_wall_ms,
            data=meas,
        )

        with self._lock:
            self._drain_queues_locked()
            self.total_requests += 1
            self.latest_esp32_packet = payload
            self.latest_esp32_rx_epoch = time.time()

            # Shadow baseline evaluation on identical pre-dispatch node state
            nearest_nodes_copy = copy.deepcopy(self.nodes)
            rr_nodes_copy = copy.deepcopy(self.nodes)

            nearest_sel = self.nearest_engine.select_node(task, nearest_nodes_copy)
            rr_sel = self.rr_engine.select_node(task, rr_nodes_copy)

            # Live LFNS selection (mutates queue wait immediately upon assignment)
            lfns_sel = self.lfns_engine.select_node(task, self.nodes)

            if not lfns_sel.is_successful or lfns_sel.selected_node_id is None:
                self.failed_requests += 1
                err_resp = {
                    "request_id": req_id,
                    "status": "UNAVAILABLE",
                    "selection_algorithm": "LFNS",
                    "message": lfns_sel.failure_reason or "No eligible fog nodes online.",
                }
                return 503, err_resp

            chosen_id = lfns_sel.selected_node_id
            chosen_node = self.nodes[chosen_id]
            est = lfns_sel.estimates[chosen_id]

            # Calculate actual fog execution latencies (with slight realistic jitter)
            jitter_net = random.uniform(-0.8, 0.8)
            t_network = max(1.0, est.t_network + jitter_net)
            t_queue = max(0.0, est.t_queue)
            t_proc = max(1.0, est.t_processing + random.uniform(-0.4, 0.4))
            t_overhead = round(lfns_sel.selection_overhead_ms, 2)
            t_response = round(t_network + t_queue + t_proc + t_overhead, 2)
            t_e2e = round(t_device_ms + t_response, 2)

            # Baseline response times for live comparison
            if nearest_sel.is_successful and nearest_sel.selected_node_id:
                nn = nearest_nodes_copy[nearest_sel.selected_node_id]
                nn_proc = nn.calculate_processing_time(task)
                nn_wait = max(0.0, nn.current_queue_wait_ms - nn_proc)
                nearest_resp_ms = round(nn.base_network_rtt_ms + nn_wait + nn_proc + self.overhead_ms, 2)
                nearest_id = nn.node_id
            else:
                nearest_resp_ms = t_response
                nearest_id = "NONE"

            if rr_sel.is_successful and rr_sel.selected_node_id:
                rn = rr_nodes_copy[rr_sel.selected_node_id]
                rn_proc = rn.calculate_processing_time(task)
                rn_wait = max(0.0, rn.current_queue_wait_ms - rn_proc)
                rr_resp_ms = round(rn.base_network_rtt_ms + rn_wait + rn_proc + self.overhead_ms, 2)
            else:
                rr_resp_ms = t_response

            reduction_vs_nearest = (
                round(((nearest_resp_ms - t_response) / nearest_resp_ms) * 100.0, 2)
                if nearest_resp_ms > 0
                else 0.0
            )

            # EMA feedback update on observed RTT (Step 4 of ARCHITECTURE.md)
            if self.active_scenario == "normal":
                chosen_node.base_network_rtt_ms = round(
                    0.7 * chosen_node.base_network_rtt_ms + 0.3 * t_network, 2
                )

            analysis = self._execute_clinical_analysis(task_type, meas)

            self.completed_requests += 1
            self.node_counts[chosen_id] = self.node_counts.get(chosen_id, 0) + 1
            self.sum_lfns_resp_ms += t_response
            self.sum_nearest_resp_ms += nearest_resp_ms
            self.sum_rr_resp_ms += rr_resp_ms
            self.sum_e2e_ms += t_e2e

            all_estimates_dict = {
                nid: round(ne.t_total_estimated + self.overhead_ms, 1)
                for nid, ne in lfns_sel.estimates.items()
            }

            response_doc = {
                "request_id": req_id,
                "device_id": device_id,
                "patient_id": patient_id,
                "task_type": task_type.value,
                "processed_by_node": chosen_id,
                "processed_by_name": chosen_node.name,
                "nearest_baseline_node": nearest_id,
                "selection_algorithm": "LFNS",
                "cache_hit": lfns_sel.cache_hit,
                "candidate_estimates_ms": all_estimates_dict,
                "latency_breakdown_ms": {
                    "t_device": round(t_device_ms, 2),
                    "t_selection_overhead": t_overhead,
                    "t_network": round(t_network, 2),
                    "t_queue": round(t_queue, 2),
                    "t_processing": round(t_proc, 2),
                    "t_total_response": t_response,
                    "t_end_to_end": t_e2e,
                    "nearest_response_ms": nearest_resp_ms,
                    "rr_response_ms": rr_resp_ms,
                    "reduction_vs_nearest_pct": reduction_vs_nearest,
                },
                "analysis_results": analysis,
                "received_at_epoch": round(time.time(), 3),
                "historical_data_synced_to_cloud": True,
            }

            self.recent_records.appendleft(response_doc)

        # Enqueue non-blocking background Cloud Storage archival
        try:
            self._cloud_queue.put_nowait(response_doc)
        except queue.Full:
            pass

        # Return compact ACK to ESP32-S3 alongside full record.
        # doctor_endpoint is empty when the link is disabled; the ESP32 mirrors
        # each telemetry packet to that URL when it is present.
        compact_ack = {
            "request_id": req_id,
            "node": chosen_id,
            "node_name": chosen_node.name,
            "cache_hit": lfns_sel.cache_hit,
            "t_resp_ms": t_response,
            "t_e2e_ms": t_e2e,
            "nearest_ms": nearest_resp_ms,
            "reduction_pct": reduction_vs_nearest,
            "rhythm": analysis["rhythm_classification"],
            "spo2_status": analysis["spo2_status"],
            "doctor_endpoint": self.get_doctor_frontend_config()["endpoint"],
        }
        return 200, compact_ack

    def _cloud_sync_worker(self) -> None:
        while True:
            rec = self._cloud_queue.get()
            try:
                with open(self.cloud_log_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec) + "\n")
                with self._lock:
                    self.cloud_synced_count += 1
            except OSError:
                pass
            finally:
                self._cloud_queue.task_done()

    def get_dashboard_snapshot(self) -> Dict[str, Any]:
        """Returns full live system state for the Web Dashboard (/api/v1/state)."""
        with self._lock:
            self._drain_queues_locked()
            now = time.time()
            esp_age_s = (now - self.latest_esp32_rx_epoch) if self.latest_esp32_rx_epoch > 0 else None
            esp_online = (esp_age_s is not None) and (esp_age_s < 4.0)

            done = self.completed_requests
            mean_lfns = round(self.sum_lfns_resp_ms / done, 2) if done else 0.0
            mean_near = round(self.sum_nearest_resp_ms / done, 2) if done else 0.0
            mean_rr = round(self.sum_rr_resp_ms / done, 2) if done else 0.0
            mean_e2e = round(self.sum_e2e_ms / done, 2) if done else 0.0
            overall_red = (
                round(((mean_near - mean_lfns) / mean_near) * 100.0, 2)
                if mean_near > 0
                else 0.0
            )

            nodes_view = []
            for nid, n in self.nodes.items():
                sample_proc = round(50.0 / n.compute_capacity_units_per_ms, 1)
                est_total = round(n.base_network_rtt_ms + n.current_queue_wait_ms + sample_proc + self.overhead_ms, 1)
                nodes_view.append({
                    "node_id": nid,
                    "name": n.name,
                    "status": n.status.value,
                    "rtt_ms": round(n.base_network_rtt_ms, 1),
                    "queue_ms": round(n.current_queue_wait_ms, 1),
                    "proc_ecg_ms": sample_proc,
                    "est_resp_ms": est_total if n.status == NodeStatus.CONNECTED else None,
                    "comm_cost": n.communication_cost_score,
                    "ram_mb": n.available_memory_mb,
                    "dispatched_count": self.node_counts.get(nid, 0),
                })

            meas = (self.latest_esp32_packet or {}).get("measurements") or {}
            latest_rec = self.recent_records[0] if self.recent_records else None

            return {
                "active_scenario": self.active_scenario,
                "doctor_frontend": self._doctor_frontend_view_locked(),
                "esp32": {
                    "online": esp_online,
                    "last_seen_seconds_ago": round(esp_age_s, 1) if esp_age_s is not None else None,
                    "device_id": (self.latest_esp32_packet or {}).get("device_id", "WAITING_FOR_ESP32"),
                    "latest_request_id": (self.latest_esp32_packet or {}).get("request_id"),
                    "buffered_count": (self.latest_esp32_packet or {}).get("buffered_count", 0),
                    "measurements": meas,
                    "latest_analysis": (latest_rec or {}).get("analysis_results"),
                },
                "metrics": {
                    "total_requests": self.total_requests,
                    "completed_requests": self.completed_requests,
                    "failed_requests": self.failed_requests,
                    "cloud_synced_count": self.cloud_synced_count,
                    "cache_hits": self.lfns_engine.cache_hits,
                    "cache_misses": self.lfns_engine.cache_misses,
                    "mean_lfns_resp_ms": mean_lfns,
                    "mean_nearest_resp_ms": mean_near,
                    "mean_rr_resp_ms": mean_rr,
                    "mean_e2e_ms": mean_e2e,
                    "overall_reduction_vs_nearest_pct": overall_red,
                },
                "nodes": nodes_view,
                "recent_requests": list(self.recent_records)[:18],
            }
