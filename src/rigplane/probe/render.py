"""Customer-facing probe text as pure functions (MOR-4464).

Every string the customer sees lives here so exact-string tests pin it;
the CLI only wires prompts and ports.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from rigplane.commands import parse_civ_frame
from rigplane.probe.model import CheckRecord, TerminationInfo

#: The display name of this command in every customer-facing hint.
#: The Pro sidecar calls the probe under its own command name, so every
#: hint takes a ``prog`` parameter defaulting to this instead of spelling
#: the name inline. This is the one place the default is spelled.
DEFAULT_PROBE_PROG = "rigplane probe"


def termination_line(termination: TerminationInfo | None) -> str:
    """The plain-words stop line, or ``""`` when the run completed."""
    if termination is None or termination.status == "completed":
        return ""
    return f"  - stopped early: {termination.detail}\n"


__all__ = [
    "DEFAULT_PROBE_PROG",
    "AbsentAnswer",
    "absent_answered_line",
    "bad_choice_message",
    "check_prompt",
    "check_question_prompt",
    "check_result_line",
    "check_screen",
    "checks_block_start",
    "checks_done_line",
    "checks_need_terminal_message",
    "checks_not_on_windows_message",
    "checks_prompt",
    "checks_summary_line",
    "closing_line",
    "cannot_open_message",
    "confirm_radio_prompt",
    "discovery_announcement",
    "found_line",
    "human_read_name",
    "journal_instruction_line",
    "journal_set_back_prompt",
    "journal_unreadable_line",
    "no_answers_message",
    "no_checks_message",
    "no_profile_for_radio_message",
    "no_radio_found_message",
    "not_supported_message",
    "opening_folder_line",
    "port_without_profile_message",
    "pre_save_summary",
    "present_missed_line",
    "probe_help",
    "progress_line",
    "radio_choice_list",
    "radio_choice_prompt",
    "several_no_tty_message",
    "silent_stop_message",
    "single_no_tty_message",
    "skip_reason_text",
    "skipped_line",
    "start_screen",
    "termination_line",
]

#: Skip reasons in the order the summary counts them.
_REASON_ORDER = (
    "unsafe_family",
    "private",
    "response_code",
    "no_unambiguous_bytes",
    "run_aborted",
)

#: Plain-words meaning of each skip reason enum in the file contract.
#: The file keeps the enum; the screen shows the sentence.
_SKIP_REASON_TEXT = {
    "unsafe_family": "never asked: asking could change something on the radio",
    "response_code": "not a question: this entry is an answer the radio gives",
    "private": "stored memory, only read if you ask for it",
    "no_unambiguous_bytes": "no safe way to ask it for this radio",
    "run_aborted": "the run stopped before this question",
}


def skip_reason_text(reason: str) -> str:
    """The plain-words meaning of one skip reason enum."""
    return _SKIP_REASON_TEXT[reason]


def human_read_name(name: str) -> str:
    """The human name of one profile read (``get_auto_notch`` -> ``auto notch``)."""
    short = name[4:] if name.startswith("get_") else name
    return short.replace("_", " ")


#: How many finding names print before the rest folds into "and N more".
_MAX_FINDING_NAMES = 10


@dataclass(frozen=True, slots=True)
class AbsentAnswer:
    """One declared-absent read the radio answered with data.

    ``request_hex`` is the sent body; ``reply_hex`` is the raw reply chunk
    (the full CI-V frame on CI-V profiles), or ``None`` when nothing arrived.
    """

    name: str
    request_hex: str
    reply_hex: str | None


def probe_help(prog: str = DEFAULT_PROBE_PROG, *, core: bool = False) -> str:
    """The probe help text, naming the command the user actually ran.

    The Core entry point (``core=True``) names the experimental IC-7110
    check and its USB keying precaution; the Pro sidecar entry point
    keeps the generic text and never names the model.
    """
    promise = (
        "It sends no command that\nchanges a setting, transmits, starts the tuner"
        " or writes to radio memory."
        if core
        else "It sends no command that\ntransmits, changes a setting, starts the"
        " tuner or writes to radio memory.\nOpening the port can still pulse"
        " DTR or RTS; if your radio keys from\nthose lines, switch that off first."
    )
    text = f"""{prog} - record how your radio answers, into one file you can send to us.

