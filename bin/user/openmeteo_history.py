# weewx-openmeteo: add Open-Meteo history to a WeeWX database.
# Copyright (C) 2026 Ian Millard
# Distributed under the terms of the GNU General Public License v3 (GPLv3): see LICENSE.
"""Add historical weather from Open-Meteo to WeeWX, and fill gaps in a
station's own records.

    weectl openmeteo import --from=2010-01-01 --to=2024-12-31
    weectl openmeteo fill-gaps
    weectl openmeteo status

The same commands work without the weectl hook, using the Python that WeeWX
runs under:

    python3 openmeteo_history.py import --from=2010-01-01 --to=2024-12-31

weewxd can keep running. Its default is to wait five seconds for a locked
SQLite database and then give up, so everything here that touches a database
is done in short pieces, with a pause after each write.

Existing records are never changed. 'import' skips a day on which there is any
record, and 'fill-gaps' an hour in which there is one.

Open-Meteo's metric values are converted to the unit system each database
already uses before they are written.

Weather data by Open-Meteo.com, https://open-meteo.com/ (CC BY 4.0, free for
non-commercial use), generated from Copernicus Climate Change Service
information (ERA5 and ERA5-Land).
"""
import argparse
import contextlib
import datetime
import itertools
import json
import logging
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import fcntl
except ImportError:
    fcntl = None

VERSION = '1.0.1'
CREDIT = 'Weather data by Open-Meteo.com  https://open-meteo.com/  (CC BY 4.0)'
log = logging.getLogger(__name__)

API = 'https://archive-api.open-meteo.com/v1/archive'
# One reanalysis for every year. Open-Meteo's default ("best match") moves to
# a different model in 2017, which could look like a change in the climate.
MODEL = 'era5_seamless'
DELAY_DAYS = 10             # ERA5 is published roughly five to eight days late
EXTRAS_BINDING = 'divumwx_extras_binding'

LOCK_TARGET = 0.5           # seconds to hold the database, while weewxd runs
LOCK_TARGET_ALONE = 2.0     # ... and when it does not
MAX_DAYS = 30               # days in one write, at most

# Open-Meteo name -> the unit it must come back in
VARIABLES = {
    'temperature_2m': '\u00b0C',
    'relative_humidity_2m': '%',
    'pressure_msl': 'hPa',
    'surface_pressure': 'hPa',
    'precipitation': 'mm',
    'wind_speed_10m': 'm/s',
    'wind_direction_10m': '\u00b0',
    'wind_gusts_10m': 'm/s',
    'shortwave_radiation': 'W/m\u00b2',
    'et0_fao_evapotranspiration': 'mm',
    'cloud_cover': '%',
    'sunshine_duration': 's',
}
# An hour without all of these is not used.
ESSENTIAL = ('temperature_2m', 'relative_humidity_2m', 'pressure_msl',
             'precipitation', 'wind_speed_10m')


class Stopped(Exception):
    """Something the user has to know about. Nothing is left half done."""


# ================================================================ progress

def hms(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return '%ds' % seconds
    if seconds < 3600:
        return '%dm %02ds' % (seconds // 60, seconds % 60)
    return '%dh %02dm' % (seconds // 3600, seconds % 3600 // 60)


class Progress:
    """Progress on the screen, in the WeeWX log, and in a small file that
    'weectl openmeteo status' reads from another terminal."""

    def __init__(self, path, command):
        self.path = path
        self.tty = sys.stdout.isatty()
        self.state = {'command': command, 'pid': os.getpid(), 'state': 'running',
                      'started': time.time(), 'phase': '', 'done': 0, 'total': 0,
                      'detail': '', 'message': ''}
        self.drawn = self.saved = 0
        self.open_line = False

    def phase(self, name, total):
        self.close_line()
        self.state.update(phase=name, done=0, total=total, detail='', phase_started=time.time())
        self.printed = self.logged = 0
        self.save()
        log.info('%s: started', name)

    def update(self, done, detail=''):
        s, now = self.state, time.time()
        s.update(done=done, detail=detail)
        final = done >= s['total']
        if final or now - self.saved >= 1:
            self.save()
        pct = 100 * done // s['total'] if s['total'] else 100
        if self.tty:
            if final or now - self.drawn >= 0.25:
                self.drawn = now
                width = shutil.get_terminal_size((80, 24)).columns - 1
                print('\r' + render(s)[:width].ljust(width), end='', flush=True)
                self.open_line = True
        elif final or pct >= self.printed + 20:
            self.printed = pct - pct % 20
            print(render(s), flush=True)
        if final or pct >= self.logged + 25:
            self.logged = pct - pct % 25
            log.info('%s: %d%% %s', s['phase'], pct, detail)
        if final:
            self.close_line()

    def note(self, text):
        self.close_line()
        print('  ' + text, flush=True)

    def close_line(self):
        if self.open_line:
            print(flush=True)
            self.open_line = False

    def finish(self, state, message):
        self.close_line()
        self.state.update(state=state, message=message, ended=time.time())
        self.save()
        (log.info if state == 'finished' else log.error)('%s: %s', state, message)

    def save(self):
        self.saved = self.state['updated'] = time.time()
        try:
            with open(self.path + '.tmp', 'w') as f:
                json.dump(self.state, f)
            os.replace(self.path + '.tmp', self.path)
        except OSError:
            pass


def render(s):
    """One line: what, a bar, how far, how long to go."""
    total = s['total'] or 1
    part = min(1.0, s['done'] / total)
    bar = '#' * int(20 * part) + '-' * (20 - int(20 * part))
    line = '  %-25s [%s] %3d%%' % (s['phase'], bar, int(100 * part))
    spent = s['updated'] - s.get('phase_started', s['started']) if part >= 1 \
        else time.time() - s.get('phase_started', s['started'])
    if part >= 1:
        line += '  took %s' % hms(spent)
    elif part > 0.02 and spent > 3:
        line += '  about %s left' % hms(spent / part * (1 - part))
    return line + ('  ' + s['detail'] if s['detail'] else '')


# ================================================================ time

def day_start(ts):
    """Local midnight at the start of the WeeWX day a record belongs to. A
    record stamped exactly midnight belongs to the day just ended."""
    t = time.localtime(ts - 1)
    return int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1)))


