# SYRD-1083: two pins on the mid-ticket return to the primary

Test change only, in `tests/provider_fallback_syrd1076_test.py`. No program change.

`end_role_fallback(text, text, boolean, boolean)` with handover could lose either of these and the suite still passed:

| Part | Why the old test missed it | Pin |
|---|---|---|
| Deletes the role's old conversation record | The record was added before the setup switch, which deletes it | Add the record after the setup switch |
| Releases a notice parked by the quota hold | No notice was ever parked | Park the queued older notice, and require it to be due after the return |

## Why the notice is parked after the hold has ended

Parking the notice is not enough by itself. `end_provider_hold` already releases parked notices that nobody has
claimed, and the handover ends every open hold first. With the hold still open at the return, removing the function's
own release changes nothing.

It matters for a notice parked after the hold ended: the new process ends the hold (`replaced`), and the listener,
which asked about the hold just before, requeues the notice until the old deadline. The test does exactly that inside
its stand-in switch, with the real `end_provider_hold` and `requeue_notification`.
