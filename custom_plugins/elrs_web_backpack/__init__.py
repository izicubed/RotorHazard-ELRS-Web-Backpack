"""
ELRS Web Backpack -- pilot OSD over an ExpressLRS backpack that is plugged
into the operator's PC instead of the timer.

The RotorHazard server builds the MSP packets exactly as before, but hands
them to the browser over socket.io; the browser writes them to the ESP on
its own USB port through the Web Serial API. The transmitter therefore sits
wherever the race director sits, which is usually much closer to the pilots
than the timing gate is.

Based on VRxC_ELRS by Bryce "GRUBBY" Gruber, GPL-3.0.
"""

import logging

from eventmanager import Evt
from flask import Blueprint
from RHUI import UIField, UIFieldSelectOption, UIFieldType

from .backpack import ELRSWebBackpack
from .transports import (
    EV_ACTION,
    EV_BYE,
    EV_GET_STATE,
    EV_HELLO,
    EV_PING,
    EV_RX,
)

logger = logging.getLogger(__name__)

PLUGIN_ID = "elrs_web_backpack"
STATIC_URL = "/elrs_web_backpack/static"

#: pages that carry the client script, so the serial link is re-opened
#: automatically whichever RotorHazard page the operator navigates to
SCRIPT_PAGES = ("run", "marshal", "format")


