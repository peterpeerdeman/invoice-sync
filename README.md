# invoice-sync

Keeps a bookkeeping folder of purchase invoices (and, optionally, payslips) in sync
with yearly CSVs and an InfluxDB measurement, so costs can be graphed next to revenue
in Grafana. Invoice metadata lives in the filename; invoice PDFs are never read.

Python 3.9+ standard library only. Reading payslips additionally needs `pdftotext`
(`brew install poppler`); without it, salary is skipped with a warning.

## filename convention

Invoices live in `<root>/<year>/<subdir>/` (subfolders allowed; `subdir` defaults to `invoices`):

```
YYYYMMDD-vendor-category-amountincents[ code].pdf|jpg|png      (lowercase)

20240115-acme-hosting-1210 A-1001.pdf          €12.10
20240201-globex-domains-1500.pdf               code is optional
20240220-initech-office--4999 CR-17.pdf        credit: -€49.99
```

Amounts are the EUR amount actually paid, also for invoices in other currencies.

## categories.json: groups and VAT

Copy `categories.example.json` to `categories.json` (git-ignored) and adapt it:

```json
{
  "groups": {"IT & software": ["hosting", "domains"], "Salary": ["salary", "allowance"]},
  "vat": {"default": 21, "categories": {"insurance": 0, "travel": 9}}
}
```

- **groups**: each category belongs to one top-level group, stored as the `group` tag.
  Categories without a group get `Other`, and `check` warns about them. Changing a group
  is picked up by the next `sync` (old points are replaced, nothing is counted twice).
- **vat**: the VAT rate included in the invoice amounts, used to compute the amount
  excluding VAT (what a VAT-registered company actually pays). Use 0 for exempt
  costs, reverse-charged foreign services and margin-scheme purchases.

Vendor- or file-specific rates go in `overrides.json` (git-ignored, see
`overrides.example.json`), so vendor names and purchases stay out of the repository.
Precedence: file > vendor > category > default.

## salary from payslips (optional)

Set `PAYSLIPS_SUBDIR` to the payslip folder inside each year folder. For each Dutch
payslip PDF (salarisspecificatie), the tool reads the
year-to-date taxable wage (*Loon LH, cumulatief*) and expense allowance (*Vergoeding
onkosten*). The cost of a month is the increase since the previous payslip, so
retroactive corrections on later payslips are handled. If a year has payslips without
readable text, the first readable year-to-date total is spread evenly over the months
before it.

Salary becomes points with category `salary` / `allowance` and vendor `payslip`, on the
last day of the month, plus `csv/salary-<year>.csv`. It assumes no employer premiums on
top of the gross wage.

## setup

```
cp .env.example .env                           # set INVOICES_ROOT, INFLUX_URL, INFLUX_DB
cp categories.example.json categories.json     # your categories, groups and VAT rates
make test
```

| variable | required for | |
|---|---|---|
| `INVOICES_ROOT` | all commands | folder containing the year folders, `~` allowed |
| `INVOICES_SUBDIR` | optional | invoice folder per year, default `invoices` |
| `INVOICES_DONE_DIR` | optional | warn about invoices outside a subfolder with this name |
| `INFLUX_URL`, `INFLUX_DB` | `sync` | InfluxDB 1.x, e.g. `http://localhost:8086` |
| `INFLUX_USER`, `INFLUX_PASSWORD` | `sync`, if auth is on | |
| `INVOICES_CSV_DIR` | optional | default `./csv` |
| `INVOICES_GROUPS` | optional | default `./categories.json` |
| `INVOICES_OVERRIDES` | optional | default `./overrides.json` |
| `PAYSLIPS_SUBDIR` | optional | payslip folder per year; unset = no salary |

Environment variables override `.env`; every value can also be given as a flag (`--help`).
`.env`, `categories.json`, `overrides.json` and the generated CSVs are git-ignored.

## usage

```
./invoices.py check            # validate filenames; flags typos, duplicates, misfiled invoices
./invoices.py csv              # + write <csv-dir>/<year>.csv (DD/MM/YYYY, spreadsheet-friendly)
./invoices.py sync             # + write to InfluxDB (--dry-run to preview)
```

- Files with an invalid name are reported and skipped; the exit code is then 1.
- `sync` is idempotent: each file maps to one point (tag `id` = hash of filename + group),
  so reruns overwrite, and points of renamed or deleted files are removed.
- After writing, `sync` checks the number of stored points and rewrites if InfluxDB
  dropped any (seen with InfluxDB 1.13 for points that create a new shard).

## InfluxDB schema

measurement `invoices`, tags `vendor`, `category`, `group`, `id`, fields `amount`
(EUR incl. VAT, float), `amount_ex` (excl. VAT), `vat_rate`, `code`, `file`;
timestamp = invoice date (salary: last day of the month) at 12:00 UTC.

```sql
SELECT sum("amount_ex") FROM "invoices" WHERE $timeFilter GROUP BY "group"
SELECT sum("amount_ex") FROM "invoices" WHERE "group" != 'Salary' AND $timeFilter
```

InfluxQL cannot group by calendar month (`time(30d)` drifts). For monthly or yearly
bars in Grafana, select the raw points and use the transformations
*Format time* (`YYYY-MM`) → *Group by* (sum) → *Convert field type* (to time).

## scheduling (optional)

`make install` installs a launchd agent (macOS) that runs `sync --notify` daily at 08:00
and shows a notification when files are skipped or InfluxDB is unreachable.
`make log`, `make run-now`, `make uninstall`.
