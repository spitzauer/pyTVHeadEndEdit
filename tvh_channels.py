#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 spitzauer
"""Keep the tvheadend channel list in a CSV file.

The CSV file is the master list: export the current channels, edit numbers,
names, tags and the enabled flag in a spreadsheet, review the difference with
`plan` and write it back with `apply`. tvheadend keeps running; everything goes
through its HTTP API.

Channels are matched by the DVB triplet of their service plus the satellite
namespace (SID:TSID:ONID:NS, the same values as in picon file names). That key
survives rescans and reinstalls, unlike UUIDs and service names.

Workflow:
  export  channels.csv          current state (also serves as a backup)
  check   [channels.csv]        consistency report for the server and the list
  plan    channels.csv          show what apply would change
  apply   channels.csv [--yes]  write the changes (dry run without --yes)
  bouquet favourites            Enigma2 bouquet files (.tv/.radio) from the server
  m3u     channels.m3u          M3U playlist from the server

Examples:
  tvh_channels.py export channels.csv --with-unmapped
  tvh_channels.py check channels.csv
  tvh_channels.py apply channels.csv            # dry run
  tvh_channels.py apply channels.csv --yes
"""
from __future__ import annotations

import argparse
import configparser
import csv
import datetime as dt
import io
import json
import logging
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol

log = logging.getLogger("tvh_channels")

EXIT_OK = 0
EXIT_PARTIAL = 1
EXIT_ABORT = 2
EXIT_INTERRUPTED = 130

DEFAULT_CONFIG = Path(__file__).with_name("tvh_channels.ini")
# "uuid" is only filled when several channels share one service: then the key alone is ambiguous.
COLUMNS = ["number", "name", "tags", "enabled", "key", "service", "provider", "type", "uuid", "note"]
REQUIRED_COLUMNS = {"number", "name", "tags", "enabled", "key"}
GRID_LIMIT = 1_000_000  # tvheadend returns only 50 entries per grid call unless told otherwise
SAVE_CHUNK = 50

# DVB service types (EN 300 468, table 87) that tvheadend reports as dvb_servicetype.
SERVICE_TYPES = {
    0x01: "SDTV", 0x02: "Radio", 0x0A: "Radio", 0x11: "HDTV",
    0x16: "SDTV", 0x19: "HDTV", 0x1F: "UHDTV", 0x20: "UHDTV",
}
RADIO_TYPES = {0x02, 0x0A}

TRUE_WORDS = {"yes", "y", "ja", "j", "true", "1", "on", "x"}
FALSE_WORDS = {"no", "n", "nein", "false", "0", "off", "-"}


class ToolError(Exception):
    """An expected failure: reported as one log line, without a traceback."""


class ConfigError(ToolError):
    """Missing or invalid configuration (exit code 2)."""


# --------------------------------------------------------------------------- model


@dataclass(frozen=True, order=True)
class Number:
    """A channel number, major.minor as in tvheadend. 0 means "no number"."""

    major: int = 0
    minor: int = 0

    @classmethod
    def parse(cls, text: Any) -> "Number":
        # A spreadsheet with a German locale may turn 5.1 into 5,1.
        value = str(text if text is not None else "").strip().replace(",", ".")
        if value in {"", "0"}:
            return cls()
        major, _, minor = value.partition(".")
        if not major.isdigit() or (minor and not minor.isdigit()):
            raise ValueError(f"invalid channel number {value!r}")
        return cls(int(major), int(minor or 0))

    def __bool__(self) -> bool:
        return self.major > 0 or self.minor > 0

    def __str__(self) -> str:
        if not self:
            return ""
        return f"{self.major}.{self.minor}" if self.minor else str(self.major)


@dataclass(frozen=True)
class Key:
    """DVB triplet plus namespace, written like the picon file name parts (hex)."""

    sid: int
    tsid: int
    onid: int
    ns: int

    @classmethod
    def parse(cls, text: str) -> "Key":
        parts = text.strip().split(":")
        if len(parts) != 4:
            raise ValueError(f"invalid key {text!r} (expected SID:TSID:ONID:NS in hex)")
        try:
            sid, tsid, onid, ns = (int(p, 16) for p in parts)
        except ValueError:
            raise ValueError(f"invalid key {text!r} (expected SID:TSID:ONID:NS in hex)") from None
        return cls(sid, tsid, onid, ns)

    def __str__(self) -> str:
        return f"{self.sid:X}:{self.tsid:X}:{self.onid:X}:{self.ns:X}"

    def picon_name(self, service_type: int) -> str:
        return f"1_0_{service_type:X}_{self.sid:X}_{self.tsid:X}_{self.onid:X}_{self.ns:X}_0_0_0"

    def enigma2_ref(self, service_type: int) -> str:
        return f"1:0:{service_type:X}:{self.sid:X}:{self.tsid:X}:{self.onid:X}:{self.ns:X}:0:0:0:"


@dataclass
class Tag:
    uuid: str
    name: str
    enabled: bool


