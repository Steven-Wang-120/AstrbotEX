"""Cold-process recovery with real EX manager/dispatcher and no ROS installation."""
import json
import os
import sys
from pathlib import Path
from astrbot_ex.core.actions.ledger import ActionLedger
from astrbot_ex.core.actions.dispatcher import ActionDispatcher
from astrbot_ex.core.actions.segments import SQLiteSegmentStore
from astrbot_ex.core.environments.manager import EnvironmentManager
from astrbot_ex.core.event_bus import EventBus
from astrbot_ex.core.topic_bus import TopicBus


def main(root, report):
    root=Path(root)
    ledger=ActionLedger(root/'actions.sqlite3')
    dispatcher=ActionDispatcher(ledger)
    store=SQLiteSegmentStore(root/'execution/ros_action_goals.sqlite3')
    manager=EnvironmentManager(data_root=root,event_bus=EventBus(),topic_bus=TopicBus())
    recovery=manager.configure_controlled_recovery(store,ledger,dispatcher)
    status=recovery.recover_async().result(5)
    target=manager.target_registry.snapshots()[0]
    parent=ledger.get('parent-1').result(2)
    terminal=ledger.terminal_snapshot('parent-1').result(2)
    output=dict(complete=status.complete,scanned=status.scanned,goal_id=target.goal_id,
                requires_reconciliation=target.requires_reconciliation,held=parent.held_resources,
                parent_status=parent.status,parent_event_seq=parent.event_seq,gate=dispatcher._gate,
                store_blocked=store.health.blocked,active_mode=manager.snapshot()['active_mode'],
                snapshot_id=terminal.snapshot_id,parent_snapshot_ref=parent.details['terminal_snapshot_id'],
                snapshot_reason=terminal.missing_reason,snapshot_event_seq=terminal.event_seq)
    with Path(report).open('w',encoding='utf-8') as handle:
        json.dump(output,handle); handle.flush(); os.fsync(handle.fileno())
    # A second abrupt process end must not convert missing progress into no-send.
    os._exit(72)


if __name__=='__main__': main(sys.argv[1],sys.argv[2])
