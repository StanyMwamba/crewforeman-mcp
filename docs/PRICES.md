# Prices and the local models.dev catalog (4.1.0)

CrewForeman prices models from operator config, a local models.dev-shaped
catalog, and built-in pinned tables, in that order. The catalog code is
Python 3.9+ standard library only. A missing CrewForeman private cache,
or one older than min(price_catalog_ttl_seconds, 24h), refreshes
automatically on builder use (see Freshness below); when no refresh is
allowed, no price file means built-in tables, then unknown.

## Which file is read

An explicit path pins one file (no fall-through from a missing explicit
file). Without one, the newest local file below wins by mtime: local
catalog changes therefore win over an older cached copy.

1. Explicit override: config `price_catalog_path`, else environment
   `CREWFOREMAN_PRICE_CATALOG_PATH`.
2. CrewForeman private cache: `<state_dir>/price-catalog/models.json`.
3. MiMoCode local cache: `$XDG_CACHE_HOME/mimocode/models.json` when
   `XDG_CACHE_HOME` is set, else `~/.cache/mimocode/models.json`.

Config keys (config file and environment spellings are the same names,
with the `CREWFOREMAN_` prefix in the environment):

| Key | Default | Meaning |
| --- | --- | --- |
| `price_catalog_path` | `""` (auto-discover) | Explicit catalog file |
| `price_catalog_ttl_seconds` | `2592000` (30 days) | Serving validity: maximum catalog age by file mtime for serving rows (default 30 days); also caps the refresh interval when shorter, and the refresh interval itself is capped at 24h |
| `price_catalog_enabled` | `true` | Set false to serve no catalog rows |
| `price_catalog_auto_refresh` | unset (on, outside offline/CI/test gates) | Set false to stop automatic refresh on builder use |

## Catalog schema

Top level is an object mapping provider name to an object with a `models`
object mapping model id to a `cost` object. Rates are USD per 1M tokens:

```json
{
  "deepseek": {
    "models": {
      "deepseek-chat": {
        "cost": {"input": 0.27, "cache_read": 0.07, "output": 1.1}
      }
    }
  }
}
```

`input`, `cache_read`, and `output` are required. Each must be a finite,
non-boolean number >= 0. `reasoning` is optional, but when present and
non-null it must pass the same validation. A row that is partial or has a
negative, non-finite, or non-numeric rate is rejected. A corrupt file,
top level that is not an object, `NaN`/`Infinity` JSON constants, or a
local file over 16 MiB makes the whole catalog unusable. The same
16 MiB limit applies to network and local files, with bounded reads;
bodies over the limit are rejected. Rejected and stale rows are never
guessed at or partially repaired.

## Vendor mapping and exact matching

Catalog lookup is exact only: no prefix, substring, fuzzy, or
case-insensitive matching. A bare model id, or `<vendor>/<id>` where the
prefix is exactly the mapped vendor, can match. An unknown provider never
matches.

| CrewForeman provider | models.dev vendor |
| --- | --- |
| `dsh`, `deepseek-official`, `deepseek` | `deepseek` |
| `muse`, `meta` | `meta` |
| `mimo`, `xiaomi` | `xiaomi` |
| `openai` (API-billed only) | `openai` |
| `codex` | none: subscription, never catalog-priced |

Codex subscription executions keep `cost_source: subscription` and are
never priced with `openai` API rates. Only an explicit `openai` API target
uses `openai` catalog rows.

## Precedence

For actuals, a genuine vendor-reported native charge wins first,
including a valid zero. Otherwise, and for estimates:

1. Native reported charge (actuals only; kept as-is, never re-priced).
2. Operator override (configured price tables, e.g. `model_prices`,
   `muse_prices`, `mimo_prices`).
3. Fresh exact catalog row.
4. Built-in pinned table.
5. Unknown: no rate, `cost_known=false`, never an invented rate or a
   silent zero for a paid model. Unknown never blocks an uncapped job;
   only a user-configured cap fails closed on unknown cost.

There is no `muse-ember-1.1` special case: it is priced only by a fresh
exact `meta` catalog row like any model, stays unknown when that row is
absent or stale, and is never prefix-derived from `muse-ember-1.0`.

## Freshness, TTL, and refresh

Rows are served only while the catalog state is `fresh`. A file older
than `price_catalog_ttl_seconds` (default 30 days, by mtime) is `stale`
and serves no rows. Missing, corrupt, oversize, or disabled
(`price_catalog_enabled=false`) catalogs likewise serve no rows.

The parsed catalog is cached in memory by (path, mtime, size): an
unchanged local file is not re-parsed, and a changed file reloads
immediately on next use.

Automatic refresh runs on real builder use, when allowed, if the
CrewForeman private cache is missing or older than
min(price_catalog_ttl_seconds, 24h) - even if the MiMo local cache is
newer or fresher (it may lack new models), because this check keys off
the private cache only. It never runs under the offline/CI/test gates
(`CREWFOREMAN_OFFLINE`, CI, tests) - never in tests, CI, or offline
runs. Opt-outs: `price_catalog_auto_refresh=false`, the offline
environment, or an explicit `price_catalog_path` (a pinned file never
refreshes). The legacy environment variable
`CREWFOREMAN_PRICE_CATALOG_REFRESH` still forces it on (`1`, `true`,
`yes`, `on`) or off (`off` and the other off values); env-on enables
automatic refresh subject to the same private-cache freshness check
and throttle, so it does not force a download when the private cache
is fresh. Attempts are throttled to one per 300s per destination,
including failures. Serving validity is unchanged: rows are served
while age <= TTL (30d default), so a failed or throttled refresh still
falls back to a private or MiMo file that is fresh under TTL. A refresh
fetches the fixed URL `https://models.dev/api.json` with no credentials
or secrets, accepts no redirects, times out after 5 seconds, and
rejects bodies over 16 MiB - the same limit as local files, with
bounded reads. A valid payload is written atomically to the private
cache above (directory `0700`, file `0600`). A failed refresh leaves the
existing files alone, and stale, corrupt, or missing catalogs stay
unknown rates - never invented. A priced model is not thereby enabled
for selection.

## Listing prices

```bash
python3 -m crewforeman_mcp --list-prices PROVIDER
python3 -m crewforeman_mcp --list-prices=PROVIDER
```

One tab-separated line per model in the visible catalog:
`model<TAB>source<TAB>freshness<TAB>detail`, where source is `operator`,
`catalog`, `builtin`, `unknown`, or `subscription`, freshness is `fresh`,
`stale`, or `none`, and detail is rates in USD per 1M or `unknown`.

```text
<model>	catalog	fresh	input=0.15 cache_read=0.015 output=0.6
muse-ember-1.1	unknown	none	unknown
codex-model	subscription	none	subscription
```

A priced model is not thereby enabled or allowed. `--list-prices` only
reports prices for models the existing discovery and allowlists already
make visible; those allowlists are unchanged by the price catalog.

## Limitations

- Base rates only. Tiered rates and context-over-200k rates in a catalog
  file are ignored, so long-context or tiered actuals can differ.
- A stale, corrupt, missing, or disabled catalog falls back to built-in
  tables, then unknown. Unknown never blocks an uncapped job; it fails
  closed only under a user-configured cap. An unchanged local file is
  served from the in-memory parse cache; a changed file reloads.
- Refresh is automatic on builder use when the CrewForeman private
  cache is missing or older than min(price_catalog_ttl_seconds, 24h),
  subject to the offline/CI/test gates and
  `price_catalog_auto_refresh=false`; see above.

## Tests

```bash
timeout 180 python3 -m unittest tests.test_v410_price_catalog tests.test_v410_version
```
