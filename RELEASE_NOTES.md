# Stable Test Snapshot

Date: 2026-07-02

This snapshot is the current stable CTRR live-test version.

## Why This Version Is Important

Earlier 4-channel bidirectional MUX tests showed strong TX feedthrough and unstable ringing when TX and RX were both routed through the MUX. This CTRR version avoids that by keeping TX fixed on the original pic0rick pulser path and using the MUX only for receive-channel selection.

## Stable Viewer Features

- B-mode-like line scan across RX1-RX8.
- Clickable `B-Mode` / `M-Mode` title for switching between current line-scan view and rolling M-mode history.
- Eight compact A-scans aligned below the B-mode channel columns.
- Click-to-select enlarged A-scan.
- Selected A-scan y-axis can expand immediately but only shrinks after 3 seconds, reducing scale flicker.
- Folder picker for CSV output.
- Record button is enabled only when Live is on.
- Record button shows elapsed seconds and a slow red recording indicator.
- CSV output stores only raw ADC samples:

```csv
sample_index,time_us,rx1_adc,rx2_adc,rx3_adc,rx4_adc,rx5_adc,rx6_adc,rx7_adc,rx8_adc
```

## Stable Code Points

- Server and UI: `serve_ctrr.py`
- Firmware command: `firmware/main.c`
- CTRR acquisition loop: `firmware/adc/adc.c`
- MUX PIO helper: `firmware/max/max14866.pio`
- Built firmware: `firmware/pic0rick_ctrr_rp2040.uf2`
- macOS launcher: `Start pic0rick CTRR.command`

## Current Test Behavior

The page is stable enough for live testing and recording. The most useful workflow is:

1. Flash `firmware/pic0rick_ctrr_rp2040.uf2`.
2. Start the viewer.
3. Select the output folder.
4. Turn Live on.
5. Start Record.
6. Apply the test condition.
7. Stop Record to save CSV.

## Repository Scope

This repository is intended as a clean CTRR release. It excludes generated build folders, Python cache files, and older experimental modes.