def initialize(rhapi):
    controller = ELRSWebBackpack("elrs_web", "ELRS Web Backpack", rhapi)

    rhapi.ui.blueprint_add(
        Blueprint(
            PLUGIN_ID,
            __name__,
            static_folder="static",
            static_url_path=STATIC_URL,
        )
    )

    #
    # Events
    #

    rhapi.events.on(Evt.VRX_INITIALIZE, controller.register_handlers)
    rhapi.events.on(Evt.PILOT_ALTER, controller.pilot_alter, name="ewb_pilot_alter")
    rhapi.events.on(Evt.STARTUP, controller.on_startup, name="ewb_startup")
    rhapi.events.on(Evt.SHUTDOWN, controller.on_shutdown, name="ewb_shutdown")

    #
    # Browser link
    #

    rhapi.ui.socket_listen(EV_HELLO, controller.browser.on_hello)
    rhapi.ui.socket_listen(EV_BYE, controller.browser.on_bye)
    rhapi.ui.socket_listen(EV_PING, controller.browser.on_ping)
    rhapi.ui.socket_listen(EV_RX, controller.browser.on_rx)
    rhapi.ui.socket_listen(EV_GET_STATE, controller.on_get_state)
    rhapi.ui.socket_listen(EV_ACTION, controller.on_browser_action)

    #
    # Pilot attributes -- deliberately the same names VRxC_ELRS uses, so
    # bind phrases already entered for that plugin keep working
    #

    rhapi.fields.register_pilot_attribute(
        UIField(
            name="comm_elrs",
            label="ELRS BP Bind Phrase",
            field_type=UIFieldType.TEXT,
            desc="Backpack bind phrase of this pilot's goggles. "
            "Falls back to the callsign when empty.",
        )
    )
    rhapi.fields.register_pilot_attribute(
        UIField(
            name="elrs_active",
            label="Enable ELRS OSD",
            field_type=UIFieldType.CHECKBOX,
        )
    )

    #
    # Panels
    #

    rhapi.ui.register_panel(
        "ewb_link", "ELRS Backpack Transmitter", "settings", order=0
    )
    rhapi.ui.register_panel(
        "ewb_notify", "ELRS Backpack Notifications", "settings", order=0
    )
    rhapi.ui.register_panel("ewb_osd", "ELRS Backpack OSD", "settings", order=0)

    # the transmitter UI itself lives in the browser: it needs Web Serial,
    # which only the page can reach
    rhapi.ui.register_markdown(
        "ewb_link",
        "ewb_boot",
        '<div id="ewb-panel"></div>'
        f'<script src="{STATIC_URL}/elrs_web_backpack.js"></script>',
    )

    # Keep the link alive across page navigation. The loader panels are
    # hidden by the plugin CSS; the script rides in twice because the page
    # templates differ: run/format render panel markdowns, marshal renders
    # only the settings, where jQuery executes a <script> in a field's desc.
    # The script guards itself against loading twice.
    loader = f'<script src="{STATIC_URL}/elrs_web_backpack.js"></script>'
    for page in SCRIPT_PAGES:
        panel = f"ewb_load_{page}"
        rhapi.ui.register_panel(panel, "ELRS Backpack", page, order=0)
        rhapi.ui.register_markdown(panel, f"ewb_boot_{page}", loader)
        rhapi.fields.register_option(
            UIField(
                name=f"_ewb_boot_{page}",
                label="",
                value="",
                field_type=UIFieldType.TEXT,
                private=True,
                desc=loader,
            ),
            panel,
        )

    #
    # Transmitter options
    #

    for field in (
        UIField(
            "ewb_browser_tx",
            "Transmit from the browser",
            desc="Send OSD data through the backpack plugged into the PC that "
            "has RotorHazard open. This is the point of the plugin; leave it on.",
            field_type=UIFieldType.CHECKBOX,
            value="1",
        ),
        UIField(
            "ewb_server_tx",
            "Also transmit from the server",
            desc="Additionally use a backpack plugged into the machine running "
            "RotorHazard. Both radios then send the same data.",
            field_type=UIFieldType.CHECKBOX,
            value="0",
        ),
        UIField(
            "ewb_serial_port",
            "Server serial port",
            desc="Optional. Port to try first for the server's backpack, "
            "e.g. /dev/ttyUSB0. Leave empty to probe every port.",
            field_type=UIFieldType.TEXT,
            value="",
        ),
        UIField(
            "ewb_race_start",
            "Start Race from Transmitter",
            desc="Let the race director start races from the radio's DVR switch",
            field_type=UIFieldType.CHECKBOX,
        ),
        UIField(
            "ewb_race_stop",
            "Stop Race from Transmitter",
            desc="Let the race director stop races from the radio's DVR switch",
            field_type=UIFieldType.CHECKBOX,
        ),
        UIField(
            "ewb_autosave_on_stop",
            "Autosave on stop",
            desc="Save the race automatically when it is stopped from the radio",
            field_type=UIFieldType.CHECKBOX,
        ),
    ):
        _register(rhapi, "ewb_link", field)

    #
    # Notifications: which race events prompt the pilots, and with what text.
    # Every prompt can be switched off on its own; the OSD stays clean either
    # way, because clearing a screen is not a notification.
    #

    for field in (
        UIField(
            "ewb_notify_stage",
            "Notify on Staging",
            desc="Show the staging prompt when a race is staged",
            field_type=UIFieldType.CHECKBOX,
            value="1",
        ),
        UIField(
            "ewb_racestage_message",
            "Staging Message",
            desc="lowercase letters are symbols",
            field_type=UIFieldType.TEXT,
            value="w ARM NOW x",
        ),
        UIField(
            "ewb_notify_start",
            "Notify on Race Start",
            desc="Show the start prompt when the race starts",
            field_type=UIFieldType.CHECKBOX,
            value="1",
        ),
        UIField(
            "ewb_racestart_message",
            "Race Start Message",
            desc="lowercase letters are symbols",
            field_type=UIFieldType.TEXT,
            value="w   GO!   x",
        ),
        UIField(
            "ewb_racestart_uptime",
            "Start Message Uptime",
            desc="decaseconds",
            field_type=UIFieldType.BASIC_INT,
            value=5,
        ),
        UIField(
            "ewb_notify_finish",
            "Notify on Race Finish",
            desc="Show the finish-lap prompt when the race time runs out",
            field_type=UIFieldType.CHECKBOX,
            value="1",
        ),
        UIField(
            "ewb_racefinish_message",
            "Race Finish Message",
            desc="lowercase letters are symbols",
            field_type=UIFieldType.TEXT,
            value="w FINISH LAP! x",
        ),
        UIField(
            "ewb_notify_stop",
            "Notify on Race Stop",
            desc="Show the land prompt when a race is stopped",
            field_type=UIFieldType.CHECKBOX,
            value="1",
        ),
        UIField(
            "ewb_racestop_message",
            "Race Stop Message",
            desc="lowercase letters are symbols",
            field_type=UIFieldType.TEXT,
            value="w  LAND NOW!  x",
        ),
        UIField(
            "ewb_notify_done",
            "Notify Pilot on Finishing",
            desc="Show the done prompt to a pilot who has completed the race",
            field_type=UIFieldType.CHECKBOX,
            value="1",
        ),
        UIField(
            "ewb_pilotdone_message",
            "Pilot Done Message",
            desc="lowercase letters are symbols",
            field_type=UIFieldType.TEXT,
            value="w FINISHED! x",
        ),
        UIField(
            "ewb_finish_uptime",
            "Finish Message Uptime",
            desc="decaseconds",
            field_type=UIFieldType.BASIC_INT,
            value=20,
        ),
        UIField(
            "ewb_announcement_uptime",
            "Announcement Uptime",
            desc="How long a RotorHazard priority message stays up, "
            "in decaseconds",
            field_type=UIFieldType.BASIC_INT,
            value=50,
        ),
    ):
        _register(rhapi, "ewb_notify", field)

    #
    # OSD content: the live race data drawn on the pilot's screen
    #

    lapresults_options = [
        UIFieldSelectOption(value="lap", label="Lap time"),
        UIFieldSelectOption(value="gap", label="Gap to other pilots"),
        UIFieldSelectOption(value="off", label="Nothing"),
    ]

    for field in (
        UIField(
            "ewb_show_lap",
            "Show Lap Number",
            desc="Show the pilot's current lap number after every gate pass",
            field_type=UIFieldType.CHECKBOX,
            value="1",
        ),
        UIField(
            "ewb_show_position",
            "Show Position",
            desc="Show the pilot's position in the heat after every gate pass",
            field_type=UIFieldType.CHECKBOX,
            value="0",
        ),
        UIField(
            "ewb_lapresults_mode",
            "Lap Result Line",
            desc="What to show after a gate pass: the lap time just flown, "
            "the gap to the pilot ahead, or nothing",
            field_type=UIFieldType.SELECT,
            options=lapresults_options,
            value="lap",
        ),
        UIField(
            "ewb_leader_message",
            "Race Leader Message",
            desc="Shown in place of a gap when the pilot is leading. "
            "lowercase letters are symbols",
            field_type=UIFieldType.TEXT,
            value="RACE LEADER",
        ),
        UIField(
            "ewb_results_uptime",
            "Lap Result Uptime",
            desc="decaseconds",
            field_type=UIFieldType.BASIC_INT,
            value=40,
        ),
        UIField(
            "ewb_results_mode",
            "Show Post-Race Results",
            desc="Show placement and the deciding result when a pilot finishes",
            field_type=UIFieldType.CHECKBOX,
        ),
        UIField(
            "ewb_event_name",
            "Show Event Name",
            desc="Show the event's name on staging",
            field_type=UIFieldType.CHECKBOX,
        ),
        UIField(
            "ewb_class_name",
            "Show Class Name",
            desc="Show the class's name on staging",
            field_type=UIFieldType.CHECKBOX,
        ),
        UIField(
            "ewb_heat_name",
            "Show Heat Name",
            desc="Show the heat's name on staging",
            field_type=UIFieldType.CHECKBOX,
        ),
        UIField(
            "ewb_round_num",
            "Show Round Number",
            desc="Add the round number to the heat name",
            field_type=UIFieldType.CHECKBOX,
        ),
        UIField(
            "ewb_eventname_row",
            "Event Name Row",
            desc="Use rows between 0-17",
            field_type=UIFieldType.BASIC_INT,
            value=0,
        ),
        UIField(
            "ewb_classname_row",
            "Class Name Row",
            desc="Use rows between 0-17",
            field_type=UIFieldType.BASIC_INT,
            value=1,
        ),
        UIField(
            "ewb_heatname_row",
            "Heat Name Row",
            desc="Use rows between 0-17",
            field_type=UIFieldType.BASIC_INT,
            value=2,
        ),
        UIField(
            "ewb_announcement_row",
            "Announcement Row",
            desc="Use rows between 0-17",
            field_type=UIFieldType.BASIC_INT,
            value=3,
        ),
        UIField(
            "ewb_status_row",
            "Race Status Row",
            desc="Row used by every prompt. Use rows between 0-17",
            field_type=UIFieldType.BASIC_INT,
            value=5,
        ),
        UIField(
            "ewb_currentlap_row",
            "Current Lap/Position Row",
            desc="Use rows between 0-17",
            field_type=UIFieldType.BASIC_INT,
            value=0,
        ),
        UIField(
            "ewb_lapresults_row",
            "Lap Result Row",
            desc="Use rows between 0-17",
            field_type=UIFieldType.BASIC_INT,
            value=15,
        ),
        UIField(
            "ewb_results_row",
            "Results Rows",
            desc="Use rows between 0-16. Uses two rows.",
            field_type=UIFieldType.BASIC_INT,
            value=13,
        ),
        UIField(
            "ewb_osd_cols",
            "OSD Width",
            desc="Characters per row used for centring text. 50 on HDZero goggles.",
            field_type=UIFieldType.BASIC_INT,
            value=50,
        ),
    ):
        _register(rhapi, "ewb_osd", field)

    #
    # Quick buttons
    #

    rhapi.ui.register_quickbutton(
        "ewb_link", "ewb_bind", "Start Backpack Bind", controller.activate_bind
    )
    rhapi.ui.register_quickbutton(
        "ewb_link", "ewb_wifi", "Start Backpack WiFi", controller.activate_wifi
    )
    rhapi.ui.register_quickbutton(
        "ewb_link", "ewb_test_osd", "Test Bound Backpack's OSD", controller.test_bind_osd
    )
    rhapi.ui.register_quickbutton(
        "ewb_link", "ewb_test_pilots", "Radio Check to Heat", controller.test_pilot_osd
    )
    rhapi.ui.register_quickbutton(
        "ewb_link", "ewb_server_connect", "Connect Server Backpack",
        controller.connect_serial,
    )
    rhapi.ui.register_quickbutton(
        "ewb_link", "ewb_server_disconnect", "Disconnect Server Backpack",
        controller.disconnect_serial,
    )


def _register(rhapi, panel: str, field: UIField) -> None:
    rhapi.fields.register_option(field, panel)
