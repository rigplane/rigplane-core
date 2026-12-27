# Serial port ownership (MOR-6836)

After USB loss, a waiting command and the watchdog can both try to reopen
the same port. Checking readiness alone misses the time spent opening it
and can report success while the identity read can still fail.

* `_icom_serial_base.py` keeps one port operation per radio. A connect,
  watchdog link-down or soft reconnect owns it through port teardown or
  identity and TX binding. Scope and audio do not block the next repair.
  Operator Connect sees the reserved port via `wake_recovery()` and returns
  `reconnecting` even before the task starts. Competing SDK opens get a
  retryable connection error. A completed silent gate still hands the open
  link to the existing identity reader.
* Concurrent disconnects share one close. First, managed TX owns any owed
  OFF. During its existing retirement budget, a pending bind may finish
  and the watchdog or a command may restore USB for that release. No
  fresh user connect starts. Only the TX authority decides when OFF settles.
* Close then takes the operation slot before stopping and joining the
  previous operation. It keeps the slot through audio cleanup and physical
  close. A late opener cannot outlive that close. A later explicit connect
  can start again.
* Cancellation belongs to the caller. Stopping an operation gives its live
  caller a connection error. Cancelling a disconnect waiter can interrupt
  a stuck receive pump, but the waiter leaves only after the shared close.
  LAN continues to use its own recovery policy.
