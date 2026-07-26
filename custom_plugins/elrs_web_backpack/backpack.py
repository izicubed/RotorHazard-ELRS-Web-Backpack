"""
The VRx controller: turns RotorHazard race events into ExpressLRS
backpack OSD packets.

The OSD layout and message set follow the VRxC_ELRS plugin by
Bryce "GRUBBY" Gruber (https://github.com/i-am-grub/VRxC_ELRS), GPL-3.0.
What differs here is where the packets go: they are handed to a transport
hub, whose main member is the browser link, so the radio that reaches the
pilots is the one plugged into the operator's PC.
"""

import hashlib
import logging
from typing import Optional

import gevent
import gevent.lock
from gevent.queue import Queue
from RHRace import RaceStatus, WinCondition
from VRxControl import VRxController

from .msp import MSPPacket, MSPPacketType, MSPTypes, build_packet
from .transports import BrowserTransport, SerialTransport, TransportHub

logger = logging.getLogger(__name__)

#: how many characters fit on one HDZero OSD row
DEFAULT_OSD_COLS = 50
#: highest usable OSD row
MAX_OSD_ROW = 17

#: Cyrillic -> Latin, uppercase only: in the HDZero font the lowercase
#: ASCII range holds symbols rather than letters, which is why the stock
#: messages use "x" and "w" as decorative brackets. Anything outside ASCII
#: has no glyph at all and would be dropped by the goggles, so callsigns
#: written in Cyrillic are transliterated instead.
TRANSLITERATION = {
    "А": "A", "Б": "B", "В": "V", "Г": "G", "Ґ": "G", "Д": "D", "Е": "E",
    "Ё": "E", "Є": "YE", "Ж": "ZH", "З": "Z", "И": "I", "І": "I", "Ї": "YI",
    "Й": "Y", "К": "K", "Л": "L", "М": "M", "Н": "N", "О": "O", "П": "P",
    "Р": "R", "С": "S", "Т": "T", "У": "U", "Ў": "U", "Ф": "F", "Х": "KH",
    "Ц": "TS", "Ч": "CH", "Ш": "SH", "Щ": "SCH", "Ъ": "", "Ы": "Y", "Ь": "",
    "Э": "E", "Ю": "YU", "Я": "YA",
}


