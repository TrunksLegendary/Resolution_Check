# Resolution check

Checks whether the support resolutions an AI vendor counted actually lasted, and what each lasting one cost. See [sample-report.md](sample-report.md).

A resolution lasted if the same customer did not come back about the same issue within 7 days (`--days`).

## Use it

Needs Python 3.12+. It reads local files and makes no network calls.

```sh
python3 resolution_check.py export.json --price intercom=0.99 --human-cost 5 --write-review review.csv
```

Uncertain cases go to `review.csv`. Answer yes or no in the `not_resolved` column, then run again with `--reviewed review.csv`.

## What it reads

- **Intercom:** conversations from the REST API, each fetched on its own so that the messages are included.
- **Zendesk:** the AI agents data export (JSON).
- **CSV:** `conversation_id, customer, started_at, ended_at, counted_resolved, human, topic, text, vendor`.

## Limits

- The readers follow the vendors' public documentation. They have not been run on a real export.
- Issues are matched by shared words and order numbers, so different wording can be missed. Zendesk exports carry topic names, not messages, so matching there is rougher.
- Customers are matched within one vendor by ID or email. A return by phone or from another address is missed.
- Intercom also bills some handoffs. Those are not included.
- `--price` is what you pay per counted resolution. For a Zendesk allowance, work out your own rate.
- The report hides email addresses and long numbers, but topics can still quote customers. Check it before sharing.

## Test it

```sh
python3 -m unittest discover -s tests
```
