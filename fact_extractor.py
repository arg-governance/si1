"""Fact extraction interfaces and structural pattern matching implementations."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass

from config import FACT_PATTERNS


@dataclass(frozen=True)
class ExtractedFact:
    statement: str
    evidence_span: str


class AbstractFactExtractor(ABC):
    """Interface for replaceable fact extraction strategies."""

    @abstractmethod
    def extract(self, user_input: str, model_output: str) -> list[str]:
        """Extract raw candidate facts from the interaction."""


class RegexFactExtractor(AbstractFactExtractor):
    """Context-aware regex extractor that preserves structural integrity without corrupting statements."""

    def __init__(self, patterns: Sequence[str] = FACT_PATTERNS):
        self.patterns = tuple(patterns)

    def extract(self, user_input: str, model_output: str) -> list[str]:
        text = f"{user_input} {model_output}"
        return [candidate.statement for candidate in self.extract_candidates(text)]

    def extract_candidates(self, text: str) -> list[ExtractedFact]:
        facts: list[ExtractedFact] = []
        for pattern in self.patterns:
            for match in re.finditer(pattern, text, re.IGNORECASE):
                evidence = (
                    match.group(1).strip()
                    if match.lastindex
                    else match.group(0).strip()
                )
                if not evidence:
                    continue

                if any(marker in pattern.lower() for marker in ("name", "i am", "call me")):
                    statement = f"I am {evidence}"
                else:
                    statement = evidence

                facts.append(ExtractedFact(statement=statement, evidence_span=evidence))
        return facts
