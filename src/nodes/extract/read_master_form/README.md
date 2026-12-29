# Read Master Form

Node type `ReadMasterForm`.

## Purpose and selection

Use this node to read reference or business data maintained in a Master Form in the project's
organization. It reads the published schema and the rows visible in the selected version.

## Inputs and configuration

- `form_id` is the form UUID. Use `list_master_forms` and `get_master_form` to find the form and
  inspect its schema.
- `version_number` defaults to `null`, which selects the form's current active version. Set a
  positive integer to select a published version, including a locked historical version.

## Outputs

`output` is a Dask DataFrame with a positional index. Columns use the field names and order from
the selected version. String and choice fields produce nullable strings, integer fields nullable
integers, decimal fields nullable floats, boolean fields nullable booleans, and dates and timestamps
timezone-naive nanosecond datetimes by default. Dates appear at midnight.
The opt-in DATETIME rule `type_params.time_semantics = "instant_v1"` produces
UTC-aware microsecond timestamps. These inputs require an explicit offset or Z
at whole-second precision. The selected version determines the rule. Decimal values use floating-point
precision.

## Behavior and limitations

Rows appear in the form's visual order, with row ID breaking ties. A missing field uses its schema
default when configured. An explicitly stored null remains null for legacy fields. For an
`instant_v1` field, the published default also applies to blank values inherited from previous
versions, matching the form's unique-key checks and Excel export. An empty form produces zero rows
with the same columns and types. Metadata inference reads the published schema, including
descriptions and nullability, without reading any rows. Computing the output loads the visible
rows into one partition in the worker's memory. The node does not modify the form.

With literal inputs, Data Catalog shows the selected version's field descriptions on `output`
before the first run. Descriptions follow columns through pass-through and rename operations.
A description entered directly in the catalog takes precedence over the form's description.

## Examples

Suppose the example form has a published version 2 with a string field `SKU` and an integer field
`Stock`. If its first visible row contains `A-12` and `30`, computing `output` returns that row
first with those two columns.

```json
{
  "form_id": "d5304b1d-f24a-47d0-82c8-e78f62e18c61",
  "version_number": 2
}
```

Set the inputs as literals. Connect `ReadMasterForm.output` to the next node's DataFrame input.

## Common errors

- If the form cannot be read, confirm its UUID, organization, and deletion status.
- If the version is missing or migrating, choose an existing published version. To follow the
  current version, clear `version_number` and make sure the form has an active version.
