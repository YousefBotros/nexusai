"""Versioned prompt files: loaded by name and version, hashed for traceability.

Layout: prompts/<name>/<version>.md. Each file has a SYSTEM and a USER section. The USER section
may reference {placeholders}. Retrieved or user-supplied text is substituted only inside
explicit delimiters, and the system text tells the model that delimited content is untrusted data.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

PROMPTS_ROOT = Path(__file__).resolve().parents[3] / "prompts"
_SECTION = re.compile(r"^## (SYSTEM|USER)\s*$", re.MULTILINE)
_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")


class PromptError(RuntimeError):
    pass


@dataclass(frozen=True)
class PromptTemplate:
    name: str
    version: str
    system: str
    user: str
    sha256: str

    def placeholders(self) -> set[str]:
        return set(_PLACEHOLDER.findall(self.user))

    def render_user(self, **values: str) -> str:
        missing = self.placeholders() - set(values)
        if missing:
            raise PromptError(
                f"prompt {self.name}/{self.version} is missing values for {sorted(missing)}"
            )
        return _PLACEHOLDER.sub(lambda m: values[m.group(1)], self.user)


def load_prompt(name: str, version: str, *, root: Path = PROMPTS_ROOT) -> PromptTemplate:
    if not re.fullmatch(r"[a-z_]+", name) or not re.fullmatch(r"v[0-9]+", version):
        raise PromptError("prompt names must be lowercase words and versions must look like v1")
    path = root / name / f"{version}.md"
    if not path.is_file():
        raise PromptError(f"prompt file not found: {name}/{version}")
    raw = path.read_text(encoding="utf-8")
    parts = _SECTION.split(raw)
    sections = {parts[i]: parts[i + 1].strip() for i in range(1, len(parts) - 1, 2)}
    if set(sections) != {"SYSTEM", "USER"} or not sections["SYSTEM"] or not sections["USER"]:
        raise PromptError(
            f"prompt {name}/{version} must contain non-empty SYSTEM and USER sections"
        )
    return PromptTemplate(
        name=name,
        version=version,
        system=sections["SYSTEM"],
        user=sections["USER"],
        sha256=hashlib.sha256(raw.encode("utf-8")).hexdigest(),
    )
