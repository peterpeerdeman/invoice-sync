#!/usr/bin/env python3
"""Turn invoice filenames in a bookkeeping folder into yearly CSVs and InfluxDB points.

Filename convention (lowercase):

    YYYYMMDD-vendor-category-amountincents[ code].pdf
    20240115-acme-hosting-1210 A-1001.pdf
    20240220-globex-office--4999 CR-17.pdf     (credit: negative amount)

Only the standard library is used, so it runs on any python3 >= 3.9.
Configuration comes from environment variables or a .env file next to this
script (see .env.example); real environment variables take precedence.
"""
import argparse
import collections
import csv
import difflib
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime, timezone

import payslips

HERE = os.path.dirname(os.path.abspath(__file__))
MEASUREMENT = 'invoices'
EXTENSIONS = ('pdf', 'jpg', 'jpeg', 'png')

FILENAME = re.compile(
    r'^(?P<date>\d{8})'
    r'-(?P<vendor>[a-z0-9]+)'
    r'-(?P<category>[a-z0-9]+)'
    r'-(?P<amount>-?\d+)'
    r'(?: (?P<code>\S+))?'
    r'\.(?P<ext>' + '|'.join(EXTENSIONS) + r')$'
)


def load_env(path):
    """Minimal .env reader: KEY=VALUE lines, # comments, optional quotes.
    Does not override variables that are already set in the environment."""
    if not os.path.isfile(path):
        return
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, value = line.split('=', 1)
            key, value = key.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
                value = value[1:-1]
            os.environ.setdefault(key, value)


def env_path(name, default=None):
    value = os.environ.get(name, default)
    return os.path.expanduser(value) if value else value


@dataclass(frozen=True)
class Invoice:
    date: datetime
    vendor: str
    category: str
    cents: int
    code: str
    path: str  # relative to root
    group: str = ''
    vat: float = 0.0   # VAT rate in percent included in the amount
    uid: str = ''      # identity for points not backed by one file (salary months)

    @property
    def amount(self):
        return self.cents / 100

    @property
    def amount_ex(self):
        return round(self.cents / (1 + self.vat / 100)) / 100

    @property
    def id(self):
        # Stable per filename + group: a rename or regrouping changes the tag set, and
        # with it the id, so the old point is recognised as stale and cleaned up.
        key = (self.uid or os.path.basename(self.path)) + '\0' + self.group
        return hashlib.sha1(key.encode()).hexdigest()[:12]


UNGROUPED = 'Other'


def _read_json(path):
    if not path or not os.path.isfile(path):
        return {}
    with open(path) as fh:
        return json.load(fh)


def load_groups(path):
    """Read categories.json and return {category: group}.
    Accepts {"groups": {"Group": [categories]}, ...} or the bare {"Group": [categories]}."""
    data = _read_json(path)
    data = data.get('groups', data) if 'groups' in data or 'vat' in data else data
    mapping = {}
    for group, categories in data.items():
        for c in categories:
            if c in mapping:
                raise ValueError('%s: category "%s" is in both "%s" and "%s"'
                                 % (path, c, mapping[c], group))
            mapping[c] = group
    return mapping


@dataclass
class VatRules:
    """VAT rate (percent) included in invoice amounts. Most specific wins:
    file name > vendor > category > default."""
    default: float = 21.0
    categories: dict = None
    vendors: dict = None
    files: dict = None

    def rate(self, inv):
        name = os.path.basename(inv.path)
        for table, key in ((self.files, name), (self.vendors, inv.vendor),
                           (self.categories, inv.category)):
            if table and key in table:
                return float(table[key])
        return float(self.default)


