"""Runtime settings. Everything that changes behaviour is an env var or a policy file."""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
POLICY_DIR = ROOT / "policy"
SANDBOX_SRC = ROOT / "sandbox"


class Settings:
    def __init__(self, runtime_dir: Path | None = None):
        self.runtime = Path(runtime_dir or os.environ.get("RUNTIME_DIR", ROOT / "runtime"))
        self.platform_db = self.runtime / "platform.db"
        self.sandbox_db = self.runtime / "sandbox.db"
        self.logs = self.runtime / "logs.jsonl"
        self.deployed = self.runtime / "deployed"          # what "production" runs
        self.workspaces = self.runtime / "workspaces"      # agent branches
        self.artifacts = self.runtime / "artifacts"        # PRs, escalation reports
        self.today = os.environ.get("SANDBOX_TODAY", "2026-12-12")
        # LLM: "offline" (deterministic reasoner), "anthropic", "azure" (Azure AI Foundry deployments,
        # Entra ID sign-in through the Azure CLI; no API key needed), or "hybrid": offline for every step
        # the deterministic reasoner handles, the Azure model only where a model is needed (writing a
        # reproducing test, a fix, the reproduction review, PRD alternatives). Hybrid is the default
        # with an endpoint because it spends the least credit.
        self.azure_endpoint = os.environ.get("AZURE_AI_ENDPOINT", "").rstrip("/")
        default_mode = ("hybrid" if self.azure_endpoint else
                        "anthropic" if os.environ.get("ANTHROPIC_API_KEY") else "offline")
        self.llm_mode = os.environ.get("LLM_MODE", default_mode)
        azure = self.llm_mode in ("azure", "hybrid")
        # Defaults are the Azure *deployment names* in azure mode.
        self.model_large = os.environ.get("MODEL_LARGE", "gpt-oss-120b" if azure else "claude-opus-5-5")
        self.model_small = os.environ.get("MODEL_SMALL", "gpt-4.1-mini" if azure else "claude-haiku-5-5")
        # Evidence tagging runs N times per investigation (consistency check): on a credit budget it
        # uses the small model.
        self.model_tagging = os.environ.get("MODEL_TAGGING", self.model_small if azure else self.model_large)
        # Hard spending cap (estimated USD, summed from llm_calls). Past it, the offline reasoner answers.
        self.llm_budget_usd = float(os.environ.get("LLM_BUDGET_USD", "2.0"))
        # Feature switches used by ablation evals
        self.tools_first = os.environ.get("TOOLS_FIRST", "1") == "1"
        self.stopping_rule = os.environ.get("STOPPING_RULE", "1") == "1"
        self.test_first_guard = os.environ.get("TEST_FIRST_GUARD", "1") == "1"
        self.ledger = os.environ.get("DECISION_LEDGER", "1") == "1"
        self.test_timeout = int(os.environ.get("TEST_TIMEOUT", "90"))

    def ensure(self):
        for p in (self.runtime, self.workspaces, self.artifacts):
            p.mkdir(parents=True, exist_ok=True)
