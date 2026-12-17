from typing import Optional
from datetime import datetime
from pydantic import BaseModel


class UserTokenRead(BaseModel):
    id: str
    token_type: str
    name: Optional[str]
    created_at: datetime
    expires_at: Optional[int]

    model_config = {
        "from_attributes": True
    }
