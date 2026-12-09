from typing import Protocol


class SkillBundleFetcher(Protocol):
    async def fetch(self, address: str) -> bytes | None:
        """Download the skill bundle archive published at `address`.

        Returns None when nothing is published there (HTTP 404). Raises `SkillBundleFetchError`
        with a one-sentence reason for any other failure.
        """
        ...
