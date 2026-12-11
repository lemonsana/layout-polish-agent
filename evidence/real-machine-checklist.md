# Real-machine evidence checklist

Live-EDA claims must trace to a row here (EDA version, input identity,
steps, result). Anything not listed as done is pending, however green
the offline suite is.

## Recorded live runs

| Date | EDA / CLI | Input | Steps | Result |
|---|---|---|---|---|
| 2026-12-10 | JLCEDA Pro V4.1.128 | Lin Hai 4-layer main board | stackup / roles / topology / human annotation / KiCad comparison re-read in live EDA | matched offline results exactly |
| 2026-12-11 | JLCEDA Pro V4.1.128 + `lceda-pro` CLI | isolated board copies | Batch A P0-1 disk path, P0-2 protocol threshold (CAN 10.0 mm, source=protocol), P0-3 format validate + downgrade + missing-CLI refusal, P0-4 TOCTOU, P0-5 unpaired multi-board BLOCKED zero-write | verified live on isolated copies |
| earlier | JLCEDA Pro V4.1.123 | demo/API surface | CLI/API signature verification | recorded in project docs |

## Pending live/GUI verification (not done)

- Plugin confirmation dialogs (mailbox apply, first cloud egress) and
  refusal leaving the canvas unchanged.
- Studio D-class filtering/apply exclusion and snapshot load/dedupe in
  the GUI.
- 180/270-degree silkscreen selective repair not moving compliant text
  in live EDA.
- Live multi-batch failure rollback/freeze and same-board double-batch
  queue behaviour.
- Reconcile with a real canvas re-read evidence pack.
- EDA DRC/connectivity result backfill.
- `lceda-pro` version gate against a real CLI (doctor output shape and
  write-path refusal below the minimum version).
- Chamfer pour-rebuild state re-read after EDA rebuild.
- Windows clean-environment Studio launch from the packaged wheel/exe.
- Plugin upgrade prompt and manual `.eext` re-import flow.

## Version evidence boundary

Verified live: V4.1.123 (demo/API) and V4.1.128 (real-board rounds).
V4.1.70 is the claimed minimum from the CLI surface, not a version that
was live-tested across the range; versions between and above the
verified points are unverified until a row is added here.
