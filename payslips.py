"""Salary cost per month from Dutch payslip PDFs (salarisspecificatie).

The company's cost per month is the change in the year-to-date taxable wage
("Loon LH ... Cumulatief") since the previous payslip, plus the change in the
year-to-date expense allowance ("Vergoeding onkosten"). Working with year-to-date
figures makes retroactive corrections (re-issued months on a later payslip)
come out right without special handling.

Assumes no employer-paid premiums on top of the gross wage (payroll tax and the
Zvw contribution withheld from the gross are part of it, not extra).

Needs `pdftotext` (poppler). Without it, salary is skipped with a warning.
"""
import calendar
import collections
import os
import re
import shutil
import subprocess
from datetime import datetime

MONTHS = {m: i + 1 for i, m in enumerate(
    'januari februari maart april mei juni juli augustus september oktober november december'.split())}
PAYSLIP_NAME = re.compile(r'loonstrook|salarisproductie|salarisspecificatie', re.I)
NUM = r'(-?[\d.]+,\d{2})'


def cents(s):
    return int(s.replace('.', '').replace(',', ''))


def pdf_text(path):
    return subprocess.run(['pdftotext', '-layout', path, '-'],
                          capture_output=True, text=True, timeout=60).stdout


def parse_specs(text):
    """Return [(year, month, ytd_wage_cents, ytd_allowance_cents)] for each
    salarisspecificatie in a payslip PDF's text (corrections come as extra specs)."""
    out = []
    for spec in text.split('SALARISSPECIFICATIE')[1:]:
        y = re.search(r'Jaar:\s+(\d{4})', spec)
        per = re.search(r'Periode:\s+([A-Za-z]+)', spec)
        lh = re.search(r'Loon LH:\s+' + NUM + r'\s+' + NUM, spec)
        if not (y and per and lh) or per.group(1).lower() not in MONTHS:
            continue
        al = re.search(r'^\s*Vergoeding onkosten\s+' + NUM + r'\s+' + NUM, spec, re.M)
        out.append((int(y.group(1)), MONTHS[per.group(1).lower()],
                    cents(lh.group(2)), cents(al.group(2)) if al else 0))
    return out


def monthly_costs(files, spread_years=()):
    """files: [(source, [(year, month, ytd_wage, ytd_allowance), ...]), ...]

    Each file counts as one payment moment: its spec with the highest year-to-date
    wage (the corrections it contains have lower ones). Per year, the cost of a
    payment is the increase of the year-to-date figures since the previous payment.
    For years in spread_years (earlier payslips exist but are unreadable), the first
    known year-to-date amount is spread evenly over January up to that month.

    Returns {(year, month, kind): (cents, source)} with kind 'salary' or
    'allowance'."""
    by_year = collections.defaultdict(list)
    for source, specs in files:
        if specs:
            y, m, wage, allow = max(specs, key=lambda s: (s[2], s[1]))
            by_year[y].append((m, wage, allow, source))
    result = {}

    def add(y, m, kind, amount, source):
        if amount:
            old = result.get((y, m, kind), (0, source))[0]
            result[(y, m, kind)] = (old + amount, source)

    for y, payments in by_year.items():
        payments.sort(key=lambda p: (p[0], p[1]))
        prev_wage = prev_allow = 0
        for i, (m, wage, allow, source) in enumerate(payments):
            for kind, value, prev in (('salary', wage, prev_wage), ('allowance', allow, prev_allow)):
                delta = value - prev
                if i == 0 and y in spread_years and m > 1:
                    share, rest = divmod(delta, m)
                    for mm in range(1, m + 1):
                        add(y, mm, kind, share + (rest if mm == m else 0), source)
                else:
                    add(y, m, kind, delta, source)
            prev_wage, prev_allow = wage, allow
    return result


def scan(root, subdir):
    """Read <root>/<year>/<subdir>/*.pdf. Returns ({(y, m, kind): (cents, relpath)}, warnings)."""
    warnings = []
    if not subdir:
        return {}, warnings
    if not shutil.which('pdftotext'):
        return {}, [(subdir, 'pdftotext not found (brew install poppler): salary skipped')]
    files, unreadable = [], collections.Counter()
    for year in sorted(os.listdir(root)):
        folder = os.path.join(root, year, subdir)
        if not re.fullmatch(r'\d{4}', year) or not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            if not name.lower().endswith('.pdf') or not PAYSLIP_NAME.search(name):
                continue
            rel = os.path.relpath(os.path.join(folder, name), root)
            specs = parse_specs(pdf_text(os.path.join(folder, name)))
            if specs:
                files.append((rel, specs))
            else:
                unreadable[int(year)] += 1
    for y, n in sorted(unreadable.items()):
        warnings.append(('%d/%s' % (y, subdir), '%d payslip(s) without readable text; '
                         'their year-to-date total is spread over the months up to the first '
                         'readable payslip' % n))
    costs = monthly_costs(files, spread_years=set(unreadable))
    for (y, m, kind), (amount, src) in sorted(costs.items()):
        if amount < 0:
            warnings.append((src, '%s %d-%02d is negative (%.2f): check the payslips'
                             % (kind, y, m, amount / 100)))
    return costs, warnings


def month_end(year, month):
    return datetime(year, month, calendar.monthrange(year, month)[1])
