---
description: Keep the person's mapped connectors current, by each connection's sync recipe (run on a schedule)
allowed-tools: mcp__plugin_bombos_memory__read_config, mcp__plugin_bombos_memory__read_docs
---

This is a sync run: page each connection that has a sync recipe and read every new record. Bombos
lands what you read and judges the run itself; do nothing else, and do not summarise the records.

1. Call `read_config("connectors")`. For each connector whose decision is `map`, call
   `read_config("connectors/<label>/sync")`. Skip a connector that answers `null` or no `recipe`.
2. For each recipe (its vocabulary: `read_docs("sync")`), with `since` = the `watermark` it gave,
   or the recipe's `since.first` when the watermark is `null`, passed exactly as written:
   - Call the `start.tool` with `start.arguments`, the `since.argument` set to `since`, and, when
     the recipe names them, `page.limit` set to `page.size` and `page.offset` set to 0.
   - From each page, read every listed entry in full: call `read.tool` with `read.argument` set to
     the entry's value at `read.id`. Read every entry, one call each, except the entries Bombos
     names after the page as skipped by the connection's skip filter: never read those, and
     never skip any other.
   - If the page's result holds a value at `page.next` (or `page.next_cursor`), call the start
     tool again with the same arguments and `page.offset` set to that value (or `page.cursor` set
     to it, leaving out the offset). Stop paging when a page holds neither.
   - A start-tool call that answers nothing (no output) is a page with no entries: the window
     holds no new records, and the run is done. That is no failure.
3. If a call fails, call it again once. If it fails again, stop and say which call failed; the
   next run repeats the window.
4. End with one line per connector: pages, records read and records skipped.