def load_vat(categories_path, overrides_path=None):
    """VAT rules from categories.json ("vat": {"default", "categories"}) plus an
    optional private overrides file ("vat": {"vendors", "files"}, not in git)."""
    base = _read_json(categories_path).get('vat', {})
    extra = _read_json(overrides_path).get('vat', {})
    merged = {k: dict(base.get(k) or {}, **(extra.get(k) or {}))
              for k in ('categories', 'vendors', 'files')}
    for k, table in merged.items():
        for key, value in table.items():
            if not isinstance(value, (int, float)) or not 0 <= value <= 100:
                raise ValueError('vat %s "%s": rate must be a number 0-100' % (k, key))
    return VatRules(default=extra.get('default', base.get('default', 21.0)), **merged)


def parse_filename(name, relpath=''):
    """Return an Invoice, or raise ValueError explaining what is wrong."""
    m = FILENAME.match(name)
    if not m:
        lower = name.lower()
        if lower != name and FILENAME.match(lower):
            raise ValueError('contains uppercase characters')
        raise ValueError('does not match YYYYMMDD-vendor-category-cents[ code].ext')
    try:
        date = datetime.strptime(m['date'], '%Y%m%d')
    except ValueError:
        raise ValueError('invalid date %s' % m['date'])
    return Invoice(date, m['vendor'], m['category'], int(m['amount']), m['code'] or '', relpath or name)


DEFAULT_SUBDIR = 'invoices'


def scan(root, groups=None, vat=None, subdir=DEFAULT_SUBDIR, done_dir=None):
    """Walk <root>/<year>/<subdir>/** and return (invoices, errors, warnings).

    groups maps category -> group; categories without one get group "Other".
    vat (VatRules) sets the VAT rate included in each amount."""
    invoices, errors, warnings = _scan(root, subdir, done_dir)
    invoices, extra = classify(invoices, groups, vat)
    return invoices, errors, warnings + extra


def classify(points, groups=None, vat=None):
    warnings = []
    if groups is not None:
        for c in sorted({i.category for i in points} - set(groups)):
            warnings.append(('categories.json', 'category "%s" has no group (using "%s")'
                             % (c, UNGROUPED)))
        points = [replace(i, group=groups.get(i.category, UNGROUPED)) for i in points]
    if vat is not None:
        points = [replace(i, vat=vat.rate(i)) for i in points]
    return points, warnings


def salary_points(costs):
    """Turn payslips.scan() output into cost points (no VAT, vendor "payslip")."""
    out = []
    for (y, m, kind), (amount, source) in sorted(costs.items()):
        out.append(Invoice(payslips.month_end(y, m), 'payslip', kind, amount, '', source,
                           uid='payslip:%d-%02d:%s' % (y, m, kind)))
    return out


def _scan(root, subdir=DEFAULT_SUBDIR, done_dir=None):
    """Walk <root>/<year>/<subdir>/** and return (invoices, errors, warnings).

    Year folders are listed explicitly: walking a cloud-synced root recursively can
    silently skip folders that have not been downloaded yet.
    With done_dir set, files outside a subfolder of that name get a warning."""
    invoices, errors, warnings = [], [], []
    for year in sorted(os.listdir(root)):
        base = os.path.join(root, year, subdir)
        if not re.fullmatch(r'\d{4}', year) or not os.path.isdir(base):
            continue
        for dirpath, dirnames, files in os.walk(base):
            dirnames.sort()
            for name in sorted(files):
                if name.startswith('.'):
                    continue
                rel = os.path.relpath(os.path.join(dirpath, name), root)
                try:
                    inv = parse_filename(name, rel)
                except ValueError as e:
                    errors.append((rel, str(e)))
                    continue
                if done_dir and os.path.basename(dirpath).lower() != done_dir.lower():
                    warnings.append((rel, 'not in a %s folder' % done_dir))
                if str(inv.date.year) != year:
                    warnings.append((rel, 'dated %d but filed under %s' % (inv.date.year, year)))
                if inv.cents == 0:
                    warnings.append((rel, 'amount is zero'))
                invoices.append(inv)
    warnings.extend(lint(invoices))
    invoices.sort(key=lambda i: (i.date, i.vendor, i.path))
    return invoices, errors, warnings


