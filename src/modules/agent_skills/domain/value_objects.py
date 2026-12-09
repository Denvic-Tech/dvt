from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from .entities import SkillSource


class SkillInactiveReason(StrEnum):
    INCOMPATIBLE = "incompatible"
    """The skill's `dvt_version` does not fit the running DVT version."""
    NOT_NEWEST = "not_newest"
    """Another compatible copy has a higher version, or the same version from a preferred source."""


@dataclass(frozen=True)
class HeldSkillStatus:
    skill_id: str
    version: str
    dvt_version: str | None
    active: bool
    inactive_reason: SkillInactiveReason | None


@dataclass(frozen=True)
class BundleArchiveStatus:
    sha256: str
    file_name: str | None
    size_bytes: int
    received_at: datetime
    received_by_user_id: str | None


@dataclass(frozen=True)
class SourceStatus:
    """One source: its stored archive (none for the bundled copy), its skills, its error."""

    source: SkillSource
    skills: tuple[HeldSkillStatus, ...]
    archive: BundleArchiveStatus | None
    error: str | None


@dataclass(frozen=True)
class ActiveSkillStatus:
    skill_id: str
    source: SkillSource
    version: str


@dataclass(frozen=True)
class SkillsStatus:
    dvt_version: str
    active: tuple[ActiveSkillStatus, ...]
    sources: tuple[SourceStatus, ...]


class SkillBundleRefreshOutcome(StrEnum):
    UPDATED = "updated"
    """The published bundle was valid and replaced the stored fetched bundle."""
    UNCHANGED = "unchanged"
    """The published bundle is the one already stored (same SHA-256)."""
    NOT_PUBLISHED = "not_published"
    """The address answered 404; the stored fetched bundle stays."""
    REJECTED = "rejected"
    """The published bundle is invalid or does not fit the running DVT version; it stays."""
    FAILED = "failed"
    """The download failed; the stored fetched bundle stays."""
    SKIPPED = "skipped"
    """Another Gateway process was writing the fetched bundle; this round did nothing."""


@dataclass(frozen=True)
class SkillVersion:
    skill_id: str
    version: str


@dataclass(frozen=True)
class SkillBundleRefreshResult:
    """One check of the published skill bundle.

    `sha256` and `skills` are set only for `UPDATED`.
    """

    outcome: SkillBundleRefreshOutcome
    address: str
    checked_at: datetime
    detail: str
    sha256: str | None = None
    skills: tuple[SkillVersion, ...] = ()
