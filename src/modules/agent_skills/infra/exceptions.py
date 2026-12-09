from src.exception_registry import RegisteredException


class InvalidSkillDirectoryError(RegisteredException):
    name = "AGENT_SKILL_DIRECTORY_INVALID"
    code = "AGENT_SKILLS_101"
    category = "AGENT_SKILL_DIRECTORY_INVALID"
    description = "Agent skill directory is invalid"

    def __init__(self, message: str | None = None):
        # As in the domain exceptions: the variable text stays out of the error registry.
        super().__init__()
        Exception.__init__(self, message or self.description)


class InvalidSkillFrontmatterError(RegisteredException):
    name = "AGENT_SKILL_FRONTMATTER_INVALID"
    code = "AGENT_SKILLS_102"
    category = "AGENT_SKILL_FRONTMATTER_INVALID"
    description = "Agent skill frontmatter is invalid"

    def __init__(self, message: str | None = None):
        super().__init__()
        Exception.__init__(self, message or self.description)