def lint(invoices):
    """Data-quality warnings across all invoices: duplicates and likely typos."""
    out = []
    groups = collections.defaultdict(list)
    for inv in invoices:
        groups[(inv.date, inv.vendor, inv.cents)].append(inv.path)
    for paths in groups.values():
        if len(paths) > 1:
            out.append((' + '.join(paths), 'possible duplicate'))

    for field in ('vendor', 'category'):
        counts = collections.Counter(getattr(i, field) for i in invoices)
        for value, n in counts.items():
            if n > 2:
                continue
            others = [v for v in counts if v != value and counts[v] > n]
            close = difflib.get_close_matches(value, others, n=1, cutoff=0.85)
            if close:
                for inv in invoices:
                    if getattr(inv, field) == value:
                        out.append((inv.path, '%s "%s" looks like a typo of "%s" (%dx)'
                                    % (field, value, close[0], counts[close[0]])))
    return out


# --- CSV -----------------------------------------------------------------

CSV_COLUMNS = ['Date', 'Vendor', 'Subject', 'Amount', 'Invoice Code', 'Group',
               'VAT %', 'Amount ex VAT']
SALARY_COLUMNS = ['Date', 'Category', 'Amount', 'Payslip']


def write_salary_csvs(points, outdir):
    os.makedirs(outdir, exist_ok=True)
    by_year = collections.defaultdict(list)
    for p in points:
        by_year[p.date.year].append(p)
    written = []
    for year, rows in sorted(by_year.items()):
        path = os.path.join(outdir, 'salary-%d.csv' % year)
        with open(path + '.tmp', 'w', newline='') as fh:
            w = csv.writer(fh)
            w.writerow(SALARY_COLUMNS)
            for p in rows:
                w.writerow([p.date.strftime('%d/%m/%Y'), p.category, '%.2f' % p.amount,
                            os.path.basename(p.path)])
        os.replace(path + '.tmp', path)
        written.append(path)
    return written


def write_csvs(invoices, outdir):
    os.makedirs(outdir, exist_ok=True)
    by_year = collections.defaultdict(list)
    for inv in invoices:
        by_year[inv.date.year].append(inv)
    written = []
    for year, rows in sorted(by_year.items()):
        path = os.path.join(outdir, '%d.csv' % year)
        tmp = path + '.tmp'
        with open(tmp, 'w', newline='') as fh:
            w = csv.writer(fh)
            w.writerow(CSV_COLUMNS)
            for inv in rows:
                w.writerow([inv.date.strftime('%d/%m/%Y'), inv.vendor, inv.category,
                            '%.2f' % inv.amount, inv.code, inv.group,
                            ('%g' % inv.vat), '%.2f' % inv.amount_ex])
        os.replace(tmp, path)
        written.append(path)
    return written


# --- InfluxDB 1.x ----------------------------------------------------------

def _esc_tag(v):
    return re.sub(r'([,= ])', r'\\\1', v)


def _esc_str(v):
    return '"' + v.replace('\\', '\\\\').replace('"', '\\"') + '"'


def to_line(inv):
    # Noon UTC, like the revenue measurement: never shifts to another day in Grafana.
    ts = int(inv.date.replace(hour=12, tzinfo=timezone.utc).timestamp())
    tags = 'category=%s,group=%s,id=%s,vendor=%s' % (
        _esc_tag(inv.category), _esc_tag(inv.group or UNGROUPED), inv.id, _esc_tag(inv.vendor))
    fields = 'amount=%s,amount_ex=%s,vat_rate=%s,code=%s,file=%s' % (
        repr(float(inv.amount)), repr(float(inv.amount_ex)), repr(float(inv.vat)),
        _esc_str(inv.code), _esc_str(os.path.basename(inv.path)))
    return '%s,%s %s %d' % (MEASUREMENT, tags, fields, ts)


