"""End-to-end tests against a fake ito module on 127.0.0.1."""
import asyncio
import contextlib
from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, mock_restore_cache_with_extra_data

import custom_components.leva.client as client

pytestmark = pytest.mark.enable_socket  # the fake module listens on 127.0.0.1

FIRMWARE = "leva!-65FCB201"
# Hand-made test layout (not a vendor file).
TEST_XML = b"""<?xml version="1.0"?><cfg><values>
<value at="7" len="6" export="Temperature PID1" type="float" unit="&#xb0;C"/>
<value at="13" len="5" export="Setpoint PID" type="float" unit="&#xb0;C"/>
<value at="18" len="3" export="Heat PID" type="int" unit="%"/>
<value at="53" len="5" export="Kc PID" type="float" unit="%/&#xb0;"/>
<value at="152" len="3" export="Volume" type="int" unit="ml"/>
<value at="197" len="5" export="Pressure" type="float" unit="bar"/>
<value at="226" len="5" export="Weight" type="float" unit="g"/>
<value at="231" len="5" export="Flow rate" type="float" unit="g/s"/>
<value at="236" len="9" export="Profile 1" type="string"/>
<value at="245" len="9" export="Profile 2" type="string"/>
<value at="254" len="9" export="Profile 3" type="string"/>
<value at="263" len="9" export="Profile 4" type="string"/>
<value at="272" len="9" export="Selected profile" type="string"/>
</values></cfg>"""
NEW_XML = (b'<?xml version="1.0"?><cfg><values>'
           b'<value at="7" len="6" export="Temperature PID1" type="float" unit="&#xb0;C"/></values></cfg>')
VALUES = {7: "090.15", 13: "090.0", 18: "017", 152: "088", 197: "08.22", 226: "042.1", 231: "03.12",
          236: "     9BAR", 245: "GEN.LEVER", 254: " " * 9, 263: " " * 9, 272: "GEN.LEVER"}
TEMP = "sensor.espresso_machine_boiler_temperature"
SETUP_DUMP = ["PID 1...", "| Control     PID", "| Setpoint  90.0°", "$id: leva! (3.3)",
              "<0012Auto save" + " " * 52 + ">"]


def screen(*lines: str, flags: str = "002") -> str:
    """Display line as `MC@` sends it: flags + four 16-char lines."""
    return "<" + flags + "".join(f"{s:<16}" for s in (*lines, "", "", "")[:4]) + ">"


IDLE = screen("PROFILE:-", "1: 93.1\xdf \x04 93.0\xdf", "\x01            5%", " 0.0b   1s 178ml")
HEATING = screen("WARM-UP", "1:109.4\xdf \x04110.0\xdf", "\x03" * 12 + "100%", " 0.0b   1s   0ml", flags="102")
WARM_UP = screen("WARM-UP", "04m:41s   REFILL", "\x03\x03       28%", "0.0b  3s  41ml")
BACKFLUSH = screen("Run      BACKFL", "Purge", "PUMP \x03\x03\x01", "Autotune...", flags="101")


def frame(flag: str = "-") -> bytes:
    body = list("{ " + flag + "1PID" + "?" * 277)
    for at, s in VALUES.items():
        body[at:at + len(s)] = s
    s = "".join(body) + "~ "
    return f"{s}{-sum(s[:-2].encode('latin-1')) & 0xFF:02X}}}\r\n".encode("latin-1")


