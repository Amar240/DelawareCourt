"""Tests for the `section` enum check in `scripts/validate_corpus.py`.

`section` is the corpus's top-level facet and the only one that partitions the
whole corpus usefully: `court` is `general` for 208 of the 308 pages (correctly —
most pages outside `/help/` are not court-specific), and `topic` degenerates to a
per-page slug in the flat sections. If `section` is wrong or missing, two-thirds
of the corpus loses its only working filter, which is the problem the field was
added to solve.

The enum is deliberately closed. `extractor.derive_section()` returns an
unrecognised first path segment verbatim rather than bucketing it as `other`, so
this check is where a new section surfaces — by name, with the fix being a
deliberate addition to `config.SECTIONS`. These tests pin that behaviour, because
the tempting "fix" for a failing run is to widen the enum to anything, which
would retire the check permanently.

`scripts/validate_corpus.py` is a script, not a package module, so it is loaded
here by path, matching `test_validate_corpus_fees.py`.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys

from ingest.config import ROOT_SECTION, SECTIONS

_SCRIPT = (
    pathlib.Path(__file__).resolve().parent.parent / "scripts" / "validate_corpus.py"
)


def _load_validator():
    """Import `scripts/validate_corpus.py` as a module object.

    Registered in `sys.modules` *before* execution: the script defines dataclasses,
    and `@dataclass` resolves annotations through `sys.modules[cls.__module__]`,
    which does not exist yet during `exec_module`.
    """
    spec = importlib.util.spec_from_file_location("validate_corpus", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


validator = _load_validator()


def record(section, chunk_id="abc123abc123-000"):
    """One corpus line carrying only the fields this check reads."""
    line = {"chunk_id": chunk_id}
    if section is not None:
        line["section"] = section
    return line


def records(*entries):
    """`[(line_number, record), ...]`, as `_load_corpus()` returns."""
    return list(enumerate(entries, start=1))


# --- The enum itself ---------------------------------------------------------

def test_validator_enum_is_the_package_enum():
    """The validator enforces the same set `derive_section()` checks against.

    Taken from `config` rather than retyped: a validator that drifts from the code
    writing the file is worse than no validator, because it passes runs it should
    fail.
    """
    assert validator.SECTION_VALUES == frozenset(SECTIONS)
    assert ROOT_SECTION in validator.SECTION_VALUES


# --- Passing cases -----------------------------------------------------------

def test_every_known_section_passes():
    """No value in the enum is rejected, including `root`."""
    result = validator.check_section_enum(
        records(*(record(section) for section in SECTIONS))
    )

    assert result.status == validator.PASS, result.details
    assert not result.details


# --- Failing cases -----------------------------------------------------------

def test_an_unknown_section_fails_and_is_named():
    """A section outside the enum fails with its real value in the detail.

    Naming it is the point: the operator needs to know whether the site grew a
    `/probation/` area or the extractor mangled a path.
    """
    result = validator.check_section_enum(
        records(record("help"), record("probation"))
    )

    assert result.status == validator.FAIL
    assert len(result.details) == 1
    assert "probation" in result.details[0]
    assert "L2" in result.details[0]


def test_a_missing_section_field_fails_separately_from_an_unknown_value():
    """Absent and unrecognised are different defects and read differently.

    A missing field means the extractor never derived one — a pipeline bug. An
    unknown value means the site has a section the config has not been told about
    — a config change. Collapsing them into one message would send an operator to
    the wrong file.
    """
    result = validator.check_section_enum(
        records(record(None), record("probation"))
    )

    assert result.status == validator.FAIL
    assert len(result.details) == 2
    missing_detail, unknown_detail = result.details
    assert "missing or empty" in missing_detail
    assert "unknown section" in unknown_detail


def test_an_empty_or_whitespace_section_fails():
    """`""` and `"   "` are as unusable as an absent field."""
    result = validator.check_section_enum(records(record(""), record("   ")))

    assert result.status == validator.FAIL
    assert len(result.details) == 2
    assert all("missing or empty" in detail for detail in result.details)


def test_a_non_string_section_fails_rather_than_raising():
    """A JSON line with `"section": 42` is a corpus defect, not a crash.

    The validator's contract is to report every problem in one pass, so a
    malformed type has to land as a failure rather than a traceback that hides the
    remaining checks.
    """
    result = validator.check_section_enum(records({"chunk_id": "x-000", "section": 42}))

    assert result.status == validator.FAIL
    assert "missing or empty" in result.details[0]


def test_section_matching_is_case_sensitive():
    """`derive_section()` case-folds, so an upper-case value never comes from it.

    Accepting `Help` here would mean the corpus can carry two spellings of one
    section and every consumer filtering on `section == "help"` silently misses
    rows.
    """
    result = validator.check_section_enum(records(record("Help")))

    assert result.status == validator.FAIL
    assert "'Help'" in result.details[0]


# --- Wiring ------------------------------------------------------------------

def test_the_check_is_registered_as_corpus_dependent():
    """The check is skipped, not silently dropped, when the corpus fails to load.

    `_CORPUS_DEPENDENT` is what turns a missing corpus into one failure plus N
    skips rather than one failure and N checks that never ran.
    """
    assert "section enum" in validator._CORPUS_DEPENDENT
