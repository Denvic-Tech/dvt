from src.exception_registry import RegisteredException


class AgentSkillsDomainError(RegisteredException):
    name = "AGENT_SKILLS_DOMAIN_ERROR"
    code = "AGENT_SKILLS_001"
    category = "AGENT_SKILLS_DOMAIN_ERROR"
    description = "Agent skills domain error"

    def __init__(self, message: str | None = None):
        # The registry records one entry per distinct description; the caller-supplied names
        # stay out of it so arbitrary lookups cannot grow it.
        super().__init__()
        Exception.__init__(self, message or self.description)


class SkillNotFoundError(AgentSkillsDomainError):
    name = "AGENT_SKILL_NOT_FOUND"
    code = "AGENT_SKILLS_002"
    category = "AGENT_SKILL_NOT_FOUND"
    description = "Agent skill was not found"

    def __init__(self, skill_id: str, available_skill_ids: list[str]):
        super().__init__(f"Agent skill not found: {skill_id}")
        self.skill_id = skill_id
        self.available_skill_ids = available_skill_ids


class SkillDocumentNotFoundError(AgentSkillsDomainError):
    name = "AGENT_SKILL_DOCUMENT_NOT_FOUND"
    code = "AGENT_SKILLS_003"
    category = "AGENT_SKILL_DOCUMENT_NOT_FOUND"
    description = "Agent skill document was not found"

    def __init__(self, skill_id: str, document: str, available_documents: list[str]):
        super().__init__(f"Document {document} not found in agent skill {skill_id}")
        self.skill_id = skill_id
        self.document = document
        self.available_documents = available_documents


class SkillBundleRejectedError(AgentSkillsDomainError):
    """A skill bundle is refused; the message names the member or skill and the rule.

    `status_code` is the HTTP status the Gateway answers an upload with.
    """

    status_code = 400
    name = "AGENT_SKILL_BUNDLE_REJECTED"
    code = "AGENT_SKILLS_004"
    category = "AGENT_SKILL_BUNDLE_REJECTED"
    description = "Agent skill bundle was rejected"


class InvalidSkillBundleError(SkillBundleRejectedError):
    status_code = 400
    name = "AGENT_SKILL_BUNDLE_INVALID"
    code = "AGENT_SKILLS_005"
    category = "AGENT_SKILL_BUNDLE_INVALID"
    description = "Agent skill bundle is invalid"


class SkillBundleTooLargeError(InvalidSkillBundleError):
    status_code = 413
    name = "AGENT_SKILL_BUNDLE_TOO_LARGE"
    code = "AGENT_SKILLS_006"
    category = "AGENT_SKILL_BUNDLE_TOO_LARGE"
    description = "Agent skill bundle exceeds the size limit"


class IncompatibleSkillBundleError(SkillBundleRejectedError):
    status_code = 422
    name = "AGENT_SKILL_BUNDLE_INCOMPATIBLE"
    code = "AGENT_SKILLS_007"
    category = "AGENT_SKILL_BUNDLE_INCOMPATIBLE"
    description = "Agent skill bundle does not fit the running DVT version"

    def __init__(self, skill_id: str, dvt_version: str | None, running_version: str):
        super().__init__(
            f"Skill {skill_id} requires DVT {dvt_version}, but this instance runs DVT "
            f"{running_version}; build the bundle for this version."
        )
        self.skill_id = skill_id
        self.dvt_version = dvt_version
        self.running_version = running_version


class SkillBundleFetchError(AgentSkillsDomainError):
    """The published skill bundle could not be downloaded; the message gives the reason."""

    name = "AGENT_SKILL_BUNDLE_FETCH_FAILED"
    code = "AGENT_SKILLS_008"
    category = "AGENT_SKILL_BUNDLE_FETCH_FAILED"
    description = "Agent skill bundle could not be downloaded"