By default this only READS. It asks the radio the questions its profile lists
(frequency, mode, settings...) and writes the replies to a file. {promise} Nothing is uploaded: you decide whether to send the file.

With no arguments it scans USB serial ports for your radio and asks which
one is yours. You can also name the model and port yourself:

  {prog}
  {prog} FT-991A
  {prog} FT-991A --port /dev/ttyUSB0

  --include-private   also read stored memory contents (may hold callsigns/text)
"""
    if core:
        text += (
            "The experimental IC-7110 check sends read commands only.\n"
            "A USB driver may still pulse DTR or RTS when the port opens and key"
            " the radio,\nso USB SEND and USB keying must be OFF on the IC-7110"
            " first.\n"
        )
    return text


def start_screen(
    profile_name: str,
    port_label: str,
    n_questions: int,
    *,
    checks: bool = False,
    declared_only: bool = False,
) -> str:
    """The screen shown before the read pass starts (``checks``: checks follow)."""
    title, promise = (
        "READ ONLY",
        "It sends no command that transmits or changes a setting. "
        "Opening the port can still pulse DTR or RTS; "
        "if your radio keys from those lines, switch that off first.",
    )
    if declared_only:
        promise = (
            "CI-V read requests only. Before opening the port, set USB SEND, "
            "USB Keying (CW) and USB Keying (RTTY) to OFF. "
            "The driver may pulse DTR or RTS on open and key the transmitter."
        )
    if checks:
        title = "read, then optional checks"
        promise = (
            "The read part sends no command that transmits or changes a setting; "
            "each optional check after it asks you first. "
            "Opening the port can still pulse DTR or RTS; "
            "if your radio keys from those lines, switch that off first."
        )
    return (
        f"RigPlane radio probe - {title}\n"
        f"Radio profile: {profile_name}    Port: {port_label}\n"
        f"This run asks about {n_questions} read questions, one at a time, "
        "usually under a minute.\n"
        f"{promise} Press Ctrl-C at any time to stop.\n"
        "Continue? [Y/n] "
    )


def progress_line(done: int, total: int) -> str:
    """One mid-run progress line."""
    return f"answered {done} of {total}"


def silent_stop_message() -> str:
    """The message when the radio stops answering mid-run."""
    return (
        "The radio stopped answering. Check it is on, and the port and speed are right."
    )


def _format_kb(size_bytes: int) -> str:
    return f"{max(size_bytes, 1024) // 1024} KB"


def _short_names(names: list[str]) -> str:
    """Up to ten names, then ``and N more``."""
    shown = names[:_MAX_FINDING_NAMES]
    text = ", ".join(shown)
    rest = len(names) - len(shown)
    if rest:
        text += f" and {rest} more"
    return text


def skipped_line(counts: dict[str, int]) -> str:
    """The ``N reads were not sent`` line, or ``""`` when nothing was skipped."""
    total = sum(counts.values())
    if not total:
        return ""
    parts = "; ".join(
        f"{counts[reason]} {skip_reason_text(reason)}"
        for reason in _REASON_ORDER
        if counts.get(reason)
    )
    return (
        f"  - {total} reads were not sent ({parts}); "
        "each is listed under 'skipped' in the file with why\n"
    )


def _civ_payload(reply_hex: str) -> bytes | None:
    """Frame data of one CI-V reply frame, or ``None`` when not a frame."""
    try:
        reply = bytes.fromhex(reply_hex)
    except ValueError:
        return None
    try:
        parse_civ_frame(reply)
    except ValueError:
        return None
    return reply[4:-1]


def _answer_value(request_hex: str, reply_hex: str | None) -> str:
    """The value text for one answered absent read.

    The reply payload after the echoed request body: for a CI-V reply
    ``FE FE <ctrl> <radio> <request body> <value bytes> FD`` that is the
    ``<value bytes>`` hex. When the reply does not start with the request
    body, the full reply hex in brackets instead.
    """
    try:
        request = bytes.fromhex(request_hex)
    except ValueError:
        request = b""
    payload = _civ_payload(reply_hex or "")
    if payload is not None and request and payload.startswith(request):
        return payload[len(request) :].hex()
    return f"[{reply_hex or ''}]"


def absent_answered_line(entries: Sequence[AbsentAnswer]) -> str:
    """Reads the profile calls absent that the radio answered with data."""
    if not entries:
        return ""
    reads = "read" if len(entries) == 1 else "reads"
    shown = [
        f"{human_read_name(entry.name)}"
        f" ({_answer_value(entry.request_hex, entry.reply_hex)})"
        for entry in entries
    ]
    return (
        f"  - notable: the radio answered {len(entries)} {reads} "
        f"the profile calls absent: {_short_names(shown)}\n"
    )


def present_missed_line(names: list[str]) -> str:
    """Reads the profile declares present that were refused or silent."""
    if not names:
        return ""
    reads = "read" if len(names) == 1 else "reads"
    shown = [human_read_name(name) for name in names]
    return (
        f"  - notable: the radio did not answer {len(names)} {reads} "
        f"the profile declares present: {_short_names(shown)}\n"
    )


def pre_save_summary(
    path: str,
    size_bytes: int,
    n_commands: int,
    identity_text: str,
    settings_lines: list[str],
    private_reads_included: bool,
    *,
    skipped_counts: dict[str, int] | None = None,
    absent_answered: Sequence[AbsentAnswer] | None = None,
    present_missed: list[str] | None = None,
    termination: TerminationInfo | None = None,
    checks: Sequence[CheckRecord] = (),
) -> str:
    """The summary shown before the file exists on disk."""
    settings = ", ".join(settings_lines)
    # after a check the radio may differ from the snapshot taken before it
    when = (
        "settings at the start of this run"
        if checks
        else ("current settings as of this moment")
    )
    if private_reads_included:
        memory_line = (
            "  - stored memory contents: these can contain callsigns "
            "and stored text. Look through the file before you send it.\n"
        )
    else:
        memory_line = (
            "  - not included: stored memory contents (you did not ask for them)\n"
        )
    return (
        f"Ready to save: {path}  ({_format_kb(size_bytes)})\n"
        "It contains:\n"
        f"  - the questions we asked and the radio's exact replies ({n_commands} of them)\n"
        f"  - what the radio says it is ({identity_text}) and the RigPlane version\n"
        f"  - your radio's {when}: {settings}\n"
        f"{memory_line}"
        f"{skipped_line(skipped_counts or {})}"
        f"{absent_answered_line(absent_answered or [])}"
        f"{present_missed_line(present_missed or [])}"
        f"{termination_line(termination)}"
        f"{checks_summary_line(checks)}"
        "The tool itself does not add your name, computer name, internet "
        "address, or any file from your computer.\n"
        "But the --label text is saved exactly as you typed it, and stored "
        "memory contents (only with --include-private) can hold text you "
        "stored. Look through the file before you send it.\n"
        "Radio settings can show what you use the radio for (frequencies, mode).\n"
        "Nothing has been sent anywhere. "
        "To review it: open the file in any text editor.\n"
        "Save the file? [Y/n] "
    )


def closing_line(path: str, *, declared_only: bool = False) -> str:
    """The line printed after the file is saved; it names the full path."""
    if declared_only:
        return (
            f"Saved to {path}. Keep the file on your own computer. "
            "If you are asked to share it, send only a short summary, not the file."
        )
    return (
        f"Saved to {path}. "
        "Nothing was uploaded. Send the file to the person who asked you for it."
    )


def discovery_announcement() -> str:
    """The lines printed before scanning USB serial ports for the radio.

    The scan itself opens every port, so the DTR/RTS precaution prints
    here, before the first open, not only on the later start screen.
    """
    return (
        "Looking for your radio on USB serial ports...\n"
        "This only asks each port a read-only identity question; "
        "it sends no command that transmits or changes a setting.\n"
        "Opening a port can still pulse DTR or RTS; "
        "if your radio keys from those lines, switch that off first.\n"
    )


def found_line(model: str, port: str) -> str:
    """The one-radio discovery result."""
    return f"Found: {model} on {port}"


def discovery_failed_message() -> str:
    """The sentence when the USB scan itself fails (exit 3)."""
    return "Could not scan the USB ports, so no radio was checked."


def confirm_radio_prompt() -> str:
    """The question after a one-radio discovery result."""
    return "Is this your radio? [Y/n] "


def radio_choice_list(entries: Sequence[tuple[str, str]]) -> str:
    """The numbered list for a multi-radio discovery result."""
    lines = [f"Found {len(entries)} radios:"]
    lines.extend(
        f"  {index}. {model} on {port}"
        for index, (model, port) in enumerate(entries, 1)
    )
    return "\n".join(lines)


def radio_choice_prompt(n: int) -> str:
    """The question after a multi-radio discovery result."""
    return f"Type the number of your radio (1-{n}), or press Enter to quit: "


def bad_choice_message() -> str:
    """The line for a number that is not on the discovery list."""
    return "That is not one of the numbers above."


def no_radio_found_message(profile: str | None, prog: str = DEFAULT_PROBE_PROG) -> str:
    """The checklist when discovery found no usable radio (exit 3)."""
    header = f"No {profile} found." if profile else "No radio found."
    hand = profile if profile else "<model>"
    return (
        f"{header} Check that:\n"
        "  - the radio is on\n"
        "  - the USB cable is firmly connected\n"
        "  - the USB driver is installed\n"
        "  - RigPlane Pro is closed, if you use it\n"
        "  - other programs that use the radio are closed\n"
        "If you know the port, name the model and port by hand: "
        f"{prog} {hand} --port <device>"
    )


def port_without_profile_message(prog: str = DEFAULT_PROBE_PROG) -> str:
    """The sentence for ``--port`` without a profile (exit 2)."""
    return (
        "A port alone is not enough: name your radio model too, for example: "
        f"{prog} FT-991A --port COM5. "
        "Or drop --port to scan for it automatically."
    )


def single_no_tty_message(model: str, port: str, prog: str = DEFAULT_PROBE_PROG) -> str:
    """The sentence for one radio with no terminal to confirm in (exit 2)."""
    return (
        f"Found {model} on {port}, but there is no terminal to confirm in. "
        "Rerun with --yes to take this radio, or name it by hand: "
        f"{prog} {model} --port {port}."
    )


def several_no_tty_message(prog: str = DEFAULT_PROBE_PROG) -> str:
    """The sentence for several radios with no terminal to choose in (exit 2)."""
    return (
        "More than one radio found and there is no terminal to choose in. "
        "Rerun naming your radio, for example: "
        f"{prog} <model> --port <device>."
    )


def no_profile_for_radio_message(model: str) -> str:
    """The sentence for a discovered radio with no shipped profile (exit 2)."""
    return f"No shipped profile matches {model}, so the probe cannot run for it."


def opening_folder_line(directory: str) -> str:
    """The line printed when the save folder is opened after saving."""
    return f"Opening the folder: {directory}"


def not_supported_message(protocol: str) -> str:
    """The message for a profile protocol the probe does not speak."""
    return (
        f"Probe for protocol {protocol!r} is not supported yet "
        "(USB CI-V and Yaesu CAT only)."
    )


def cannot_open_message(device: str) -> str:
    """The message when the serial port cannot be opened."""
    return (
        f"Cannot open {device}. Check the radio is on and the port and speed are right."
    )


def no_answers_message() -> str:
    """The message when nothing answered at all."""
    return (
        "The radio did not answer any question. "
        "Check it is on, and the port and speed are right."
    )


# --- write checks (--checks, MOR-4502) ------------------------------------------


def checks_need_terminal_message() -> str:
    """``--checks`` without a terminal (exit 2, before the port is opened)."""
    return (
        "--checks asks you questions, so it needs a terminal window: "
        "run it there, not from a script or a pipe."
    )


def checks_not_on_windows_message() -> str:
    """``--checks`` on Windows, which has no terminal reader for it yet."""
    return "--checks does not work on Windows yet. Running the read-only probe only."


def no_checks_message() -> str:
    """``--checks`` on a profile that carries no checks."""
    return "This radio has no checks yet. Running the read-only probe only."


def journal_unreadable_line(path: str | None) -> str:
    """A check journal left behind that cannot be read: with its path on the
    console, without it (``None``) in a refusal saved in the capture."""
    where = "" if path is None else f": {path}"
    return (
        "The file with the values an earlier check should have set back cannot "
        f"be read{where}. Check the radio's settings by hand."
    )


def journal_set_back_prompt() -> str:
    """The question after a leftover journal on a terminal (default no)."""
    return "Are these set back on the radio now? [y/N] "


def journal_instruction_line(path: str) -> str:
    """How to go on after a journal left behind; checks refuse while it exists."""
    return f"When the radio is set back, delete this file and run the program again: {path}"


def checks_block_start(n: int) -> str:
    """The block printed after the read pass, before the checks question."""
    count = "is 1 optional check" if n == 1 else f"are {n} optional checks"
    return (
        "The read-only part is done.\n"
        f"Next there {count}. Each one CHANGES one or more settings on your radio "
        "for a moment, asks the radio what it now says, then sets them back and reads "
        "them again to confirm. If the radio does not take a setting back, this "
        "program tells you what to set by hand. None of them sends a command that transmits, starts the antenna tuner or writes to the radio's "
        "memory channels. You can say no to any check.\n"
        'Do not touch the knobs or buttons of the radio until this program says "done".\n'
        "Do not transmit while a check runs: no PTT, no CW key, no VOX, "
        "no digital-mode program.\n"
        "Do not close this window while a check is running. Press Ctrl-C instead; "
        "the program then tries to put the settings back before it stops.\n"
        "If you close this window anyway, the radio may be left changed. Run the "
        "program again: it will show the values to set back.\n"
        'If the cable comes out, set the values listed under "Right now" back by hand.'
    )


def checks_prompt() -> str:
    """The one question for the whole block (default no)."""
    return "Run the checks? [y/N] "


def check_screen(
    index: int,
    total: int,
    title: str,
    what: str,
    after: str,
    originals: Mapping[str, str],
    warnings: Sequence[str],
) -> str:
    """One check before its question; ``warnings`` come from the profile."""
    now = ", ".join(f"{name} {value}" for name, value in originals.items())
    lines = [
        f"Check {index} of {total}: {title}",
        f"  What it does: {what}",
        f"  Afterwards:   {after}",
        f"  Right now:    {now} (the check will try to set these back).",
        "  Never:        no transmit, no tuner, no memory channel write.",
        *(f"  {warning}" for warning in warnings),
        "  Ctrl-C at any time: the program tries to put the settings back, then stops.",
    ]
    return "\n".join(lines)


def check_prompt() -> str:
    """The question for one check (default no)."""
    return "Run this check? [y/N] "


def check_question_prompt(question: str, timeout_s: float) -> str:
    """A check's question to the person; Enter or the time limit skips it."""
    return (
        f"Look at the radio. {question} Type your answer, or press Enter to skip "
        f"(it is skipped after {timeout_s:g} seconds): "
    )


