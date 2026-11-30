"""Tests for validation module."""

from __future__ import annotations

import pytest

from gg_core._errors import ValidationError
from gg_core.core import validation as validation_module
from gg_core.core.validation import (
    DEFAULT_AGENT,
    infer_agent,
    infer_agent_from_window,
    normalize_agent,
    validate_agent,
    validate_project,
)


class TestValidateProject:
    """Tests for validate_project function."""

    def test_valid_simple_name(self):
        """Test simple valid project name."""
        validate_project("myproject")
        validate_project("test123")
        validate_project("project_name")
        validate_project("project-name")

    def test_valid_with_numbers(self):
        """Test project name with numbers."""
        validate_project("project123")
        validate_project("123project")

    def test_valid_max_length(self):
        """Test project name at max length."""
        name = "a" * 64
        validate_project(name)

    def test_empty_name_raises(self):
        """Test empty name raises ValidationError."""
        with pytest.raises(ValidationError, match="cannot be empty"):
            validate_project("")

    def test_too_long_raises(self):
        """Test name too long raises ValidationError."""
        name = "a" * 65
        with pytest.raises(ValidationError, match="too long"):
            validate_project(name)

    def test_invalid_chars_raises(self):
        """Test invalid characters raise ValidationError."""
        with pytest.raises(ValidationError, match="Invalid project name"):
            validate_project("test;rm -rf")
        with pytest.raises(ValidationError, match="Invalid project name"):
            validate_project("test$var")
        with pytest.raises(ValidationError, match="Invalid project name"):
            validate_project("test space")

    def test_starts_with_hyphen_raises(self):
        """Test name starting with hyphen."""
        with pytest.raises(ValidationError, match="Invalid project name"):
            validate_project("-startswithhyphen")

    def test_starts_with_underscore_raises(self):
        """Test name starting with underscore."""
        with pytest.raises(ValidationError, match="Invalid project name"):
            validate_project("_startswithunderscore")

    def test_path_traversal_raises(self):
        """Test path traversal attempts."""
        with pytest.raises(ValidationError, match="Invalid project name"):
            validate_project("../etc")
        with pytest.raises(ValidationError, match="Invalid project name"):
            validate_project("..")


class TestValidateAgent:
    """Tests for validate_agent function."""

    def test_omp_validation(self):
        """Test omp agent validation and aliases."""
        assert validate_agent("omp") == "omp"
        assert validate_agent("OMP") == "omp"
        assert validate_agent("oh-my-pi") == "omp"

    def test_omp_normalization(self):
        """Test omp name normalization."""
        assert normalize_agent("oh_my_pi") == "omp"
        assert normalize_agent("OH-MY-PI") == "omp"

    def test_omp_inference(self):
        """Test omp inference from window name."""
        assert infer_agent_from_window("omp") == "omp"
        assert infer_agent_from_window("oh-my-pi session") == "omp"

    def test_dsh_validation_and_inference(self):
        """dsh and its launcher name normalize and infer to dsh."""
        assert validate_agent("dsh") == "dsh"
        assert validate_agent("dsh-tui") == "dsh"
        assert infer_agent_from_window("dsh") == "dsh"
        assert infer_agent_from_window("dsh-tui") == "dsh"

    def test_unknown_window_falls_back_to_default(self):
        """Unknown window names fall back to the configured default agent."""
        assert infer_agent_from_window("some random title") == DEFAULT_AGENT

    def test_valid_agents(self):
        """Test valid agent names."""
        assert validate_agent("dsh") == "dsh"
        assert validate_agent("kimi") == "kimi"
        assert validate_agent("coder") == "coder"
        assert validate_agent("grok") == "grok"
        assert validate_agent("minimax") == "minimax"
        assert validate_agent("gemini") == "gemini"
        assert validate_agent("opencode") == "opencode"
        assert validate_agent("custom") == "custom"

    def test_case_normalized(self):
        """Test agent name is normalized to lowercase."""
        assert validate_agent("KIMI") == "kimi"
        assert validate_agent("Coder") == "coder"
        assert validate_agent("  grok  ") == "grok"

    def test_invalid_agent_raises(self):
        """Test invalid agent raises ValidationError."""
        with pytest.raises(ValidationError, match="Unknown agent"):
            validate_agent("invalid")
        with pytest.raises(ValidationError, match="Unknown agent"):
            validate_agent("")

    def test_opencode_validation(self):
        """Test opencode agent validation."""
        assert validate_agent("opencode") == "opencode"
        assert validate_agent("OpenCode") == "opencode"
        assert validate_agent("open-code") == "opencode"
        assert validate_agent("OPENCODE") == "opencode"

    def test_opencode_normalization(self):
        """Test opencode name normalization."""
        assert normalize_agent("opencode") == "opencode"
        assert normalize_agent("OpenCode") == "opencode"
        assert normalize_agent("open-code") == "opencode"
        assert normalize_agent("opencode-ai") == "opencode"

    def test_opencode_inference(self):
        """Test opencode inference from window name."""
        assert infer_agent_from_window("OpenCode") == "opencode"
        assert infer_agent_from_window("opencode session") == "opencode"
        assert infer_agent_from_window("OpenCode Project") == "opencode"


class TestInferAgent:
    """Tests for infer_agent (window hint then project name)."""

    def test_window_hint_wins_even_when_it_is_the_default_agent(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """A real default-agent window must not defer to the project name."""
        monkeypatch.setattr(
            validation_module, "window_agent_hint", lambda _name: DEFAULT_AGENT
        )
        assert infer_agent("kimi-tests") == DEFAULT_AGENT

    def test_project_name_pattern_used_without_window_hint(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(validation_module, "window_agent_hint", lambda _name: None)
        assert infer_agent("kimi-tests") == "kimi"

    def test_default_agent_when_nothing_matches(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(validation_module, "window_agent_hint", lambda _name: None)
        assert infer_agent("plain-project") == DEFAULT_AGENT
