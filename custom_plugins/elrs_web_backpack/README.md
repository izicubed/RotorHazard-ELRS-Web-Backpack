# RotorHazard ELRS Web Backpack

Pilot OSD over the ExpressLRS Backpack — **transmitted from the computer that
has RotorHazard open in a browser**, not from the timer.

The classic [VRxC_ELRS](https://github.com/i-am-grub/VRxC_ELRS) plugin plugs
the backpack ESP into the machine running RotorHazard. At most events that
machine is a Raspberry Pi sitting on the timing gate, while the pilots sit
tens of metres away in the pits — far enough that the OSD never reaches their
goggles.

This plugin keeps everything about that plugin except the last hop:

```
race event  ->  RotorHazard server  ->  socket.io  ->  browser
            ->  Web Serial  ->  USB  ->  ESP backpack  ->  goggles
```

The server still builds every MSP packet; the browser is a dumb pipe that
writes those bytes to the ESP on **its own** USB port and hands back whatever
the ESP answers. The transmitting radio therefore stands wherever the race
director stands.

## What it does

- **Staging** — event, class and heat name plus round number, and an
  "ARM NOW" prompt.
- **Race** — "GO!", the live lap number and/or position, lap or gap times
  after every gate pass, "FINISH LAP!" and "LAND NOW!".
- **Finish** — a "FINISHED!" prompt and, optionally, placement and the
  result that decided it (fastest lap, fastest consecutives, total time or
  lap count).
- **Every item is switchable** — each prompt (staging, start, finish, stop,
  pilot done) has its own on/off toggle, and so do the lap number, the
  position and the lap-result line, so pilots get exactly what you choose.
- **Announcements** — RotorHazard priority messages are relayed to the
  pilots of the current heat.
- **Race control from the radio** — the race director's DVR Rec switch can
  stage and stop races, with optional autosave on stop.
- **Cyrillic callsigns** — the HDZero font has no Cyrillic glyphs, so
  callsigns, heat, class and event names written in Cyrillic are
  transliterated (`ЯКУБ` → `YAKUB`) instead of coming out blank.
- **Several transmitters at once** — every browser that has a backpack open
  transmits the same data, and a backpack on the timer itself can be added
  alongside them for wider coverage.
- **Survives navigation** — once the serial port has been granted, the link
  re-opens by itself on every page load, so moving between the Run, Marshal
  and Settings pages does not interrupt the OSD.

## Requirements

- RotorHazard 4.x (RHAPI 1.3 or newer).
- A **desktop Chromium browser** — Chrome, Edge or Opera. Web Serial is not
  implemented in Firefox or Safari, and not on mobile.
- An ESP32/ESP8266 board flashed with **ExpressLRS Backpack firmware, target
  "RotorHazard" (timer backpack)**, connected to that computer by USB.

  A board that arrived with Espressif's AT firmware, MicroPython or anything
  else will show up as a serial port but never answer — the panel then says
  *"no MSP answer — check the firmware"*. Flash it with the
  [ExpressLRS Configurator](https://github.com/ExpressLRS/ExpressLRS-Configurator)
  or the [Web Flasher](https://expresslrs.github.io/web-flasher/): firmware
  *Backpack*, category *RotorHazard*, your board, and set a **binding
  phrase**.

### Web Serial needs a secure context

Browsers only offer `navigator.serial` to pages in a *secure context*.
RotorHazard is served over plain HTTP, so on `http://<timer-ip>:5000` the API
is missing and the panel explains this. Two ways out:

1. **Allow the origin** (simplest). Open
   `chrome://flags/#unsafely-treat-insecure-origin-as-secure`, add
   `http://<timer-ip>:5000`, set the flag to **Enabled** and relaunch Chrome.
   Do this once per operator PC.
2. **Reach the timer through a tunnel**, so the page is served from
   `localhost`, which is always a secure context:

   ```bash
   ssh -N -L 5000:localhost:5000 pi@<timer-ip>
   ```

   then open `http://localhost:5000`.

## Installation

Copy `custom_plugins/elrs_web_backpack` into the `plugins` directory of your
RotorHazard data folder (`~/rh-data/plugins/` on a standard Raspberry Pi
install) and restart the server.

If VRxC_ELRS is installed, **remove it first**: both register a VRx
controller and both read the same pilot attributes, so the two would send
duplicated OSD data. The pilot attributes are deliberately the same names, so
bind phrases already entered for VRxC_ELRS keep working.

## Setting up

1. **Per pilot** (Settings → Pilots): tick *Enable ELRS OSD* and, if the
   pilot's goggles use their own phrase, fill in *ELRS BP Bind Phrase*. With
   the field empty the pilot's callsign is used as the phrase.
2. **Settings → ELRS Backpack Transmitter**: press **Connect backpack…**,
   pick the ESP's serial port in the browser prompt. The lamp turns green and
   the firmware version appears.
3. Press **Start Backpack Bind** and bind the race director's transmitter, if
   you want race control from the radio.
4. Press **Radio check to heat** — every pilot of the current heat should see
   `RADIO CHECK` for a few seconds. This is the quickest way to prove the
   radio on your desk reaches the pits.

Give the transmitter a name (*Transmitter name*) if more than one PC will
carry the OSD; the name is what the other operators see.

### Settings

**ELRS Backpack Transmitter**

| Setting | Meaning |
| --- | --- |
| Transmit from the browser | Use the backpack on the PC that has RotorHazard open. This is the point of the plugin. |
| Also transmit from the server | Additionally use a backpack plugged into the timer itself. |
| Server serial port | Port to try first for that backpack, e.g. `/dev/ttyUSB0`. Empty probes every port. |
| Start / Stop Race from Transmitter | Allow the race director's DVR Rec switch to stage and stop races. |
| Autosave on stop | Save the race when it is stopped from the radio. |

**ELRS Backpack Notifications** — which race events prompt the pilots. Each
prompt has its own on/off switch and its own text, so you can send only the
ones you want.

| Setting | Prompt | Default |
| --- | --- | --- |
| Notify on Staging | `w ARM NOW x` when a race is staged | on |
| Notify on Race Start | `w   GO!   x` when the race starts | on |
| Notify on Race Finish | `w FINISH LAP! x` when the race time runs out | on |
| Notify on Race Stop | `w  LAND NOW!  x` when a race is stopped | on |
| Notify Pilot on Finishing | `w FINISHED! x` when that pilot is done | on |

Each prompt also has an uptime (in decaseconds) after which it is wiped, plus
the uptime for RotorHazard priority messages relayed to the pilots.

Switching a prompt off suppresses only the text. The OSD is still cleared at
staging, at the start and when a pilot finishes — a screen that stops showing
stale data is not a notification.

**ELRS Backpack OSD** — the live race data on the pilot's screen.

| Setting | Meaning | Default |
| --- | --- | --- |
| Show Lap Number | `LAP: 3` after every gate pass | on |
| Show Position | `POSN: 2` after every gate pass | off |
| Lap Result Line | after a gate pass show the *lap time* just flown, the *gap* to the pilot ahead, or *nothing* | lap time |
| Show Post-Race Results | placement and the deciding result when a pilot finishes | off |
| Show Event / Class / Heat Name, Show Round Number | name lines drawn on staging | off |

Lap number and position share one row and combine: with both on the line
reads `POSN: 2 | LAP: 3`, with one on it reads just that part, with both off
the row is left alone entirely.

The panel also holds the row each element is drawn on (0–17) and the OSD
width used for centring (50 on HDZero goggles).

In the stock messages **lowercase letters are symbols**, not letters: `x` and
`w` draw the decorative brackets in the HDZero font. Keep real text
uppercase.

## How the link behaves

- Packets are coalesced: a burst of OSD writes (clear, one per row, display)
  travels as one socket message rather than a dozen.
- Every browser holding a port pings the server twice a second. A
  transmitter that stops pinging is dropped after 7 s and the OSD stops
  being queued for it, so a closed laptop lid cannot stall the plugin.
- Opening the port deliberately leaves DTR and RTS deasserted, so it does
  not reboot the ESP. If the device does not answer the version request, the
  plugin pulses a reset and asks again.
- Race events are still timed by the server, so a browser tab that the OS
  throttles in the background does not shift any timing.

## Credits

Derived from [VRxC_ELRS](https://github.com/i-am-grub/VRxC_ELRS) by
Bryce "GRUBBY" Gruber, GPL-3.0 — the MSP framing, the OSD layout and the
message set come from there. Licensed GPL-3.0, see [LICENSE](LICENSE).
