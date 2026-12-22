---
name: data-qa
description: Answer questions about Miko's box office predictions or the retail sales data by querying the project's databases. Use for any question about movies, forecasts, misses, the industry tracker, box office grosses, sales, orders, customers or products, even if it doesn't mention a database.
---

# Data Q&A

Answer from the databases through the `data-qa` MCP tools, never from memory.

## Steps

1. Call `list_tables`, then `describe_table` for each table you will use. Do this before writing any SQL.
2. If the question uses a metric ("typical miss", "beat the tracker", "nailed it"), call `explain_metric` and use that definition.
3. Write the query and run it with `run_query`.
4. Check the result before you trust it (see below). If a check fails, fix the query and run it again.
5. Answer.

## How this data behaves

- **Every weekly run repeats every movie.** Use only the latest run, `run_date = (SELECT MAX(run_date) FROM movie_scores)`. The exceptions are questions about change over time, which compare runs, and questions about a named date, which use that run.
- **Every movie has two rows per run**, one per `forecaster`. Filter on one, or join the two. Adding up `actual` across both counts each movie twice.
- "I", "my" and "my model" mean `forecaster = 'Predictions'`. "The tracker" means `'Tracker Projection'`.
- Only `status = 'Final'` movies have a score. Don't score movies that are still in theaters.
- `movie_scores` decides which movies are scored. `actual_results` holds the last gross seen for any movie, including ones still in theaters and ones that were never predicted.
- NULL means unknown, not zero. Say that the number isn't available.
- Retail tables need the `retail.` prefix. If they aren't listed, tell the user to run `python -m src.sales_database`.

## Checks

- **Row count:** is it what you expect? One movie should appear once. If a count looks like a multiple of the number of movies, a run or forecaster filter is missing.
- **NULLs:** did any reach the calculation or the sort?
- **Totals:** do the groups add up to the overall count?
- **Truncated:** if `truncated` is true, aggregate in SQL instead of reading the rows.

## Answer format

- Lead with the answer in a sentence, with units.
- Name the run date used and how many movies or rows it covers.
- Show the final SQL in a code block.
- If the question could be read two ways, say which reading you used.