@dataclass
class Service:
    uuid: str
    key: Key | None
    name: str
    provider: str
    service_type: int
    enabled: bool
    created: int
    last_seen: int = 0

    @property
    def type_label(self) -> str:
        return SERVICE_TYPES.get(self.service_type, f"0x{self.service_type:02X}")

    @property
    def is_radio(self) -> bool:
        return self.service_type in RADIO_TYPES

    @property
    def is_tv_or_radio(self) -> bool:
        return self.service_type in SERVICE_TYPES


@dataclass
class Channel:
    uuid: str
    name: str
    number: Number
    enabled: bool
    tag_uuids: list[str]
    service_uuids: list[str]
    has_icon: bool


@dataclass
class ServerState:
    channels: dict[str, Channel]
    tags: dict[str, Tag]
    services: dict[str, Service]

    def channel_services(self, channel: Channel) -> list[Service]:
        return [self.services[u] for u in channel.service_uuids if u in self.services]

    def channel_key(self, channel: Channel) -> Key | None:
        """The key of the channel's first service, which is what the CSV row carries."""
        for service in self.channel_services(channel):
            if service.key is not None:
                return service.key
        return None

    def channel_tag_names(self, channel: Channel) -> list[str]:
        return [self.tags[u].name for u in channel.tag_uuids if u in self.tags]

    def channels_by_key(self, primary_only: bool = False) -> dict[Key, list[Channel]]:
        """Channels per service key. With primary_only, a channel counts only under the key of its
        first service, its programme; further services are fallbacks and never identify it."""
        result: dict[Key, list[Channel]] = {}
        for channel in self.channels.values():
            keys = ([self.channel_key(channel)] if primary_only
                    else [s.key for s in self.channel_services(channel)])
            for key in keys:
                if key is not None and channel not in result.setdefault(key, []):
                    result[key].append(channel)
        return result

    def services_by_key(self) -> dict[Key, list[Service]]:
        result: dict[Key, list[Service]] = {}
        for service in self.services.values():
            if service.key is not None:
                result.setdefault(service.key, []).append(service)
        return result

    def best_service(self, key: Key) -> Service | None:
        """The service for a key when tvheadend has several (duplicate muxes of one transponder):
        enabled first, then the one tvheadend saw most recently."""
        candidates = self.services_by_key().get(key, [])
        return max(candidates, key=lambda s: (s.enabled, s.last_seen), default=None)

    def mapped_service_uuids(self) -> set[str]:
        return {u for c in self.channels.values() for u in c.service_uuids}

    def tag_uuid(self, name: str) -> str | None:
        """Tag UUID by name; an enabled tag wins over a disabled one of the same name."""
        matches = [t for t in self.tags.values() if t.name == name]
        matches.sort(key=lambda t: not t.enabled)
        return matches[0].uuid if matches else None


@dataclass
class Row:
    line: int
    number: Number
    name: str
    tags: list[str]
    enabled: bool
    key: Key | None
    service: str = ""
    provider: str = ""
    type: str = ""
    uuid: str = ""  # channel UUID, only to tell apart channels that share a service
    note: str = ""


# ------------------------------------------------------------------ DVB namespace


def parse_orbital(text: Any) -> int | None:
    """'19.2E' -> 192, '30W' -> -300 (tenths of a degree, west negative)."""
    value = str(text or "").strip().upper()
    if len(value) < 2 or value[-1] not in "EW":
        return None
    try:
        tenths = round(float(value[:-1]) * 10)
    except ValueError:
        return None
    return -tenths if value[-1] == "W" else tenths


def picon_mux_is_valid(onid: int, tsid: int, position: int) -> bool:
    """Port of tvheadend's mpegts_picon_mux_isvalid()."""
    if onid in (0, 0x1111):
        return False
    if onid == 1:
        return position == 192
    if onid == 0x00B1:
        return tsid != 0x00B0
    if onid == 0x0002:
        return abs(position - 282) < 6
    return tsid < 0xFF00


