# Measure a change in repository traffic

Use GitHub's [daily traffic counts](https://docs.github.com/en/rest/metrics/traffic)
to compare the seven complete UTC days before a change with the seven after it.
Skip the change date itself. Use the actual UTC merge date for a README change.
Record a later social preview upload or promotion separately if it may affect the result.

Run these commands from a trusted checkout with Python 3.11+ and an authenticated
GitHub CLI account that can view [repository traffic](https://docs.github.com/en/repositories/viewing-activity-and-data-for-your-repository/viewing-traffic-to-a-repository).
GitHub requires push access and, for a fine-grained token, read access to repository
administration. The script uses the repository configured in
[repository settings](../.github/repository-settings.json) and only reads views and
clones. No tracking code or scheduled workflow runs.

## Capture and compare

Replace the example date in both commands. Capture the baseline on the merge
date or the next UTC day. Use a new private file outside the checkout.

```bash
python3 scripts/repository_traffic.py before 2026-12-31 "$HOME/gitops-2026-12-31.json"
```

Run the comparison nine days after the merge (January 9 in this example).
It prints the date ranges, totals, absolute changes and percentages locally.
Keep the file and output out of source control, PRs and CI logs.

```bash
python3 scripts/repository_traffic.py after 2026-12-31 "$HOME/gitops-2026-12-31.json"
```

GitHub retains 14 days. The script reserves today for partial data, so capture
the baseline on day 0–6 and compare on day 8–14. Allow time for GitHub to
refresh. If a window expires, choose a new measurement period. A missing day
counts as zero only when all returned buckets reconcile with the API total.
An unavailable endpoint or incomplete breakdown stops the comparison.

These are page views and full clones, including possible repeat or automated
activity. Daily unique counts overlap and are never added. A zero baseline
gives `n/a` for percentage change. Traffic alone cannot establish adoption,
identify who tried the demo, or attribute changes to the README.
