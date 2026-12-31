# mfxml

Inspect, compact, and edit Gmail `mailFilters.xml` export files directly from the
command line — no API credentials or external dependencies required.

> [!TIP]
> If you need instructions on how to export and then import the Gmail Filters, check this help [page](https://support.google.com/mail/answer/6579).  
> Personally, I export all, update the xml file using this tool, and then delete all rules before uploading the modified xml file.

## Installation

With [`uv`](https://docs.astral.sh/uv/):

```sh
uv tool install mfxml
```

Or run without installing:

```sh
uvx mfxml
```

Or with `pip`:

```sh
pip install mfxml
```

## Usage

All commands default to `mailFilters.xml` in the current working directory. Pass a path
positionally (for `describe`/`compact`) or with `-f`/`--file` to target another file.

### Describe (default)

Show feed metadata, filter/label/action counts, per-filter criteria lengths, Gmail limit
warnings, formatting issues, and cross-filter sender overlaps (including action
comparisons):

```sh
mfxml                         # describe ./mailFilters.xml
mfxml path/to/other.xml       # describe a specific file
mfxml describe -v             # list every individual term in each from/to field
```

### Compact

Normalize whitespace, strip redundant outer `(...)`, strip leading `@` from `@domain`
terms, deduplicate case-insensitively, drop intra-filter subsumed terms, and format
multi-term lists as `{a b c}` (quoting multi-word phrases):

```sh
mfxml compact --dry-run                 # preview changes without writing
mfxml compact --backup                  # overwrite in place, saving .bak
mfxml compact -o compacted.xml          # write to a new file
mfxml compact --syntax or               # keep `a OR b` syntax instead of `{a b}`
mfxml compact --keep-at                 # keep leading '@' on '@domain' terms
mfxml compact --keep-subsumed           # keep terms covered by a domain in the same filter
mfxml compact --collapse-domains        # interactively collapse 2+ emails/subdomains into a domain
```

Run `mfxml compact --help` for detailed notes on bare `domain` vs `@domain`
(`--keep-at`) and `--collapse-domains` (multi-part TLD guards, common provider warnings,
and cross-filter overlap checks).

### Remove

Remove specific term(s) from a filter's `from` or `to` field, or delete an entire filter
entry:

```sh
mfxml remove 3 billtrust.com --dry-run
mfxml remove --label forwarded_to_suzanne billtrust.com --backup
mfxml remove --id 2499666130904960876 billtrust.com publix.com
mfxml remove 5 --field to pyguy411@gmail.com --delete-entry
mfxml remove 9 --delete-entry           # delete entry directly
```

When an `<entry>` is deleted, `mfxml` also updates the `<feed><id>` header to stay
consistent with Gmail exports.

## Gmail Limits

- Up to **1,000 filters** per account
- Roughly **~1,450–1,500 characters** per criteria field (exact limit undocumented)

`mfxml` warns when a file or field reaches **80%** of either limit (`>= 800` filters or
`>= 1,200` chars).

## Development

```sh
uv sync
uv run mfxml --help
uv build
```

## License

Apache License 2.0. See [LICENSE](LICENSE).

## Disclaimer

Gmail is a trademark of Google LLC. This project is not affiliated with or endorsed by
Google.
