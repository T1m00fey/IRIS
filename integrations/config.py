"""Versioned configuration for one IRIS deployment."""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


Code = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
PositiveSeconds = Annotated[int, Field(gt=0)]
Priority = Literal["low", "normal", "high"]
Binding = Literal["mock", "disabled"]


class ConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Organization(ConfigModel):
    code: Code
    name: Text
    locale: Annotated[str, StringConstraints(pattern=r"^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")]
    timezone: Annotated[str, StringConstraints(pattern=r"^(UTC|[A-Za-z_]+(?:/[A-Za-z0-9_+-]+)+)$")]
    currency: Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
    phone_region: Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]


class Department(ConfigModel):
    code: Code
    name: Text
    skills: tuple[Code, ...] = ()


class Category(ConfigModel):
    code: Code
    name: Text
    department: Code
    priority: Priority = "normal"
    required_skills: tuple[Code, ...] = ()
    first_response_seconds: PositiveSeconds | None = None


class Routing(ConfigModel):
    fallback_department: Code
    assignment_timeout_seconds: PositiveSeconds = 15
    connection_timeout_seconds: PositiveSeconds = 30


class VoicePolicy(ConfigModel):
    greeting: Text
    handoff_message: Text
    confirmation_prompt: Text


class CatalogPolicy(ConfigModel):
    segments: tuple[Code, ...]
    catalog_max_age_days: Annotated[int, Field(gt=0)] = 30
    coverage_max_age_days: Annotated[int, Field(gt=0)] = 7


class AdapterBindings(ConfigModel):
    crm: Binding
    billing: Binding
    telephony: Binding
    catalog: Binding
    incidents: Binding
    helpdesk: Binding


class ProductConfig(ConfigModel):
    schema_version: Annotated[int, Field(ge=1, le=1)]
    organization: Organization
    departments: Annotated[tuple[Department, ...], Field(min_length=1)]
    categories: Annotated[tuple[Category, ...], Field(min_length=1)]
    routing: Routing
    voice: VoicePolicy
    catalog: CatalogPolicy
    adapters: AdapterBindings

    @model_validator(mode="after")
    def check_references(self) -> "ProductConfig":
        departments = {department.code: department for department in self.departments}
        if len(departments) != len(self.departments):
            raise ValueError("department codes must be unique")
        if len({category.code for category in self.categories}) != len(self.categories):
            raise ValueError("category codes must be unique")
        if len(set(self.catalog.segments)) != len(self.catalog.segments):
            raise ValueError("catalog segments must be unique")
        if self.adapters.catalog == "mock" and not self.catalog.segments:
            raise ValueError("an enabled catalog requires at least one segment")
        if self.routing.fallback_department not in departments:
            raise ValueError("fallback department must be declared")
        for category in self.categories:
            department = departments.get(category.department)
            if department is None:
                raise ValueError(f"category {category.code} points to an unknown department")
            if not set(category.required_skills).issubset(department.skills):
                raise ValueError(f"category {category.code} requires skills outside its department")
        return self


def load_profile(path: Path) -> ProductConfig:
    """Read a UTF-8 profile and reject unsupported fields and inconsistent routing."""
    return ProductConfig.model_validate_json(path.read_text(encoding="utf-8-sig"))
