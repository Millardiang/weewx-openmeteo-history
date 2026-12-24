# weewx-openmeteo

Adds historical weather from [Open-Meteo](https://open-meteo.com) to a WeeWX
database, and fills gaps in a station's own records. Any skin that reads the
WeeWX database can then use it. If DivumWX is installed, its extras database
(cloud cover, sunshine, VPD, air density) is filled as well.

Needs WeeWX 5. No other Python packages.

## Install

    weectl extension install weewx-openmeteo.zip

Use `sudo` with a package install, or activate the virtual environment first
with a pip install. No restart is needed.

WeeWX has no official way for an extension to add a `weectl` command, so the
installer asks to add a few marked lines to WeeWX's own `weectl.py`. If you say
no, use `python3 .../bin/user/openmeteo_history.py` instead of
`weectl openmeteo`. A WeeWX upgrade replaces `weectl.py`; to add the lines again:

    python3 .../bin/user/openmeteo_history.py hook add

## Use

    weectl openmeteo import --from=2000-01-01 --to=2024-12-31
    weectl openmeteo fill-gaps
    weectl openmeteo status --follow

| Command | What it does |
|---|---|
| `import` | Adds hourly records on days that have no records at all |
| `fill-gaps` | Adds hourly records in whole clock hours that have none |
| `status` | Shows how a run is getting on, from any terminal |

`import` and `fill-gaps` show what they found, download it, print yearly figures
to compare with what you expect, and then ask before writing. `--dry-run` stops
before writing; `-y` does not ask. See `--help` for the other options.

Latitude and longitude come from `[Station]` in `weewx.conf`, unless you give
`--latitude` and `--longitude`.

### While weewxd is running

It can keep running. The database is read and written in short pieces with
pauses, so that weewxd is not locked out. Progress is shown on the screen, in
`status`, and at each quarter in the WeeWX log.

To log out during a long run:

    nohup weectl openmeteo import --from=2000-01-01 -y > openmeteo.log 2>&1 &

If a run is interrupted, give the same command again and it carries on.

## What it does to your data

* Records you already have are never changed or removed.
* An SQLite database is copied first, to `*.before-openmeteo-DATE` beside it.
  Delete old copies when you are happy. MySQL is not backed up here, and has
  not been tested.
* Added records have an interval of 60 minutes and are modelled, not measured.
  Gusts and heavy showers are often lower than a station would record.
* On a day that is partly filled, a modelled hour can become that day's high,
  low or peak gust. The station's own highs and lows otherwise stay.
* ERA5 is published several days late, so nothing is added for the last 10 days.
* Hours in which WeeWX has records but no outdoor temperature are counted, and
  left alone.

To go back: stop WeeWX, replace the database with the copy, and start it again.
Anything recorded since the copy was made is lost.

Downloads are kept in `openmeteo/` beside the databases, and can be deleted.

## Uninstall

    python3 .../bin/user/openmeteo_history.py hook remove
    weectl extension uninstall openmeteo

Imported records stay in the database.

## Data credit

Weather data by [Open-Meteo.com](https://open-meteo.com), CC BY 4.0, free for
non-commercial use. Generated using Copernicus Climate Change Service
information (ERA5 and ERA5-Land).

## Licence

GPLv3
