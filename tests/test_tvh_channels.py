# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 spitzauer
"""Tests for tvh_channels.py against recorded-style API data (no tvheadend needed).

Run: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import copy
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tvh_channels as tc  # noqa: E402

FIXTURE = Path(__file__).with_name("fixtures") / "server.json"


class FakeApi:
    """In-memory tvheadend: answers grids from the fixture and applies writes to it."""

    def __init__(self) -> None:
        self.data: dict[str, list[dict[str, Any]]] = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.writes: list[tuple[str, Any]] = []
        self._next = 0

    def grid(self, path: str) -> list[dict[str, Any]]:
        return copy.deepcopy(self.data[path])

    def save_nodes(self, nodes: list[dict[str, Any]]) -> None:
        self.writes.append(("save", copy.deepcopy(nodes)))
        channels = {c["uuid"]: c for c in self.data["channel/grid"]}
        for node in nodes:
            channel = channels[node["uuid"]]
            for name, value in node.items():
                if name == "number":
                    assert isinstance(value, str), "tvheadend ignores channel numbers that are not strings"
                    number = tc.Number.parse(value)
                    value = str(number) if number.minor else number.major
                channel[name] = value

    def create_tag(self, conf: dict[str, Any]) -> str:
        self.writes.append(("create_tag", conf))
        self._next += 1
        uuid = f"tag-new-{self._next}"
        self.data["channeltag/grid"].append({"uuid": uuid, **conf})
        return uuid

    def create_channel(self, conf: dict[str, Any]) -> str:
        self.writes.append(("create_channel", conf))
        self._next += 1
        uuid = f"ch-new-{self._next}"
        number = tc.Number.parse(conf.get("number", ""))
        self.data["channel/grid"].append({
            "uuid": uuid, "name": conf.get("name", ""), "enabled": conf["enabled"],
            "number": str(number) if number.minor else number.major, "tags": conf.get("tags", []),
            "services": conf["services"], "icon_public_url": ""})
        return uuid


class ToolTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.config = self.dir / "tvh.ini"
        self.config.write_text("[tvheadend]\nurl = http://tvh.example:9981\nusername = admin\n"
                               "password = not-a-real-one\n", encoding="utf-8")
        os.chmod(self.config, 0o600)
        self.api = FakeApi()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_tool(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            code = tc.main(["-c", str(self.config), *argv], api_factory=lambda cfg: self.api)
        return code, out.getvalue()

    def export(self, *extra: str) -> Path:
        path = self.dir / "channels.csv"
        code, _ = self.run_tool("export", str(path), *extra)
        self.assertEqual(code, tc.EXIT_OK)
        return path

    def edit(self, path: Path, changes: dict[str, dict[str, str]]) -> None:
        """Change cells by key, like a user in a spreadsheet would."""
        import csv
        text = path.read_text(encoding="utf-8-sig")
        rows = list(csv.DictReader(io.StringIO(text), delimiter=";"))
        for row in rows:
            row.update(changes.get(row["key"], {}))
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=tc.COLUMNS, delimiter=";", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
        path.write_text(out.getvalue(), encoding="utf-8-sig")


class NumberAndKeyTest(unittest.TestCase):
    def test_number(self) -> None:
        self.assertEqual(str(tc.Number.parse("5")), "5")
        self.assertEqual(str(tc.Number.parse("5.1")), "5.1")
        self.assertEqual(tc.Number.parse("5,1"), tc.Number(5, 1))
        self.assertEqual(tc.Number.parse(""), tc.Number())
        self.assertEqual(tc.Number.parse("0"), tc.Number())
        self.assertEqual(tc.Number.parse(1001), tc.Number(1001))
        self.assertFalse(tc.Number())
        self.assertLess(tc.Number(5), tc.Number(5, 1))
        self.assertLess(tc.Number(5, 1), tc.Number(6))
        for bad in ("x", "5.a", "-3"):
            with self.assertRaises(ValueError):
                tc.Number.parse(bad)

    def test_key(self) -> None:
        key = tc.Key.parse("283d:3fb:1:c00000")
        self.assertEqual(str(key), "283D:3FB:1:C00000")
        self.assertEqual(key.picon_name(0x19), "1_0_19_283D_3FB_1_C00000_0_0_0")
        self.assertEqual(key.enigma2_ref(0x19), "1:0:19:283D:3FB:1:C00000:0:0:0:")
        for bad in ("283D:3FB:1", "XYZ:1:1:1", ""):
            with self.assertRaises(ValueError):
                tc.Key.parse(bad)


class NamespaceTest(unittest.TestCase):
    def test_satellite_positions(self) -> None:
        astra = {"delsys": "DVB-S2", "orbital": "19.2E", "onid": 1, "tsid": 1019}
        self.assertEqual(tc.namespace(astra, {"orbital_pos": "19.2E"}), 0xC00000)
        self.assertEqual(tc.namespace(astra, None), 0xC00000)  # falls back to the mux position
        west = {"delsys": "DVB-S", "onid": 0x55, "tsid": 0x10}
        self.assertEqual(tc.namespace(west, {"orbital_pos": "30W"}), (3600 - 300) << 16)
        self.assertIsNone(tc.namespace({"delsys": "DVB-S", "onid": 1, "tsid": 1}, {"orbital_pos": ""}))

    def test_cable_and_terrestrial(self) -> None:
        self.assertEqual(tc.namespace({"delsys": "DVB-C"}, None), 0xFFFF0000)
        self.assertEqual(tc.namespace({"delsys": "DVB-T2"}, None), 0xEEEE0000)
        self.assertEqual(tc.namespace({"delsys": "ATSC-T"}, None), 0xDDDD0000)
        self.assertIsNone(tc.namespace({"delsys": "ISDB-T"}, None))

    def test_invalid_mux_gets_frequency_bits(self) -> None:
        mux = {"delsys": "DVB-S2", "orbital": "19.2E", "onid": 0, "tsid": 5, "frequency": 12345000}
        self.assertEqual(tc.namespace(mux, {"orbital_pos": "19.2E"}), 0xC00000 | 12345)
        # onid 1 is only accepted at 19.2E
        mux = {"delsys": "DVB-S2", "orbital": "23.5E", "onid": 1, "tsid": 5, "frequency": 11000000}
        self.assertEqual(tc.namespace(mux, {"orbital_pos": "23.5E"}), (235 << 16) | 11000)

    def test_keys_match_picons_from_the_old_list(self) -> None:
        """The 2015 channels.csv had picon names that tvheadend generated; keys must match them."""
        state = tc.load_state(FakeApi())
        keys = {s.name: str(s.key) for s in state.services.values()}
        self.assertEqual(keys["Das Erste HD"], "283D:3FB:1:C00000")
        self.assertEqual(keys["ZDF HD"], "2B66:3F3:1:C00000")
        self.assertEqual(keys["BR Fernsehen Süd HD"], "2855:401:1:C00000")


class ExportTest(ToolTestCase):
    def test_export_writes_sorted_list(self) -> None:
        path = self.export()
        raw = path.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), "Excel needs the BOM to read UTF-8")
        rows = tc.read_csv(path)
        self.assertEqual([r.name for r in rows[:3]], ["Das Erste", "ZDF", "BR Fernsehen Süd"])
        self.assertEqual(rows[-1].name, "Alter Kanal")  # disabled channels last
        erste = rows[0]
        self.assertEqual(erste.tags, ["Hauptsender", "HDTV"])  # disabled tags are kept
        self.assertEqual((erste.service, erste.provider, erste.type), ("Das Erste HD", "ARD", "HDTV"))
        bayern = next(r for r in rows if r.name == "BAYERN 3")
        self.assertEqual(str(bayern.number), "1001.1")
        self.assertNotIn("KiKA HD", [r.name for r in rows])

    def test_with_unmapped_lists_tv_and_radio_only(self) -> None:
        rows = tc.read_csv(self.export("--with-unmapped"))
        kika = next(r for r in rows if r.name == "KiKA HD")
        self.assertFalse(kika.enabled)
        self.assertFalse(kika.number)
        self.assertNotIn("EPG data", [r.name for r in rows])

    def test_with_unmapped_skips_duplicates_and_fallback_services(self) -> None:
        """Duplicate muxes repeat every service with the same key; a channel's second service is
        a fallback. Neither may show up as a separate row (it would clash with the channel)."""
        names = [r.name for r in tc.read_csv(self.export("--with-unmapped"))]
        self.assertEqual(names.count("KiKA HD"), 1)
        self.assertEqual(names.count("ZDF HD"), 0)  # the ZDF channel already covers this key
        self.assertNotIn("DFB.TV FREE", names)       # ZDF's fallback service

    def test_export_keeps_previous_file_and_notes(self) -> None:
        path = self.export()
        self.edit(path, {"283D:3FB:1:C00000": {"note": "Hauptprogramm"}})
        self.export()
        self.assertEqual(len(list(self.dir.glob("channels.csv.*.bak"))), 1)
        rows = tc.read_csv(path)
        self.assertEqual(rows[0].note, "Hauptprogramm")


class CsvTest(unittest.TestCase):
    def write(self, text: str) -> Path:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / "list.csv"
        path.write_text(text, encoding="utf-8")
        return path

    def test_collects_all_errors(self) -> None:
        path = self.write("number;name;tags;enabled;key\n"
                          "1;A;;maybe;283D:3FB:1:C00000\n"
                          "x;B;;yes;2B66:3F3:1:C00000\n"
                          "3;C;;yes;283D:3FB:1:C00000\n"
                          "4;D;;yes;nonsense\n")
        with self.assertRaises(tc.ToolError) as ctx:
            tc.read_csv(path)
        message = str(ctx.exception)
        for part in ("line 2", "line 3", "line 5", "invalid enabled value", "invalid channel number",
                     "invalid key"):
            self.assertIn(part, message)

    def test_duplicate_key(self) -> None:
        path = self.write("number;name;tags;enabled;key\n1;A;;yes;283D:3FB:1:C00000\n"
                          "2;B;;yes;283d:3fb:1:c00000\n")
        with self.assertRaises(tc.ToolError) as ctx:
            tc.read_csv(path)
        self.assertIn("already used in line 2", str(ctx.exception))

    def test_comma_separated_and_column_order(self) -> None:
        path = self.write('Key,Enabled,Name,Number,Tags\n283D:3FB:1:C00000,ja,Das Erste,1,"A, B, A"\n\n')
        (row,) = tc.read_csv(path)
        self.assertEqual((row.number, row.enabled, row.tags), (tc.Number(1), True, ["A", "B"]))

    def test_missing_columns(self) -> None:
        with self.assertRaises(tc.ToolError) as ctx:
            tc.read_csv(self.write("number;name\n1;A\n"))
        self.assertIn("missing columns enabled, key, tags", str(ctx.exception))


class CheckTest(ToolTestCase):
    def test_server_findings(self) -> None:
        code, out = self.run_tool("check")
        self.assertEqual(code, tc.EXIT_PARTIAL)
        self.assertIn("ERROR   number 10 used by RTL Television, RTLZWEI", out)
        self.assertIn("ERROR   channel 60 France 24: all services are disabled", out)
        self.assertIn("WARNING channel 2 ZDF: 2 services (ZDF HD, DFB.TV FREE)", out)
        self.assertIn("WARNING channel 3 BR Fernsehen Süd: no logo", out)
        self.assertNotIn("Alter Kanal", out)  # disabled channels without a service are fine
        self.assertIn("INFO    2 programme(s) exist as several services with the same key "
                      "(1 used by channels), usually duplicate muxes of one transponder "
                      "(e.g. ZDF HD, KiKA HD)", out)

    def test_list_findings(self) -> None:
        path = self.export()
        self.edit(path, {"283D:3FB:1:C00000": {"number": "2"}})
        with path.open("a", encoding="utf-8") as f:
            f.write("99;Gone;;yes;1234:1:1:C00000;;;;;\n")
        os.utime(path, (1750000000, 1750000000))  # after the fixture services, before KiKA HD
        code, out = self.run_tool("check", str(path))
        self.assertEqual(code, tc.EXIT_PARTIAL)
        self.assertIn("ERROR   list: number 2 used in lines", out)
        self.assertIn("service 1234:1:1:C00000 no longer exists", out)
        self.assertIn("INFO    new service since the list was written: KiKA HD", out)

    def test_service_on_two_channels(self) -> None:
        self.api.data["channel/grid"].append({"uuid": "ch-copy", "name": "Erste Kopie", "number": 99,
                                               "enabled": False, "tags": [], "services": ["svc-erste"]})
        _, out = self.run_tool("check")
        self.assertIn("service 283D:3FB:1:C00000 is mapped to 2 channels: Das Erste, Erste Kopie", out)


class PlanApplyTest(ToolTestCase):
    ERSTE, ZDF, RTL2, KIKA = ("283D:3FB:1:C00000", "2B66:3F3:1:C00000", "2EF4:441:1:C00000",
                              "2B98:3F3:1:C00000")

    def edited_list(self) -> Path:
        path = self.export("--with-unmapped")
        self.edit(path, {
            self.ERSTE: {"name": "Das Erste HD", "tags": "Hauptsender, Sport"},
            self.ZDF: {"number": "5.1"},
            self.RTL2: {"enabled": "no"},
            self.KIKA: {"enabled": "yes", "number": "30", "name": "KiKA", "tags": "Kinder"},
        })
        return path

    def test_unchanged_export_plans_nothing(self) -> None:
        code, out = self.run_tool("plan", str(self.export()))
        self.assertEqual(code, tc.EXIT_OK)
        self.assertIn("Plan: 0 update(s), 0 new channel(s), 0 new tag(s), 0 disable(s)", out)

    def test_plan_lists_every_change(self) -> None:
        code, out = self.run_tool("plan", str(self.edited_list()))
        self.assertEqual(code, tc.EXIT_OK)
        self.assertIn("Plan: 3 update(s), 1 new channel(s), 2 new tag(s), 0 disable(s)", out)
        self.assertIn("+ tag 'Sport'", out)
        self.assertIn("+ tag 'Kinder'", out)
        self.assertIn("+ channel 'KiKA' (2B98:3F3:1:C00000, number 30, tags Kinder)", out)
        self.assertIn("~ Das Erste (283D:3FB:1:C00000): name 'Das Erste' -> 'Das Erste HD'; tags +Sport -HDTV", out)
        self.assertIn("~ ZDF (2B66:3F3:1:C00000): number 2 -> 5.1", out)
        self.assertIn("~ RTLZWEI (2EF4:441:1:C00000): disable", out)

    def test_apply_without_yes_changes_nothing(self) -> None:
        code, out = self.run_tool("apply", str(self.edited_list()))
        self.assertEqual(code, tc.EXIT_OK)
        self.assertIn("Dry run: nothing was changed", out)
        self.assertEqual(self.api.writes, [])

    def test_apply_writes_backup_and_verifies(self) -> None:
        path = self.edited_list()
        code, out = self.run_tool("apply", str(path), "--yes")
        self.assertEqual(code, tc.EXIT_OK, out)
        self.assertIn("The server now matches the list.", out)
        self.assertEqual(len(list((self.dir / "backups").glob("channels-*.csv"))), 1)

        kinds = [w[0] for w in self.api.writes]
        self.assertEqual(kinds, ["create_tag", "create_tag", "create_channel", "save"])
        created = self.api.writes[2][1]
        self.assertEqual(created["number"], "30")
        self.assertEqual(created["services"], ["svc-kika"])
        self.assertEqual(created["name"], "KiKA")
        self.assertFalse(created["autoname"])
        nodes = {n["uuid"]: n for n in self.api.writes[3][1]}
        self.assertEqual(nodes["ch-zdf"], {"uuid": "ch-zdf", "number": "5.1"})
        self.assertEqual(nodes["ch-rtl2"], {"uuid": "ch-rtl2", "enabled": False})
        self.assertEqual(nodes["ch-erste"]["name"], "Das Erste HD")
        self.assertIs(nodes["ch-erste"]["autoname"], False)
        self.assertEqual(set(nodes["ch-erste"]["tags"]), {"tag-haupt", "tag-new-1"})

        code, out = self.run_tool("plan", str(path))
        self.assertIn("Plan: 0 update(s)", out)

    def test_disable_missing(self) -> None:
        path = self.export()
        lines = path.read_text(encoding="utf-8-sig").splitlines()
        path.write_text("\n".join(line for line in lines if "France 24" not in line) + "\n", encoding="utf-8-sig")
        _, out = self.run_tool("plan", str(path))
        # "Alter Kanal" has no service, so no key: it cannot be matched either
        self.assertIn("2 channel(s) on the server are not in the list (1 enabled), left unchanged", out)
        _, out = self.run_tool("plan", str(path), "--disable-missing")
        self.assertIn("- disable France 24 (number 60, not in the list)", out)

    def add_copy_of_das_erste(self) -> None:
        self.api.data["channel/grid"].append({"uuid": "ch-copy", "name": "Erste Kopie", "number": 0,
                                               "enabled": False, "tags": [], "services": ["svc-erste"]})

    def test_shared_service_round_trip(self) -> None:
        """Two channels on one service: the export must read back and match both channels."""
        self.add_copy_of_das_erste()
        path = self.export()
        rows = tc.read_csv(path)
        shared = [r for r in rows if r.key == tc.Key.parse(self.ERSTE)]
        self.assertEqual(sorted(r.uuid for r in shared), ["ch-copy", "ch-erste"])
        self.assertEqual([r.uuid for r in rows if str(r.key) != self.ERSTE and r.key], [""] * 6)
        self.edit(path, {self.ERSTE: {"enabled": "yes"}})  # enables the copy, Das Erste already is
        _, out = self.run_tool("plan", str(path))
        self.assertIn("Plan: 1 update(s)", out)
        self.assertIn("~ Erste Kopie (283D:3FB:1:C00000): enable", out)

    def test_fallback_service_key_never_matches_its_channel(self) -> None:
        """A row for ZDF's fallback service describes another programme: it creates a channel
        for it and leaves ZDF alone."""
        path = self.export()
        with path.open("a", encoding="utf-8-sig") as f:
            f.write("70;DFB.TV;;yes;2BA2:3F3:1:C00000;;;;;\n")
        _, out = self.run_tool("plan", str(path))
        self.assertIn("Plan: 0 update(s), 1 new channel(s)", out)
        self.assertIn("+ channel 'DFB.TV' (2BA2:3F3:1:C00000, number 70)", out)
        self.assertNotIn("~ ZDF", out)

    def test_unknown_and_ambiguous_keys_are_skipped(self) -> None:
        self.add_copy_of_das_erste()
        path = self.export()
        text = path.read_text(encoding="utf-8-sig").replace(";ch-erste;", ";;")
        path.write_text(text + "99;Gone;;yes;1234:1:1:C00000;;;;;\n", encoding="utf-8-sig")
        _, out = self.run_tool("plan", str(path))
        self.assertIn("is mapped to 2 channels and the uuid column is empty, skipped", out)
        self.assertIn("service 1234:1:1:C00000 not found on the server, skipped", out)


class OutputTest(ToolTestCase):
    def test_bouquet(self) -> None:
        base = self.dir / "userbouquet.favourites"
        code, _ = self.run_tool("bouquet", str(base), "--name", "Familie")
        self.assertEqual(code, tc.EXIT_OK)
        tv = (self.dir / "userbouquet.favourites.tv").read_text(encoding="utf-8").splitlines()
        self.assertEqual(tv[0], "#NAME Familie (TV)")
        self.assertEqual(tv[1:3], ["#SERVICE 1:64:1:0:0:0:0:0:0:0::Hauptsender", "#DESCRIPTION Hauptsender"])
        self.assertEqual(tv[3:5], ["#SERVICE 1:0:19:283D:3FB:1:C00000:0:0:0:", "#DESCRIPTION Das Erste"])
        self.assertIn("#SERVICE 1:64:2:0:0:0:0:0:0:0::Privat", tv)
        radio = (self.dir / "userbouquet.favourites.radio").read_text(encoding="utf-8")
        self.assertIn("#SERVICE 1:0:2:6D66:445:1:C00000:0:0:0:", radio)
        self.assertNotIn("BAYERN", "\n".join(tv))

    def test_m3u(self) -> None:
        self.config.write_text(self.config.read_text() + "[m3u]\nlogo_url = http://pics/{picon}.png\n")
        path = self.dir / "channels.m3u"
        code, _ = self.run_tool("m3u", str(path))
        self.assertEqual(code, tc.EXIT_OK)
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("#EXTM3U\n"))
        self.assertIn('#EXTINF:-1 tvg-chno="1" tvg-id="283D:3FB:1:C00000" tvg-name="Das Erste" '
                      'tvg-logo="http://pics/1_0_19_283D_3FB_1_C00000_0_0_0.png" group-title="Hauptsender",Das Erste\n'
                      "http://tvh.example:9981/stream/channel/ch-erste?profile=pass\n", text)


class ApiTest(unittest.TestCase):
    class Opener:
        def __init__(self, error: Exception | None = None, body: bytes = b'{"entries": [{"uuid": "a"}]}') -> None:
            self.error, self.body, self.requests = error, body, []

        def open(self, request: Any, timeout: float) -> Any:
            self.requests.append(request)
            if self.error:
                raise self.error
            return io.BytesIO(self.body)

    def test_posts_json_parameters(self) -> None:
        opener = self.Opener(body=b"{}")
        api = tc.TvhApi("http://tvh:9981/", "u", "p", opener=opener)
        api.save_nodes([{"uuid": "x", "number": "5"}])
        request = opener.requests[0]
        self.assertEqual(request.full_url, "http://tvh:9981/api/idnode/save")
        self.assertEqual(request.data, b"node=%5B%7B%22uuid%22%3A+%22x%22%2C+%22number%22%3A+%225%22%7D%5D")

    def test_grid_asks_for_everything(self) -> None:
        opener = self.Opener()
        self.assertEqual(tc.TvhApi("http://tvh", "u", "p", opener=opener).grid("channel/grid"), [{"uuid": "a"}])
        self.assertIn(b"limit=1000000", opener.requests[0].data)

    def test_errors_are_readable(self) -> None:
        for code, text in ((401, "authentication failed"), (403, "needs admin rights"), (500, "HTTP 500")):
            error = urllib.error.HTTPError("http://tvh/api/x", code, "reason", {}, None)  # type: ignore[arg-type]
            with self.assertRaises(tc.ToolError) as ctx:
                tc.TvhApi("http://tvh", "u", "p", opener=self.Opener(error)).call("x")
            self.assertIn(text, str(ctx.exception))


class ConfigTest(unittest.TestCase):
    def test_missing_config_aborts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code = tc.main(["-c", str(Path(tmp) / "none.ini"), "check"], api_factory=lambda cfg: FakeApi())
        self.assertEqual(code, tc.EXIT_ABORT)

    def test_password_not_in_repr(self) -> None:
        cfg = tc.Config(url="http://x", username="admin", password="secret")
        self.assertNotIn("secret", repr(cfg))


if __name__ == "__main__":
    unittest.main()
