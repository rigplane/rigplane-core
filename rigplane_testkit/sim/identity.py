"""The shared unverified-identity placeholder for synthetic radios.

A simulation profile whose capability profile declares no ``[identity]``
token (no recording and no documented reply documents the real radio's
``19 00`` answer) cannot be given a verified identity: Core refuses
commands until ``19 00`` is answered with *some* bytes, so the simulator
answers this explicit placeholder — neither the CI-V address nor any
model's token — marks it ``unverified``, and Core classifies the answer
UNVERIFIED, never VERIFIED. The real radios' replies are unknown.
"""

from __future__ import annotations

#: The ``19 00`` answer of a synthetic personality whose profile declares no
#: identity token. A declared placeholder, deliberately not a model identity
#: (it is not the CI-V address and no profile lists it), so nothing
#: downstream can mistake it for a verified one.
UNVERIFIED_IDENTITY_TOKEN = b"\x00"

__all__ = ["UNVERIFIED_IDENTITY_TOKEN"]
