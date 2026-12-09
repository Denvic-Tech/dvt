from typing import Annotated

from fastapi import FastAPI, File, UploadFile
from pydantic import BaseModel

from src.utils.openapi import rebuild_openapi


class IncludedModel(BaseModel):
    name: str


class IncludedItem(BaseModel):
    value: int


def _upload_properties(openapi: dict) -> dict:
    request_body = openapi["paths"]["/upload"]["post"]["requestBody"]
    schema_ref = request_body["content"]["multipart/form-data"]["schema"]["$ref"]
    schema_name = schema_ref.rsplit("/", 1)[-1]
    return openapi["components"]["schemas"][schema_name]["properties"]


def test_rebuild_openapi_describes_upload_field_as_binary_string():
    app = FastAPI()

    @app.post("/upload")
    async def upload(file: Annotated[UploadFile, File()]):
        return {}

    rebuild_openapi(app)

    file_property = _upload_properties(app.openapi_schema)["file"]
    assert file_property["type"] == "string"
    assert file_property["format"] == "binary"
    assert "contentMediaType" not in file_property


def test_rebuild_openapi_adds_model_classes_and_named_types_to_components():
    app = FastAPI()

    rebuild_openapi(
        app,
        include_models=[IncludedModel, ("IncludedItemList", list[IncludedItem])],
    )

    schemas = app.openapi_schema["components"]["schemas"]
    assert schemas["IncludedModel"]["properties"]["name"]["type"] == "string"
    assert schemas["IncludedItemList"]["type"] == "array"
    assert schemas["IncludedItemList"]["items"] == {"$ref": "#/components/schemas/IncludedItem"}
    assert "IncludedItem" in schemas
