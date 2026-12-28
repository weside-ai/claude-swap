# JSON output reference

`cswap list --json`, `cswap status --json` and `cswap switch --json` print a single JSON object on stdout; human-readable notices go to stderr. The commands and an example are in the [README](../README.md#json-output-for-scripting).

## Contract

- Every payload carries a `schemaVersion` (currently `1`).
- On a handled error stdout is `{"schemaVersion":1,"error":{...}}` with a non-zero exit code.
- `--switch`/`--switch-to` report `{"switched": true|false, "from": …, "to": …, "reason": …}`.

## Usage windows

Each account row has a `usage` object with `fiveHour` and `sevenDay` windows (`pct`, `resetsAt`).

- A window's `pct` is `null` when the usage API reported `utilization: null` for it.
- A window the account does not have (an Ultra account's `fiveHour`) is omitted.
- A per-model `scoped` window carries `probeAfter` (ISO-8601) when a setup-token's Fable probe (`usage.fableProbe`) found it used up: the row is kept as read, and Fable is not asked again before that time.
- Usage is served from a per-account cache: when the usage API is briefly unreachable, the last-known numbers are shown instead of nothing (the human view heads them with their age and the failure, e.g. `last read 6m ago (timeout)`).
- A window's `pct` is the figure as last read. Once its `resetsAt` has passed, that figure describes the window that ended; the human views print `?` for it, and the JSON is unchanged.
- `resetsAt` is not stable to the second. The usage API can return it with sub-second jitter, so two reads of the same window may differ (`2026-12-10T06:00:00.327962+00:00` and `2026-12-10T05:59:59.557971+00:00`), and a reading taken from the rate-limit headers is in whole seconds. To tell whether two readings belong to the same window, compare the parsed instants with a few seconds of tolerance rather than the strings; cswap allows 5 seconds when it makes the same comparison.

## Optional row fields

These apply to `list` rows and the managed active row from `status --json`. All are additive.

| Field | Present when | Meaning |
|---|---|---|
| `usageFetchedAt`, `usageAgeSeconds` | the row has decision-trusted usage | How old the measurement is. |
| `lastGoodUsage`, `lastGoodFetchedAt`, `lastGoodAgeSeconds` | `usage` is null but a last-known measurement exists: data too old to drive a decision (`usageStatus` stays `unavailable`), or a row in a non-`ok` state such as `token_expired` | Preserves the human display without making the account actionable. |
| `usageError` | `usage` is null and nothing else explains it (`usageStatus` is `unavailable`) | The last fetch failure by kind (e.g. `http-429`, `timeout`). |
| `usageRetryAt` | the cache is backing off from that failure | The time of the next attempt. |
| `disabled` | the account is held out of rotation with `cswap disable` | `true`; absent otherwise. |
| `threshold` | a per-account threshold is set with `cswap threshold` | e.g. `85.0`; absent otherwise, so a fleet that never sets a policy emits rows identical to before. |
| `alias` | an alias is set with `cswap alias` | e.g. `"dev"`; accounts without one omit the key. |
| `loginExpiresAt` | the stored login records when its refresh token expires | ISO-8601 UTC: the moment the slot will need `cswap login N`, so a script can warn a few days ahead instead of discovering `relogin_required`. Absent when Claude Code recorded no such date for that login. |
| `usableAt` | the account is at a limit, judged on `usage` (`list` rows only) | ISO-8601: when it can serve requests again, the `resetsAt` of the last full window to reset. The windows that count are the ones auto-switch weighs: `fiveHour`, `sevenDay` and the per-model windows named in `autoswitch.model`. Absent when the account is usable, its usage is unknown, or a full window carries no reset time. |
| `plan` | the slot's subscription plan has been read from the profile endpoint at least once | `label` as the human views print it (`Ultra`, `Max 5x`, `Pro`, `Team`, `Free`), the raw `tier`, then `organizationType`, `billingType`, `subscriptionStatus` and `planDisplayName` when the profile carried them, `expired` (`true` once the subscription is `canceled` and the account is back on the free tier; the human views show that as a highlighted `Free`) and `fetchedAt`, the last successful profile read. Plans refresh on their own six-hour cadence, not with usage. |

`cswap list --json --usable-first` orders `accounts` by the same judgement: usable accounts first, then those with a `usableAt`, soonest first, then those at a limit with no known end, then those whose usage is unknown. Ties keep the usual order. Because it reads `usage`, a reading too old to act on counts as unknown. The human view orders the same way.

## `cswap list --json --store-only`

`--store-only` reads the stores and nothing else: no network request, no token refresh, no file written (not `cache/usage.json`, not a credential, not the log, no pending one-time migration). It shows what the last ordinary pass left behind, so the payload adds fields that make its age visible:

| Field | Meaning |
|---|---|
| `storeOnly` | `true` at the top of the payload. |
| `storeFetchedAt`, `storeAgeSeconds` | On every row: when the stored measurement was taken and how old it is, whether or not it is still decision-trusted. Both `null` when the store holds no measurement for the account. |

A dead-token strike that an ordinary pass would clear is left in place, and the row shows without `relogin_required`. A slot added before organization support shows an empty organization until an ordinary command migrates it.

## Pace fields on weekly windows

Weekly windows (`sevenDay` and per-model `scoped` entries, never `fiveHour`) additively carry pace fields once the week is about a day old.

| Field | Meaning |
|---|---|
| `expectedPct` | Where usage would sit if spread evenly across the week. |
| `aheadOfPace` | `true` when meaningfully above that: the same signal the human views show as an `(ahead)`/`(ahead of pace)` marker. |
| `projectedExhaustionAt` | The current rate extrapolated into an ETA to 100%. |
| `willLastToReset` | Whether the quota will last to the reset at the current rate. |

The two projections stay `--json`-only, since a linear projection is too rough to present as fact in the UI.

## `cswap auto --json`

`cswap auto --json` emits an event stream instead: one JSON object per line (`{"schemaVersion":1,"event":"switch","ts":…, …}`) with kinds like `poll`, `switch`, `no-switch`, `account-quarantined`, `all-exhausted`, `error`. The contract is additive: new kinds and fields may appear, so scripts should ignore unknown ones.

## `cswap load --json`

`{"schemaVersion": 1, "load": 0.72, "window": "7d", "windows": {"5h": {…}, "7d": {…}}, "ageSeconds": …, "resets": [{"number": 4, "resetsAt": "2026-12-22T06:00:00Z"}, …]}`. `load` is the larger of the two windows' `ratio`; `window` names the one that binds. Each entry of `windows` has `ratio`, `burnPerHour` (percentage points per hour over the enabled accounts, the last 6 hours) and `headroom` (points left to the switch lines). `ageSeconds` is the age of the oldest reading it used; `resets` lists the next two weekly resets of the enabled accounts, soonest first. When the load cannot be computed (an account without a reading, a reading older than an hour, a burn measured for less than 30 minutes) `load`, `window` and `windows` are null or absent and `reason` says why. How the ratio is computed: the docstring of `load.py`.

Every `cswap load` adds one line to `cache/load-history.jsonl`, the readings the burn is measured from; lines older than 8 hours are dropped. A drop that is back at its old level within 15 minutes without a reset in between is a stray reading and counts as no burn.

`cswap load --store-only` reads the accounts as `cswap list --store-only` does: no network request and no token refresh, so a caller with a timeout can stop it at any point. `cache/load-history.jsonl` is the only file it writes. The output has the same fields; `ageSeconds` shows how old the stored readings are. It relies on something else to keep them fresh (`cswap auto`, the dashboard, an ordinary `cswap list`): once one is older than an hour, `load` is null and `reason` says so.

## `cswap tokens --json`

`{"schemaVersion": 1, "hours": …, "totals": {…}, "prompts": […]}`. `totals` maps an account number (`"?"` when unknown) to `sent`, `received`, `calls`, `prompts`, `cacheRead`, `uncertainCalls` and `uncertainSent`. Each entry of `prompts`, oldest first, has `ts` (when it was sent, as a UTC ISO time like `2026-12-01T09:30:00Z`), `account`, `accounts`, `project` (folder name only), `calls`, `sent`, `received`, `cacheRead`, `peakContext` and `models` (model id → calls). No prompt or reply text is included.

Tokens are credited per API request, to the account that was active when the request was *sent* (a request in flight during a switch stays with the old account). `account` is the account that served a prompt's first request. `accounts` maps every account that paid for any of its requests to `calls`, `sent` and `received`. It has more than one key only when a switch happened while the prompt was being answered. In `totals`, such a prompt counts once in `prompts` under each of its accounts. Each API response is counted once, even when a resumed or forked session copies it into another transcript.

Known limitation: crediting by send time assumes a running Claude Code uses the new login from its first request after a switch. cswap's README says that holds on Linux and Windows (the credentials file is re-read when it changes) and that macOS caches the Keychain login for about 30 seconds. The transcripts do not record which login a request used, so this is not checked. It does not always hold: a running VS Code extension has been measured keeping its old login for hours (issue #612), and where the server's usage percentage disagrees with these figures, the server is right. `uncertainCalls` and `uncertainSent` count the requests sent within 60 seconds after a switch, whose account depends on that assumption; a longer gap like that one is not caught.

Accounts are keyed by slot number. `cswap move`, `swap` and `remove` renumber slots, so requests sent before one of them are listed under whichever account holds that number now.