class Influx:
    def __init__(self, url, db, user=None, password=None):
        self.url, self.db = url.rstrip('/'), db
        self.auth = {'u': user, 'p': password} if user else {}

    def _req(self, path, params, data=None):
        qs = urllib.parse.urlencode(dict(params, **self.auth))
        req = urllib.request.Request('%s/%s?%s' % (self.url, path, qs), data=data)
        try:
            # generous: a first load creates one shard per week of history (~350), which is slow
            with urllib.request.urlopen(req, timeout=180) as r:
                body = r.read()
        except urllib.error.HTTPError as e:
            raise RuntimeError('InfluxDB %s: %s' % (e.code, e.read().decode(errors='replace')))
        return json.loads(body) if body else None

    def query(self, q, method='GET'):
        data = b'' if method == 'POST' else None
        res = self._req('query', {'db': self.db, 'q': q}, data)['results'][0]
        if 'error' in res:
            raise RuntimeError('InfluxDB: %s' % res['error'])
        return res

    def write(self, lines):
        for i in range(0, len(lines), 5000):
            self._req('write', {'db': self.db, 'precision': 's'},
                      '\n'.join(lines[i:i + 5000]).encode())

    def count(self):
        res = self.query('SELECT count("amount") FROM "%s"' % MEASUREMENT)
        series = res.get('series') or [{'values': [[0, 0]]}]
        return series[0]['values'][0][1]

    def ids(self):
        res = self.query('SHOW TAG VALUES FROM "%s" WITH KEY = "id"' % MEASUREMENT)
        return {v[1] for s in res.get('series', []) for v in s['values']}

    def drop_ids(self, ids):
        ids = sorted(ids)
        for i in range(0, len(ids), 50):
            cond = ' OR '.join("\"id\" = '%s'" % x for x in ids[i:i + 50])
            self.query('DROP SERIES FROM "%s" WHERE %s' % (MEASUREMENT, cond), method='POST')


def sync_influx(invoices, influx, dry_run=False):
    lines = [to_line(i) for i in invoices]
    current = {i.id for i in invoices}
    if dry_run:
        print('\n'.join(lines[:3] + ['...'] if len(lines) > 3 else lines))
        return len(lines), 0
    influx.write(lines)                       # idempotent: same series + timestamp overwrites
    stale = influx.ids() - current            # renamed or deleted files
    if stale:
        influx.drop_ids(stale)
    # InfluxDB 1.13 was seen to acknowledge writes but lose points that create a new
    # shard (a week without data yet). Verify, and rewrite (idempotent) if needed.
    for attempt in range(3):
        stored = influx.count()
        if stored == len(lines):
            break
        time.sleep(2 * (attempt + 1))
        influx.write(lines)
    else:
        raise RuntimeError('InfluxDB holds %d points, expected %d, after 3 writes'
                           % (influx.count(), len(lines)))
    return len(lines), len(stale)


# --- CLI -------------------------------------------------------------------

def report(errors, warnings):
    for rel, msg in errors:
        print('ERROR  %s: %s' % (rel, msg))
    for rel, msg in warnings:
        print('WARN   %s: %s' % (rel, msg))


def notify(text):
    if sys.platform == 'darwin':
        subprocess.run(['osascript', '-e', 'display notification %s with title "invoices"'
                        % json.dumps(text)], check=False)


