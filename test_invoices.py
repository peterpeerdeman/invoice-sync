import os
import re
import tempfile
import unittest

import invoices as inv
import payslips


class ParseTest(unittest.TestCase):
    def test_with_code(self):
        i = inv.parse_filename('20240102-acme-hosting-1210 A-1001.pdf')
        self.assertEqual((i.date.day, i.date.month), (2, 1))  # day first, not US
        self.assertEqual((i.vendor, i.category, i.amount, i.code),
                         ('acme', 'hosting', 12.10, 'A-1001'))

    def test_without_code(self):
        i = inv.parse_filename('20200701-globex-domains-1500.pdf')
        self.assertEqual((i.amount, i.code), (15.00, ''))

    def test_credit_is_negative(self):
        i = inv.parse_filename('20250203-initech-office--4999 CR-17.pdf')
        self.assertEqual(i.amount, -49.99)

    def test_code_with_dashes(self):
        i = inv.parse_filename('20241024-umbrella-hardware-9900 INV-2024-0001-42.pdf')
        self.assertEqual((i.amount, i.code), (99.00, 'INV-2024-0001-42'))

    def test_rejects(self):
        for bad in ['20220328-Acme-hardware-1000 x.pdf', '20250616-a-b-1000 x.PDF',
                    '20261020-acme-refund 1.pdf', '20241324-a-b-1.pdf', 'notes.txt']:
            with self.assertRaises(ValueError, msg=bad):
                inv.parse_filename(bad)

    def test_line_protocol(self):
        i = inv.parse_filename('20240102-acme-hosting-1210 A-1001.pdf')
        line = inv.to_line(i)
        self.assertTrue(line.startswith('invoices,category=hosting,group=Other,id='))
        self.assertIn(',vendor=acme ', line)
        grouped = inv.replace(i, group='IT & software')
        self.assertIn(',group=IT\\ &\\ software,', inv.to_line(grouped))
        self.assertNotEqual(i.id, grouped.id)  # regrouping must yield a new series id
        self.assertIn(' amount=12.1,amount_ex=12.1,vat_rate=0.0,code="A-1001",', line)
        with_vat = inv.replace(i, vat=21.0)
        self.assertEqual(with_vat.amount_ex, 10.00)  # 12.10 / 1.21
        self.assertEqual(with_vat.id, i.id)  # VAT is a field, not part of the series identity
        self.assertTrue(line.endswith(' 1704196800'))  # 2024-01-02T12:00:00Z


class ScanTest(unittest.TestCase):
    def test_scan_lint_and_csv(self):
        with tempfile.TemporaryDirectory() as root:
            d = os.path.join(root, '2024', 'invoices', 'processed')
            os.makedirs(d)
            for n in ['20240102-acme-hosting-1210 1.pdf', '20240102-acme-hosting-1210 2.pdf',
                      '20240201-globex-domains-1500 3.pdf', '20240301-globex-domains-1500 4.pdf',
                      '20240401-globex-domains-1500 5.pdf', '20240501-globex-domians-1500 6.pdf',
                      '20230101-bad-filing-100.pdf', 'scan.PDF']:
                open(os.path.join(d, n), 'w').close()
            open(os.path.join(root, '2024', 'invoices', '20240601-acme-hosting-1210.pdf'), 'w').close()
            invoices, errors, warnings = inv.scan(root, done_dir='processed')
            self.assertEqual(len(invoices), 8)
            self.assertEqual([e[0].split('/')[-1] for e in errors], ['scan.PDF'])
            msgs = ' | '.join(w[1] for w in warnings)
            self.assertIn('possible duplicate', msgs)
            self.assertIn('"domians" looks like a typo of "domains"', msgs)
            self.assertIn('dated 2023 but filed under 2024', msgs)
            self.assertEqual(msgs.count('not in a processed folder'), 1)
            self.assertNotIn('not in a', ' '.join(w[1] for w in inv.scan(root)[2]))  # check off by default
            self.assertEqual(inv.scan(root, subdir='elsewhere')[0], [])

            groups = {'hosting': 'IT', 'domains': 'IT'}
            invoices, _, warnings = inv.scan(root, groups)
            self.assertEqual({i.group for i in invoices}, {'IT', 'Other'})
            unmapped = [w[1] for w in warnings if 'has no group' in w[1]]
            self.assertEqual(len(unmapped), 2)  # domians, filing

            out = inv.write_csvs(invoices, os.path.join(root, 'csv'))
            self.assertEqual([os.path.basename(p) for p in out], ['2023.csv', '2024.csv'])
            with open(out[1]) as fh:
                self.assertEqual(fh.readline().strip(), 'Date,Vendor,Subject,Amount,Invoice Code,Group,VAT %,Amount ex VAT')
                self.assertEqual(fh.readline().strip(), '02/01/2024,acme,hosting,12.10,1,IT,0,12.10')

    def test_load_groups(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'g.json')
            with open(p, 'w') as fh:
                fh.write('{"A": ["x", "y"], "B": ["z"]}')
            self.assertEqual(inv.load_groups(p), {'x': 'A', 'y': 'A', 'z': 'B'})
            with open(p, 'w') as fh:
                fh.write('{"A": ["x"], "B": ["x"]}')
            with self.assertRaises(ValueError):
                inv.load_groups(p)
            self.assertEqual(inv.load_groups(os.path.join(d, 'missing.json')), {})

    def test_example_config_is_valid(self):
        here = os.path.dirname(os.path.abspath(__file__))
        example = os.path.join(here, 'categories.example.json')
        self.assertTrue(inv.load_groups(example))
        self.assertEqual(inv.load_vat(example).rate(inv.parse_filename('20240101-a-insurance-100.pdf')), 0)


