commit 55b9b77de94b1bde25ce5b334271bfa0e99b0d4f
Author: Sergey Morozik <morozsm@gmail.com>
Date:   Wed Dec 30 20:26:22 2026 +0000

    test(MOR-6956): the second rigctld client connects after the first is admitted (#5698)
    
    Client ids follow the server's accept order. The test opened its second
    connection without waiting for the first to be admitted and took the second to
    be rigctld-client-2; in full loop run 78 the ids came out the other way, so the
    holder was correctly client 1. Admitting the first connection late gives the
    same assertion without this change and passes with it.
    
    Co-authored-by: Claude Sonnet 5.6 <noreply@anthropic.com>

diff --git a/tests/test_rigctld_managed_tx.py b/tests/test_rigctld_managed_tx.py
index e2b7b38b09..b8b8e5452f 100644
--- a/tests/test_rigctld_managed_tx.py
+++ b/tests/test_rigctld_managed_tx.py
@@ -726,6 +726,13 @@ async def test_a_spent_sessions_unkey_cannot_de_key_the_newer_owner(
             await runs[index]
     else:
         port = rig.server._server.sockets[0].getsockname()[1]  # noqa: SLF001
+        # Client ids follow the server's accept order, so it must hold the
+        # first connection before the second one exists.
+        await await_until(
+            lambda: rig.server._client_count == 1,  # noqa: SLF001
+            timeout=10.0,
+            description="the first rigctld connection admitted",
+        )
         other_reader, other_writer = await asyncio.open_connection("127.0.0.1", port)
         readers = [rig.reader, other_reader]
         writers = [rig.writer, other_writer]
