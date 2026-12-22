# Flydigi Vader 4 Pro protocol (2.4G dongle, firmware 6.9.3.3)

Reverse-engineered from Flydigi Space Station 4.2.0.9: the .NET service
(`Flydigi.ControllerSdk.dll`, `SpaceStationService.dll`), its Electron UI and
the `Xbox360Filter64.sys` / `XboxComm64.dll` driver pair. Everything below was
verified live except where marked *untested*.

## Transports

The SDK has three controller types; each prefixes commands with a lead byte.

| Mode | USB id | Type | Lead | Transport on Linux |
|---|---|---|---|---|
| D-input | `04b4:2412` | 2 | `0x05` (HID report id) | hidraw on the interface with usage page `0xFFA0` (MI_02) |
| X-input | `045e:028e` | 1 | `0xA5` | raw USB: interrupt OUT `0x05`, IN `0x81`, interface 0 |
| NewXInput | VID `0x37D7` | 3 | `0x06` | HID, newer devices only (not the Vader 4 Pro) |

Old-protocol commands are 15 bytes: `[lead, cmd, params…]`, zero padded
(hidraw writes are padded to 32). Timeout 500 ms, 3 retries in the SDK.

- **D-input is "firmware update mode"**: reads work, every config write is
  refused (start command answered with `ff ff … ef`). Space Station's UI also
  blocks editing in this mode.
- **X-input**: on Windows the filter driver sends the 15-byte buffer unchanged as
  an interrupt OUT URB (IOCTL `0xC07FE004` → `URB_FUNCTION_BULK_OR_INTERRUPT_TRANSFER`).
  On Linux: open `/dev/bus/usb/BBB/DDD`, `USBDEVFS_DISCONNECT` xpad from
  interface 0, claim it, use `USBDEVFS_BULK` on both endpoints, then release and
  `USBDEVFS_CONNECT`. Needs a udev `uaccess` rule for `045e:028e`.

## Replies

- D-input: 32-byte report `0x04`. Input reports start `04 fe`. Replies start
  `04 ff f0`; command echo at raw[15]. The SDK strips the report id, so its
  `data[i]` is `raw[i+1]` (echo at `data[14]`).
- X-input: 32-byte IN transfers. Normal input reports are `00 14 …` with
  `data[14] = 00`. Replies reuse that frame: `data[14] = a5`, ack id at
  `data[15]`, payload from `data[16]`. Bytes 27+ still belong to the input
  report (not reply data).

## Commands

### D-input (lead `05`)

| Cmd | Params | Ack (`data[14]`) | Reply |
|---|---|---|---|
| `EC` heartbeat | – | `EC` | `data[2]` device id (85 = Vader 4 Pro), `data[3]` profile, fw `data[9]`/`data[8]` nibbles |
| `EB` current profile | `A0` | `data[2..3] = aa ac` | `data[4]` profile |
| `E5` read lights | cfg | `E5` | multi: `data[2]` packet index, `data[4..13]` payload |
| `E6` write start | cfg, start, count | `E7` | refused in this mode |
| `33` write packet | 10 bytes, `A0`, n | `33` | refused in this mode |

### X-input (lead `A5`)

| Cmd | Params | Ack (`data[15]`) | Reply |
|---|---|---|---|
| `10` heartbeat | random byte | `10` | `[16]` device id, `[17..20]` MAC, fw `[22]`/`[21]` nibbles, `[23]` battery |
| `20` current profile | – | `20` | `[16]` profile |
| `26` read lights | cfg | `27` | multi: `[16]` packet index 0–49, `[17..26]` payload |
| `28` partial write start | start, count, `A0`, cfg | `28` | used by the UI's light editor |
| `2A` full write start | count, `A0`, cfg | `2A` | acked, but changes never applied in testing |
| `29` write packet | 10 bytes, `A0`, n | `29` | `[16]` = n+1, payload echoed; n is relative to the run start |
| `50 02` read config version | cfg | `50`, `[16]=02` | `[17] | [18]<<8` |
| `50 03` save to flash | version lo, hi | `50`, `[16]=03` | saves the **active** profile |

Quirks found live:

- `26` (read lights) **activates** that profile. Re-read the original one afterwards.
- Writes only change RAM; they are lost at power-off unless followed by `50 03`.
  Space Station sends a new random version (≠ current, 1–65535).
- The heartbeat's `[27]` (SDK's "current config id") is not reliable here; use `20`.
- Battery: 1–5 bars, 6 is a special state (probably charging), 0 hidden.
- Profiles 0–3.

## Light config (version 2.0, 500 bytes = 50 packets × 10)

| Offset | Field |
|---|---|
| 0, 1 | version (`00 02`; `[1] = 3` means V30, own parser, not implemented) |
| 2 | click feedback (1 in feedback mode) |
| 3, 4 | loop start / end frame |
| 5 | cycle time (UI "light time", 1–100) |
| 6 | brightness (0–100, stored as is) |
| 7 | LED count (5) |
| 8 | mode |
| 9–19 | `ff` filler |
| 20+ | LED groups: offset `20 + led*30 + frame*3`, RGB, 10 frames per LED |

Modes: 1 flow, 2 breath, 3 gradient, 4 feedback, 5 solid (ON), 6 off, 7 default.
How the service fills frames (`ControllerDataMapper.ConvertLedConfigToBean`):

- loop end: flow 5 (4 for device 91), breath `2n-1`, gradient `n-1`,
  feedback `n`, solid/off 0 (n = color count).
- solid: every frame = color 0.
- breath: even frames `2k` = color k, odd frames black.
- gradient / feedback / off: frame f = color f, rest black.
- breath and feedback light only LEDs 1, 2, 5; LEDs other than 1 are scaled ×0.8.
- flow: fixed table `LedConstants.FlowF4Std` (`FlowF4Acc` for device 91).
- UI color limits: breath 1–5, gradient 2–5, solid 1, feedback 1.

## Not decoded yet

Mapping, macros, sticks, triggers, motion and vibration configs have their own
read/write commands in the SDK (`ReadMappingConfig*`, `WriteMappingConfig*`,
`WriteMacroConfig*`, …), same start/packet/save pattern.