def check_result_line(index: int, record: CheckRecord) -> str:
    """The one result line of a check."""
    error = (record.error or "").rstrip(".")
    if record.status == "declined":
        return f"Check {index} skipped by you."
    if record.status != "ran":
        return f"Check {index} not run: {error}. Nothing was changed."
    if not record.restored:
        error = error or "could not put the settings back"
        return f"WARNING: {error}. Please set it by hand before you transmit."
    if not record.verified:
        return (
            f"Check {index} done: the settings were sent back, but the radio did not "
            "confirm them (see the file). Check them on the radio before transmitting."
        )
    early = f" It stopped early: {error}." if error else ""
    return f"Check {index} done: settings put back and verified.{early}"


def checks_done_line() -> str:
    """The line after the last check: the person may touch the radio again."""
    return "The checks are done."


def checks_summary_line(records: Sequence[CheckRecord]) -> str:
    """The pre-save summary line for the checks, or ``""`` without any."""
    if not records:
        return ""
    ran = [r for r in records if r.status == "ran"]
    confirmed = [r for r in ran if r.restored and r.verified]
    unconfirmed = [r for r in ran if r.restored and not r.verified]
    lost = [r for r in ran if not r.restored]
    kinds = (
        ("verified", confirmed),
        ("sent back but not confirmed", unconfirmed),
        ("NOT put back", lost),
        ("skipped by you", [r for r in records if r.status == "declined"]),
        ("not run", [r for r in records if r.status not in ("ran", "declined")]),
    )
    parts = ", ".join(f"{len(group)} {name}" for name, group in kinds if group)
    named = (
        ("settings changed and put back (confirmed)", confirmed),
        ("sent back but not confirmed, check them on the radio", unconfirmed),
        ("NOT put back, set by hand", lost),
    )
    said = [
        f"{text}: {', '.join(name for r in group for name in r.originals)}"
        for text, group in named
        if group
    ]
    changed = "; " + "; ".join(said or ["nothing was changed"])
    return f"  - checks: {len(records)} offered ({parts}){changed}\n"
