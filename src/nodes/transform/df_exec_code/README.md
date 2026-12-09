# DataFrameExecCode

Node type: `DataFrameExecCode`.

## Purpose and selection

Apply custom Python to a required DataFrame when specialized transformations do not express the task. Through MCP, explain the reason in the node comment.

## Inputs and configuration

Connect `df`; set `code` (default `df_out = df_in`). Code can use `df_in`, `pd`, `dd`, `node`, `logger`, immutable `input_variables` / `project_variables`, and the mutable `output_variables`.

## Outputs

Assign a Dask DataFrame to `df_out`; it becomes `output`. Unlike ExecutePython, a pandas DataFrame is not automatically accepted. Entries the code writes to `output_variables` are published on the `output_variables` port together with the incoming input variables; write each entry as a `VariableOutput` (from `src.node_dsl.variables`) so that a downstream code node can read it through `input_variables`.

## Behavior and limitations

Code runs with Python builtins in the worker, without a sandbox. This node does not override the base metadata execution path, so custom code can run while deriving metadata, including any `compute()` in it.

Keep all computation on Dask. Build the result from lazy DataFrame, Series and Scalar operations; use reductions such as `df_in['amount'].sum()` directly in expressions. Avoid `compute()`, `persist()`, `len()`, `head()`, row iteration, conversion to pandas or numpy, `repartition(npartitions=1)` and `reset_index()`. The one accepted `reset_index()` is `groupby(...).agg(...).reset_index()` without `drop=True`: the installed Dask has no `as_index=False`, the group keys live in the index, and file writers drop the index by default. Use `map_partitions` only for row-local logic with an exact `meta`, built from `df_in._meta`. DVT passes outputs between nodes lazily and the sink computes the graph; a downstream SaveExcel with `single_file=true` (the default) computes the whole result into worker memory. Avoid external side effects in transforms.

Reductions such as `count()`, `nunique()` and `df_in.shape[0]` also return lazy Scalars; a Scalar in `if`, `bool()`, `int()` or `float()` raises `TypeError`. `pd.to_datetime`, `pd.Series`, `pd.DataFrame`, `np.where`, `np.asarray` and `list()` silently compute Dask data; use `dd.to_datetime`, `dd.to_numeric`, `Series.where`/`mask` and the `.str`/`.dt` accessors. `isin` with a lazy Series raises `NotImplementedError`; merge with the key frame instead, for example `df_in.merge(keys, on='region')`. A `compute()` in the node, `sort_values` and `set_index` each make DVT read the upstream data one more time. For top-N use `nlargest`/`nsmallest`, and select columns before them: the installed Dask fails when a later column selection drops the sort column or keeps only that column. Groupby, deduplication, sorting, ranking or cumulative values inside `map_partitions` are computed per partition and are wrong.

## Examples

With a connected DataFrame, this contract example returns it unchanged. For a real use case, document why built-in nodes cannot express the required transform.

Parameter values, without an MCP patch envelope:

```json
{
  "code": "df_out = df_in"
}
```

## Common errors

Missing df_out or wrong output type raises an error. A pandas `df_out` is rejected: build the result with Dask operations on `df_in` instead of computing it. Runtime Python errors are reported as code errors.
