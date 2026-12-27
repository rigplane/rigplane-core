# Memory channels as CSV

The Memory window saves the channels it shows as a CSV file and reads a CSV file
into its **In RigPlane** list. The file uses the generic CSV layout that CHIRP
opens. Import never writes into a radio.

## Export

The file holds the channels shown at that moment: the chosen place, group and
search apply. The window names everything the file cannot carry before you save.

| Column | From the channel |
|--------|------------------|
| `Location` | Channel number |
| `Name` | Name; a name that starts with `=`, `+`, `-` or `@`, even after leading apostrophes, gets a leading `'`, so a spreadsheet does not run it as a formula; reading the file back removes it. A leading `'` before anything else stays as it is. A file without the `RigPlane mode` column is read as before: there `''@Home` is the name itself |
| `Frequency` | Receive frequency, MHz |
| `Duplex` | Blank, `+`, `-` or `split` |
| `Offset` | Shift in MHz; with `split`, the transmit frequency itself |
| `Tone` | Blank, `Tone`, `TSQL` or `DTCS` |
| `rToneFreq`, `cToneFreq` | Transmit tone and tone squelch, Hz |
| `DtcsCode`, `DtcsPolarity` | DTCS code; `NN`, `NR`, `RN` or `RR`, transmit first |
| `Mode` | Mode; `CW-R`, `RTTY-R`, `FM-N`, `AM-N` and `C4FM-DN` are written `CWR`, `RTTYR`, `NFM`, `NAM` and `DN`; a mode CHIRP does not know is written as the nearest one, which is what other programs see |
| `Comment` | The radio's own group and channel, when it has groups; a shift or tone whose value the radio does not report; the real mode when `Mode` holds the nearest one |
| `RigPlane mode` | The real mode, written last when some row's mode has no CHIRP spelling, or blank when a name keeps its own apostrophes; reading the file back undoes that guard only in a file with this column. CHIRP may warn about the unknown column; the same leading-`'` guard as `Name` applies |

`Skip`, `URCALL`, `RPT1CALL`, `RPT2CALL` and `DVCODE` are always blank.
`RxDtcsCode`, `CrossMode`, `TStep` and `Power` are not written, because a channel
has no value for them and CHIRP refuses them blank. The tone and DTCS columns are
left out when no channel in the file has a value, as in the **In RigPlane** list.
When the file has one of them, a channel without a value of its own gets 88.5,
`023` or `NN`, because CHIRP refuses a blank cell there. The value means nothing
while `Tone` is blank. Import reads files with or without these columns.

- The filter, the data mode mark, and the transmit mode and tone of a split
  channel have no column.
- Reading the file back restores the real mode on a radio that has it, as long
  as the `Mode` cell was not changed: a `DATA-U` channel written as `USB`
  comes back as `DATA-U` where the radio has `DATA-U`, otherwise the written
  mode is used. The window says so before you save.
- When two groups hold the same channel number, the channels are numbered from 1.
- The FTX-1 does not report the shift size or the tone frequency of a channel.
  CHIRP would fill a missing value with its own default, so `Duplex` and `Tone`
  stay blank on such a channel, `Offset` is 0, and `Comment` says what was set,
  for example "shift +, tone on; values not reported by the radio". Set them
  again before you write the file to a radio.

## Import

1. Open **In RigPlane** and press **Import…**.
2. Choose a UTF-8 CSV file. The separator may be a comma, a semicolon or a tab.
   With a semicolon or a tab, `145,500` is read as 145.500 MHz.
   CHIRP's layout is recognised by `Location` as the first column and a
   `Frequency` column. For any other file, choose what each column holds.
   RigPlane remembers the choice for files with the same column names. If
   `Location` is not a channel number on any line, press **Match columns…**.
3. Check the preview and press **Import**.

The list keeps the number, name, frequency and mode. The preview names every
other column that holds values.

- One line with an error stops the import. The preview lists every such line.
- An entry already in the list is never replaced. A channel whose number is in
  use is skipped, and the preview and the result count it. Tick it in the
  preview to add it under a free number.
- After the import the window says: "Added to the RigPlane list. The radio's own
  memory is not changed."
- With a radio connected, a mode the radio does not have is named with the number
  of its channels, and you choose the mode to use instead. `NFM` becomes `FM`,
  and `NAM` becomes `AM`, unless you choose another. Without a radio, every mode
  is kept as it is in the file.
- The list holds 99 channels. If the file has more, choose which to import.
- A file may have up to 1,000 channels and 2 MB. Control characters are refused.
