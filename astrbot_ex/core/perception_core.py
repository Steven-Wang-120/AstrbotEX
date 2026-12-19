from __future__ import annotations

from concurrent.futures import wait
import time

from astrbot_ex.core.event_bus import EventBus
from astrbot_ex.core.models import RobotState, ScanResult, VisionResult, WorldState
from astrbot_ex.core.plugin_registry import PluginRegistry, PluginSlot
from astrbot_ex.core.world_builder import WorldBuilder
from astrbot_ex.interfaces.fusion import FusionProvider


class PerceptionCore:
    def __init__(
        self,
        *,
        registry: PluginRegistry,
        event_bus: EventBus,
        fusion: FusionProvider | None = None,
    ) -> None:
        self.registry = registry
        self.event_bus = event_bus
        self.world_builder = WorldBuilder(fusion=fusion)
        self.on_observation = None
        self._pending = {}

    def update(self, robot: RobotState, previous_world: WorldState) -> WorldState:
        vision_provider = self._vision_provider()
        scan_provider = self._scan_provider()

        # One short scheduling allowance for both sensors, never a per-source wait.
        pending = {}
        submitted = []
        for provider, method in ((vision_provider, "get_result"), (scan_provider, "get_scan")):
            if provider is None:
                continue
            key = (provider.actor, provider.generation, provider.runtime_start_epoch)
            try:
                if key not in self._pending:
                    self._pending[key] = (provider.actor.sample(method), time.monotonic())
                    submitted.append(self._pending[key][0])
                pending[key] = self._pending[key]
            except RuntimeError:
                continue
        self._pending = pending
        if submitted:
            wait(submitted, timeout=.005)
        values = {}
        missing = []
        for provider, kind in ((vision_provider, "vision"), (scan_provider, "scan")):
            if provider is None:
                self.event_bus.emit_throttled(kind, kind + " provider unavailable", interval_sec=1.0)
                continue
            key = (provider.actor, provider.generation, provider.runtime_start_epoch)
            pair = pending.get(key)
            if pair and pair[0].done():
                job, started = pending.pop(key)
                try:
                    value = job.result()
                    expected = VisionResult if kind == "vision" else ScanResult
                    if (time.monotonic() - started <= .15 and isinstance(value, expected)
                            and not (getattr(value, "metadata", None) or {}).get("stale")):
                        values[kind] = value
                        if self.on_observation:
                            self.on_observation(provider, value)
                        continue
                except Exception as exc:
                    self.event_bus.emit_throttled("plugin_fault", kind + " read failed",
                        interval_sec=1.0, plugin=provider.id, error=str(exc))
                    if kind == "vision" and not provider.runtime_started:
                        raise
            missing.append(kind + " unavailable")
        vision = values.get("vision") or VisionResult(frame_id=0, timestamp=previous_world.timestamp,
                                                       metadata={"source": "missing_vision"})
        scan = values.get("scan")
        world = self.world_builder.update(vision, scan, robot)
        if missing:
            world.perception_degraded = True
            world.task_state["perception_notes"].extend(missing)
        self.event_bus.emit_throttled(
            "vision",
            "vision frame received",
            interval_sec=0.5,
            key="runtime:vision_frame",
            frame_id=vision.frame_id,
            entities=len(vision.entities),
        )
        if scan is not None:
            self.event_bus.emit_throttled(
                "scan",
                "scan frame received",
                interval_sec=0.5,
                key="runtime:scan_frame",
                frame_id=scan.frame_id,
                points=len(scan.ranges),
            )
        return world

    def _vision_provider(self) -> PluginSlot | None:
        return self.registry.get_slot("vision")

    def _scan_provider(self) -> PluginSlot | None:
        return self.registry.get_slot("scan")
