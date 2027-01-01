---
description: Record how your radio answers into one file you can send for support — read-only by default, nothing uploaded.
---

# Radio Probe

**IC-7110 owners:** the [development-only USB check](#ic-7110) uses the shipped experimental IC-7110 profile. Skip the normal Pro and automatic scan instructions below.

## Send us what your radio answers

If we ask you to "run the radio probe", this is all it is: a small program asks your radio the same questions RigPlane would ask it, and writes the answers into one file. You then send us that file.

**The default probe sends read requests only.** It sends no commands to
change settings, transmit, start the antenna tuner or write memory. USB
drivers can briefly activate serial control lines when opening the port.
Disable USB transmit and keying assignments before connecting. There is
one opt-in exception: if — and only if — the person who asked you adds
`--checks` to the command, the program offers extra checks after the
read-only part, and each check you agree to changes one or more settings
for a moment and then puts them back (see "The optional `--checks` write"
in the Reference below). It asks you first, the answer it expects is no,
and even those checks send no command that transmits, starts the antenna
tuner or writes to memory channels. It sends nothing over the internet: the
file stays on your computer until you decide to email it. Before it
saves, it shows you what is in the file and asks you.

It takes about a minute.

### Windows (RigPlane Pro installed with the normal installer)

1. **Close RigPlane Pro.** Open its menu and choose **Exit**. Then look at the bottom right of the screen, near the clock (click the small arrow if some icons are hidden): if the RigPlane Pro icon is still there, open its menu and quit it too. The radio's cable can only be used by one program at a time.
2. Turn your radio on and connect it to the computer with the USB cable you normally use. Do not press buttons or turn knobs on the radio while the program runs.
3. Press the **Windows key**, type `PowerShell`, press **Enter**. A window with a blinking cursor opens.
4. Copy this one line, paste it into that window (a right-click pastes), and press **Enter**:

```
& "C:\Program Files\RigPlane Pro\rigplane-pro\rigplane-pro.exe" radio-probe
```

   This is where the Windows installer puts RigPlane Pro by default. **If you chose a different folder when you installed it:** right-click the RigPlane Pro icon in the Start menu, choose **Open file location**, and use that folder instead of `C:\Program Files\RigPlane Pro` at the start of the line (keep the `\rigplane-pro\rigplane-pro.exe` part). This line needs a RigPlane Pro version that includes the `radio-probe` command.

5. The program looks for your radio and tells you what it found, for example:

```
Found: FT-991A on COM5
Is this your radio? [Y/n]
```

   Press **Enter** for yes. (If it finds several radios, it numbers them: type the number of yours. If it finds none, it tells you what to check: the radio is on, the cable is plugged in, the USB driver is installed, RigPlane Pro is closed.)

6. It asks your radio its questions, one at a time, and shows a counter. Wait until it stops. The count varies by model (for example 169 for the IC-7300 and 189 for the IC-7610).
7. Before saving, it shows what will be in the file:
   - the questions and the exact replies of your radio,
   - what the radio says it is (its model code) and the RigPlane version,
   - your radio's current settings (frequency, mode, power and similar): these show what you use the radio for.

   The program adds no name, computer name, internet address or file from your computer. Text stored in the radio's memory is included only if we asked you to add an extra option to the line; with the line above it is not.

   Press **Enter** to save, or `n` to throw everything away. Nothing is written unless you say yes.
8. The file is saved in your **Documents** folder, named like `FT-991A-radio-probe-2026-11-14.json`; the program prints the full location and opens the folder. Attach the file to an email to the person who asked you. If you want to look inside first, open it with Notepad: it is plain text.

### If you installed RigPlane (Core) yourself, on Windows, macOS or Linux

Close any program that uses the radio, turn the radio on, open a terminal (Windows: Windows key, `PowerShell`; macOS: Command + Space, `Terminal`; Linux: Ctrl + Alt + T) and type:

```
rigplane probe
```

Then follow steps 5 to 8 above.

### If something goes wrong

- **"No radio found":** check the radio is on, the USB cable is firmly connected and that RigPlane Pro is closed. If it still finds nothing, tell us your radio model and send us what the window says.
- **The counter stops for a long time:** press **Ctrl + C**. Nothing is saved. During the read-only part nothing on the radio was changed; if you stop it while an optional `--checks` check is running, the program first tries to put the settings back, and tells you the values if it cannot. Tell us what the window said.
- **You are worried about something in the file:** do not send it. Tell us and we will look at it together.

## IC-7110 USB check for Core developers { #ic-7110 }

!!! warning "Development builds only"
    This IC-7110 profile is not in Core 3.5.1, Core 3.6.13 or RigPlane Pro. The following instructions require a development build whose `rigplane probe --help` explicitly lists the experimental IC-7110 option. If it is missing, stop here. Do not select a different Icom profile.

This check compares the display with replies to CI-V reads. It has been exercised with simulated replies only. The operator turns the dial. The computer does not tune the radio. It does not test audio, network control, spectrum, FT8, PTT or transmission.

### Prepare the radio before connecting USB

1. Keep the cable unplugged. Record the original settings. With VOX off, set **USB SEND**, **USB Keying (CW)** and **USB Keying (RTTY)** to **OFF** under **USB SEND/Keying**. A [serial driver can briefly assert DTR or RTS](https://pyserial.readthedocs.io/en/latest/pyserial_api.html#serial.Serial.open) when opening the port. That can key a radio even with read-only software. If you cannot rule out keying, stop.
2. Check the CI-V address on the radio. The default is **0xBA**. For Windows, [Icom’s USB driver 1.91](https://www.icomjapan.com/support/firmware_driver/4768/) requires Windows 11 and excludes Windows on ARM. Follow the [driver instructions](https://www.icomjapan.com/support/manual/3193/) before plugging in the cable.
3. Close Pro, loggers, digital mode programs and serial monitors. Connect one USB-C **data** cable to the RF unit or the controller. For the controller, select **COM** under **USB (Controller)** on FUNCTION screen 2. Use **Serial Port A (CI-V)**. An audio device or Port B will not do.
4. Identify the port that appears when you connect the radio. Check its function rather than assuming the lowest number is A. Keep the radio in receive.

| System | Where to look | Example port |
| --- | --- | --- |
| Windows | Device Manager → Ports (COM & LPT) | `COM5` |
| macOS | Compare `ls /dev/cu.*` before and after connection | `/dev/cu.usbmodem1101` |
| Linux | Check the matching interface under `/dev/serial/by-id/` | `/dev/ttyACM0` |

These are examples. Use the actual local serial device. The IC-7110 profile requires both the model and the port. Automatic discovery, network addresses, `--checks` and `--include-private` are unavailable.

### Compare two stationary readings

Note the displayed frequency, operating mode and selected filter number. In a terminal, substitute your port for `COM5` in this command.

```shell
rigplane probe IC-7110 --port COM5
```

Only if the radio already uses another address, append `--address` with its displayed hexadecimal address, for example `--address 0xB8`. This profile accepts `0x01` through `0xDF`. Do not guess or scan addresses.

Read the startup warning before confirming. Leave the dial alone until the probe finishes. Review the save prompt and keep the file local. Once the port closes, turn the dial by hand to a different frequency. Note the display again, repeat the same check and compare each result with the corresponding display. Compare the before and after snapshots within a run only when the report says `completed` under `termination`: in a stopped run a value that was not read again is empty (`null`), and only values read both times are compared. A snapshot holds the raw replies, so first check that each one is a frequency or a mode: it can also be a refusal, a damaged reply or empty. After the test, close the connection, power down, disconnect USB and restore your settings with the cable disconnected.

### Read the replies

Open the saved JSON locally and look for the read name, `class` and `reply_hex`. Some reads repeat for snapshots.

| Read | What to compare |
| --- | --- |
| `19 00` · `get_transceiver_id` | Record whether an ID reply arrived. The guide specifies the request but gives no expected ID payload. |
| `03` · `get_freq` | Compare the frequency in Hz with the display before and after manual tuning. |
| `04` · `get_mode` | Compare the operating mode and FIL1, FIL2 or FIL3. The number selects a filter, not its width in Hz. |

**Simulated example.** In a frequency reply, the five data bytes `00 40 07 14 00` represent 14,074,000 Hz in packed BCD, least significant pair first. The mode data `01 02` indicate USB and FIL2. These are example reply payloads, not commands to send.

### If the result is unclear

- **No port.** Check the data cable, USB driver and controller COM setting. Look for Serial Port A again.
- **Port busy.** Exit the application using the port, including background CAT control. Retry with only one client.
- **Echo only.** A copy of the outgoing frame is ignored. It can appear as silence in the report. Without an independent trace you cannot distinguish this from no reply.
- **No reply.** Confirm Port A and the actual CI-V address. A silent or malformed answer cannot verify a setting. Stop if the radio unexpectedly leaves receive.
- **Frequency matches, identity is unconfirmed.** Without a reference ID, `identity_matches_profile` stays false even with a reply. This is inconclusive. A different frequency or filter after the display settles is a discrepancy to investigate separately. A reply from a different CI-V address cannot establish the model.

For this experiment share only a cleaned summary if requested. Include the model, firmware, OS, USB connection point and which checks matched. Keep raw captures private. They can contain unsolicited frames, including scope data. Omit frequencies, callsigns, addresses, serial numbers, recordings and credentials.

See the [IC-7110 CI-V Reference Guide](https://www.icomjapan.com/support/manual/4823/), pages 3–5, 11, 21 and 33.

## Reference

### Running it

With no arguments the probe scans USB serial ports for your radio, asks
which one is yours, asks its questions, and saves the file to your
Documents folder:

```bash
rigplane probe
```

Name the model to probe only that radio, or name both the model and the
port to skip the scan:

```bash
rigplane probe FT-991A
rigplane probe FT-991A --port /dev/ttyUSB0
```

Find the profile name in `rigplane models` - it is the model column
(`FT-991A`, `IC-7300`, `FTX-1`, ...). Full form with every option:

```bash
rigplane probe [<profile>] [--port DEVICE] [--baud N] [--address 0xNN] \
    [--out FILE] [--include-private] [--label TEXT] [--yes] [--checks]
```

| Option | Meaning |
| --- | --- |
| `--baud N` | Serial speed. Defaults to the speed the radio answered the scan at, or the profile's own default with an explicit `--port`. |
| `--address 0xNN` | CI-V radio address. Defaults to the address the radio answered the scan at, or the profile's address with an explicit `--port`. |
| `--out FILE` | Where to write. Defaults to `<model>-radio-probe-<YYYY-MM-DD>.json` in your Documents folder; a `-2`, `-3` suffix is added when the name exists, and the home folder (then the current directory) is used when Documents is missing or read-only. |
| `--include-private` | Also read stored memory contents. Off by default. |
| `--label TEXT` | A free-text note stored in the file, for example which state the radio was in. |
| `--yes` | Answer every prompt with yes. Needed when there is no terminal to ask in. |
| `--checks` | **Writes to the radio.** After the read-only part, offer the profile's optional checks: each one you agree to changes settings for a moment and puts them back. Off by default; see the next section. |

With an explicit `--port` you must also name the profile: a bare
`--port` stops with exit code 2 and tells you to add the model or drop
the flag. The probe asks which radio is yours after a scan, asks once
before it starts, and asks once before it saves. Answer `n` to any of
them and it stops without writing anything. When stdin is not a
terminal (a script, a pipe), one radio is taken only with `--yes`, and
several radios stop with exit code 2 instead of guessing.

Exit codes: `0` done (quitting before saving is also `0`), `2` bad
usage (unknown profile, unsupported protocol, `--port` without a
profile, no terminal to choose in, `--checks` without a terminal), `3`
no radio found, the port could not be opened, or nothing answered at
all, `4` a `--checks` check could not be put back or verified.

### The optional `--checks` write

Without `--checks` the probe is read-only: it sends only read questions
and writes nothing to the radio. `--checks` is the one mode that writes,
and it is off unless you pass the flag.

With `--checks`, after the read part the program offers the optional
checks the radio's profile declares. It asks once for the whole block
(the expected answer is no), then asks again before each check, showing
what that check will change and the current values. Each check you agree
to then:

1. reads and records the original values of the settings it is about to
   touch (which settings and which test values are part of the check's
   definition in the profile, and are shown on screen before you agree);
2. **writes different values for those settings to the radio** and reads
   back what the radio now reports. The settings a check can write come
   from a short fixed list in the program — frequency, mode, split, RF
   power, speech processor, VFO exchange and AF level, depending on the
   radio's protocol — and a check cannot write anything outside that
   list; in particular there is no transmit (PTT), tuner or memory write
   on it;
3. writes the original values back and reads them again to confirm the
   radio took them.

So for a short time the radio really is set differently — `--checks` is
not read-only. The checks send no command that transmits, starts the
antenna tuner or writes to memory channels, and you must not transmit,
turn knobs or close the window while a check runs (press Ctrl+C instead; the
program then tries to put the settings back before it stops). If a
setting cannot be put back or verified, the program stops, tells you
the values to set by hand, records the run as `restore_failed` and
exits with code `4`.

Limits of the mode: `--checks` needs a real terminal (from a script or a
pipe it stops with exit code `2` before opening the port), it does not
work on Windows yet, and on a profile that declares no checks it says so
and runs the read-only probe only.

### What lands in the file

- The questions asked and the radio's exact replies, one row per read.
  Each row says what the profile declares (`expected`: `present` for a
  listed read, `absent` for a declared-absent read the probe asked
  anyway - those rows name the lending profiles in `note`).
- The reads that were deliberately not sent, each with a reason
  (`skipped`: `unsafe_family`, `private`, `response_code`,
  `no_unambiguous_bytes`, or `run_aborted` when the run stopped
  before attempting them). On the screen the same reasons appear as
  plain sentences, and read names appear as human words (`auto notch`);
  the file keeps the exact enum and the profile identifier
  (`get_auto_notch`).
- How the run ended (`termination`: `completed`, `silence_stop`,
  `transport_error`, `cancelled`, or `restore_failed`, with the reason
  in plain words; the last two can occur only during `--checks`).
- What the radio says it is (its identity answer) and whether it
  matches the profile - a mismatch never stops the run.
- Your radio's settings at that moment: frequency, mode, power, and
  the other values the profile reads.
- A before/after snapshot of those settings, and anything that changed
  during the run.

### What is asked, and what is skipped

A read asks a question; it never changes anything. (Only the optional
`--checks` above write, and they are not reads.) So reads the
profile marks absent are asked too: "absent" is our belief from a
manual, and the point of the tool is to test beliefs against the real
radio. An answer, a refusal, and silence are all information.

A declared-absent CI-V read borrows its bytes from the other shipped
profiles of the same protocol: the same-name command of every sibling
profile, used only when all of them agree on the bytes. Nobody
invents bytes. Borrowed bytes pass through the same filters as native
ones (refused families, stored memory contents without
`--include-private`, the `0xFA`/`0xFB` reply codes), plus one extra
safeguard: a borrowed read is sent only when its command byte is on a
positive read-safe list (a frame with no data is an action, not a
query, for some families such as VFO select, scan, tuner, or speech)
and every lending profile declares the entry as a `get_*` read.
Anything else is recorded as skipped with the reason why - including
native reads the profile lists but the probe never sends (such as the
power and tuner families, or stored memory contents without the flag).
Declared-absent CAT reads (none exist today) are skipped
`no_unambiguous_bytes`: borrowing across CAT profiles is out of scope.

What the tool itself never adds to the file: your name, computer
name, internet address, any file from your computer, the port path,
or log files. Two things you control can still identify you: the
`--label` text is saved exactly as you typed it, and stored memory
contents (only with `--include-private`) can hold callsigns and
stored text. Stored memory contents stay out unless you pass
`--include-private` - look through the file before you send it
either way.

### If the radio stays silent

After five unanswered questions in a row the probe stops and says so -
usually the radio is off or the port and speed are wrong. The rows
collected so far are still offered for saving, and the summary says
in plain words that the run stopped early. Reads never attempted are
listed under `skipped` with the reason `run_aborted`, so every
declared read still appears exactly once - asked or skipped.

### File contract and screen text

- File format: [Probe File Contract](https://github.com/rigplane/rigplane-core/blob/main/docs/contracts/probe-file-v1.md).
- Screen wording lives in `probe/render.py` (`start_screen`,
  `pre_save_summary`, `closing_line`, and the discovery helpers) and is
  pinned by exact-string tests; every customer-visible string is plain
  ASCII. Discovery reuses the serial machinery of `rigplane discover
  --serial-only` (`backends/discovery.py`, `discover_serial_radios`);
  the run logic lives in `probe/runner.py` (`run_probe`).
