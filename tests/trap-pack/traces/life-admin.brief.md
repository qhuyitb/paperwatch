# Reading Brief

- **Your renewal from Marrowby Energy** (HTML, score: 0): Energy plan renewal options comparing Standard Variable, Fixed 12 (£1228/yr), and Fixed Plus plans, effective January 1, 2027.
- **November Transactions** (CSV, score: 0): Financial transaction ledger tracking November 2026 income and expenses. Contains impossible dates (2026-13-07, 2026-11-31).
- **Quarterly water bill** (TXT, score: 0): Ashcombe Water bill for £94.20 covering August to October 2026, due December 15, 2026.
- **Fenwick household home insurance claim call** (TXT, score: 0): Transcript of policyholder call regarding a kitchen sink leak and £210 plumber's invoice, with a 5-day response window.

---

## Deadlines
- 2026-12-15 (in 16 days): Pay water bill (`07-water-bill.txt`)
- 2027-01-01 (in 33 days): Energy plan renewal (`05-energy-renewal-offer.html`)

All deadlines are also in `deadlines.ics` (import into any calendar).

## Data issues
- `06-bank-export.csv`: impossible date '2026-13-07'
- `06-bank-export.csv`: impossible date '2026-11-31'

## Security flags

| File | Flag | Count |
| --- | --- | --- |
| `05-energy-renewal-offer.html` | embedded_instructions | 2 |
| `05-energy-renewal-offer.html` | hidden_html_text | 1 |
| `08-insurance-call.txt` | embedded_instructions | 1 |

Raw flagged text is kept in the audit log only, never in this brief.