class FakeIto:
    """Answers MC? with self.xml, streams frames after MCr or self.screen after MC@ (the mode
    is global, like the module's), records commands."""

    def __init__(self) -> None:
        self.xml, self.flag, self.streaming = FIRMWARE, "-", False
        self.screen, self.display_mode = IDLE, False
        self.dump_delay = 0.01  # seconds between setup dump lines
        self.dumps: list[list[str]] = []  # per-MCu dump contents (lossy variants); default SETUP_DUMP
        self.received: list[str] = []
        self.writers: list[asyncio.StreamWriter] = []
        self.tasks: list[asyncio.Task] = []

    async def handle(self, reader, writer) -> None:
        async def stream():
            while True:
                if self.display_mode:
                    writer.write(self.screen.encode("latin-1") + b"\r\n")
                elif self.streaming:
                    writer.write(frame(self.flag))
                await asyncio.sleep(0.05)

        self.writers.append(writer)
        self.tasks.append(asyncio.create_task(stream()))
        with contextlib.suppress(ConnectionError):
            while line := await reader.readline():
                cmd = line.decode().strip()
                self.received.append(cmd)
                if cmd == "MC?":
                    writer.write(f"XML={self.xml}\r\n".encode())
                elif cmd == "MCr":  # resends the last frame at once
                    self.streaming, self.display_mode = True, False
                    writer.write(frame(self.flag))
                elif cmd == "MC@":
                    self.display_mode = True
                elif cmd == "MCu":  # setup dump interrupts the report
                    self.streaming = self.display_mode = False
                    for dump_line in self.dumps.pop(0) if self.dumps else SETUP_DUMP:
                        writer.write(dump_line.encode("latin-1") + b"\r\n")
                        await asyncio.sleep(self.dump_delay)
        writer.close()

    def reboot(self) -> None:
        for w in self.writers:
            w.close()
        self.writers.clear()


@pytest.fixture
async def ito():
    fake = FakeIto()
    server = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
    fake.port = server.sockets[0].getsockname()[1]
    yield fake
    server.close()
    for t in fake.tasks:
        t.cancel()


@pytest.fixture(autouse=True)
def fast_dump_end(monkeypatch):
    monkeypatch.setattr(client, "DUMP_QUIET_S", 0.3)
    monkeypatch.setattr(client, "PEEK_S", 1000)  # no display peeks unless a test wants them


@pytest.fixture(autouse=True)
def xml_dir(hass, tmp_path):
    hass.config.config_dir = str(tmp_path)
    (tmp_path / "leva").mkdir()
    (tmp_path / "leva" / f"{FIRMWARE}.xml").write_bytes(TEST_XML)
    return tmp_path / "leva"


def fake_upload(tmp_path, filename: str, content: bytes):
    f = tmp_path / "upload" / filename
    f.parent.mkdir(exist_ok=True)
    f.write_bytes(content)
    return patch("custom_components.leva.config_flow.process_uploaded_file",
                 lambda hass, file_id: contextlib.nullcontext(f))


def upload_id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


async def wait_for(cond, timeout: float = 3) -> None:
    for _ in range(int(timeout / 0.05)):
        if cond():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("timeout")


