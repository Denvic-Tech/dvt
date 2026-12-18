import asyncio
import runpy
import sys
from typing import Any

import pytest
import uvicorn


def test_run_gateway_uses_selector_compatible_loop_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}
    is_real_windows = sys.platform == "win32"
    previous_policy = asyncio.get_event_loop_policy()

    def fake_run(app: Any, **kwargs: Any) -> None:
        captured["app"] = app
        captured.update(kwargs)

    monkeypatch.setenv("SERVICE_NAME", "test")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(uvicorn, "run", fake_run)
    if not hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
        monkeypatch.setattr(
            asyncio,
            "WindowsSelectorEventLoopPolicy",
            type("FakeWindowsSelectorEventLoopPolicy", (), {}),
            raising=False,
        )
        monkeypatch.setattr(asyncio, "set_event_loop_policy", lambda _policy: None)

    try:
        runpy.run_module("scripts.services.run_gateway", run_name="__main__")
        assert captured["app"] == "services.gateway.main:app"
        assert captured["loop"] == "none"

        loop_factory = uvicorn.Config(captured["app"], loop=captured["loop"]).get_loop_factory()
        assert loop_factory is None

        if is_real_windows:
            async def _get_loop() -> asyncio.AbstractEventLoop:
                return asyncio.get_running_loop()

            running_loop = asyncio.run(_get_loop(), loop_factory=loop_factory)
            assert isinstance(running_loop, asyncio.SelectorEventLoop)
    finally:
        asyncio.set_event_loop_policy(previous_policy)


def test_run_gateway_keeps_auto_loop_on_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_run(app: Any, **kwargs: Any) -> None:
        captured["app"] = app
        captured.update(kwargs)

    monkeypatch.setenv("SERVICE_NAME", "test")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(uvicorn, "run", fake_run)

    runpy.run_module("scripts.services.run_gateway", run_name="__main__")

    assert captured["app"] == "services.gateway.main:app"
    assert captured["loop"] == "auto"
