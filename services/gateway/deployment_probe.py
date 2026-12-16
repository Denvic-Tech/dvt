"""Probe the running Scheduler and actual execution workers from the target network."""

import argparse
import json
import sys
import urllib.request

import grpc
from contracts.src.orchestrator.v1 import orchestrator_pb2, orchestrator_pb2_grpc

import config


def probe(hostnames: set[str], *, idle: bool = False, exact: bool = False) -> bool:
    with grpc.insecure_channel(
        config.ORCHESTRATOR.ORCHESTRATOR_URL, options=(("grpc.enable_http_proxy", 0),)
    ) as channel:
        capacity = orchestrator_pb2_grpc.OrchestratorStub(channel).GetExecutionCapacity(
            orchestrator_pb2.GetExecutionCapacityRequest(), timeout=4
        )
    if exact and capacity.alive_workers_count != len(hostnames):
        # The Orchestrator may still count a removed worker until its heartbeat
        # expires, admitting more synchronous child waits than can finish.
        return False
    ready_hostnames = {
        worker.worker_id.removeprefix("task-worker-").rpartition("-")[0]
        for worker in capacity.workers
        if worker.alive
        and worker.status.lower() == "online"
        and worker.max_concurrent == 1
        and (worker.available_slots == 1 or (worker.busy and not idle))
    }
    if not hostnames or not hostnames <= ready_hostnames:
        return False

    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
        f"http://{config.PROJECT_SCHEDULER.PROJECT_SCHEDULER_HOST}:"
        f"{config.PROJECT_SCHEDULER.PROJECT_SCHEDULER_PORT}/health",
        timeout=4,
    ) as response:
        return response.status == 200 and json.load(response)["status"] == "ok"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--idle", action="store_true")
    parser.add_argument("--exact", action="store_true")
    parser.add_argument("hostnames", nargs="+")
    args = parser.parse_args()
    sys.exit(0 if probe(set(args.hostnames), idle=args.idle, exact=args.exact) else 1)
