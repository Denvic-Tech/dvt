# ExecutePython

Node type: `ExecutePython`.

## Purpose and selection

Run custom Python with optional DataFrame/JSON inputs when specialized nodes are insufficient. Explain that choice in the MCP node comment.

## Inputs and configuration

Set non-empty `code`. Optional edges feed `df_in` and `json_in`. The code sees `pd`, `dd`, `node`, `logger`, immutable input/project variables and mutable `output_variables`. Assign `df_out` and/or `json_out`.

The code runs with separate globals and locals: top-level names such as imports, `pd`, `dd` and `df_in` are not visible inside functions or lambdas. Import inside the function. `logger` uses `{}` placeholders (`logger.info("Result: {}", value)`); `%s` is not substituted. To let functions and lambdas also see top-level names and each other, call `globals().update(locals())` after the imports and definitions. `print()` output does not reach task logs; log through `logger`.

## Outputs

`output` receives df_out. A pandas df_out is converted to a one-partition Dask DataFrame: the data is already materialized in worker memory and later nodes lose parallelism, so build the result as a Dask DataFrame lazily from `df_in`. `output_json` receives JSON-safe json_out; `signal_out` activates on success. Unassigned data outputs remain None. Entries the code writes to `output_variables` are published on the `output_variables` port; write each as `VariableOutput(name=..., type=..., value=...)` from `src.node_dsl.variables`, with `name` equal to its key. A downstream code node reads each entry's `.value` into `input_variables`, so a plain dict fails there with `AttributeError`.

## Behavior and limitations

Execution uses full Python builtins in the worker, not an isolated sandbox. Metadata-only mode does not run code; it publishes an empty DataFrame schema, empty JSON and an active signal. Thus arbitrary runtime output schemas cannot be proven by metadata alone. External side effects must account for reruns.

Keep all computation on Dask. Build the result from lazy DataFrame, Series and Scalar operations; use reductions such as `df_in['amount'].sum()` directly in expressions. Avoid `compute()`, `persist()`, `len()`, `head()`, row iteration, conversion to pandas or numpy, `repartition(npartitions=1)` and `reset_index()`. The one accepted `reset_index()` is `groupby(...).agg(...).reset_index()` without `drop=True`: the installed Dask has no `as_index=False`, the group keys live in the index, and file writers drop the index by default. DVT passes outputs between nodes lazily and the sink computes the graph; a downstream SaveExcel with `single_file=true` (the default) computes the whole result into worker memory. `json_out` and output variables need concrete values, so compute only a small final aggregate for them, for example `json_out = {'total_amount': float(df_in['amount'].sum().compute())}`. Large JSON outputs also use worker memory.

Reductions such as `count()`, `nunique()` and `df_in.shape[0]` also return lazy Scalars; a Scalar in `if`, `bool()`, `int()` or `float()` raises `TypeError`. `pd.to_datetime`, `pd.Series`, `pd.DataFrame`, `np.where`, `np.asarray` and `list()` silently compute Dask data; use `dd.to_datetime`, `dd.to_numeric`, `Series.where`/`mask` and the `.str`/`.dt` accessors. `isin` with a lazy Series raises `NotImplementedError`; merge with the key frame instead, for example `df_in.merge(keys, on='region')`. A `compute()` in the node, `sort_values` and `set_index` each make DVT read the upstream data one more time. For top-N use `nlargest`/`nsmallest`, and select columns before them: the installed Dask fails when a later column selection drops the sort column or keeps only that column. Use `map_partitions` only for row-local logic, with `meta` built from `df_in._meta`; groupby, deduplication, sorting, ranking or cumulative values inside it are computed per partition and are wrong.

## Examples

This minimal contract example emits `{"ok":true}` at `output_json` and activates `signal_out`. It needs no data edges.

Parameter values, without an MCP patch envelope:

```json
{
  "code": "json_out = {'ok': True}"
}
```

## Common errors

Empty code, unsupported df_out or non-JSON-compatible json_out (including a lazy Dask Scalar) is rejected. A NameError for `pd` or an import inside a function or lambda means a top-level name was used there; import inside the function. When `meta` was given, this error can surface only later, in the downstream writer that computes the graph. A metadata success does not validate Python execution; run the intended target and inspect errors.
