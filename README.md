pyTVHeadEndEdit
===============

Keep the [tvheadend](https://tvheadend.org/) channel list in a CSV file: export it, edit numbers,
names, tags and the enabled flag in a spreadsheet, review the difference and write it back.

`tvh_channels.py` talks to the running tvheadend through its HTTP API, so tvheadend keeps running
and nothing touches its config files. The CSV file is the master list. It can live in git, and it
can be applied again after a rescan or a reinstall.

Requirements: Python 3.10 or newer (standard library only), tvheadend 4.2 or newer, and a tvheadend
user with admin rights (digest or basic authentication).


Quick start
-----------

```sh
cp tvh_channels.example.ini tvh_channels.ini && chmod 600 tvh_channels.ini   # then edit it
./tvh_channels.py export channels.csv      # current state of the server
./tvh_channels.py check channels.csv       # problems on the server and in the list
# edit channels.csv in LibreOffice/Excel (separator ";", UTF-8)
./tvh_channels.py plan channels.csv        # what would change
./tvh_channels.py apply channels.csv       # dry run: shows the plan, changes nothing
./tvh_channels.py apply channels.csv --yes # back up the server state, apply, verify
```


The list
--------

| Column     | Editable | Meaning |
|------------|----------|---------|
| `number`   | yes | Channel number, `5` or `5.1` (major.minor). Empty means no number. |
| `name`     | yes | Channel name. Empty leaves the name on the server unchanged. A new name also switches off tvheadend's automatic naming, so it is kept. |
| `tags`     | yes | Comma-separated tag names. Tags that do not exist yet are created. |
| `enabled`  | yes | `yes` or `no` (`ja`/`nein`, `1`/`0` also work). |
| `key`      | no  | Identifies the channel, see below. |
| `service`, `provider`, `type` | no | For reading only: the channel's service. |
| `uuid`     | no  | Only filled when several channels share one service. It tells them apart. |
| `note`     | yes | Free text. `export` carries it over into the new file. |

Rows can be sorted and reordered freely; the column order does not matter either.

**The key** is the DVB triplet of the channel's (first) service plus the satellite namespace:
`SID:TSID:ONID:NS` in hex, for example `283D:3FB:1:C00000` for Das Erste HD on Astra 19.2°E. These
are the same values as in picon file names (`1_0_19_283D_3FB_1_C00000_0_0_0.png`), computed the way
tvheadend computes them. Unlike UUIDs and service names, the key survives rescans and reinstalls.
A channel is identified by the key of its first service only. Further services are fallbacks and
never match a row.


Commands
--------

`export FILE [--with-unmapped]`
: Writes the server state as a list, enabled channels first, sorted by number. An existing file is
  kept as `FILE.<timestamp>.bak`. `--with-unmapped` adds TV and radio services that have no channel
  yet, as disabled rows without number. To create a channel, set `enabled` to `yes` and give it a
  number. Each programme appears only once, even when tvheadend knows a transponder twice (duplicate
  muxes with slightly different frequencies, each repeating all services). A new channel then gets
  the service tvheadend has seen most recently.

`check [FILE]`
: Reports channels that cannot work or are inconsistent:
  - enabled channels without a service, or whose services are all disabled
  - duplicate numbers
  - channels with several services (a busy tuner can switch them to the wrong service)
  - services shared by several channels
  - enabled channels without a logo

  With a list, it also reports:
  - duplicate numbers in the list
  - services that no longer exist
  - services that appeared after the list was written

  Exit code 1 if there are errors.

`plan FILE [--disable-missing]`
: Shows what `apply` would change: new tags, new channels, changed number, name, tags, enabled.
  Channels on the server that are not in the list stay as they are; `--disable-missing` disables
  them.

`apply FILE [--yes] [--disable-missing] [--backup-dir DIR]`
: Without `--yes` it only prints the plan. With `--yes` it first exports the complete server state to
  `backups/channels-<timestamp>.csv` next to the list, then creates tags and channels and saves the
  changes in batches. Finally it compares the server with the list again.

`bouquet BASENAME [--name NAME]`
: Writes Enigma2 bouquets `BASENAME.tv` and `BASENAME.radio` from the server: enabled channels in
  number order, with a marker whenever the first tag changes. Enigma2 has no channel numbers, so gaps
  are not kept. tvheadend itself can import such a file (Configuration → Channel/EPG → Bouquets,
  external URL `file:///…`). Its parser cuts marker names at the first space, though.

`m3u FILE`
: Writes an M3U playlist (`tvg-chno`, `tvg-id`, `tvg-name`, `tvg-logo`, `group-title`). Stream and logo
  URLs come from the templates in the ini file.

Global options: `-c/--config FILE` (default `tvh_channels.ini` next to the script) and
`-v/--verbose` (shows the API calls). Exit codes: 0 ok, 1 errors found or partly failed,
2 configuration or connection problem, 130 interrupted.


Limits
------

- The mapping between channels and services is read, never changed.
- Keys exist for DVB-S, DVB-C, DVB-T and ATSC services. IPTV channels have no DVB triplet; they
  are exported without key and left alone.
- A channel without any service has no key and cannot be matched.


Tests
-----

```sh
python3 -m unittest discover -s tests
```

The tests run against recorded-style API data in `tests/fixtures/server.json`. No tvheadend needed.


History
-------

Version 1 (2014–2015, tag `v1-legacy`) edited tvheadend's config files directly and matched services
by name and provider. Since tvheadend 4.2 the services are stored inside binary mux files, so that
approach no longer works. This version keeps the idea (the channel list as a spreadsheet, Enigma2
output) and uses the API instead.


License
-------

GPL-3.0-or-later, see [LICENSE](LICENSE). The picon namespace computation in `tvh_channels.py` follows
tvheadend's own code (`mpegts_service_channel_icon()` and `mpegts_picon_mux_isvalid()`), which is
also licensed under the GPL v3.