class VatTest(unittest.TestCase):
    def test_precedence_and_files(self):
        with tempfile.TemporaryDirectory() as d:
            cats, over = os.path.join(d, 'c.json'), os.path.join(d, 'o.json')
            with open(cats, 'w') as fh:
                fh.write('{"groups": {"IT": ["software"]}, "vat": {"default": 21, '
                         '"categories": {"insurance": 0, "software": 9}}}')
            with open(over, 'w') as fh:
                fh.write('{"vat": {"vendors": {"globex": 0}, '
                         '"files": {"20240101-acme-software-1000 x.pdf": 21}}}')
            rules = inv.load_vat(cats, over)
            self.assertEqual(inv.load_groups(cats), {'software': 'IT'})
            rate = lambda n: rules.rate(inv.parse_filename(n))
            self.assertEqual(rate('20240101-initech-insurance-1000.pdf'), 0)    # category
            self.assertEqual(rate('20240101-acme-office-1000.pdf'), 21)         # default
            self.assertEqual(rate('20240101-globex-software-1000.pdf'), 0)      # vendor > category
            self.assertEqual(rate('20240101-acme-software-1000 x.pdf'), 21)     # file > category
            self.assertEqual(inv.load_vat(cats, None).rate(
                inv.parse_filename('20240101-globex-software-1000.pdf')), 9)    # no overrides

    def test_invalid_rate(self):
        with tempfile.TemporaryDirectory() as d:
            cats = os.path.join(d, 'c.json')
            with open(cats, 'w') as fh:
                fh.write('{"vat": {"categories": {"x": "21%"}}}')
            with self.assertRaises(ValueError):
                inv.load_vat(cats)


PAYSLIP = """
                     SALARISSPECIFICATIE
Jaar:       {y}
Periode:    {month}
Salaris        21,00            {gross}      0,00
Vergoeding onkosten             100,00       {allow}
Basis salaris:  1.000,00    Loon SV/WNV:   {gross}   {ytd}
Uurloon:  10,00   Loon LH:               {gross}       {ytd}
"""


def slip(y, month, ytd, allow='0,00', gross='1.000,00'):
    return PAYSLIP.format(y=y, month=month, ytd=ytd, allow=allow, gross=gross)