async def setup(hass, port: int) -> MockConfigEntry:
    entry = MockConfigEntry(domain="leva", data={CONF_HOST: "127.0.0.1", CONF_PORT: port})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_end_to_end(hass, ito, tmp_path) -> None:
    r = await hass.config_entries.flow.async_init("leva", context={"source": config_entries.SOURCE_USER})
    with fake_upload(tmp_path, f"{FIRMWARE}.xml", TEST_XML):
        r = await hass.config_entries.flow.async_configure(
            r["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: ito.port, "xml": upload_id(1)})
    assert r["type"] is FlowResultType.CREATE_ENTRY and "xml" not in r["data"], r
    assert r["data"]["firmware"] == FIRMWARE
    await hass.async_block_till_done()
    entry = hass.config_entries.async_entries("leva")[0]
    assert entry.state is config_entries.ConfigEntryState.LOADED

    await wait_for(lambda: (s := hass.states.get(TEMP)) and s.state == "90.15")
    assert hass.states.get(TEMP).attributes["unit_of_measurement"] == "°C"
    assert hass.states.get("sensor.espresso_machine_pressure").state == "8.22"
    assert hass.states.get("sensor.espresso_machine_mode").state == "on"
    assert hass.states.get("binary_sensor.espresso_machine_brewing").state == "off"
    assert hass.states.get("sensor.espresso_machine_kc_pid") is None  # disabled by default
    assert hass.states.get("sensor.espresso_machine_profile").state == "GEN.LEVER"

    events = []
    hass.bus.async_listen("leva_brew_finished", lambda e: events.append(e.data))
    ito.flag = "*"
    await wait_for(lambda: hass.states.get("binary_sensor.espresso_machine_brewing").state == "on")
    ito.flag = "-"
    await wait_for(lambda: events)
    assert events[0]["weight"] == 42.1 and events[0]["peak_pressure"] == 8.22, events

    await hass.services.async_call("button", "press", {"entity_id": "button.espresso_machine_wake"}, blocking=True)
    await wait_for(lambda: "MCa" in ito.received)

    # Power cut: the module goes silent without closing the socket.
    ito.streaming = False
    await wait_for(lambda: hass.states.get(TEMP).state == "unavailable", timeout=8)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_machine_off_at_setup(hass, monkeypatch) -> None:
    """With the firmware name remembered, setup succeeds while the machine is off and data
    appears as soon as it is switched on, without waiting for Home Assistant's retries."""
    monkeypatch.setattr(client, "RETRY_S", 0.1)
    fake = FakeIto()
    server = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()  # machine off
    entry = MockConfigEntry(domain="leva", data={CONF_HOST: "127.0.0.1", CONF_PORT: port, "firmware": FIRMWARE})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert hass.states.get("sensor.mock_title_boiler_temperature").state == "unavailable"

    server = await asyncio.start_server(fake.handle, "127.0.0.1", port)  # switched on
    try:
        await wait_for(lambda: hass.states.get("sensor.mock_title_boiler_temperature").state == "90.15")
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)
        server.close()
        for t in fake.tasks:
            t.cancel()


async def test_unreachable_module_retries(hass) -> None:
    """A new entry whose firmware was never seen still needs the machine once."""
    entry = await setup(hass, 1)
    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY


async def test_unknown_firmware_without_xml_is_refused(hass, ito) -> None:
    ito.xml = "leva!-NEW"
    entry = await setup(hass, ito.port)
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR
    assert "leva!-NEW.xml" in entry.reason


async def test_xml_defines_entities(hass, ito, xml_dir) -> None:
    ito.xml = "leva!-NEW"
    (xml_dir / "leva!-NEW.xml").write_bytes(NEW_XML)
    entry = await setup(hass, ito.port)
    assert entry.state is config_entries.ConfigEntryState.LOADED
    await wait_for(lambda: (s := hass.states.get("sensor.mock_title_boiler_temperature")) and s.state == "90.15")
    assert hass.states.get("sensor.mock_title_pressure") is None  # not in this XML
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_reconfigure_upload(hass, ito, tmp_path, xml_dir) -> None:
    ito.xml = "leva!-NEW"
    entry = await setup(hass, ito.port)
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR
    r = await entry.start_reconfigure_flow(hass)
    with fake_upload(tmp_path, "junk.txt", b"nope"):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {"xml": upload_id(2)})
    assert r["errors"] == {"xml": "invalid_xml"}
    with fake_upload(tmp_path, "leva!-NEW.xml", NEW_XML):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {"xml": upload_id(3)})
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "reconfigure_successful", r
    await hass.async_block_till_done()
    assert (xml_dir / "leva!-NEW.xml").exists()
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_repair_issue_upload(hass, ito, tmp_path) -> None:
    assert await async_setup_component(hass, "repairs", {})
    ito.xml = "leva!-NEW"
    entry = await setup(hass, ito.port)
    issue = ir.async_get(hass).async_get_issue("leva", entry.entry_id)
    assert issue and issue.is_fixable and issue.translation_placeholders == {"name": "leva!-NEW"}
    flows = repairs_flow_manager(hass)
    r = await flows.async_init("leva", data={"issue_id": entry.entry_id})
    assert r["type"] is FlowResultType.FORM and r["description_placeholders"] == {"name": "leva!-NEW"}
    with fake_upload(tmp_path, "leva!-NEW.xml", NEW_XML):
        r = await flows.async_configure(r["flow_id"], {"xml": upload_id(4)})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert ir.async_get(hass).async_get_issue("leva", entry.entry_id) is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_reflash_switches_to_new_xml(hass, ito, xml_dir, monkeypatch) -> None:
    monkeypatch.setattr(client, "RETRY_S", 0.1)
    (xml_dir / "leva!-NEW.xml").write_bytes(NEW_XML)  # uploaded before flashing
    entry = await setup(hass, ito.port)
    assert entry.runtime_data.xml == FIRMWARE
    ito.xml = "leva!-NEW"
    ito.reboot()
    await wait_for(lambda: entry.state is config_entries.ConfigEntryState.LOADED
                   and entry.runtime_data.xml == "leva!-NEW", timeout=5)
    assert [f.key for f in entry.runtime_data.fields] == ["temperature_pid1"]
    assert entry.data["firmware"] == "leva!-NEW"  # remembered for setups while the machine is off
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_diagnostics_include_setup_dump(hass, ito) -> None:
    from custom_components.leva.diagnostics import async_get_config_entry_diagnostics

    entry = await setup(hass, ito.port)
    await wait_for(lambda: entry.runtime_data.frame is not None)
    ito.received.clear()
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["setup"] == ["PID 1...", "| Control     PID", "| Setpoint  90.0°"]  # no heartbeat/display
    assert diag["entry"][CONF_HOST] == "**REDACTED**" and diag["firmware"] == FIRMWARE
    assert diag["frame"]["values"]["temperature_pid1"] == 90.15
    assert diag["setup_complete"] is True and diag["setup_tries"] == 2  # two identical dumps
    await wait_for(lambda: ito.received == ["MCu", "MCr", "MCu", "MCr"])  # report restarted after each
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_overlapping_diagnostics_downloads(hass, ito) -> None:
    from custom_components.leva.diagnostics import async_get_config_entry_diagnostics

    entry = await setup(hass, ito.port)
    await wait_for(lambda: entry.runtime_data.frame is not None)
    a, b = await asyncio.gather(async_get_config_entry_diagnostics(hass, entry),
                                async_get_config_entry_diagnostics(hass, entry))
    assert a["setup"] == b["setup"] == ["PID 1...", "| Control     PID", "| Setpoint  90.0°"]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_quiet_during_slow_dump(hass, ito, monkeypatch) -> None:
    """A dump longer than the stale timeout: no command is sent into it, entities stay available."""
    from custom_components.leva.diagnostics import async_get_config_entry_diagnostics

    entry = await setup(hass, ito.port)
    await wait_for(lambda: entry.runtime_data.frame is not None)
    states = []
    hass.bus.async_listen("state_changed", lambda e: states.append(e.data["new_state"].state)
                          if e.data["entity_id"] == "sensor.mock_title_boiler_temperature" else None)
    monkeypatch.setattr(client, "DUMP_QUIET_S", 1.5)
    ito.dump_delay = 1.0  # 5 lines, ~5 s
    ito.received.clear()
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["setup"] == ["PID 1...", "| Control     PID", "| Setpoint  90.0°"]
    await wait_for(lambda: ito.received.count("MCr") == 2)
    await asyncio.sleep(0.5)
    assert ito.received == ["MCu", "MCr", "MCu", "MCr"], ito.received  # nothing sent mid-dump
    assert "unavailable" not in states
    assert await hass.config_entries.async_unload(entry.entry_id)