def next_day(day):
    t = time.localtime(day)
    return int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday + 1, 0, 0, 0, 0, 0, -1)))


def midnight(date):
    return int(time.mktime(date.timetuple()))


def utc_date(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).date()


def show(ts):
    return time.strftime('%a %d %b %Y %H:%M', time.localtime(ts))


# ================================================================ Open-Meteo

class Source:
    """Hourly data for one place, downloaded a year at a time and kept."""

    def __init__(self, folder, lat, lon, model):
        self.folder, self.lat, self.lon, self.model = folder, lat, lon, model
        self.spans = {}

    def need(self, stamps):
        """Work out which dates to ask for, from the hours that are needed."""
        for ts in stamps:
            d = utc_date(ts)
            a, b = self.spans.get(d.year, (d, d))
            self.spans[d.year] = (min(a, d), max(b, d))

    def _path(self, year):
        a, b = self.spans[year]
        return os.path.join(self.folder, 'openmeteo_%s_%s_%s_%s_%s.json'
                            % (self.lat, self.lon, self.model, a, b))

    def download(self, progress):
        years = sorted(self.spans)
        progress.phase('Downloading', len(years))
        fetched = False
        for i, year in enumerate(years):
            progress.update(i, str(year))
            if not os.path.exists(self._path(year)):
                if fetched:
                    time.sleep(6)       # the free service has a limit per minute
                self._fetch(year, progress)
                fetched = True
        progress.update(len(years))

    def _fetch(self, year, progress):
        a, b = self.spans[year]
        url = API + '?' + urllib.parse.urlencode({
            'latitude': self.lat, 'longitude': self.lon,
            'start_date': a.isoformat(), 'end_date': b.isoformat(),
            'hourly': ','.join(VARIABLES), 'models': self.model,
            'wind_speed_unit': 'ms', 'timeformat': 'unixtime', 'timezone': 'GMT',
        })
        request = urllib.request.Request(url, headers={'User-Agent': 'weewx-openmeteo/' + VERSION})
        for attempt in range(6):
            try:
                with urllib.request.urlopen(request, timeout=120) as r:
                    data = json.loads(r.read().decode('utf-8'))
                break
            except urllib.error.HTTPError as e:
                body = e.read().decode('utf-8', 'replace')[:300]
                if e.code != 429 and e.code < 500:
                    raise Stopped('Open-Meteo refused the request for %s (HTTP %s): %s' % (year, e.code, body))
                reason = 'HTTP %s' % e.code
            except (urllib.error.URLError, OSError, ValueError) as e:
                reason = str(e)
            if attempt == 5:
                raise Stopped('Could not download %s (%s). Run the same command later: '
                              'the years already downloaded are kept.' % (year, reason))
            progress.note('%s: %s, trying again in 65 seconds' % (year, reason))
            time.sleep(65)
        self._check(data, year)
        path = self._path(year)
        with open(path + '.tmp', 'w', encoding='utf-8') as f:
            json.dump(data, f)
        os.replace(path + '.tmp', path)

    def _check(self, data, year):
        """The columns of a reply, once it is known to be what was asked for."""
        hourly, units = data.get('hourly'), data.get('hourly_units', {})
        if not hourly or not hourly.get('time'):
            raise Stopped('No hourly data in the reply for %s: %s' % (year, str(data)[:300]))
        out = {}
        for name, unit in VARIABLES.items():
            key = name if name in hourly else '%s_%s' % (name, self.model)
            values = hourly.get(key)
            if values is None or len(values) != len(hourly['time']):
                raise Stopped('%s is missing or incomplete for %s.' % (name, year))
            if units.get(key) not in (unit, None):
                raise Stopped('%s came back in %r, expected %r.' % (name, units.get(key), unit))
            if name in ESSENTIAL and all(v is None for v in values):
                raise Stopped('Open-Meteo has no %s for %s.' % (name, year))
            out[name] = values
        return hourly['time'], out

    def hours(self, wanted):
        """Yield (time, {variable: value}) in order for the hours in wanted.
        Only one year is in memory at a time."""
        for year in sorted(self.spans):
            with open(self._path(year), encoding='utf-8') as f:
                times, columns = self._check(json.load(f), year)
            for i, ts in enumerate(times):
                if ts in wanted:
                    h = {k: v[i] for k, v in columns.items()}
                    if all(h[k] is not None for k in ESSENTIAL):
                        yield int(ts), h


