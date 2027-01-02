from types import SimpleNamespace as NS
from pathlib import Path
import unittest

from astrbot_ex.core.control_extensions import ControlExtensions


class ExtensionTests(unittest.TestCase):
    def test_identity_collision_active_slot_and_shutdown(self):
        owner = NS(id="fixture")
        slot = NS(plugin=owner, enabled=True, state="ready")
        host = NS(controller=NS(runtime=NS(registry={"fixture": slot})))
        routes = ControlExtensions(host, Path("."))
        calls = []
        extension = NS(close=lambda: calls.append("closed"))
        factory = lambda *_: extension
        for reserved in ("", "upper", "decision", "not.a.namespace", "system"):
            with self.assertRaises(ValueError):
                routes.attach(owner, reserved, factory)
        routes.attach(owner, "device", factory)
        self.assertIs(routes.require("device"), extension)
        with self.assertRaises(ValueError):
            routes.attach(owner, "device", factory)
        routes.detach(NS(id="fixture"), "device")
        self.assertIs(routes.get("device"), extension)
        slot.enabled = False
        self.assertIsNone(routes.get("device"))
        with self.assertRaises(ValueError):
            routes.require("device")
        slot.enabled = True
        slot.plugin = NS(id="fixture")
        self.assertIsNone(routes.get("device"))
        routes.close()
        routes.close()
        self.assertEqual(calls, ["closed"])
        with self.assertRaises(ValueError):
            routes.attach(owner, "device", factory)
