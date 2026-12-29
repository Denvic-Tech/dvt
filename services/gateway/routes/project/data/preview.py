"""JSON presentation of cached data; never modify the execution DataFrame."""

import orjson
import pandas as pd
import pyarrow as pa


def _preview_value(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<binary: {len(value)} bytes>"
    if isinstance(value, dict):
        return {key: _preview_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_preview_value(item) for item in value]
    return value


def _preview_timestamp(value) -> str | None:
    if pd.isna(value):
        return None
    stamp = pd.Timestamp(value)
    if stamp.tz is not None:
        stamp = stamp.tz_convert("UTC")
    # Preserve the established .000Z shape for exact milliseconds, and retain
    # extra digits when two rows differ only below the millisecond boundary.
    scale = "milliseconds"
    if stamp.nanosecond:
        scale = "nanoseconds"
    elif stamp.microsecond % 1000:
        scale = "microseconds"
    return stamp.isoformat(timespec=scale).replace("+00:00", "Z")


def dataframe_preview_values(frame: pd.DataFrame) -> list[list]:
    preview = frame.copy(deep=False)
    for index, dtype in enumerate(frame.dtypes):
        arrow = dtype.pyarrow_dtype if isinstance(dtype, pd.ArrowDtype) else None
        if pd.api.types.is_datetime64_any_dtype(dtype) and (
            arrow is None or pa.types.is_timestamp(arrow)
        ):
            preview.isetitem(index, frame.iloc[:, index].map(_preview_timestamp))
        elif arrow is not None and (
            pa.types.is_binary(arrow)
            or pa.types.is_large_binary(arrow)
            or pa.types.is_fixed_size_binary(arrow)
            or pa.types.is_nested(arrow)
        ):
            # Construct an object column only in the presentation copy. pandas' JSON writer
            # otherwise tries to decode binary values as UTF-8, including nested headers.
            preview.isetitem(index, pd.Series(
                [_preview_value(value) for value in frame.iloc[:, index]],
                index=frame.index,
                dtype=object,
            ))
    return orjson.loads(
        preview.to_json(orient="split", date_format="iso", default_handler=str)
    ).get("data", [])