# ================================================================ records

def altitude_m(cfg):
    from weewx.units import convert
    try:
        value, unit = cfg['Station']['altitude']
        return convert((float(value), unit.strip(), 'group_altitude'), 'meter')[0]
    except Exception:
        return None


def make_records(ts, h, alt):
    """(main record, extras record) for one hour, in WeeWX's METRICWX units:
    degree C, mbar, mm, m/s."""
    import weewx
    import weewx.wxformulas as wx
    t, rh = h['temperature_2m'], h['relative_humidity_2m']
    ws, bar = h['wind_speed_10m'], h['pressure_msl']
    rain = h['precipitation']
    have_th = t is not None and rh is not None and rh > 0
    base = {'dateTime': ts, 'usUnits': weewx.METRICWX, 'interval': 60}
    cloudbase = wx.cloudbase_Metric(t, rh, alt) if have_th and alt is not None else None

    main = dict(base)
    main.update({
        'outTemp': t, 'outHumidity': rh,
        'barometer': bar, 'pressure': h['surface_pressure'],
        'windSpeed': ws, 'windGust': h['wind_gusts_10m'],
        # WeeWX has no direction for a calm
        'windDir': h['wind_direction_10m'] if ws else None,
        'windrun': ws * 3.6 if ws is not None else None,
        'rain': rain, 'rainRate': rain,
        'radiation': h['shortwave_radiation'],
        'ET': h['et0_fao_evapotranspiration'],
        'cloudbase': cloudbase,
    })
    if have_th:
        main['dewpoint'] = wx.dewpointC(t, rh)
        main['heatindex'] = wx.heatindexC(t, rh)
        main['humidex'] = wx.humidexC(t, rh)
        if ws is not None:
            main['windchill'] = wx.windchillMetricWX(t, ws)
            main['appTemp'] = wx.apptempC(t, rh, ws)

    extras = dict(base)
    extras.update({'cloudcover': h['cloud_cover'], 'cloudbase': cloudbase})
    if h['sunshine_duration'] is not None:
        extras['sunshine_time'] = h['sunshine_duration'] / 60.0
        extras['sunshine_time_hours'] = h['sunshine_duration'] / 3600.0
    if have_th:
        # The same formulas as user/divumwx.py
        es = 0.61078 * math.exp(17.27 * t / (t + 237.3))            # kPa
        extras['vpd'] = max(0.0, es * (1 - rh / 100.0)) * 10.0       # mbar
        if bar is not None:
            e = rh / 100.0 * 6.112 * math.exp(17.67 * t / (t + 243.5))
            tk = t + 273.15
            extras['AirDensity'] = (e * 100 / (461.4964 * tk)) + ((bar - e) * 100 / (287.0531 * tk))
    return ({k: v for k, v in main.items() if v is not None},
            {k: v for k, v in extras.items() if v is not None})


def yearly_summary(hours):
    """Yearly figures, to compare with what you expect for the place."""
    print('\n  year   hours   mean C    min C    max C   rain mm   max gust m/s')
    n = 0
    for year, group in itertools.groupby(hours, lambda x: time.localtime(x[0] - 1).tm_year):
        count, total, low, high, rain, gust = 0, 0.0, 99.0, -99.0, 0.0, 0.0
        for _, h in group:
            t = h['temperature_2m']
            count += 1
            total += t
            low, high = min(low, t), max(high, t)
            rain += h['precipitation']
            gust = max(gust, h['wind_gusts_10m'] or 0.0)
        n += count
        print('  %d  %6d   %6.1f   %6.1f   %6.1f   %7.0f   %8.1f'
              % (year, count, total / count, low, high, rain, gust))
    print()
    return n


# ================================================================ database

def weewxd_running():
    try:
        out = subprocess.run(['ps', '-eo', 'args'], stdout=subprocess.PIPE,
                             universal_newlines=True).stdout
    except OSError:
        return True         # cannot tell, so be careful
    return any(os.path.basename(w) in ('weewxd', 'weewxd.py')
               for line in out.splitlines() for w in line.split()[:4])


