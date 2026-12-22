# Upgrading to 1.3

What an operator, a script or a printer backend written for 1.2 may notice.
Label files and settings stay as they are.

## Print server

- `--allow-origin '*'`, or an origin with a path, stops the start with a
  message; name each origin (`https://app.example.org`). `null` works, with
  a warning: every local file and sandboxed page sends it.
- `POST /preview` with a `row` above 1 for a label without data rows is
  answered with 400 `invalid_field`.
- The MCP tools refuse arguments they do not know (`unknown_field`).
- Messages come without the invisible direction marks U+2068 and U+2069.
- A printer address with an empty port (`printer.local:`) is refused.

## Scripts and backends

- `Label.load()`, `save()`, `store_counter()` and `saved_counter()` work as
  before; everything else about files moved from `tavletta.model` to
  `tavletta.storage`.
- `tavletta.ui.i18n`, `.settings` and `.texts` are now `tavletta.i18n`,
  `.settings` and `.texts`; the tables of choices in `texts` are functions.
- Backends of the entry point group `tavletta.backends` work unchanged,
  unless they import one of the names moved above (`from tavletta.ui.i18n
  import _`): then they are not loaded, and labels made for them cannot be
  opened, until the import is changed. What is new for backends is in
  [CONTRIBUTING.md](../CONTRIBUTING.md).
