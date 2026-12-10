from __future__ import annotations

import pytest

from app.services._llm_normalizers import needs_sci_reg


@pytest.mark.parametrize("thesis", ["IND-enabling studies", "Phase 2 trial", "orphan drug", "BLA submission", "preclinical"])
def test_regulatory_terms_match(thesis: str) -> None:
    assert needs_sci_reg(thesis)


@pytest.mark.parametrize("thesis", ["India market expansion", "industry software", "orphaned accounts", "B2B SaaS for clinics"])
def test_words_containing_terms_do_not_match(thesis: str) -> None:
    assert not needs_sci_reg(thesis)
