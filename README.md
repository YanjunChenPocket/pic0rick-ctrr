# pic0rick CTRR

**CTRR** means **common transmit, rotating receive**.

This repository is an experimental extension of the [pic0rick / un0rick ultrasound platform](https://un0rick.cc/pic0rick). The original pic0rick front-end is kept as the fixed transmit path, while the MAX14866 MUX is used only to rotate through eight receive channels.

The design goal is simple: avoid the strong TX-through-MUX coupling observed in earlier bidirectional MUX tests, while keeping a fast live viewer for line-scan and raw A-scan inspection.

## What This Version Does

- Uses one fixed TX piezo on the original pic0rick pulser path.
- Uses the MAX14866 MUX for RX1-RX8 receive selection only.
- Repeats RX1 -> RX8 continuously after each TX pulse.
- Streams packed 10-bit ADC data from the RP2040 to the Flask viewer.
- Displays a B-mode-like line scan across RX1-RX8.
- Clicks the `B-Mode` / `M-Mode` title to switch between line-scan display and rolling M-mode history.
- Displays eight compact A-scans below the B-mode image.
- Clicks any compact A-scan to show a larger selected A-scan.
- Records raw RX1-RX8 ADC data to CSV from the browser.
- Uses a 3 second delayed y-axis shrink on the selected A-scan to avoid scale flicker.

## Hardware Setup

Connect the fixed transmit piezo to the original pic0rick transmit/receive front-end.

Connect the receive array to the MUX receive inputs:

```text
RX1 -> MUX receive channel 1
RX2 -> MUX receive channel 2
RX3 -> MUX receive channel 3
RX4 -> MUX receive channel 4
RX5 -> MUX receive channel 5
RX6 -> MUX receive channel 6
RX7 -> MUX receive channel 7
RX8 -> MUX receive channel 8
```

In this CTRR mode, the firmware does not enable any MUX TX path. It only changes the selected RX channel.

## Scan Sequence

For each receive channel, the firmware performs:

1. Load the MUX mask for the next RX channel.
2. Wait for the configured MUX settling time.
3. Fire the normal pic0rick transmit pulse.
4. Apply the configured damping period on the original pulser path.
5. Acquire one ADC frame.
6. Pack the 10-bit ADC samples.
7. Move to the next RX channel.

One full scan contains eight receive paths:

```text
TX fixed -> RX1
TX fixed -> RX2
TX fixed -> RX3
TX fixed -> RX4
TX fixed -> RX5
TX fixed -> RX6
TX fixed -> RX7
TX fixed -> RX8
repeat
```

## Important Code Locations

Firmware command registration:

```text
firmware/main.c
```

The command is registered as:

```c
{"ctrr stream", adc_ctrr_stream}
```

CTRR firmware scan implementation:

```text
firmware/adc/adc.c
```

The key function is:

```c
void adc_ctrr_stream(const char *data)
```

The selected MUX channel is controlled with:

```c
uint16_t mux_mask = mux_rx_bit(rx);
max14866_write(mux_mask);
```

Live web viewer and CSV recording:

```text
serve_ctrr.py
```

The browser receives each binary frame from:

```text
/stream/latest.bin
```

The front-end recording logic is in:

```text
startRecording()
recordCycle()
stopRecording()
```

## Build Firmware

```bash
cd "/Users/chenyanjun/Workplace/myUniversity/UIUC/Project/2027-CHI Ultrasonic Sensor/Code/pic0rick_CTRR/firmware"
./build.sh
```

The generated RP2040 firmware is:

```text
firmware/pic0rick_ctrr_rp2040.uf2
```

## Flash Firmware

Put the Pico RP2040 into BOOTSEL mode, then copy the UF2 file:

```bash
cd "/Users/chenyanjun/Workplace/myUniversity/UIUC/Project/2027-CHI Ultrasonic Sensor/Code/pic0rick_CTRR"
cp firmware/pic0rick_ctrr_rp2040.uf2 /Volumes/RPI-RP2/
```

## Run The Viewer

Command-line start:

```bash
cd "/Users/chenyanjun/Workplace/myUniversity/UIUC/Project/2027-CHI Ultrasonic Sensor/Code/pic0rick_CTRR"
../.venv/bin/python serve_ctrr.py
```

Then open:

```text
http://127.0.0.1:5177/
```

For a no-hardware UI test:

```bash
../.venv/bin/python serve_ctrr.py --simulate
```

On macOS, you can also double-click:

```text
Start pic0rick CTRR.command
```

The launcher stops any old server on port `5177`, starts the CTRR server, and opens the browser.

## Live Viewer Controls

Current stable controls:

- `DAC gain`: receive gain / drive-related gain setting used by the board command.
- `pon ns`: pulse on time in nanoseconds.
- `poff ns`: pulse off time in nanoseconds.
- `damp ns`: damping time after the transmit pulse.
- `Samples`: fixed number of ADC samples per receive path.
- `MUX settle us`: delay after selecting the next MUX RX channel.
- `RX blank us`: optional RX blanking value passed to firmware.
- Frequency buttons: update `pon ns` and `poff ns` to match a half-period pulse estimate.

The `Record` button is disabled until `Live on` is active.

Click the top image title to switch display mode:

- `B-Mode`: RX1-RX8 are shown across the horizontal axis, with sample time/depth on the vertical axis.
- `M-Mode`: each RX section scrolls over time from left to right, with sample time/depth on the vertical axis.

## CSV Recording

1. Click `Folder` and select the output folder.
2. Click `Live off` to turn live scanning on.
3. Click `Record` to start recording.
4. Click `Record` again to stop and save.

The record button shows elapsed seconds while recording.

The saved CSV contains raw ADC values only:

```csv
sample_index,time_us,rx1_adc,rx2_adc,rx3_adc,rx4_adc,rx5_adc,rx6_adc,rx7_adc,rx8_adc
```

Each row is one ADC sample time. Each channel column is the raw ADC value for that receive path.

If the browser does not support folder selection, the CSV is downloaded when recording stops.

## Current Stable Test Defaults

- DAC gain: `300`
- pon ns: `250`
- poff ns: `250`
- damp ns: `30000`
- samples: `3000`
- sample window: `50 us`
- MUX settle: `8 us`
- RX blank: `0 us`

## Notes

This repository is focused on the CTRR experiment only. It intentionally does not include older two-channel, four-channel bidirectional, or TX-short experimental modes.