class ELRSWebBackpack(VRxController):
    """
    Sends pilot OSD data over an ExpressLRS backpack reached through the
    operator's browser.
    """

    def __init__(self, name: str, label: str, rhapi) -> None:
        super().__init__(name, label)
        self._rhapi = rhapi

        self._receive_queue: Queue = Queue(maxsize=200)
        self._queue_lock = gevent.lock.RLock()

        self.browser = BrowserTransport(
            rhapi, self._receive_queue, on_state_change=self._on_link_change
        )
        self.serial = SerialTransport(
            rhapi, self._receive_queue, on_state_change=self._on_link_change
        )
        self._hub = TransportHub()

        # let browsers see the server transmitter too: they must not try to
        # open a port the server is already holding
        self.browser.extra_state = self._server_state

        self._version: Optional[str] = None

    #
    # Options
    #

    def _opt(self, name: str, default: str = "") -> str:
        value = self._rhapi.db.option(name)
        if value is False or value is None or value == "":
            return default
        return str(value)

    def _int_opt(self, name: str, default: int = 0) -> int:
        try:
            return int(self._rhapi.db.option(name))
        except (TypeError, ValueError):
            return default

    def _flag(self, name: str, default: bool = False) -> bool:
        value = self._rhapi.db.option(name)
        if value is False or value is None or value == "":
            return default
        return str(value) == "1"

    def _row(self, name: str, default: int) -> int:
        return max(0, min(MAX_OSD_ROW, self._int_opt(name, default)))

    def _uptime(self, name: str, default: int) -> float:
        """
        Reads a message uptime option, stored in decaseconds
        """
        return max(0, self._int_opt(name, default)) * 0.1

    @property
    def _osd_cols(self) -> int:
        return max(20, min(80, self._int_opt("ewb_osd_cols", DEFAULT_OSD_COLS)))

    #
    # Plugin wiring
    #

    def register_handlers(self, args) -> None:
        """
        Registers this controller with RotorHazard's VRx manager
        """
        args["register_fn"](self)

    def on_startup(self, *_) -> None:
        """
        Brings up the enabled transports and the receive loop
        """
        gevent.spawn(self._receive_loop)
        self.apply_transport_options()

    def on_shutdown(self, *_) -> None:
        self.browser.stop()
        self.serial.stop()
        self._hub.transports.clear()

    def apply_transport_options(self, *_) -> None:
        """
        Starts or stops transports to match the current settings
        """
        want_browser = self._flag("ewb_browser_tx", True)
        want_serial = self._flag("ewb_server_tx", False)

        if want_browser and not self.browser.enabled:
            self.browser.start()
            self._hub.add(self.browser)
        elif not want_browser and self.browser.enabled:
            self._hub.remove(self.browser)
            self.browser.stop()

        if want_serial and not self.serial.connected:
            self._hub.add(self.serial)
            if self.serial.start(self._opt("ewb_serial_port")):
                self.request_version()
            else:
                self._hub.remove(self.serial)
                self._notify("No backpack found on the server's serial ports")
        elif not want_serial and self.serial.connected:
            self._hub.remove(self.serial)
            self.serial.stop()

    def connect_serial(self, *_) -> None:
        """
        Quick button: (re)open the backpack on the server's serial port
        """
        if self.serial.connected:
            self._notify("Server serial backpack already connected")
            return

        self._hub.add(self.serial)
        if self.serial.start(self._opt("ewb_serial_port")):
            self._notify(f"Backpack connected on {self.serial.describe()}")
            self.request_version()
        else:
            self._hub.remove(self.serial)
            self._notify("No backpack found on the server's serial ports")

    def disconnect_serial(self, *_) -> None:
        """
        Quick button: release the backpack on the server's serial port
        """
        if not self.serial.connected:
            self._notify("Server serial backpack not connected")
            return

        self._hub.remove(self.serial)
        self.serial.stop()
        self._notify("Server serial backpack disconnected")

    @property
    def link_ready(self) -> bool:
        """
        True while at least one transmitter can carry packets
        """
        return self._hub.connected

    def _server_state(self) -> dict:
        """
        The server-serial half of the state snapshot sent to browsers
        """
        return {
            "server": {
                "connected": self.serial.connected,
                "port": self.serial.describe() if self.serial.connected else "",
                "version": self._version,
            }
        }

    def _on_link_change(self) -> None:
        logger.info("Backpack transmitters: %s", self._hub.describe())
        self.browser.broadcast_state()

    def _notify(self, message: str) -> None:
        try:
            self._rhapi.ui.message_notify(self._rhapi.language.__(message))
        except Exception:
            logger.exception("Failed to emit UI message")

    #
    # Incoming packets
    #

    def _receive_loop(self) -> None:
        """
        Handles packets the backpack sends back to us
        """
        while True:
            try:
                packet: MSPPacket = self._receive_queue.get()
            except Exception:
                logger.exception("Backpack receive loop error")
                gevent.sleep(0.5)
                continue

            try:
                self._handle_packet(packet)
            except Exception:
                logger.exception("Failed to handle backpack packet")

    def _handle_packet(self, packet: MSPPacket) -> None:
        function_ = packet.function

        if packet.type_ == MSPPacketType.RESPONSE:
            if function_ == MSPTypes.MSP_ELRS_GET_BACKPACK_VERSION:
                version = bytes(i for i in packet.payload if i != 0).decode(
                    "utf-8", "replace"
                )
                # the probe retries the version request, so identical answers
                # arrive in bursts -- announce only news
                changed = version != self._version
                self._version = version
                self.browser.set_client_version(version)
                logger.info("Backpack firmware version: %s", version)
                if changed:
                    self._notify(f"Backpack firmware version: {version}")
                self.browser.broadcast_state()

        elif packet.type_ == MSPPacketType.COMMAND:
            if function_ == MSPTypes.MSP_ELRS_BACKPACK_SET_RECORDING_STATE:
                itr = packet.iterate_payload()
                value = next(itr, None)
                if value == 0x00:
                    self.stop_race()
                elif value == 0x01:
                    self.start_race()

    #
    # Race control from the race director's transmitter
    #

    def start_race(self) -> None:
        """
        Stages a race, if remote start is allowed
        """
        if not self._flag("ewb_race_start"):
            return
        if self._rhapi.race.status == RaceStatus.READY:
            self._rhapi.race.stage({"start_time_s": 10})

    def stop_race(self) -> None:
        """
        Stops (and optionally saves) a race, if remote stop is allowed
        """
        if not self._flag("ewb_race_stop"):
            return
        if self._rhapi.race.status in (RaceStatus.STAGING, RaceStatus.RACING):
            if self._flag("ewb_autosave_on_stop"):
                self._rhapi.race.save()
            else:
                self._rhapi.race.stop()

    #
    # Packet building
    #

    def hash_phrase(self, bindphrase: str) -> bytearray:
        """
        Hashes a bind phrase into a backpack UID

        :param bindphrase: The phrase to hash
        :return: The six byte UID
        """
        digest = hashlib.md5(
            f'-DMY_BINDING_PHRASE="{bindphrase}"'.encode()
        ).digest()[0:6]

        uid = bytearray(digest)
        if (uid[0] % 2) == 1:
            uid[0] -= 0x01

        return uid

    def get_pilot_uid(self, pilot_id: int) -> bytearray:
        """
        The UID of a pilot's goggles. Falls back to the callsign when no
        bind phrase is stored on the pilot.

        :param pilot_id: The pilot id
        :return: The pilot's UID
        """
        assert pilot_id > 0, "Cannot generate a backpack uid for an invalid pilot"

        bindphrase = self._rhapi.db.pilot_attribute_value(pilot_id, "comm_elrs")
        if bindphrase:
            return self.hash_phrase(bindphrase)

        pilot = self._rhapi.db.pilot_by_id(pilot_id)
        assert pilot is not None, "Pilot not in database"
        return self.hash_phrase(pilot.callsign)

    def sanitize(self, text: str) -> str:
        """
        Makes a string safe for the goggles' character set

        :param text: The text to convert
        :return: An ASCII-only string
        """
        out = []
        for char in str(text):
            if ord(char) < 0x80:
                out.append(char)
                continue

            replacement = TRANSLITERATION.get(char.upper())
            if replacement is None:
                out.append("?")
            else:
                out.append(replacement)

        return "".join(out)

    def center_osd(self, len_: int) -> int:
        """
        The column that centres a string of the given length

        :param len_: The length of the string
        :return: The starting column
        """
        return max(self._osd_cols // 2 - len_ // 2, 0)

    def send_msp(self, packet: MSPPacket) -> None:
        """
        Hands a packet to every active transport

        :param packet: The packet to send
        """
        self._hub.send(packet)

    def set_send_uid(self, address: bytes) -> None:
        """
        Directs following packets at one pair of goggles

        :param address: The recipient's UID
        """
        payload = bytearray((0x01,))
        payload += address
        self.send_msp(build_packet(MSPTypes.MSP_ELRS_SET_SEND_UID, payload))

    def reset_send_uid(self) -> None:
        """
        Returns the recipient to the system default
        """
        self.send_msp(build_packet(MSPTypes.MSP_ELRS_SET_SEND_UID, (0x00,)))

    def send_clear_osd(self) -> None:
        """
        Clears the whole OSD buffer
        """
        self.send_msp(build_packet(MSPTypes.MSP_ELRS_SET_OSD, (0x02,)))

    def send_osd_text(self, row: int, col: int, text: str) -> None:
        """
        Writes text into the OSD buffer. Nothing appears in the goggles
        until :meth:`send_display_osd` is called.

        :param row: The row to write on
        :param col: The column the text starts at
        :param text: The text to write
        """
        row = max(0, min(MAX_OSD_ROW, int(row)))
        col = max(0, int(col))
        cols = self._osd_cols

        payload = bytearray((0x03, row, col, 0))
        for char in self.sanitize(text)[: max(0, cols - col)]:
            payload.append(ord(char) & 0xFF)

        self.send_msp(build_packet(MSPTypes.MSP_ELRS_SET_OSD, payload))

    def send_clear_osd_row(self, row: int) -> None:
        """
        Blanks one row of the OSD buffer

        :param row: The row to blank
        """
        row = max(0, min(MAX_OSD_ROW, int(row)))
        payload = bytearray((0x03, row, 0, 0))
        payload += bytes(self._osd_cols)
        self.send_msp(build_packet(MSPTypes.MSP_ELRS_SET_OSD, payload))

    def send_display_osd(self) -> None:
        """
        Tells the goggles to show the buffered text
        """
        self.send_msp(build_packet(MSPTypes.MSP_ELRS_SET_OSD, (0x04,)))

    def request_version(self, *_) -> None:
        """
        Asks the backpack for its firmware version
        """
        self.send_msp(build_packet(MSPTypes.MSP_ELRS_GET_BACKPACK_VERSION))

    def activate_bind(self, *_) -> None:
        """
        Puts the backpack into bind mode
        """
        self._notify("Activating the backpack's bind mode...")
        self.send_msp(
            build_packet(MSPTypes.MSP_ELRS_BACKPACK_SET_MODE, (ord("B"),))
        )

    def activate_wifi(self, *_) -> None:
        """
        Puts the backpack into wifi mode
        """
        self._notify("Turning on the backpack's wifi...")
        self.send_msp(
            build_packet(MSPTypes.MSP_ELRS_BACKPACK_SET_MODE, (ord("W"),))
        )

    #
    # Field tests
    #

    def test_bind_osd(self, *_) -> None:
        """
        Walks a banner down every OSD row of the goggles bound to this
        backpack, so reception can be checked from the pilot's seat.
        """
        if not self.link_ready:
            self._notify("No backpack transmitter is connected")
            return

        def test():
            text = "ROTORHAZARD"
            with self._queue_lock:
                for row in range(MAX_OSD_ROW + 1):
                    self.send_clear_osd()
                    self.send_osd_text(row, self.center_osd(len(text)), text)
                    self.send_display_osd()

                    gevent.sleep(0.5)

                    self.send_clear_osd_row(row)
                    self.send_display_osd()

                gevent.sleep(1)
                self.send_clear_osd()
                self.send_display_osd()

        gevent.spawn(test)

    def test_pilot_osd(self, *_) -> None:
        """
        Shows a short banner to every pilot of the current heat, which is
        the quickest way to prove the operator's PC reaches the field.
        """
        if not self.link_ready:
            self._notify("No backpack transmitter is connected")
            return

        message = "x RADIO CHECK w"
        row = self._row("ewb_announcement_row", 3)

        def check(pilot_id: int):
            uid = self.get_pilot_uid(pilot_id)
            with self._queue_lock:
                self.set_send_uid(uid)
                self.send_osd_text(row, self.center_osd(len(message)), message)
                self.send_display_osd()
                self.reset_send_uid()

            gevent.sleep(4)

            with self._queue_lock:
                self.set_send_uid(uid)
                self.send_clear_osd_row(row)
                self.send_display_osd()
                self.reset_send_uid()

        if not self._for_active_pilots(check):
            self._notify(
                "No pilot in the current heat has the ELRS OSD enabled"
            )

    #
    # Pilot helpers
    #

    def _pilot_enabled(self, pilot_id: int) -> bool:
        return self._rhapi.db.pilot_attribute_value(pilot_id, "elrs_active") == "1"

    def _for_active_pilots(self, fn, skip_finished: bool = False) -> int:
        """
        Runs ``fn(pilot_id)`` in its own greenlet for each pilot of the
        current heat that has the ELRS OSD enabled.

        :param fn: The function to run
        :param skip_finished: Leave out pilots that already finished
        :return: How many pilots were addressed
        """
        seat_pilots = self._rhapi.race.pilots
        seats_finished = self._rhapi.race.seats_finished
        count = 0

        for seat, pilot_id in seat_pilots.items():
            if not pilot_id or not self._pilot_enabled(pilot_id):
                continue
            if skip_finished and seats_finished.get(seat):
                continue
            gevent.spawn(fn, pilot_id)
            count += 1

        return count

    def pilot_alter(self, args: dict) -> None:
        """
        Logs a pilot's UID after an edit, so bind phrases can be checked
        """
        pilot_id = args.get("pilot_id")
        if not pilot_id:
            return

        try:
            uid = self.get_pilot_uid(pilot_id)
        except AssertionError:
            return

        logger.info(
            "Pilot %s's UID set to %s", pilot_id, ".".join(str(b) for b in uid)
        )

    #
    # Race events
    #

    def onRaceStage(self, args) -> None:
        if not self.link_ready:
            return

        lines = []

        heat_data = self._rhapi.db.heat_by_id(args.get("heat_id"))
        heat_name = heat_data.display_name if heat_data else None
        class_id = heat_data.class_id if heat_data else None
        round_num = (
            self._rhapi.db.heat_max_round(args["heat_id"]) + 1 if heat_data else None
        )

        class_name = None
        if class_id:
            raceclass = self._rhapi.db.raceclass_by_id(class_id)
            class_name = raceclass.display_name if raceclass else None

        event_name = self._rhapi.db.option("eventName")

        if self._flag("ewb_event_name") and event_name:
            lines.append((self._row("ewb_eventname_row", 0), f"x {event_name.upper()} w"))

        if self._flag("ewb_class_name") and class_name:
            lines.append((self._row("ewb_classname_row", 1), f"x {class_name.upper()} w"))

        if self._flag("ewb_heat_name") and heat_name:
            if self._flag("ewb_round_num") and round_num:
                round_trans = self._rhapi.__("Round")
                heat_message = (
                    f"x {heat_name.upper()} | {round_trans.upper()} {round_num} w"
                )
            else:
                heat_message = f"x {heat_name.upper()} w"
            lines.append((self._row("ewb_heatname_row", 2), heat_message))

        if self._flag("ewb_notify_stage", True):
            stage_message = self._opt("ewb_racestage_message", "w ARM NOW x")
            lines.append((self._row("ewb_status_row", 5), stage_message))

        def arm(pilot_id: int):
            uid = self.get_pilot_uid(pilot_id)
            with self._queue_lock:
                self.set_send_uid(uid)
                self.send_clear_osd()

                for row, text in lines:
                    self.send_osd_text(row, self.center_osd(len(text)), text)

                self.send_display_osd()
                self.reset_send_uid()

        self._for_active_pilots(arm)

    def onRaceStart(self, *_) -> None:
        if not self.link_ready:
            return

        message = self._opt("ewb_racestart_message", "w   GO!   x")
        row = self._row("ewb_status_row", 5)
        uptime = self._uptime("ewb_racestart_uptime", 5)
        notify = self._flag("ewb_notify_start", True)

        def start(pilot_id: int):
            uid = self.get_pilot_uid(pilot_id)

            with self._queue_lock:
                self.set_send_uid(uid)
                # the staging screen goes away even when the start prompt
                # itself is switched off
                self.send_clear_osd()
                if notify:
                    self.send_osd_text(row, self.center_osd(len(message)), message)
                self.send_display_osd()
                self.reset_send_uid()

            if not notify:
                return

            gevent.sleep(uptime)

            with self._queue_lock:
                self.set_send_uid(uid)
                self.send_clear_osd_row(row)
                self.send_display_osd()
                self.reset_send_uid()

        self._for_active_pilots(start)

    def onRaceFinish(self, *_) -> None:
        if not self.link_ready or not self._flag("ewb_notify_finish", True):
            return

        message = self._opt("ewb_racefinish_message", "w FINISH LAP! x")
        row = self._row("ewb_status_row", 5)
        uptime = self._uptime("ewb_finish_uptime", 20)

        def finish(pilot_id: int):
            uid = self.get_pilot_uid(pilot_id)

            with self._queue_lock:
                self.set_send_uid(uid)
                self.send_clear_osd_row(row)
                self.send_osd_text(row, self.center_osd(len(message)), message)
                self.send_display_osd()
                self.reset_send_uid()

            gevent.sleep(uptime)

            with self._queue_lock:
                self.set_send_uid(uid)
                self.send_clear_osd_row(row)
                self.send_display_osd()
                self.reset_send_uid()

        self._for_active_pilots(finish, skip_finished=True)

    def onRaceStop(self, *_) -> None:
        if not self.link_ready or not self._flag("ewb_notify_stop", True):
            return

        message = self._opt("ewb_racestop_message", "w  LAND NOW!  x")
        row = self._row("ewb_status_row", 5)

        def land(pilot_id: int):
            uid = self.get_pilot_uid(pilot_id)
            with self._queue_lock:
                self.set_send_uid(uid)
                self.send_osd_text(row, self.center_osd(len(message)), message)
                self.send_display_osd()
                self.reset_send_uid()

        self._for_active_pilots(land, skip_finished=True)

    def onRaceLapRecorded(self, args: dict) -> None:
        if not self.link_ready:
            return

        lap_row = self._row("ewb_currentlap_row", 0)
        results_row = self._row("ewb_lapresults_row", 15)
        results_uptime = self._uptime("ewb_results_uptime", 40)
        show_lap = self._flag("ewb_show_lap", True)
        show_position = self._flag("ewb_show_position", False)
        results_mode = self._opt("ewb_lapresults_mode", "lap")

        def update_pos(result: dict):
            parts = []
            if show_position:
                parts.append(f"POSN: {str(result['position']).upper()}")
            if show_lap:
                parts.append(f"LAP: {result['laps'] + 1}")
            message = " | ".join(parts)

            uid = self.get_pilot_uid(result["pilot_id"])
            with self._queue_lock:
                self.set_send_uid(uid)
                self.send_clear_osd_row(lap_row)
                self.send_osd_text(lap_row, self.center_osd(len(message)), message)
                self.send_display_osd()
                self.reset_send_uid()

        def lap_results(result: dict, gap_info):
            message = self._format_lap_result(gap_info, results_mode)
            if not message:
                return

            uid = self.get_pilot_uid(result["pilot_id"])
            with self._queue_lock:
                self.set_send_uid(uid)
                self.send_osd_text(
                    results_row, self.center_osd(len(message)), message
                )
                self.send_display_osd()
                self.reset_send_uid()

            gevent.sleep(results_uptime)

            with self._queue_lock:
                self.set_send_uid(uid)
                self.send_clear_osd_row(results_row)
                self.send_display_osd()
                self.reset_send_uid()

        seats_finished = self._rhapi.race.seats_finished
        finished = {}
        for seat, pilot_id in self._rhapi.race.pilots.items():
            if pilot_id:
                finished[pilot_id] = bool(seats_finished.get(seat))

        for result in args["results"]["by_race_time"]:
            pilot_id = result["pilot_id"]
            if not self._pilot_enabled(pilot_id) or finished.get(pilot_id):
                continue

            if show_lap or show_position:
                gevent.spawn(update_pos, result)

            if (
                results_mode != "off"
                and pilot_id == args.get("pilot_id")
                and result["laps"] > 0
            ):
                gevent.spawn(lap_results, result, args["gap_info"])

    def _format_lap_result(self, gap_info, mode: str) -> str:
        """
        Builds the line shown after a gate pass

        :param gap_info: RotorHazard's gap information
        :param mode: ``lap`` for lap times, ``gap`` for gaps to other pilots,
            anything else for nothing at all
        :return: The line to display, empty when there is nothing to say
        """
        if mode not in ("lap", "gap"):
            return ""

        fmt = self._rhapi.utils.format_split_time_to_str
        leader_message = self._opt("ewb_leader_message", "RACE LEADER")
        win_condition = gap_info.race.win_condition

        if mode == "lap":
            # lap times
            if win_condition == WinCondition.FASTEST_CONSECUTIVE:
                return (
                    f"x {fmt(gap_info.current.last_lap_time, '{m}:{s}.{d}')} | "
                    f"{gap_info.current.consecutives_base}/"
                    f"{fmt(gap_info.current.consecutives, '{m}:{s}.{d}')} w"
                )
            if win_condition == WinCondition.FASTEST_LAP and gap_info.current.is_best:
                return f"x BEST LAP | {fmt(gap_info.current.last_lap_time, '{m}:{s}.{d}')} w"
            return (
                f"x {fmt(gap_info.current.last_lap_time, '{m}:{s}.{d}')} | "
                f"{fmt(gap_info.current.total_time_laps, '{m}:{s}.{d}')} w"
            )

        # gap times
        if win_condition == WinCondition.FASTEST_CONSECUTIVE:
            return (
                f"x {fmt(gap_info.current.last_lap_time, '{m}:{s}.{d}')} | "
                f"{gap_info.current.consecutives_base}/"
                f"{fmt(gap_info.current.consecutives, '{m}:{s}.{d}')} w"
            )

        if win_condition == WinCondition.FASTEST_LAP:
            if gap_info.next_rank.diff_time:
                return (
                    f"x {str.upper(gap_info.next_rank.callsign)} | "
                    f"+{fmt(gap_info.next_rank.diff_time, '{m}:{s}.{d}')} w"
                )
            if gap_info.current.is_best_lap and gap_info.current.lap_number:
                return (
                    f"x {leader_message} | "
                    f"{fmt(gap_info.current.last_lap_time, '{m}:{s}.{d}')} w"
                )
            if gap_info.current.lap_number:
                return (
                    f"x {str.upper(gap_info.first_rank.callsign)} | "
                    f"+{fmt(gap_info.first_rank.diff_time, '{m}:{s}.{d}')} w"
                )
            return ""

        if gap_info.next_rank.diff_time:
            return (
                f"x {str.upper(gap_info.next_rank.callsign)} | "
                f"+{fmt(gap_info.next_rank.diff_time, '{m}:{s}.{d}')} w"
            )
        if gap_info.current.lap_number:
            return (
                f"x {leader_message} | "
                f"{fmt(gap_info.current.last_lap_time, '{m}:{s}.{d}')} w"
            )
        return ""

    def onRacePilotDone(self, args: dict) -> None:
        if not self.link_ready:
            return

        pilot_id = args.get("pilot_id")
        if not pilot_id or not self._pilot_enabled(pilot_id):
            return

        results = args["results"]
        leaderboard = results[results["meta"]["primary_leaderboard"]]
        win_condition = results["meta"]["win_condition"]

        for result in leaderboard:
            if result["pilot_id"] == pilot_id:
                gevent.spawn(self._pilot_done, result, win_condition)
                break

    def _pilot_done(self, result: dict, win_condition) -> None:
        pilot_id = result["pilot_id"]
        message = self._opt("ewb_pilotdone_message", "w FINISHED! x")
        status_row = self._row("ewb_status_row", 5)
        lap_row = self._row("ewb_currentlap_row", 0)
        results_row = self._row("ewb_results_row", 13)
        uptime = self._uptime("ewb_finish_uptime", 20)

        notify = self._flag("ewb_notify_done", True)

        uid = self.get_pilot_uid(pilot_id)
        with self._queue_lock:
            self.set_send_uid(uid)
            # the live lap counter is stale the moment a pilot is done, so it
            # goes away whether or not the prompt itself is enabled
            self.send_clear_osd_row(lap_row)
            self.send_clear_osd_row(status_row)
            if notify:
                self.send_osd_text(status_row, self.center_osd(len(message)), message)

            if self._flag("ewb_results_mode"):
                placement = f"PLACEMENT: {result['position']}"
                self.send_osd_text(
                    results_row, self.center_osd(len(placement)), placement
                )

                if win_condition == WinCondition.FASTEST_CONSECUTIVE:
                    win_message = (
                        f"FASTEST {result['consecutives_base']} CONSEC: "
                        f"{result['consecutives']}"
                    )
                elif win_condition == WinCondition.FASTEST_LAP:
                    win_message = f"FASTEST LAP: {result['fastest_lap']}"
                elif win_condition == WinCondition.FIRST_TO_LAP_X:
                    win_message = f"TOTAL TIME: {result['total_time']}"
                else:
                    win_message = f"LAPS COMPLETED: {result['laps']}"

                self.send_osd_text(
                    min(results_row + 1, MAX_OSD_ROW),
                    self.center_osd(len(win_message)),
                    win_message,
                )

            self.send_display_osd()
            self.reset_send_uid()

        if not notify:
            return

        gevent.sleep(uptime)

        with self._queue_lock:
            self.set_send_uid(uid)
            self.send_clear_osd_row(status_row)
            self.send_display_osd()
            self.reset_send_uid()

    def onLapDelete(self, *_) -> None:
        if not self.link_ready or not self._flag("ewb_results_mode"):
            return
        self._clear_all()

    def onLapsClear(self, *_) -> None:
        if not self.link_ready:
            return
        self._clear_all()

    def _clear_all(self) -> None:
        def clear(pilot_id: int):
            uid = self.get_pilot_uid(pilot_id)
            with self._queue_lock:
                self.set_send_uid(uid)
                self.send_clear_osd()
                self.send_display_osd()
                self.reset_send_uid()

        self._for_active_pilots(clear)

    def onSendMessage(self, args: Optional[dict] = None) -> None:
        """
        Relays a priority message to the pilots of the current heat
        """
        if not self.link_ready or not args or not args.get("message"):
            return

        text = f"x {str(args['message']).upper()} w"
        row = self._row("ewb_announcement_row", 3)
        uptime = self._uptime("ewb_announcement_uptime", 50)

        def notify(pilot_id: int):
            uid = self.get_pilot_uid(pilot_id)
            with self._queue_lock:
                self.set_send_uid(uid)
                self.send_osd_text(row, self.center_osd(len(text)), text)
                self.send_display_osd()
                self.reset_send_uid()

            gevent.sleep(uptime)

            with self._queue_lock:
                self.set_send_uid(uid)
                self.send_clear_osd_row(row)
                self.send_display_osd()
                self.reset_send_uid()

        self._for_active_pilots(notify)

    def onOptionSet(self, args: Optional[dict] = None) -> None:
        """
        Applies transport settings as soon as they are changed in the UI
        """
        option = (args or {}).get("option")
        if option in ("ewb_browser_tx", "ewb_server_tx", "ewb_serial_port"):
            self.apply_transport_options()

    #
    # Browser actions
    #

    def on_browser_action(self, data: Optional[dict] = None) -> None:
        """
        Runs a backpack action requested from the browser panel

        :param data: ``{"action": "bind"|"wifi"|"version"|"test_osd"|"test_pilots"}``
        """
        action = (data or {}).get("action")

        if action == "bind":
            self.activate_bind()
        elif action == "wifi":
            self.activate_wifi()
        elif action == "version":
            self.request_version()
        elif action == "test_osd":
            self.test_bind_osd()
        elif action == "test_pilots":
            self.test_pilot_osd()
        else:
            logger.warning("Unknown backpack action requested: %s", action)

    def on_get_state(self, *_) -> None:
        """
        Answers a browser asking for the current link state
        """
        self.browser.broadcast_state()