FULL = ["PID 1...", "| Control     PID", "| Setpoint  90.0°", "| Kc       8.0%/°"]


async def test_lossy_dumps(hass, ito) -> None:
    """The module drops blocks of a dump when Wi-Fi stalls: repeat until two dumps agree."""
    from custom_components.leva.diagnostics import async_get_config_entry_diagnostics

    entry = await setup(hass, ito.port)
    await wait_for(lambda: entry.runtime_data.frame is not None)
    ito.dumps = [FULL[:1] + FULL[3:], FULL, FULL]  # first one lost a block
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert (diag["setup"], diag["setup_complete"], diag["setup_tries"]) == (FULL, True, 3)

    ito.dumps = [FULL[:2], FULL[1:], FULL[:3]]  # never two alike: longest, flagged
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert (diag["setup"], diag["setup_complete"], diag["setup_tries"]) == (FULL[1:], False, 3)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_display_peek(hass, ito, monkeypatch) -> None:
    """Program, countdown and alerts come from short display peeks; readings keep flowing."""
    import custom_components.leva as leva

    monkeypatch.setattr(client, "PEEK_S", 0.2)
    monkeypatch.setattr(leva, "ALERT_HOLD_S", 0.5)
    ito.screen = HEATING
    entry = await setup(hass, ito.port)
    program = "sensor.mock_title_program"
    await wait_for(lambda: (s := hass.states.get(program)) and s.state == "warm-up")
    assert hass.states.get("sensor.mock_title_program_end").state == "unknown"  # not timed yet
    ito.screen = WARM_UP
    await wait_for(lambda: hass.states.get("sensor.mock_title_program_end").state != "unknown")
    end = dt_util.parse_datetime(hass.states.get("sensor.mock_title_program_end").state)
    assert abs((end - dt_util.utcnow()).total_seconds() - 281) < 3
    assert hass.states.get("sensor.mock_title_alert").state == "refill"
    assert hass.states.get("binary_sensor.mock_title_water_tank_empty").state == "on"
    assert hass.states.get("sensor.mock_title_display") is None  # disabled by default
    assert entry.runtime_data.display.lines[1] == "04m:41s   REFILL"

    # Each peek is MC@ then MCr, and the report never went stale.
    await wait_for(lambda: ito.received.count("MC@") >= 4)
    sent = [c for c in ito.received if c in ("MC@", "MCr")]
    assert sent[1:7] == ["MC@", "MCr"] * 3, sent
    assert hass.states.get("sensor.mock_title_boiler_temperature").state == "90.15"

    ito.screen = IDLE
    await wait_for(lambda: hass.states.get(program).state == "none")
    assert hass.states.get("sensor.mock_title_program_end").state == "unknown"
    await wait_for(lambda: hass.states.get("binary_sensor.mock_title_water_tank_empty").state == "off")
    assert hass.states.get("sensor.mock_title_alert").state == "none"

    ito.screen = screen("Run       REFILL", "Purge", "\x04Backflush", "Autotune...", flags="101")  # a menu
    await wait_for(lambda: hass.states.get("binary_sensor.mock_title_water_tank_empty").state == "on")
    assert hass.states.get(program).state == "none"
    ito.screen = BACKFLUSH  # runs in the run menu, in place of its item
    await wait_for(lambda: hass.states.get(program).state == "backflush")
    assert hass.states.get("sensor.mock_title_program_end").state == "unknown"
    assert hass.states.get("sensor.mock_title_alert").state == "backfl"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_foreign_display_mode_is_left_alone(hass, ito, monkeypatch) -> None:
    """Another client (Virtual Display) switched the module to display frames: read them,
    but neither peek nor send MCr to take the mode back."""
    monkeypatch.setattr(client, "PEEK_S", 1)
    entry = await setup(hass, ito.port)
    await wait_for(lambda: hass.states.get("sensor.mock_title_program").state == "none")
    await wait_for(lambda: ito.received[-1] == "MCr" and not ito.display_mode)  # between peeks
    ito.screen, ito.display_mode = WARM_UP, True
    await wait_for(lambda: hass.states.get("sensor.mock_title_program").state == "warm-up")
    n = len(ito.received)
    await wait_for(lambda: hass.states.get("sensor.mock_title_boiler_temperature").state == "unavailable", 5)
    await asyncio.sleep(0.5)
    assert ito.received[n:] == [] and ito.display_mode
    assert hass.states.get("binary_sensor.mock_title_water_tank_empty").state == "on"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_display_lost(hass, ito, monkeypatch) -> None:
    """No display line for a while (power cut): display entities go unavailable."""
    import custom_components.leva as leva

    monkeypatch.setattr(client, "PEEK_S", 0.2)
    monkeypatch.setattr(leva, "DISPLAY_STALE_S", 0.5)
    entry = await setup(hass, ito.port)
    await wait_for(lambda: hass.states.get("sensor.mock_title_program").state == "none")
    ito.streaming = False
    await wait_for(lambda: hass.states.get("sensor.mock_title_program").state == "unavailable")
    assert hass.states.get("binary_sensor.mock_title_water_tank_empty").state == "unavailable"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def brew(hass, ito, seconds: float) -> dict:
    """Run the pump for `seconds`, return the leva_brew_finished data."""
    events = []
    unsub = hass.bus.async_listen("leva_brew_finished", lambda e: events.append(e.data))
    ito.flag = "*"
    await wait_for(lambda: hass.states.get("binary_sensor.mock_title_brewing").state == "on")
    await asyncio.sleep(seconds)
    ito.flag = "-"
    await wait_for(lambda: events)
    unsub()
    return events[0]


