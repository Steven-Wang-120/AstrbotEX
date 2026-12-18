import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from astrbot_ex.core.topic_bus import TopicBus


class ProbeTests(unittest.TestCase):
    def test_wrong_binding_is_rejected_and_wrong_actual_source_is_logged(self):
        source = Path(__file__).resolve().parents[1] / 'commissioning' / 'worldstate_probe' / 'main.py'
        spec = importlib.util.spec_from_file_location('probe_acceptance_test', source)
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            bus = TopicBus()
            ctx = NS(config={'pubsub': {'subscriptions': []}}, plugin_root=Path(tmp),
                     subscribe=bus.subscribe_inbox)
            p = module.Plugin(ctx)
            with self.assertRaises(ValueError): p.on_load()
            ctx.config['pubsub']['subscriptions'] = [dict(plugin_id='wrong',topic=t) for t in p.TOPICS]
            with self.assertRaises(ValueError): p.on_load()
            ctx.config['pubsub']['subscriptions'] = [dict(plugin_id='worldstate',topic=t) for t in p.TOPICS]
            p.on_load()
            try:
                bus.publish_payload('worldstate.health', timestamp=0, source='wrong', seq=1,
                                    payload={'schema':'worldstate.health.v1'})
                p.on_worker_step()
                record = json.loads((Path(tmp)/'acceptance/events.jsonl').read_text().splitlines()[0])
                self.assertEqual(record['error'], 'wrong_publisher_or_schema')
            finally: p.on_unload()