class PayslipTest(unittest.TestCase):
    def test_parse_specs(self):
        text = slip(2026, 'Oktober', '10.000,00') + slip(2026, 'Mei', '6.000,00', allow='1.000,00')
        self.assertEqual(payslips.parse_specs(text),
                         [(2026, 10, 1000000, 0), (2026, 5, 600000, 100000)])
        self.assertEqual(payslips.parse_specs('no payslip here'), [])

    def test_corrections_via_year_to_date(self):
        P = payslips.parse_specs
        files = [('jun', P(slip(2025, 'Juni', '12.000,00'))),
                 ('jul', P(slip(2025, 'Juli', '16.000,00') + slip(2025, 'Januari', '2.500,00'))),
                 ('dec', P(slip(2025, 'December', '25.000,00'))),
                 ('dec2', P(slip(2025, 'December', '30.000,00')))]
        c = payslips.monthly_costs(files)
        self.assertEqual(c[(2025, 6, 'salary')][0], 1200000)  # first payslip of the year: full YTD
        self.assertEqual(c[(2025, 7, 'salary')][0], 400000)   # July incl. retro correction
        self.assertEqual(c[(2025, 12, 'salary')][0], 1400000)  # two December payslips summed
        self.assertEqual(sum(v[0] for k, v in c.items() if k[2] == 'salary'), 3000000)

    def test_spread_and_allowance(self):
        files = [('sep', payslips.parse_specs(slip(2023, 'September', '9.000,05', allow='900,00'))),
                 ('okt', payslips.parse_specs(slip(2023, 'Oktober', '10.000,05', allow='1.000,00')))]
        c = payslips.monthly_costs(files, spread_years={2023})
        jan_sep = [c[(2023, m, 'salary')][0] for m in range(1, 10)]
        self.assertEqual(sum(jan_sep), 900005)
        self.assertLessEqual(max(jan_sep) - min(jan_sep), 9)
        self.assertEqual(c[(2023, 10, 'salary')][0], 100000)
        self.assertEqual(c[(2023, 1, 'allowance')][0], 10000)
        self.assertEqual(c[(2023, 10, 'allowance')][0], 10000)
        # without unreadable payslips, the first YTD is booked in its own month
        self.assertNotIn((2023, 1, 'salary'), payslips.monthly_costs(files))

    def test_salary_points(self):
        pts = inv.salary_points({(2026, 2, 'salary'): (100000, '2026/payroll/payslip-02.pdf'),
                                 (2026, 3, 'salary'): (100000, '2026/payroll/payslip-03.pdf')})
        self.assertEqual([p.date.day for p in pts], [28, 31])  # month end
        self.assertEqual(len({p.id for p in pts}), 2)
        self.assertTrue(inv.to_line(pts[0]).startswith('invoices,category=salary,group=Other,'))


class FakeInflux:
    """Loses the last point on the first write, like a new shard in InfluxDB 1.13."""
    def __init__(self, lose_writes=1):
        self.points, self.lose = {}, lose_writes

    def write(self, lines):
        keep = lines[:-1] if self.lose > 0 else lines
        self.lose -= 1
        for l in keep:
            self.points[l.split(' ')[0]] = l

    def ids(self):
        return {re.search(r'id=(\w+)', k).group(1) for k in self.points}

    def drop_ids(self, ids):
        self.points = {k: v for k, v in self.points.items() if re.search(r'id=(\w+)', k).group(1) not in ids}

    def count(self):
        return len(self.points)


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.sleep, inv.time.sleep = inv.time.sleep, lambda s: None

    def tearDown(self):
        inv.time.sleep = self.sleep

    def pts(self):
        return [inv.parse_filename('2024010%d-a-b-100.pdf' % d) for d in (1, 2, 3)]

    def test_rewrites_lost_points(self):
        db = FakeInflux(lose_writes=1)
        self.assertEqual(inv.sync_influx(self.pts(), db), (3, 0))
        self.assertEqual(db.count(), 3)

    def test_gives_up_loudly(self):
        with self.assertRaises(RuntimeError):
            inv.sync_influx(self.pts(), FakeInflux(lose_writes=10))

    def test_removes_stale(self):
        db = FakeInflux(lose_writes=0)
        inv.sync_influx(self.pts(), db)
        self.assertEqual(inv.sync_influx(self.pts()[:2], db), (2, 1))


class ConfigTest(unittest.TestCase):
    KEYS = ('INVOICES_ROOT', 'INFLUX_URL', 'INFLUX_DB', 'INVOICES_ENV_FILE', 'X_QUOTED')

    def setUp(self):
        self.saved = {k: os.environ.pop(k, None) for k in self.KEYS}

    def tearDown(self):
        for k, v in self.saved.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v

    def test_load_env(self):
        with tempfile.NamedTemporaryFile('w', suffix='.env', delete=False) as fh:
            fh.write('# comment\nINFLUX_DB=fromfile\nX_QUOTED="a b"\n\nINFLUX_URL=http://x:8086\n')
        os.environ['INFLUX_URL'] = 'http://real-env:8086'
        inv.load_env(fh.name)
        os.unlink(fh.name)
        self.assertEqual(os.environ['INFLUX_DB'], 'fromfile')
        self.assertEqual(os.environ['X_QUOTED'], 'a b')
        self.assertEqual(os.environ['INFLUX_URL'], 'http://real-env:8086')  # env wins

    def test_missing_config(self):
        os.environ['INVOICES_ENV_FILE'] = '/nonexistent/.env'
        self.assertEqual(inv.main(['check']), 2)
        with tempfile.TemporaryDirectory() as root:
            os.environ['INVOICES_ROOT'] = root
            self.assertEqual(inv.main(['sync', '--csv-dir', os.path.join(root, 'csv')]), 2)
            self.assertEqual(inv.main(['check']), 0)


if __name__ == '__main__':
    unittest.main()
