# Bounded task attempts and verified recovery

Each action/goal attempt has a 60-second hard deadline measured from its original
receipt or submission. Heartbeats and renewals cannot move this deadline.
Planning also has a finite budget. A local timeout retires the attempt and makes
the A.E.B task inactive; it does not imply physical stop or successful execution.

A validated success received within its motion lease can finish its durable
receipt within the original 60-second attempt budget. Native send authority is
revoked immediately while that receipt is pending. Late queued success cannot
override an already expired attempt, and this wait never extends a motion lease.

After failure, the planner receives the failed step and available execution
evidence. Automatic recovery requires the same EX session, no active or pending
goal, a closed gate, no unresolved execution, and verified stop plus matching
terminal evidence. Recovery uses bounded polling and at most three attempts.
A newer task prevents an older expired task from being reactivated.

Verified completed steps stay completed. A trusted late success can be reconciled
without another send; replanning changes only the unfinished suffix. Persisted
tasks recovered after restart still require review. A failed turn-authority bind
ends planning without calling the LLM. Completing a verified task clears transient
error codes while durable execution history remains available.

Device adapters must distinguish refusal before entering the native send path
from uncertain outcomes after send. Physical stop or no-send evidence must come
from the owner/framework, never from an LLM assertion. Device paths, temporary
permits and hardware-specific maintenance scripts do not belong in this patch.

Pre-dispatch authority reads run as one ordered ledger operation and SQLite read
transaction. Command status, held resources and validated stop evidence describe
the same committed state without per-command queue round trips. The existing
10,000-command scan capacity remains fail-closed. Progress caches are never used
as execution authority.

Already-bound actions rebuild their options after this read and repeat admission,
freshness, observation and binding validation. Goal identity and every authority
version must still match the original snapshot. This refresh does not renew a
goal or action lease. Model responses keep their original snapshot and expiry.

A bound action refused before admission retires through the same durable failure
journal after framework stop is proven. Its feedback records the exact guard
failure and step without inventing a failed physical command. The no-send path
requires an empty command set and cannot be used once admission has started.
A.E.B verifies these facts and replans the unfinished suffix; a newer goal or
unresolved physical execution prevents this recovery.

Composition authorization uses the original live parent/context deadline, capped
at 60 seconds. The composition root no longer imposes an unrelated five-second
token limit on a longer authorized segment. Reissuing a token cannot renew the
original lease, and a shorter parent retains its shorter deadline.

Stop review also uses one ordered ledger snapshot for command state, held resources
and validated stop evidence. History size does not add one queue round trip per
uncertain command; missing proof, retained reservations and live actions still
refuse review, and a successful review keeps the send gate closed.

Parent authorization observes the durable command and trusted task identity
within one total read budget, capped by the original live parent/context lease
and the 60-second composition bound. Slow reads cannot issue after expiry or
revocation; all original owner, context, version and native-send checks remain.
