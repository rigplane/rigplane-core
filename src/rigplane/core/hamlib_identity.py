"""How RigPlane's own rigctld server says "this radio has no Hamlib number".

``\\dump_state`` must carry some model number on line 2, so a radio Hamlib does
not know is reported as :data:`NO_HAMLIB_MODEL_PLACEHOLDER`. That is also the
number of Hamlib's real Dummy rig; the server's ``\\get_info`` suffix tells the
two apart. The server writes both values and discovery reads both.
"""

from __future__ import annotations

#: ``RIG_MODEL_DUMMY``: the number sent for a radio without a Hamlib number.
NO_HAMLIB_MODEL_PLACEHOLDER = 1

#: Ends every ``\get_info`` reply of RigPlane's rigctld server.
RIGPLANE_INFO_SUFFIX = "(rigplane)"


def is_no_hamlib_model_placeholder(info_text: str | None, model_id: int) -> bool:
    """Whether *model_id* is RigPlane's placeholder and not a real model number."""
    return (
        model_id == NO_HAMLIB_MODEL_PLACEHOLDER
        and info_text is not None
        and info_text.rstrip().endswith(RIGPLANE_INFO_SUFFIX)
    )