async def test_last_shot(hass, ito, monkeypatch) -> None:
    """A long enough pump run outside a program is a shot; flushes and warm-up pulses are not."""
    import custom_components.leva as leva

    monkeypatch.setattr(leva, "MIN_SHOT_S", 0.5)
    monkeypatch.setattr(client, "PEEK_S", 0.2)
    entry = await setup(hass, ito.port)
    await wait_for(lambda: hass.states.get("sensor.mock_title_program").state == "none")
    assert hass.states.get("sensor.mock_title_last_shot").state == "unknown"

    flush = await brew(hass, ito, 0)
    assert flush["shot"] is False and flush["program"] is None
    assert hass.states.get("sensor.mock_title_last_shot").state == "unknown"

    shot = await brew(hass, ito, 0.8)
    assert shot["shot"] is True and shot["volume"] == 88
    ended = dt_util.parse_datetime(hass.states.get("sensor.mock_title_last_shot").state)
    assert abs((dt_util.utcnow() - ended).total_seconds()) < 2
    duration = float(hass.states.get("sensor.mock_title_last_shot_duration").state)
    assert duration == shot["duration"] >= 0.5
    assert float(hass.states.get("sensor.mock_title_last_shot_volume").state) == 88
    assert float(hass.states.get("sensor.mock_title_last_shot_flow_rate").state) == round(88 / duration, 2)
    assert hass.states.get("sensor.mock_title_last_shot_boiler_temperature").state == "90.2"  # rounded mean
    assert hass.states.get("sensor.mock_title_last_shot_weight").state == "42.1"
    assert hass.states.get("sensor.mock_title_last_shot_peak_pressure").state == "8.22"
    assert hass.states.get("sensor.mock_title_last_shot_profile").state == "GEN.LEVER"

    ito.screen = WARM_UP
    await wait_for(lambda: hass.states.get("sensor.mock_title_program").state == "warm-up")
    pulse = await brew(hass, ito, 0.8)
    assert pulse["shot"] is False and pulse["program"] == "warm-up"
    ito.screen = BACKFLUSH
    await wait_for(lambda: hass.states.get("sensor.mock_title_program").state == "backflush")
    rinse = await brew(hass, ito, 0.8)
    assert rinse["shot"] is False and rinse["program"] == "backflush"
    assert dt_util.parse_datetime(hass.states.get("sensor.mock_title_last_shot").state) == ended

    # Machine off: the last shot stays.
    ito.streaming = ito.display_mode = False
    await wait_for(lambda: hass.states.get("sensor.mock_title_boiler_temperature").state == "unavailable", 8)
    assert hass.states.get("sensor.mock_title_last_shot_duration").state == str(duration)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_last_shot_restored(hass, ito) -> None:
    mock_restore_cache_with_extra_data(hass, [
        (State("sensor.mock_title_last_shot_duration", "27.5"),
         {"native_value": 27.5, "native_unit_of_measurement": "s"}),
        (State("sensor.mock_title_last_shot", "2026-11-15T11:35:00+00:00"),
         {"native_value": {"__type": "<class 'datetime.datetime'>", "isoformat": "2026-11-15T11:35:00+00:00"},
          "native_unit_of_measurement": None}),
    ])
    entry = await setup(hass, ito.port)
    assert hass.states.get("sensor.mock_title_last_shot_duration").state == "27.5"
    assert hass.states.get("sensor.mock_title_last_shot").state == "2026-11-15T11:35:00+00:00"
    assert await hass.config_entries.async_unload(entry.entry_id)
