# report-pdf

PDF export of the MongoDB log diagnostic reports (cluster summaries and node reports). All PDFs go to one
directory (`<day>/cluster/reports/pdf/`), and the links between them are rewritten for that directory.
See [SKILL.md](SKILL.md).

```bash
pip install reportlab
python3 scripts/report_pdf.py --root ./atlas-logs/2026-12-07
```
