from types import SimpleNamespace
from unittest.mock import MagicMock

from services.gateway import deployment_probe


def test_worker_probe_waits_for_drain_and_disappearance_of_removed_worker(monkeypatch):
    worker = SimpleNamespace(
        worker_id="task-worker-host-one-uuid", alive=True, status="online", max_concurrent=1,
        available_slots=0, busy=True,
    )
    capacity = SimpleNamespace(workers=[worker], alive_workers_count=1)
    stub = MagicMock()
    stub.return_value.GetExecutionCapacity.return_value = capacity
    monkeypatch.setattr(deployment_probe.grpc, "insecure_channel", MagicMock())
    monkeypatch.setattr(deployment_probe.orchestrator_pb2_grpc, "OrchestratorStub", stub)
    opener = MagicMock()
    response = opener.return_value.open.return_value.__enter__.return_value
    response.status = 200
    response.read.return_value = b'{"status":"ok"}'
    monkeypatch.setattr(deployment_probe.urllib.request, "build_opener", opener)
    assert deployment_probe.probe({"host-one"}, exact=True)
    assert not deployment_probe.probe({"host-one"}, idle=True)
    worker.busy = False
    assert not deployment_probe.probe({"host-one"})
    worker.available_slots = 1
    assert deployment_probe.probe({"host-one"}, idle=True)
    capacity.alive_workers_count = 2
    assert not deployment_probe.probe({"host-one"}, exact=True)
    assert not deployment_probe.probe({"other-host"})
