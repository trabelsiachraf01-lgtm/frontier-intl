"""Load prompts from the prompts/ directory."""

from dataclasses import dataclass

from .config import PROMPTS_DIR


@dataclass(frozen=True)
class Prompt:
    name: str  # also the label costs are tracked under
    text: str


def load_prompt(name: str, **variables: str) -> Prompt:
    text = (PROMPTS_DIR / f"{name}.md").read_text()
    for key, value in variables.items():
        text = text.replace(f"{{{{{key}}}}}", value.strip())
    return Prompt(name, text)