def namespace(mux: dict[str, Any], network: dict[str, Any] | None) -> int | None:
    """The namespace tvheadend puts into picon names (port of mpegts_service_channel_icon()).

    Returns None where tvheadend has no picon name either (unknown satellite position,
    unsupported delivery system).
    """
    delsys = str(mux.get("delsys") or "").upper()
    if delsys.startswith("DVB-S") or "orbital" in mux:
        position = parse_orbital((network or {}).get("orbital_pos"))
        if position is None:
            position = parse_orbital(mux.get("orbital"))
        if position is None or not -1800 <= position <= 1800:
            return None
        ns = (position if position >= 0 else 3600 + position) << 16
        if not picon_mux_is_valid(int(mux.get("onid") or 0), int(mux.get("tsid") or 0), position):
            ns |= (int(mux.get("frequency") or 0) // 1000) & 0x7FFF
            # tvheadend compares the mux orbital position with DVB_POLARISATION_HORIZONTAL (0)
            # here, not the polarisation. Mirrored on purpose so the keys match its picon names.
            if parse_orbital(mux.get("orbital")) == 0:
                ns |= 0x8000
        return ns
    if delsys.startswith(("DVB-C", "ATSC-C")):
        return 0xFFFF0000
    if delsys.startswith("DVB-T"):
        return 0xEEEE0000
    if delsys.startswith("ATSC-T"):
        return 0xDDDD0000
    return None


# --------------------------------------------------------------------------- API


class Api(Protocol):
    def grid(self, path: str) -> list[dict[str, Any]]: ...
    def save_nodes(self, nodes: list[dict[str, Any]]) -> None: ...
    def create_tag(self, conf: dict[str, Any]) -> str: ...
    def create_channel(self, conf: dict[str, Any]) -> str: ...


class TvhApi:
    """Minimal tvheadend HTTP API client (digest or basic auth)."""

    def __init__(self, url: str, username: str, password: str, timeout: float = 30.0,
                 opener: urllib.request.OpenerDirector | None = None) -> None:
        self.url = url.rstrip("/")
        self.timeout = timeout
        if opener is None:
            passwords = urllib.request.HTTPPasswordMgrWithDefaultRealm()
            passwords.add_password(None, self.url, username, password)
            opener = urllib.request.build_opener(
                urllib.request.HTTPDigestAuthHandler(passwords),
                urllib.request.HTTPBasicAuthHandler(passwords),
            )
        self._opener = opener

    def call(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        form = {k: json.dumps(v) if isinstance(v, (dict, list)) else str(v)
                for k, v in (params or {}).items()}
        data = urllib.parse.urlencode(form).encode()
        url = f"{self.url}/api/{path}"
        log.debug("POST %s (%d bytes)", url, len(data))
        try:
            with self._opener.open(urllib.request.Request(url, data=data, method="POST"),
                                   timeout=self.timeout) as response:
                body = response.read()
        except urllib.error.HTTPError as err:
            err.close()
            if err.code == 401:
                raise ToolError(f"{url}: authentication failed (check username/password)") from None
            if err.code == 403:
                raise ToolError(f"{url}: access denied (the tvheadend user needs admin rights)") from None
            raise ToolError(f"{url}: HTTP {err.code} {err.reason}") from None
        except (urllib.error.URLError, OSError) as err:
            raise ToolError(f"{url}: {getattr(err, 'reason', err)}") from None
        try:
            return json.loads(body or b"{}")
        except json.JSONDecodeError:
            raise ToolError(f"{url}: no JSON in the response") from None

    def grid(self, path: str) -> list[dict[str, Any]]:
        return list(self.call(path, {"start": 0, "limit": GRID_LIMIT}).get("entries", []))

    def save_nodes(self, nodes: list[dict[str, Any]]) -> None:
        self.call("idnode/save", {"node": nodes})

    def create_tag(self, conf: dict[str, Any]) -> str:
        return str(self.call("channeltag/create", {"conf": conf}).get("uuid", ""))

    def create_channel(self, conf: dict[str, Any]) -> str:
        return str(self.call("channel/create", {"conf": conf}).get("uuid", ""))


def load_state(api: Api) -> ServerState:
    networks = {n["uuid"]: n for n in api.grid("mpegts/network/grid")}
    muxes = {m["uuid"]: m for m in api.grid("mpegts/mux/grid")}

    services: dict[str, Service] = {}
    for s in api.grid("mpegts/service/grid"):
        key = None
        mux = muxes.get(s.get("multiplex_uuid", ""))
        if mux is not None and s.get("sid") is not None:
            ns = namespace(mux, networks.get(mux.get("network_uuid", "")))
            if ns is not None:
                key = Key(int(s["sid"]) & 0xFFFF, int(mux.get("tsid") or 0), int(mux.get("onid") or 0), ns)
        services[s["uuid"]] = Service(
            uuid=s["uuid"], key=key, name=str(s.get("svcname") or ""),
            provider=str(s.get("provider") or ""), service_type=int(s.get("dvb_servicetype") or 0),
            enabled=bool(s.get("enabled", True)), created=int(s.get("created") or 0),
            last_seen=int(s.get("last_seen") or 0))

    tags = {t["uuid"]: Tag(t["uuid"], str(t.get("name") or ""), bool(t.get("enabled", True)))
            for t in api.grid("channeltag/grid")}

    channels = {}
    for c in api.grid("channel/grid"):
        channels[c["uuid"]] = Channel(
            uuid=c["uuid"], name=str(c.get("name") or ""), number=Number.parse(c.get("number")),
            enabled=bool(c.get("enabled", True)), tag_uuids=list(c.get("tags") or []),
            service_uuids=list(c.get("services") or []), has_icon=bool(c.get("icon_public_url")))
    return ServerState(channels, tags, services)


# --------------------------------------------------------------------------- CSV


def parse_bool(text: str) -> bool:
    value = text.strip().lower()
    if value in TRUE_WORDS:
        return True
    if value in FALSE_WORDS:
        return False
    raise ValueError(f"invalid enabled value {text!r} (use yes or no)")


def split_tags(text: str) -> list[str]:
    tags: list[str] = []
    for tag in (t.strip() for t in text.split(",")):
        if tag and tag not in tags:
            tags.append(tag)
    return tags


def read_csv(path: Path) -> list[Row]:
    """Read the master list. All problems are collected and raised together."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as err:
        raise ToolError(f"{path}: {err.strerror}") from None
    delimiter = ";"
    try:
        delimiter = csv.Sniffer().sniff(text.split("\n", 1)[0], delimiters=";,\t").delimiter
    except csv.Error:
        pass  # keep ";", the format export writes
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter, restkey="_extra")
    header = {h.strip().lower() for h in reader.fieldnames or []}
    missing = REQUIRED_COLUMNS - header
    if missing:
        raise ToolError(f"{path}: missing columns {', '.join(sorted(missing))}")

    rows: list[Row] = []
    errors: list[str] = []
    seen_keys: dict[tuple[Key, str], int] = {}
    for record in reader:
        line = reader.line_num
        values = {k.strip().lower(): (v or "").strip() for k, v in record.items()
                  if isinstance(k, str) and k != "_extra"}
        if not any(values.values()):
            continue
        try:
            key = Key.parse(values["key"]) if values["key"] else None
            row = Row(line=line, number=Number.parse(values["number"]), name=values["name"],
                      tags=split_tags(values["tags"]), enabled=parse_bool(values["enabled"]), key=key,
                      service=values.get("service", ""), provider=values.get("provider", ""),
                      type=values.get("type", ""), uuid=values.get("uuid", ""), note=values.get("note", ""))
        except ValueError as err:
            errors.append(f"line {line}: {err}")
            continue
        if key is not None:
            ident = (key, row.uuid)
            if ident in seen_keys:
                errors.append(f"line {line}: key {key} already used in line {seen_keys[ident]}"
                              + (" with the same uuid" if row.uuid else
                                 " (fill in the uuid column to tell the channels apart)"))
                continue
            seen_keys[ident] = line
        rows.append(row)
    if errors:
        raise ToolError(f"{path}: {len(errors)} invalid line(s):\n  " + "\n  ".join(errors))
    return rows


def write_atomic(path: Path, text: str, encoding: str = "utf-8") -> None:
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(text, encoding=encoding)
    tmp.replace(path)


def set_aside(path: Path) -> Path | None:
    """Keep an existing file instead of overwriting it: name.csv -> name.csv.<timestamp>.bak."""
    if not path.exists():
        return None
    target = path.with_name(f"{path.name}.{dt.datetime.now():%Y%m%d-%H%M%S}.bak")
    path.replace(target)
    return target


def rows_to_csv(rows: Iterable[Row]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";", lineterminator="\n")
    writer.writerow(COLUMNS)
    for r in rows:
        writer.writerow([str(r.number), r.name, ", ".join(r.tags), "yes" if r.enabled else "no",
                         str(r.key) if r.key else "", r.service, r.provider, r.type, r.uuid, r.note])
    return out.getvalue()


def state_rows(state: ServerState, with_unmapped: bool = False) -> list[Row]:
    """The server state as list rows: numbered enabled channels first, by number."""
    rows: list[Row] = []
    shared = {k for k, channels in state.channels_by_key(primary_only=True).items() if len(channels) > 1}
    for channel in state.channels.values():
        services = state.channel_services(channel)
        first = services[0] if services else None
        key = state.channel_key(channel)
        rows.append(Row(line=0, number=channel.number, name=channel.name,
                        tags=state.channel_tag_names(channel), enabled=channel.enabled,
                        key=key, service=first.name if first else "",
                        provider=first.provider if first else "",
                        type=first.type_label if first else "",
                        uuid=channel.uuid if key in shared else ""))
    if with_unmapped:
        # One row per programme: tvheadend may know a transponder twice (duplicate muxes with
        # slightly different frequencies), then each service exists twice with the same key.
        mapped = state.mapped_service_uuids()
        listed = {s.key for c in state.channels.values() for s in state.channel_services(c) if s.key}
        for s in sorted(state.services.values(), key=lambda s: -s.last_seen):
            if (s.uuid not in mapped and s.enabled and s.key is not None and s.key not in listed
                    and s.is_tv_or_radio):
                listed.add(s.key)
                rows.append(Row(line=0, number=Number(), name=s.name, tags=[], enabled=False, key=s.key,
                                service=s.name, provider=s.provider, type=s.type_label))
    rows.sort(key=lambda r: (not r.enabled, not r.number, r.number, r.name.lower()))
    return rows


# ------------------------------------------------------------------------- check


@dataclass
class Finding:
    level: str  # "error", "warning", "info"
    text: str


def check(state: ServerState, rows: list[Row] | None = None, list_mtime: float | None = None,
          picon_dir: Path | None = None) -> list[Finding]:
    findings: list[Finding] = []

    def add(level: str, text: str) -> None:
        findings.append(Finding(level, text))

    numbers: dict[Number, list[Channel]] = {}
    for c in sorted(state.channels.values(), key=lambda c: (c.number, c.name)):
        services = state.channel_services(c)
        label = f"{c.number or '-'} {c.name}"
        if c.enabled:
            if c.number:
                numbers.setdefault(c.number, []).append(c)
            else:
                add("warning", f"channel {label}: enabled but has no number")
            if not services:
                add("error", f"channel {label}: enabled but has no service")
            elif not any(s.enabled for s in services):
                add("error", f"channel {label}: all services are disabled, it shows nothing")
            if not c.has_icon:
                add("warning", f"channel {label}: no logo")
            if picon_dir is not None:
                for s in services[:1]:
                    if s.key and not (picon_dir / f"{s.key.picon_name(s.service_type)}.png").exists():
                        add("warning", f"channel {label}: picon {s.key.picon_name(s.service_type)}.png missing")
        if len(services) > 1:
            names = ", ".join(s.name for s in services)
            add("warning", f"channel {label}: {len(services)} services ({names}); a busy tuner can switch it to the wrong one")
    for number, channels in numbers.items():
        if len(channels) > 1:
            add("error", f"number {number} used by {', '.join(c.name for c in channels)}")
    for key, channels in state.channels_by_key().items():
        if len(channels) > 1:
            add("warning", f"service {key} is mapped to {len(channels)} channels: {', '.join(c.name for c in channels)}")
    duplicates = [services for services in state.services_by_key().values() if len(services) > 1]
    if duplicates:
        mapped = state.mapped_service_uuids()
        used = [d for d in duplicates if any(s.uuid in mapped for s in d)]
        examples: list[str] = []
        for services in used + sorted(duplicates, key=lambda d: d[0].name.lower()):
            name = services[0].name
            if any(ch.isalpha() for ch in name) and name not in examples:
                examples.append(name)
        add("info", f"{len(duplicates)} programme(s) exist as several services with the same key "
                    f"({len(used)} used by channels), usually duplicate muxes of one transponder "
                    f"(e.g. {', '.join(examples[:5])})")
    tag_names: dict[str, int] = {}
    for t in state.tags.values():
        tag_names[t.name] = tag_names.get(t.name, 0) + 1
    for name, count in tag_names.items():
        if count > 1:
            add("warning", f"tag name {name!r} exists {count} times")

    if rows is not None:
        list_numbers: dict[Number, list[Row]] = {}
        for r in rows:
            if r.enabled and r.number:
                list_numbers.setdefault(r.number, []).append(r)
            if r.key is None:
                add("warning", f"list line {r.line} ({r.name}): no key, it cannot be matched")
        for number, same in list_numbers.items():
            if len(same) > 1:
                add("error", f"list: number {number} used in lines {', '.join(str(r.line) for r in same)}")
        services_by_key = state.services_by_key()
        list_keys = {r.key for r in rows if r.key is not None}
        for r in rows:
            if r.key is not None and r.key not in services_by_key:
                add("warning", f"list line {r.line} ({r.name}): service {r.key} no longer exists on the server")
        if list_mtime is not None:
            for s in sorted(state.services.values(), key=lambda s: s.name.lower()):
                if (s.key is not None and s.key not in list_keys and s.enabled and s.is_tv_or_radio
                        and s.created > list_mtime):
                    add("info", f"new service since the list was written: {s.name} ({s.provider}, {s.type_label}, {s.key})")
    return findings


# -------------------------------------------------------------------------- plan


@dataclass
class Update:
    channel: Channel
    row: Row
    fields: dict[str, Any]  # number (str), name, autoname, enabled, tags (names)
    notes: list[str]


@dataclass
class Plan:
    updates: list[Update] = field(default_factory=list)
    creates: list[tuple[Row, Service]] = field(default_factory=list)
    new_tags: list[str] = field(default_factory=list)
    disables: list[Channel] = field(default_factory=list)
    problems: list[Finding] = field(default_factory=list)
    not_listed: list[Channel] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.updates or self.creates or self.new_tags or self.disables)


def make_plan(state: ServerState, rows: list[Row], disable_missing: bool = False) -> Plan:
    plan = Plan()
    channels_by_key = state.channels_by_key(primary_only=True)

    def want_tag(name: str) -> None:
        if state.tag_uuid(name) is None and name not in plan.new_tags:
            plan.new_tags.append(name)

    listed: set[str] = set()
    for r in rows:
        if r.key is None:
            continue
        channels = channels_by_key.get(r.key, [])
        if r.uuid and r.uuid in state.channels:
            # Several channels share this service; the uuid column says which one is meant.
            channels = [state.channels[r.uuid]]
        listed.update(c.uuid for c in channels)
        if len(channels) > 1:
            plan.problems.append(Finding("error", f"line {r.line} ({r.name}): {r.key} is mapped to "
                                                  f"{len(channels)} channels and the uuid column is empty, skipped"))
            continue
        if not channels:
            service = state.best_service(r.key)
            if service is None:
                plan.problems.append(Finding("warning", f"line {r.line} ({r.name}): service {r.key} "
                                                        "not found on the server, skipped"))
            elif r.enabled:
                plan.creates.append((r, service))
                for tag in r.tags:
                    want_tag(tag)
            continue

        channel = channels[0]
        fields: dict[str, Any] = {}
        notes: list[str] = []
        if r.number != channel.number:
            fields["number"] = str(r.number) or "0"
            notes.append(f"number {channel.number or '-'} -> {r.number or '-'}")
        if r.name and r.name != channel.name:
            fields["name"] = r.name
            fields["autoname"] = False  # keep tvheadend from renaming it after the service
            notes.append(f"name {channel.name!r} -> {r.name!r}")
        if r.enabled != channel.enabled:
            fields["enabled"] = r.enabled
            notes.append("enable" if r.enabled else "disable")
        current_tags = state.channel_tag_names(channel)
        if set(r.tags) != set(current_tags):
            fields["tags"] = list(r.tags)
            added = [t for t in r.tags if t not in current_tags]
            removed = [t for t in current_tags if t not in r.tags]
            notes.append("tags " + " ".join([f"+{t}" for t in added] + [f"-{t}" for t in removed]))
            for tag in added:
                want_tag(tag)
        if fields:
            plan.updates.append(Update(channel, r, fields, notes))

    for channel in sorted(state.channels.values(), key=lambda c: (c.number, c.name)):
        if channel.uuid in listed:
            continue
        plan.not_listed.append(channel)
        if disable_missing and channel.enabled:
            plan.disables.append(channel)
    return plan


def format_plan(plan: Plan) -> str:
    lines = []
    for tag in plan.new_tags:
        lines.append(f"  + tag {tag!r}")
    for r, service in plan.creates:
        tags = f", tags {', '.join(r.tags)}" if r.tags else ""
        lines.append(f"  + channel {r.name or service.name!r} ({r.key}, number {r.number or '-'}{tags})")
    for u in plan.updates:
        lines.append(f"  ~ {u.channel.name} ({u.row.key}): " + "; ".join(u.notes))
    for c in plan.disables:
        lines.append(f"  - disable {c.name} (number {c.number or '-'}, not in the list)")
    for p in plan.problems:
        lines.append(f"  ! {p.text}")
    enabled_missing = sum(1 for c in plan.not_listed if c.enabled)
    if plan.not_listed and not plan.disables:
        lines.append(f"  . {len(plan.not_listed)} channel(s) on the server are not in the list "
                     f"({enabled_missing} enabled), left unchanged (--disable-missing disables them)")
    summary = (f"{len(plan.updates)} update(s), {len(plan.creates)} new channel(s), "
               f"{len(plan.new_tags)} new tag(s), {len(plan.disables)} disable(s)")
    return "\n".join([f"Plan: {summary}"] + lines)


def apply_plan(api: Api, state: ServerState, plan: Plan) -> list[str]:
    """Write the plan. Returns the failures (empty when everything worked)."""
    failures: list[str] = []
    tag_uuids: dict[str, str] = {}

    def tag_uuid(name: str) -> str | None:
        return tag_uuids.get(name) or state.tag_uuid(name)

    for name in plan.new_tags:
        try:
            tag_uuids[name] = api.create_tag({"name": name, "enabled": True, "internal": False, "private": False})
            log.info("created tag %s", name)
        except ToolError as err:
            failures.append(f"tag {name}: {err}")

    for r, service in plan.creates:
        conf: dict[str, Any] = {"enabled": True, "services": [service.uuid],
                                "tags": [u for u in map(tag_uuid, r.tags) if u]}
        if r.number:
            conf["number"] = str(r.number)  # tvheadend only accepts split numbers as strings
        if r.name:
            conf["name"] = r.name
            conf["autoname"] = False
        try:
            api.create_channel(conf)
            log.info("created channel %s", r.name or service.name)
        except ToolError as err:
            failures.append(f"channel {r.name or service.name}: {err}")

    nodes: list[dict[str, Any]] = []
    for u in plan.updates:
        node = {"uuid": u.channel.uuid, **u.fields}
        if "tags" in node:
            node["tags"] = [x for x in map(tag_uuid, node["tags"]) if x]
        nodes.append(node)
    nodes.extend({"uuid": c.uuid, "enabled": False} for c in plan.disables)
    for start in range(0, len(nodes), SAVE_CHUNK):
        chunk = nodes[start:start + SAVE_CHUNK]
        try:
            api.save_nodes(chunk)
            log.info("saved %d channel(s)", len(chunk))
        except ToolError as err:
            failures.append(f"saving channels {start + 1}-{start + len(chunk)}: {err}")
    return failures


# ----------------------------------------------------------------------- outputs


def numbered_channels(state: ServerState) -> list[tuple[Channel, Service]]:
    result = []
    for c in sorted(state.channels.values(), key=lambda c: c.number):
        services = state.channel_services(c)
        if c.enabled and c.number and services and services[0].key is not None:
            result.append((c, services[0]))
    return result


def enigma2_bouquet(name: str, entries: list[tuple[Channel, Service]], state: ServerState) -> str:
    """Enigma2 userbouquet: channels in number order, a marker whenever the first tag changes.

    Enigma2 has no channel numbers, only positions, so gaps in the numbering are not kept.
    """
    lines = [f"#NAME {name}"]
    current_group: str | None = None
    markers = 0
    for channel, service in entries:
        tags = state.channel_tag_names(channel)
        group = tags[0] if tags else ""
        if group and group != current_group:
            markers += 1
            lines.append(f"#SERVICE 1:64:{markers:X}:0:0:0:0:0:0:0::{group}")
            lines.append(f"#DESCRIPTION {group}")
        current_group = group
        assert service.key is not None
        lines.append(f"#SERVICE {service.key.enigma2_ref(service.service_type)}")
        lines.append(f"#DESCRIPTION {channel.name}")
    return "\n".join(lines) + "\n"


def m3u_playlist(entries: list[tuple[Channel, Service]], state: ServerState,
                 stream_url: str, logo_url: str, base_url: str) -> str:
    def attr(text: str) -> str:
        return text.replace('"', "'")

    lines = ["#EXTM3U"]
    for channel, service in entries:
        assert service.key is not None
        values = {"url": base_url, "uuid": channel.uuid, "key": str(service.key),
                  "picon": service.key.picon_name(service.service_type)}
        tags = state.channel_tag_names(channel)
        attrs = [f'tvg-chno="{channel.number}"', f'tvg-id="{service.key}"', f'tvg-name="{attr(channel.name)}"']
        if logo_url:
            attrs.append(f'tvg-logo="{attr(logo_url.format(**values))}"')
        if tags:
            attrs.append(f'group-title="{attr(tags[0])}"')
        lines.append(f"#EXTINF:-1 {' '.join(attrs)},{channel.name}")
        lines.append(stream_url.format(**values))
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------------ config


@dataclass(frozen=True)
class Config:
    url: str
    username: str
    password: str = field(repr=False)
    timeout: float = 30.0
    picon_dir: Path | None = None
    stream_url: str = "{url}/stream/channel/{uuid}?profile=pass"
    logo_url: str = ""


def load_config(path: Path) -> Config:
    if not path.exists():
        raise ConfigError(f"{path}: not found (copy tvh_channels.example.ini and fill it in)")
    if os.name == "posix" and path.stat().st_mode & 0o077:
        log.warning("%s is readable by other users, run: chmod 600 %s", path, path)
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(path, encoding="utf-8")
    try:
        tvh = parser["tvheadend"]
        picon_dir = parser.get("check", "picon_dir", fallback="").strip()
        return Config(
            url=tvh["url"].strip(), username=tvh["username"].strip(), password=tvh["password"],
            timeout=tvh.getfloat("timeout", fallback=30.0),
            picon_dir=Path(picon_dir) if picon_dir else None,
            stream_url=parser.get("m3u", "stream_url", fallback=Config.stream_url).strip(),
            logo_url=parser.get("m3u", "logo_url", fallback="").strip())
    except (KeyError, ValueError) as err:
        raise ConfigError(f"{path}: missing or invalid setting {err}") from None


# --------------------------------------------------------------------------- CLI


def cmd_export(args: argparse.Namespace, cfg: Config, api: Api) -> int:
    state = load_state(api)
    rows = state_rows(state, with_unmapped=args.with_unmapped)
    target = Path(args.file)
    if target.exists():
        try:
            notes = {r.key: r.note for r in read_csv(target) if r.key is not None and r.note}
        except ToolError as err:
            log.warning("notes not taken over, the previous list cannot be read (%s)",
                        str(err).splitlines()[0])
            notes = {}
        for r in rows:
            if r.key in notes:
                r.note = notes[r.key]
        kept = set_aside(target)
        log.info("previous list kept as %s", kept)
    write_atomic(target, rows_to_csv(rows), encoding="utf-8-sig")
    enabled = sum(1 for r in rows if r.enabled)
    log.info("wrote %s: %d rows (%d enabled channels)", target, len(rows), enabled)
    return EXIT_OK


def cmd_check(args: argparse.Namespace, cfg: Config, api: Api) -> int:
    rows = mtime = None
    if args.file:
        rows = read_csv(Path(args.file))
        mtime = Path(args.file).stat().st_mtime
    state = load_state(api)
    findings = check(state, rows, mtime, cfg.picon_dir)
    for level in ("error", "warning", "info"):
        for f in (f for f in findings if f.level == level):
            print(f"{level.upper():7} {f.text}")
    counts = {lvl: sum(1 for f in findings if f.level == lvl) for lvl in ("error", "warning", "info")}
    enabled = sum(1 for c in state.channels.values() if c.enabled)
    print(f"Checked {len(state.channels)} channels ({enabled} enabled), {len(state.services)} services: "
          f"{counts['error']} error(s), {counts['warning']} warning(s), {counts['info']} note(s)")
    return EXIT_PARTIAL if counts["error"] else EXIT_OK


def cmd_plan(args: argparse.Namespace, cfg: Config, api: Api) -> int:
    rows = read_csv(Path(args.file))
    plan = make_plan(load_state(api), rows, disable_missing=args.disable_missing)
    print(format_plan(plan))
    return EXIT_OK


def cmd_apply(args: argparse.Namespace, cfg: Config, api: Api) -> int:
    path = Path(args.file)
    rows = read_csv(path)
    state = load_state(api)
    plan = make_plan(state, rows, disable_missing=args.disable_missing)
    print(format_plan(plan))
    if plan.empty:
        print("Nothing to do.")
        return EXIT_OK
    if not args.yes:
        print("Dry run: nothing was changed. Run again with --yes to apply.")
        return EXIT_OK
    backup_dir = Path(args.backup_dir) if args.backup_dir else path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"channels-{dt.datetime.now():%Y%m%d-%H%M%S}.csv"
    write_atomic(backup, rows_to_csv(state_rows(state, with_unmapped=True)), encoding="utf-8-sig")
    log.info("backup of the server state: %s", backup)
    failures = apply_plan(api, state, plan)
    rest = make_plan(load_state(api), rows, disable_missing=args.disable_missing)
    for failure in failures:
        log.error("%s", failure)
    if rest.empty:
        print("Applied. The server now matches the list.")
    else:
        print("Applied, but the server still differs:\n" + format_plan(rest))
    return EXIT_PARTIAL if failures or not rest.empty else EXIT_OK


def cmd_bouquet(args: argparse.Namespace, cfg: Config, api: Api) -> int:
    state = load_state(api)
    entries = numbered_channels(state)
    base = Path(args.basename)
    tv = [e for e in entries if not e[1].is_radio]
    radio = [e for e in entries if e[1].is_radio]
    write_atomic(base.with_name(base.name + ".tv"), enigma2_bouquet(f"{args.name} (TV)", tv, state))
    write_atomic(base.with_name(base.name + ".radio"), enigma2_bouquet(f"{args.name} (Radio)", radio, state))
    log.info("wrote %s.tv (%d channels) and %s.radio (%d channels)", base, len(tv), base, len(radio))
    return EXIT_OK


def cmd_m3u(args: argparse.Namespace, cfg: Config, api: Api) -> int:
    state = load_state(api)
    entries = numbered_channels(state)
    text = m3u_playlist(entries, state, cfg.stream_url, cfg.logo_url, cfg.url)
    write_atomic(Path(args.file), text)
    log.info("wrote %s (%d channels)", args.file, len(entries))
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                     epilog=__doc__.split("\n\n", 1)[1],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-c", "--config", type=Path, default=DEFAULT_CONFIG, help="ini file (default: %(default)s)")
    parser.add_argument("-v", "--verbose", action="store_true", help="show API calls")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("export", help="write the current channels to a CSV file")
    p.add_argument("file")
    p.add_argument("--with-unmapped", action="store_true",
                   help="also list TV/radio services without a channel (disabled rows)")
    p.set_defaults(handler=cmd_export)

    p = sub.add_parser("check", help="report problems on the server and in the list")
    p.add_argument("file", nargs="?")
    p.set_defaults(handler=cmd_check)

    for name, handler, text in (("plan", cmd_plan, "show what apply would change"),
                                ("apply", cmd_apply, "write the list to tvheadend (dry run without --yes)")):
        p = sub.add_parser(name, help=text)
        p.add_argument("file")
        p.add_argument("--disable-missing", action="store_true",
                       help="disable channels that are not in the list")
        if name == "apply":
            p.add_argument("--yes", action="store_true", help="really apply the changes")
            p.add_argument("--backup-dir", help="where to keep the server state before applying "
                                                "(default: backups/ next to the list)")
        p.set_defaults(handler=handler)

    p = sub.add_parser("bouquet", help="write Enigma2 bouquet files from the server")
    p.add_argument("basename", help="output name without extension, e.g. userbouquet.favourites")
    p.add_argument("--name", default="Favourites", help="bouquet name (default: %(default)s)")
    p.set_defaults(handler=cmd_bouquet)

    p = sub.add_parser("m3u", help="write an M3U playlist from the server")
    p.add_argument("file")
    p.set_defaults(handler=cmd_m3u)
    return parser


class _Formatter(logging.Formatter):
    """Plain messages for INFO and DEBUG, a level prefix for everything louder."""

    def format(self, record: logging.LogRecord) -> str:
        message = super().format(record)
        return message if record.levelno <= logging.INFO else f"{record.levelname}: {message}"


def main(argv: list[str] | None = None, api_factory: Callable[[Config], Api] | None = None) -> int:
    args = build_parser().parse_args(argv)
    handler = logging.StreamHandler()
    handler.setFormatter(_Formatter("%(message)s"))
    log.handlers[:] = [handler]
    log.setLevel(logging.DEBUG if args.verbose else logging.INFO)
    log.propagate = False
    try:
        cfg = load_config(args.config)
        api = (api_factory or (lambda c: TvhApi(c.url, c.username, c.password, c.timeout)))(cfg)
        return args.handler(args, cfg, api)
    except ConfigError as err:
        log.error("%s", err)
        return EXIT_ABORT
    except ToolError as err:
        log.error("%s", err)
        return EXIT_ABORT
    except KeyboardInterrupt:
        log.error("interrupted")
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    sys.exit(main())
