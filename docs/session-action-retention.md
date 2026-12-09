# Execution history and restart

An EX instance keeps up to ten settled command receipts and ten recent execution events.
The last event identity for a still-active command remains with that command. A receipt
inside the window is idempotent; after eviction, the same command ID may represent a new
request. On restart, the previous settled receipts and execution logs are discarded.

A command without confirmed stop, a held resource, or an unresolved ROS target is current
work. It survives history pressure and restart until native evidence resolves it. Pruning a
log is never a stop acknowledgement. On the legacy JetMax, `confirmed_not_sent` is a
recognized segment fact. A conflicting native outcome stays unresolved.

The bound-action provider may install an optional preflight adapter. EX calls it at binding
and again before sending the current action. The JetMax adapter owns the raw-position
contract, the planning hints, and the mapping in `profiles/default/joint_planning.json`.
Other devices do not need this file. There is no manual `/review-stop` route.

The saved backend is loaded at startup. Confirmed mode transitions are recorded separately
in `execution/decision_mode.json`; ordinary service shutdown preserves the previous mode.
Startup uses the same activation, stop-proof and catalog checks as an operator mode change.
Restoring execute does not replay any old goal. A rejected restore leaves execution disabled
and reports the cause. For a legacy installation with no mode checkpoint, read the live mode
before stopping the old service; without a known prior mode, the default is disabled.