def main(argv=None):
    load_env(os.environ.get('INVOICES_ENV_FILE', os.path.join(HERE, '.env')))
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('command', choices=['check', 'csv', 'sync'],
                   help='check: validate filenames; csv: also write yearly CSVs; '
                        'sync: also write to InfluxDB')
    p.add_argument('--root', default=env_path('INVOICES_ROOT'),
                   help='folder holding the <year> folders (env INVOICES_ROOT)')
    p.add_argument('--subdir', default=os.environ.get('INVOICES_SUBDIR', DEFAULT_SUBDIR),
                   help='invoice folder inside each year folder (env INVOICES_SUBDIR)')
    p.add_argument('--done-dir', default=os.environ.get('INVOICES_DONE_DIR'),
                   help='warn about invoices outside a subfolder with this name (env INVOICES_DONE_DIR)')
    p.add_argument('--groups', default=env_path('INVOICES_GROUPS', os.path.join(HERE, 'categories.json')),
                   help='category -> group mapping (env INVOICES_GROUPS)')
    p.add_argument('--overrides', default=env_path('INVOICES_OVERRIDES', os.path.join(HERE, 'overrides.json')),
                   help='private per-vendor/per-file VAT overrides (env INVOICES_OVERRIDES)')
    p.add_argument('--payslips', default=os.environ.get('PAYSLIPS_SUBDIR'),
                   help='payslip folder inside each year folder (env PAYSLIPS_SUBDIR); unset = no salary')
    p.add_argument('--csv-dir', default=env_path('INVOICES_CSV_DIR', os.path.join(HERE, 'csv')))
    p.add_argument('--influx-url', default=os.environ.get('INFLUX_URL'), help='env INFLUX_URL')
    p.add_argument('--influx-db', default=os.environ.get('INFLUX_DB'), help='env INFLUX_DB')
    p.add_argument('--dry-run', action='store_true', help='sync: print points, write nothing')
    p.add_argument('--notify', action='store_true', help='macOS notification on problems')
    a = p.parse_args(argv)

    missing = [n for n, v in [('INVOICES_ROOT', a.root)] if not v]
    if a.command == 'sync':
        missing += [n for n, v in [('INFLUX_URL', a.influx_url), ('INFLUX_DB', a.influx_db)] if not v]
    if missing:
        print('missing configuration: %s (set them in .env, see .env.example)'
              % ', '.join(missing), file=sys.stderr)
        return 2
    if not os.path.isdir(a.root):
        print('root folder not found: %s' % a.root, file=sys.stderr)
        return 2

    try:
        groups = load_groups(a.groups)
        vat = load_vat(a.groups, a.overrides)
    except (ValueError, OSError) as e:
        print('invalid categories/overrides file: %s' % e, file=sys.stderr)
        return 2
    invoices, errors, warnings = scan(a.root, groups, vat, a.subdir, a.done_dir)
    costs, salary_warnings = payslips.scan(a.root, a.payslips)
    salary, extra = classify(salary_points(costs), groups, VatRules(default=0))
    warnings += salary_warnings + extra
    report(errors, warnings)
    total = sum(i.cents for i in invoices) / 100
    total_ex = sum(i.amount_ex for i in invoices)
    print('%d invoices parsed, %d errors, %d warnings (total EUR %.2f, excl. VAT %.2f)'
          % (len(invoices), len(errors), len(warnings), total, total_ex))
    if salary:
        per_year = collections.Counter()
        for s in salary:
            per_year[s.date.year] += s.cents
        print('salary from payslips: ' + ', '.join('%d EUR %.2f' % (y, c / 100)
                                                   for y, c in sorted(per_year.items())))

    if a.command in ('csv', 'sync'):
        for path in write_csvs(invoices, a.csv_dir) + write_salary_csvs(salary, a.csv_dir):
            print('wrote %s' % path)
    if a.command == 'sync':
        influx = Influx(a.influx_url, a.influx_db,
                        os.environ.get('INFLUX_USER'), os.environ.get('INFLUX_PASSWORD'))
        try:
            written, dropped = sync_influx(invoices + salary, influx, a.dry_run)
        except (RuntimeError, OSError) as e:
            print('InfluxDB sync failed: %s' % e, file=sys.stderr)
            if a.notify:
                notify('InfluxDB sync failed: %s' % e)
            return 3
        print('%s %d points to %s/%s.%s, removed %d stale'
              % ('would write' if a.dry_run else 'wrote', written,
                 a.influx_url, a.influx_db, MEASUREMENT, dropped))

    if errors and a.notify:
        notify('%d invoice file(s) skipped: bad filename. Run ./invoices.py check' % len(errors))
    return 1 if errors else 0


if __name__ == '__main__':
    sys.exit(main())
