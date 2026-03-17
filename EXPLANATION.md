# Reconciliation Engine Notes

## Share URL normalization without HTTP requests

TikTok share URLs such as `https://vm.tiktok.com/ZMrABC123/` do not contain the video ID, so a cold-start resolver cannot derive the canonical video URL from the short link alone. The module handles this by treating the short link token (`ZMrABC123`) as a stable alias key.

`normalize_url()` does three things:

1. Direct TikTok URLs are parsed locally into `@account` plus `platform_id`.
2. Share URLs are converted into a share token.
3. That token is resolved through a local alias map built from prior reconciliations or learned during the current run when the share-link record matches a direct-link record through stronger signals.

That avoids live redirects entirely. In production, the alias map should be persisted in the database and reused on future runs.

## Matching order and caption threshold

The pipeline matches in this order:

1. `platform_id`
2. `canonical_url`
3. caption similarity, but only when:
   - the account matches
   - post times are within 3 minutes
   - the captions are not only sharing the same truncated prefix

The similarity threshold is `0.97` by default because fallback caption matching should be deliberately conservative. It is only used when the stronger identifiers are unavailable. A lower threshold merges too aggressively when creators post formulaic content on the same day.

Known miss cases:

- Two copies of a short caption with only minor punctuation changes but posted several minutes apart will not match.
- Two genuinely identical reposts from the same account inside the time window can still be ambiguous.
- If both providers truncate to the same prefix and neither gives an ID or direct URL, the engine refuses to merge. That is intentional.

## Why post `7321456789` keeps `46000` views

Current provider observations are:

- Provider A: `45200`
- Provider B: `44800`
- Previous snapshot: `46000`

View counts should be monotonic unless there is strong evidence that history was bad. With only one older snapshot and one current run, the engine keeps `46000` as the effective reconciled value and logs a `metric_regression_blocked` anomaly. The provider values are still preserved in provenance.

If the old snapshot was caused by a provider bug, the engine can override it, but only when the old value looks suspect relative to current multi-provider consensus. In the implementation, that means both current providers agree closely and the old value is materially higher than the new consensus. That path produces `current_provider_max_after_suspect_history` and is covered by tests.

## What happens to post `7320111222`

`7320111222` is in yesterday's snapshot but absent from both providers today. The engine does **not** immediately remove it from reporting. Instead it creates a disappeared-post record:

- first miss: `missing_unconfirmed`
- repeated misses after the grace period, with providers healthy: `suspected_deleted`
- any run where provider health is degraded: `provider_outage`

For the sample input, the output status is `missing_unconfirmed`, `keep_in_reporting = true`. That prevents one bad scrape day from erasing historical performance or distorting client totals.
