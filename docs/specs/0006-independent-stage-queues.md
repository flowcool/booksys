# Independent stage queues

## Telegram receipt discovery

The discovery role polls completed Telegram receipts at startup and every
30 seconds. Each turn checks one enabled scope and at most one page of
32 rows. Limit each row to 64 KiB. Telegram discovery runs independently of
pyLoad observations and the originals scan.

Registration commits the origin and initial intake work item together.
Intake validates the archived file. Normal business discovery then creates
evidence and copies obligations. Metadata gives evidence an initial window. Use the existing
claims, events, retry limits, and refusal paths.
See [runtime operations](../operations.md#pull-telegram-receipts).

## Evidence

Run the `evidence` stage between `intake` and `metadata`. Intake decodes
barcodes. If no barcode yields a valid ISBN, the evidence stage reads printed
text in a separate reader container. Bound page reads and run one job at a time.
Backfill existing assets at low priority, with unresolved assets first.
A failed or unavailable reader does not block metadata; metadata proceeds with
the evidence that exists and the evidence task retries under its own limits.
Start metadata after the first evidence result or after 90 seconds from intake.
Backfill work does not delay metadata. Use the bounds in
[spec 0003](0003-work-identification-and-metadata.md#accepted-decisions).
