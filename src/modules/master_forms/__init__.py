"""Master Forms bounded context (organization-scoped reference tables / dictionaries)."""

from .facade import MasterFormsUseCases, actor_from_user, build_master_forms_use_cases

__all__ = [
    "MasterFormsUseCases",
    "actor_from_user",
    "build_master_forms_use_cases",
]
