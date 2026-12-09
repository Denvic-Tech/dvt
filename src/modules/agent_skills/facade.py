from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from .domain.gateways import SkillBundleFetcher
from .flow import (
    GetSkillDocument,
    GetSkillsStatus,
    ImportSkillBundle,
    ListSkills,
    RefreshFetchedSkillBundle,
    RemoveFetchedSkillBundle,
    RemoveImportedSkillBundle,
    SkillSourceLoader,
)
from .infra import (
    DEFAULT_SKILLS_DIR,
    DirectorySkillProvider,
    HttpSkillBundleFetcher,
    SQLSkillBundleRepository,
    ZipSkillBundleReader,
    running_dvt_version,
)


@dataclass(frozen=True, slots=True)
class AgentSkillsUseCases:
    list_skills: ListSkills
    get_skill_document: GetSkillDocument
    get_status: GetSkillsStatus
    import_bundle: ImportSkillBundle
    remove_imported_bundle: RemoveImportedSkillBundle
    remove_fetched_bundle: RemoveFetchedSkillBundle


def build_agent_skills_use_cases(
    session: AsyncSession,
    *,
    skills_dir: Path = DEFAULT_SKILLS_DIR,
    dvt_version: str | None = None,
) -> AgentSkillsUseCases:
    """Use cases bound to `session`; the caller commits after an import or a removal."""
    version = dvt_version if dvt_version is not None else running_dvt_version()
    repository = SQLSkillBundleRepository(session)
    reader = ZipSkillBundleReader()
    loader = SkillSourceLoader(
        bundled=DirectorySkillProvider(skills_dir), repository=repository, reader=reader
    )
    return AgentSkillsUseCases(
        list_skills=ListSkills(loader, running_dvt_version=version),
        get_skill_document=GetSkillDocument(loader, running_dvt_version=version),
        get_status=GetSkillsStatus(loader, running_dvt_version=version),
        import_bundle=ImportSkillBundle(repository, reader, running_dvt_version=version),
        remove_imported_bundle=RemoveImportedSkillBundle(repository, reader),
        remove_fetched_bundle=RemoveFetchedSkillBundle(repository, reader),
    )


def build_fetched_bundle_refresh(
    session: AsyncSession,
    *,
    address: str,
    fetcher: SkillBundleFetcher | None = None,
    dvt_version: str | None = None,
) -> RefreshFetchedSkillBundle:
    """The refresh of the fetched bundle from `address`, bound to `session`; the caller commits."""
    return RefreshFetchedSkillBundle(
        SQLSkillBundleRepository(session),
        ZipSkillBundleReader(),
        fetcher if fetcher is not None else HttpSkillBundleFetcher(),
        address=address,
        running_dvt_version=dvt_version if dvt_version is not None else running_dvt_version(),
    )
