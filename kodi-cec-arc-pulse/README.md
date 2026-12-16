# kodi-cec-arc-pulse

HDMI CEC + ARC daemon for Kodi on Rockchip RK3588 boards (vendor 6.1 kernel with the ARC patches).

- Owns the HDMI port's CEC adapter (`/dev/cecN`, exclusive) as Playback + Audio System.
- Does the HDMI ARC handshake with the TV, answers System Audio Mode, reports LPCM 2ch only.
- While ARC is up: loads a PulseAudio ARC source (`module-alsa-source`, S24_LE 48 kHz) + `module-loopback` to the speakers' sink; unloads them on ARC termination / TV standby.
- TV remote volume/mute keys drive only that loopback stream (cubic, like pavucontrol); the TV shows "<OSD name> +/-/mute".
- Mutes the loopback while Kodi is the TV's active source (the TV echoes Kodi's own audio back over ARC).
- Port auto-selection: the CEC adapter and the ARC ALSA card (`rockchiphdmi<N>ar`) of the one HDMI TX port with a sink connected.

Work in progress: the Kodi JSON-RPC side (TV wake/standby, remote keys) comes next.

## Run (development)

```
PYTHONPATH=src python3 -m kodi_cec_arc_pulse --list-ports
PYTHONPATH=src python3 -m kodi_cec_arc_pulse --dry-run   # claims the LAs, transmits nothing
uv run --group dev pytest
```

Never run `cec-follower` or broadcast System Audio Mode by hand next to it.

## Configuration (environment)

| Var | Default | Meaning |
|---|---|---|
| `KCAP_HDMI_PORT` | `auto` | `auto` / `0` / `1`: HDMI TX port |
| `KCAP_CEC_DEVICE` | | explicit `/dev/cecN` (overrides the port selection) |
| `KCAP_ARC_ALSA_CARD` | | explicit ALSA card id, eg. `rockchiphdmi1ar` |
| `KCAP_OSD_NAME` | `Kodi` | CEC OSD name (max 14 chars) |
| `KCAP_VENDOR_ID` | `0x000c03` | CEC vendor ID |
| `KCAP_CEC_VERSION` | `2.0` | `1.4` / `2.0` |
| `KCAP_TV_LA` | `0` | TV logical address |
| `KCAP_ENABLE_ARC` | `true` | Audio System LA + ARC |
| `KCAP_ENABLE_PLAYBACK` | `true` | Playback LA (Kodi duties) |
| `KCAP_VOLUME_STEP` | `2` | volume % per TV remote key press |
| `KCAP_VOLUME_INITIAL` | `50` | start volume |
| `KCAP_MUTE_WHEN_ACTIVE_SOURCE` | `true` | mute TV audio while Kodi is on screen (the TV echoes Kodi's audio back over ARC) |
| `KCAP_ENABLE_PULSE` | `true` | ARC source + loopback in PulseAudio |
| `KCAP_PULSE_SERVER` | `unix:/run/pulse/native` | PulseAudio server |
| `KCAP_ARC_SOURCE_NAME` | `tv_arc` | PA source name for the ARC capture |
| `KCAP_SINK` | default sink | PA sink for the TV audio |
| `KCAP_LOOPBACK_LATENCY_MS` | `60` | `module-loopback` latency |
| `KCAP_LOOPBACK_DELAY_MS` | `1000` | wait after ARC is initiated before loading |
| `KCAP_STATE_FILE` | `/run/kodi-cec-arc-pulse/state.json` | volume persistence (`""` = off) |
| `KCAP_INITIATE_ARC_ON_START` | `true` | start ARC at daemon start when the TV is already on |
| `KCAP_DRY_RUN` | `false` | claim LAs, log what would be sent, transmit nothing |
| `KCAP_LOG_LEVEL` | `INFO` | |