class Target:
    """One database, and which hours it needs."""

    def __init__(self, cfg, binding, which, label):
        import weewx.manager
        self.cfg, self.binding, self.which, self.label = cfg, binding, which, label
        db = weewx.manager.get_database_dict_from_config(cfg, cfg['DataBindings'][binding]['database'])
        self.path = None
        if 'sqlite' in str(db.get('driver', '')).lower():
            self.path = os.path.join(db.get('SQLITE_ROOT', ''), db['database_name'])
        self.wanted, self.taken_days, self.no_temp = [], 0, 0

    def open(self):
        import weewx.manager
        dbm = weewx.manager.open_manager_with_config(self.cfg, self.binding)
        if self.path:
            dbm.connection.connection.execute('PRAGMA busy_timeout = 3000')
        return dbm

    def scan(self, first_ts, last_ts, by_hour, progress, exclude):
        """Find the hours to add between two times."""
        import weewx.units
        with self.open() as dbm:
            self.columns = [c for c in dbm.sqlkeys if c not in exclude]
            self.usys = dbm.std_unit_system or weewx.units.unit_constants[
                self.cfg.get('StdConvert', {}).get('target_unit', 'US').upper()]
            self.first = dbm.firstGoodStamp()
            if first_ts is None:
                first_ts = self.first or last_ts
            stamps = range((int(first_ts) // 3600 + 1) * 3600, int(last_ts) + 1, 3600)
            blank = blank_records(dbm, first_ts, last_ts)
            temp = 'outTemp' if 'outTemp' in dbm.sqlkeys else 'NULL'
            covered, with_temp, days = set(), set(), set()
            begin, end = int(first_ts) - 7200, int(last_ts) + 86400
            progress.phase('Reading ' + self.label, end - begin)
            # A month at a time: one long read would keep weewxd from writing
            for a in range(begin, end, 30 * 86400):
                b = min(a + 30 * 86400, end)
                progress.update(a - begin, time.strftime('%b %Y', time.localtime(a)))
                for ts, minutes, t in list(dbm.genSql(
                        'SELECT dateTime, `interval`, %s FROM %s WHERE dateTime > ? AND dateTime <= ?'
                        % (temp, dbm.table_name), (a, b))):
                    if ts in blank:
                        continue
                    days.add(day_start(ts))
                    start = ts - int((minutes or 1) * 60)
                    for h in range((start // 3600 + 1) * 3600, -(-ts // 3600) * 3600 + 1, 3600):
                        covered.add(h)
                        if t is not None:
                            with_temp.add(h)
            # A day whose records were purged but whose summary was kept
            for obs in ('outTemp', 'barometer'):
                if obs in dbm.daykeys:
                    days.update(r[0] for r in list(dbm.genSql(
                        'SELECT dateTime FROM %s_day_%s WHERE count > 0' % (dbm.table_name, obs))))
            progress.update(end - begin)
        self.used_days = days
        if by_hour:
            self.wanted = [ts for ts in stamps if ts not in covered]
            self.no_temp = sum(1 for ts in stamps if ts in covered and ts not in with_temp)
        else:
            self.wanted = [ts for ts in stamps if day_start(ts) not in days]
            self.taken_days = len({day_start(ts) for ts in stamps} & days)

    def back_up(self, progress):
        """A consistent copy of the SQLite file beside it, made in small
        steps so that weewxd can write in between."""
        size = os.path.getsize(self.path)
        if shutil.disk_usage(os.path.dirname(self.path)).free < size * 2 + 200e6:
            raise Stopped('Not enough free disk space beside %s for a backup and the new data.' % self.path)
        dest = '%s.before-openmeteo-%s' % (self.path, time.strftime('%Y%m%d-%H%M%S'))
        progress.phase('Backing up ' + self.label, size)
        page = [4096, None, 0]

        def step(status, remaining, total):
            if page[1] is not None and remaining > page[1]:
                page[2] += 1        # weewxd wrote, so SQLite began again
                if page[2] > 5:
                    raise Stopped('The backup of %s keeps being overtaken by WeeWX writing to it. '
                                  'Stop WeeWX for this run, or make your own backup and add '
                                  '--no-backup.' % self.path)
            page[1] = remaining
            progress.update(min((total - remaining) * page[0], size - 1))

        src, dst = sqlite3.connect(self.path, timeout=30), sqlite3.connect(dest)
        try:
            page[0] = src.execute('PRAGMA page_size').fetchone()[0]
            src.backup(dst, pages=1000, progress=step, sleep=0.02)
            ok = dst.execute('PRAGMA quick_check').fetchone()[0]
        except BaseException:
            dst.close()
            os.remove(dest)
            raise
        finally:
            dst.close()
            src.close()
        if ok != 'ok':
            raise Stopped('The backup of %s failed its check: %s' % (self.path, ok))
        st = os.stat(self.path)
        with contextlib.suppress(OSError):
            os.chown(dest, st.st_uid, st.st_gid)
        progress.update(size)
        progress.note(dest)

    def write(self, source, altitude, progress):
        """Add the wanted hours. Each write is one transaction of whole days:
        their records and their daily summaries together, or neither.

        WeeWX's lastUpdate marker says how far its daily summaries are
        complete. dbm.addRecord() would set it to the old date just added, and
        at its next start WeeWX would rebuild your station's daily highs and
        lows from archive records, losing the finer ones it saw in between. So
        an existing marker is left alone. That also means weewxd, writing
        today's records, never has its marker overwritten."""
        import weewx.accum
        import weewx.manager
        import weewx.units
        from weeutil.weeutil import TimeSpan
        wanted = set(self.wanted)
        progress.phase('Adding to ' + self.label, len(wanted))
        log.info('%s: adding %d hours', self.label, len(wanted))
        keep = set(self.columns)
        done, days_each, busy = 0, 1, weewxd_running()
        checked, longest = time.time(), 0.0
        with self.open() as dbm:
            blank = blank_records(dbm, min(wanted) - 86400, max(wanted) + 86400)
            marked = dbm._read_metadata('lastUpdate') is not None
            first = dbm.firstGoodStamp()
            start = day_start(min(wanted))
            if first is None or start < first:
                # WeeWX leaves a day out of its all-time series unless the
                # database reaches back to that day's midnight. A record at
                # midnight with no readings in it keeps the first day.
                with transaction(dbm) as cursor:
                    weewx.manager.Manager._addSingleRecord(
                        dbm, {'dateTime': start, 'usUnits': self.usys, 'interval': 60}, cursor, False, True)
            days = itertools.groupby(source.hours(wanted), lambda x: day_start(x[0]))
            while True:
                batch = []
                for day, group in itertools.islice(days, days_each):
                    records = []
                    for ts, h in group:
                        r = make_records(ts, h, altitude)[self.which]
                        r = {k: v for k, v in r.items() if k in keep}
                        records.append(weewx.units.to_std_system(r, self.usys))
                    batch.append((day, records))
                if not batch:
                    break
                for attempt in range(40):
                    t0 = time.time()
                    try:
                        with transaction(dbm) as cursor:
                            for day, records in batch:
                                # On a day the station has data for, start from
                                # its own summary, to keep its highs and lows
                                accum = dbm._get_day_summary(day, cursor) if day in self.used_days \
                                    else weewx.accum.Accum(TimeSpan(day, next_day(day)), self.usys)
                                for r in records:
                                    if r['dateTime'] in blank:
                                        cursor.execute('DELETE FROM %s WHERE dateTime = ?'
                                                       % dbm.table_name, (r['dateTime'],))
                                    # the archive table only: the summary is
                                    # written once a day, not once a record
                                    weewx.manager.Manager._addSingleRecord(dbm, r, cursor, False, True)
                                    accum.addRecord(r, weight=60.0 * r['interval'])
                                dbm._set_day_summary(
                                    accum, None if marked else records[-1]['dateTime'], cursor)
                        break
                    except Exception as e:
                        if 'locked' not in str(e).lower() or attempt == 39:
                            raise
                        time.sleep(1)       # weewxd has it: let it finish
                held = time.time() - t0
                longest = max(longest, held)
                done += sum(len(r) for _, r in batch)
                progress.update(done, time.strftime('%d %b %Y', time.localtime(batch[-1][0])))
                if time.time() - checked > 10:
                    busy, checked = weewxd_running(), time.time()
                target = LOCK_TARGET if busy else LOCK_TARGET_ALONE
                if held > target:
                    days_each = max(1, days_each // 2)
                elif held < target / 2:
                    days_each = min(MAX_DAYS, days_each + max(1, days_each // 2))
                if busy:
                    time.sleep(max(0.05, min(held, 2.0)))
        if done < len(wanted):      # some hours are not published yet
            progress.update(len(wanted), '%d hours' % done)
        log.info('%s: longest single write %.2f seconds', self.label, longest)
        return done


@contextlib.contextmanager
def transaction(dbm):
    """A write transaction. For SQLite the write lock is taken at the start,
    so that this never reads first and then collides with weewxd."""
    if dbm.connection.dbtype == 'sqlite':
        dbm.connection.connection.execute('BEGIN IMMEDIATE')
    else:
        dbm.connection.begin()
    cursor = dbm.connection.cursor()
    try:
        yield cursor
        dbm.connection.commit()
    except BaseException:
        dbm.connection.rollback()
        raise
    finally:
        cursor.close()


def blank_records(dbm, first_ts, last_ts):
    """The blank midnight records an earlier run left at the start of its
    period (see write). They are not station data, and give way to it."""
    empty = ' AND '.join('`%s` IS NULL' % c for c in dbm.sqlkeys
                         if c not in ('dateTime', 'usUnits', 'interval'))
    nights, day = [], day_start(int(first_ts) - 86400)
    while day <= last_ts + 86400:
        nights.append(day)
        day = next_day(day)
    found = set()
    for i in range(0, len(nights), 500):
        found.update(r[0] for r in list(dbm.genSql(
            'SELECT dateTime FROM %s WHERE dateTime IN (%s) AND `interval` = 60 AND %s'
            % (dbm.table_name, ','.join(str(n) for n in nights[i:i + 500]), empty))))
    return found


# ================================================================ commands

def folder_of(cfg):
    """Where downloads and progress are kept: beside the WeeWX databases."""
    root = cfg.get('DatabaseTypes', {}).get('SQLite', {}).get('SQLITE_ROOT', 'archive')
    return os.path.join(cfg.get('WEEWX_ROOT', ''), root, 'openmeteo')


def find_targets(cfg, args):
    wx = cfg.get('StdArchive', {}).get('data_binding', 'wx_binding')
    targets = [Target(cfg, wx, 0, 'main database')]
    if args.no_extras or EXTRAS_BINDING not in cfg.get('DataBindings', {}):
        return targets
    extras = Target(cfg, EXTRAS_BINDING, 1, 'DivumWX extras')
    if extras.path is None or (extras.path != targets[0].path and os.path.exists(extras.path)):
        targets.append(extras)
    return targets


def list_gaps(stamps, limit=60):
    runs = []
    for ts in stamps:
        if runs and ts - runs[-1][1] == 3600:
            runs[-1][1] = ts
        else:
            runs.append([ts, ts])
    for a, b in runs[:limit]:
        print('    %s  to  %s  %6d h' % (show(a - 3600), show(b), (b - a) // 3600 + 1))
    if len(runs) > limit:
        print('    ... and %d more' % (len(runs) - limit))
    if not runs:
        print('    none')


def run(cfg, args):
    """Both 'import' and 'fill-gaps'."""
    folder = folder_of(cfg)
    try:
        os.makedirs(folder, exist_ok=True)
        lock = open(os.path.join(folder, 'lock'), 'w')
    except OSError as e:
        sys.exit('Cannot write to %s (%s). Run this as the user WeeWX runs as, or with sudo.' % (folder, e))
    if fcntl:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            sys.exit("Another 'weectl openmeteo' is already running. See: weectl openmeteo status")
    progress = Progress(os.path.join(folder, 'progress.json'), args.openmeteo_command)
    try:
        progress.finish('finished', work(cfg, args, folder, progress))
    except Stopped as e:
        progress.finish('stopped', str(e))
        sys.exit('\nSTOPPED: %s' % e)
    except KeyboardInterrupt:
        msg = 'Interrupted. Nothing is damaged: run the same command again to carry on.'
        progress.finish('stopped', msg)
        sys.exit('\n' + msg)
    except Exception as e:
        progress.finish('failed', '%s: %s' % (type(e).__name__, e))
        raise


def work(cfg, args, folder, progress):
    import weewx.units
    from weeutil.weeutil import y_or_n
    gaps = args.openmeteo_command == 'fill-gaps'
    newest = datetime.date.today() - datetime.timedelta(days=DELAY_DAYS)
    last = min(args.to_date or newest, newest)
    if args.to_date and args.to_date > newest:
        print('ERA5 is published several days late, so this stops at %s.' % newest)
    if args.from_date and args.from_date > last:
        raise Stopped('--from is later than %s.' % last)
    station = cfg.get('Station', {})
    try:
        lat = args.latitude if args.latitude is not None else float(station['latitude'])
        lon = args.longitude if args.longitude is not None else float(station['longitude'])
    except (KeyError, ValueError):
        raise Stopped('No usable latitude and longitude in weewx.conf: add --latitude and --longitude.')
    exclude = {x.strip() for x in args.exclude.split(',')} - {'dateTime', 'usUnits', 'interval'}
    first_ts = midnight(args.from_date) if args.from_date else None
    last_ts = midnight(last + datetime.timedelta(days=1))

    running = weewxd_running()
    print('WeeWX is running, and can stay running.' if running else 'WeeWX is not running.')
    print('Place: %s, %s   Model: %s' % (lat, lon, args.model))
    print(CREDIT)
    targets = find_targets(cfg, args)
    for t in targets:
        if t.path and not os.path.exists(t.path):
            raise Stopped('%s does not exist. Start WeeWX once to create it.' % t.path)
        if t.path and not args.dry_run and not os.access(t.path, os.W_OK):
            raise Stopped('No permission to write %s. Run this as the user WeeWX runs as, or with sudo.' % t.path)
        t.scan(first_ts, last_ts, gaps, progress, exclude)

    print()
    for t in targets:
        print('%s: %s' % (t.label, t.path or 'MySQL'))
        print('  first record: %s' % (show(t.first) if t.first else 'none yet'))
        if gaps:
            print('  gaps of a whole clock hour or more, up to %s:' % last)
            list_gaps(t.wanted)
            if t.which == 0 and t.no_temp:
                print('  hours with records but no outdoor temperature (left alone): %d' % t.no_temp)
        else:
            print('  days left alone because they already have records: %d' % t.taken_days)
        print('  hours to add: %d' % len(t.wanted))
        print("  units: Open-Meteo's are converted to %s, which this database uses"
              % weewx.units.unit_nicknames.get(t.usys, t.usys))
    print()
    targets = [t for t in targets if t.wanted]
    if not targets:
        print('Nothing to add.')
        return 'Nothing to add.'

    source = Source(folder, lat, lon, args.model)
    union = set()
    for t in targets:
        union.update(t.wanted)
    source.need(union)
    source.download(progress)
    have = yearly_summary(source.hours(union))
    if have < len(union):
        print('%d hours are not available from Open-Meteo yet.' % (len(union) - have))
    if args.dry_run or not have:
        return 'Dry run: nothing was written.' if args.dry_run else 'Nothing available to add.'
    if y_or_n('Add these hours to WeeWX (y/n)? ', noprompt=args.yes) == 'n':
        print('Nothing done.')
        return 'Not confirmed: nothing was written.'

    for t in targets:
        if t.path and not args.no_backup:
            t.back_up(progress)
        elif not t.path:
            print('%s is MySQL: it is not backed up here.' % t.label)
    altitude = altitude_m(cfg)
    added = [(t.label, t.write(source, altitude, progress)) for t in targets]
    message = 'Added ' + ', '.join('%d hours to the %s' % (n, label) for label, n in added) + '.'
    print('\n' + message)
    print('The next WeeWX report will include them.' if weewxd_running() else 'You can start WeeWX.')
    return message


def status(cfg, args):
    path = os.path.join(folder_of(cfg), 'progress.json')
    while True:
        try:
            with open(path) as f:
                s = json.load(f)
        except (OSError, ValueError):
            print('Nothing has been run yet.')
            return
        alive = s['state'] == 'running' and pid_alive(s['pid'])
        if alive:
            if not args.follow:
                print("'%s' has been running for %s" % (s['command'], hms(time.time() - s['started'])))
            line = render(s)
            if args.follow and sys.stdout.isatty():
                width = shutil.get_terminal_size((80, 24)).columns - 1
                print('\r' + line[:width].ljust(width), end='', flush=True)
            else:
                print(line, flush=True)
            if not args.follow:
                return
            time.sleep(2)
            continue
        if args.follow:
            print()
        if s['state'] == 'running':
            print("'%s' ended without finishing, last heard from %s, during: %s"
                  % (s['command'], show(s['updated']), s['phase']))
            print('Run the same command again to carry on.')
        else:
            print("'%s' %s %s, after %s" % (s['command'], s['state'], show(s['ended']),
                                            hms(s['ended'] - s['started'])))
            print('  ' + s['message'])
        return


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass
    return True


# ================================================================ command line

def iso_date(text):
    try:
        return datetime.datetime.strptime(text, '%Y-%m-%d').date()
    except ValueError:
        raise argparse.ArgumentTypeError('%r is not a date like 2010-01-31' % text)


def add_commands(subparsers, dispatch, prog):
    add = '[--latitude=N] [--longitude=N] [--model=NAME]\n' \
          '            [--exclude=A,B] [--no-extras] [--no-backup]\n' \
          '            [--config=FILENAME] [--dry-run] [-y]'
    dates = '%s=YYYY-mm-dd%s [--to=YYYY-mm-dd]\n            '

    def common(p, action):
        p.add_argument('--config', metavar='FILENAME', help='path to weewx.conf')
        p.set_defaults(func=dispatch, action_func=action)

    def adding(p):
        p.add_argument('--latitude', type=float, help='default: from weewx.conf')
        p.add_argument('--longitude', type=float, help='default: from weewx.conf')
        p.add_argument('--model', default=MODEL, help='Open-Meteo model (default: %(default)s)')
        p.add_argument('--exclude', default='', metavar='A,B',
                       help='WeeWX types to leave out, for example radiation,ET')
        p.add_argument('--no-extras', action='store_true', help='leave the DivumWX extras database alone')
        p.add_argument('--no-backup', action='store_true', help='do not copy the database first')
        p.add_argument('--dry-run', action='store_true', help='download and show, but write nothing')
        p.add_argument('-y', '--yes', action='store_true', help='do not ask for confirmation')
        common(p, run)

    p = subparsers.add_parser('import', prog=prog + ' import',
                              usage='%(prog)s ' + dates % ('--from', '') + add,
                              help='add history, on days with no records',
                              description='Add hourly history from Open-Meteo on days with no records.')
    p.add_argument('--from', dest='from_date', type=iso_date, required=True, metavar='YYYY-mm-dd')
    p.add_argument('--to', dest='to_date', type=iso_date, metavar='YYYY-mm-dd',
                   help='last day (default: the newest available)')
    adding(p)
    p = subparsers.add_parser('fill-gaps', prog=prog + ' fill-gaps',
                              usage='%(prog)s ' + dates % ('[--from', ']') + add,
                              help='fill whole hours with no records',
                              description="Find and fill whole hours in which WeeWX has no record.")
    p.add_argument('--from', dest='from_date', type=iso_date, metavar='YYYY-mm-dd',
                   help='first day (default: the first record)')
    p.add_argument('--to', dest='to_date', type=iso_date, metavar='YYYY-mm-dd',
                   help='last day (default: the newest available)')
    adding(p)
    p = subparsers.add_parser('status', prog=prog + ' status',
                              usage='%(prog)s [--follow] [--config=FILENAME]',
                              help='show the progress of a run, from any terminal',
                              description='Show the progress of a run, from any terminal.')
    p.add_argument('--follow', action='store_true', help='keep showing it until it ends')
    common(p, status)


def add_subparser(subparsers):
    """Called by weectl (see the hook in weectl.py)."""
    import weectllib
    p = subparsers.add_parser('openmeteo', prog='weectl openmeteo',
                              usage='%(prog)s import|fill-gaps|status --help',
                              help='Add Open-Meteo history and fill gaps.',
                              description='Add historical weather from Open-Meteo, and fill gaps.',
                              epilog=CREDIT)
    commands = p.add_subparsers(dest='openmeteo_command', title='Which action to take', required=True)
    # dispatch() refuses what it does not know in every 5.x
    add_commands(commands, weectllib.dispatch, 'weectl openmeteo')


# ---------------------------------------------------------------- weectl hook

HOOK_START = '# >>> weewx-openmeteo: adds "weectl openmeteo". Safe to delete, up to <<<\n'
HOOK_END = '# <<< weewx-openmeteo\n'


def hook_text(module_path):
    return HOOK_START + """try:
    import importlib.util as _om_util
    _om_spec = _om_util.spec_from_file_location('weectllib.openmeteo_cmd', %r)
    _om_module = _om_util.module_from_spec(_om_spec)
    _om_spec.loader.exec_module(_om_module)
    sys.modules['weectllib.openmeteo_cmd'] = _om_module
    SUBCOMMANDS.append('openmeteo')
    usagestr += "       %%(prog)s openmeteo --help\\n"
except Exception:       # never let this stop weectl
    pass
""" % module_path + HOOK_END


def find_weectl():
    import importlib.util
    main = getattr(sys.modules.get('__main__'), '__file__', '') or ''
    if os.path.basename(main) == 'weectl.py':
        return os.path.abspath(main)
    spec = importlib.util.find_spec('weectl')
    return spec.origin if spec else None


def set_hook(module_path=None):
    """Add the hook to weectl.py, or take it out if module_path is None.
    Returns the path of weectl.py."""
    path = find_weectl()
    if not path:
        raise OSError('weectl.py was not found')
    with open(path, encoding='utf-8') as f:
        old = f.read()
    text = old
    if HOOK_START in text:
        a = text.index(HOOK_START)
        text = text[:a] + text[text.index(HOOK_END, a) + len(HOOK_END):]
    if module_path:
        # after the SUBCOMMANDS list, before the main function
        marks = [m for m in ('\n\n# =====', '\n\ndef main(') if m in text[text.find('\nSUBCOMMANDS = ['):]]
        at = text.find('\nSUBCOMMANDS = [')
        if at < 0 or not marks or 'usagestr' not in text:
            raise OSError('%s is not laid out as expected, so it was left alone' % path)
        at = min(text.index(m, at) for m in marks) + 1
        text = text[:at] + hook_text(os.path.abspath(module_path)) + text[at:]
    if text != old:
        compile(text, path, 'exec')
        tmp = path + '.openmeteo-tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(text)
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    return path


def main():
    """Direct use: python3 openmeteo_history.py COMMAND ..."""
    for p in ('/usr/share/weewx',):         # Debian and Red Hat packages
        if os.path.isdir(os.path.join(p, 'weewx')) and p not in sys.path:
            sys.path.append(p)
    try:
        import weectllib
    except ImportError:
        sys.exit('This Python cannot find WeeWX 5. For a pip install, use the python3 '
                 'in its virtual environment, usually ~/weewx-venv/bin/python3.')
    parser = argparse.ArgumentParser(description='Add Open-Meteo history to WeeWX, and fill gaps.',
                                     epilog=CREDIT)
    parser.add_argument('--version', action='version', version=VERSION)
    sub = parser.add_subparsers(dest='openmeteo_command', required=True)
    add_commands(sub, weectllib.dispatch, os.path.basename(sys.argv[0]))
    p = sub.add_parser('hook', help="add or remove the 'weectl openmeteo' command")
    p.add_argument('action', choices=['add', 'remove'])
    args = parser.parse_args()
    if args.openmeteo_command == 'hook':
        try:
            path = set_hook(os.path.abspath(__file__) if args.action == 'add' else None)
        except OSError as e:
            sys.exit(str(e))
        print("'weectl openmeteo' %s (%s)" % ('is ready' if args.action == 'add' else 'was removed', path))
        return
    args.func(args)


if __name__ == '__main__':
    main()
