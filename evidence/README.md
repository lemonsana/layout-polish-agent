# Evidence pack

This directory is the in-repo evidence index for LayoutPolish claims. It
does **not** vendor third-party boards whole.

- `manifest.json` — one entry per claim-bearing input: source, license
  status, SHA-256, reproduction command, expected result and evidence
  level.
- `truth-tables.md` — sanitized numeric truth tables for external boards
  whose files stay outside the repository.
- `real-machine-checklist.md` — live EDA records and the still-pending
  GUI checks. Offline/CI results are never presented as live results.

Validate the pack (hashes of in-repo inputs, schema, forbidden content):

```bash
python scripts/check_evidence.py
```

Default-clone reproduction:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
python scripts/run_demo.py
```

Expected skips on a default clone are listed in `manifest.json` under
`expected_skips_default_clone`: external evidence files are absent, no
live `lceda-pro` is attached, and slow tests skip only in explicit fast
mode. A skip is reported as a skip, never counted as a pass.
