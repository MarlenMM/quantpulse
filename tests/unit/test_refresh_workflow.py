"""The refresh workflow's trigger and secret-wiring rules are asserted here.

Automatic scheduled retrieval is intentionally paused so external APIs are not
polled unattended; data refreshes run strictly on demand via `workflow_dispatch`
(with `force_weekly` and `ignore_market_calendar` controls), while alert and
paper-trading secrets remain safely wired and isolated from live endpoints.
"""

from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "refresh_data.yml"


@pytest.fixture(scope="module")
def workflow() -> dict:
    # `on:` is parsed as YAML 1.1 boolean `True` by PyYAML; handle both keys.
    loaded = yaml.safe_load(WORKFLOW.read_text())
    return loaded


def _triggers(workflow: dict) -> dict:
    return workflow.get("on") or workflow[True]


def test_scheduled_refresh_is_paused(workflow: dict) -> None:
    """Automatic cron polling is paused; refreshes run only when dispatched."""
    triggers = _triggers(workflow)
    assert "schedule" not in triggers, (
        "refresh_data.yml still carries a `schedule:` trigger; automatic data "
        "retrieval should remain paused in favour of on-demand dispatch"
    )


def test_manual_dispatch_is_configured(workflow: dict) -> None:
    """On-demand dispatch exposes both operational overrides."""
    triggers = _triggers(workflow)
    assert "workflow_dispatch" in triggers
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert {"force_weekly", "ignore_market_calendar"} <= set(inputs)


def _refresh_step_env(workflow: dict) -> dict:
    steps = workflow["jobs"]["refresh"]["steps"]
    run_step = next(step for step in steps if step.get("name") == "Run refresh")
    return run_step["env"]


class TestAlertDestination:
    """Where the alert goes, asserted from the workflow that wires it."""

    def test_the_webhook_reaches_the_refresh_step(self, workflow: dict) -> None:
        env = _refresh_step_env(workflow)
        assert "ALERT_DISCORD_WEBHOOK_URL" in env, (
            "the refresh step cannot see the webhook secret, so the alert step "
            "logs 'not configured' and nothing is ever sent"
        )

    def test_it_comes_from_a_secret_and_not_from_a_literal(self, workflow: dict) -> None:
        """A webhook URL in a workflow file would be a published credential."""
        value = _refresh_step_env(workflow)["ALERT_DISCORD_WEBHOOK_URL"]
        assert value.strip() == "${{ secrets.ALERT_DISCORD_WEBHOOK_URL }}"

    def test_no_workflow_file_contains_a_webhook_url(self) -> None:
        for path in WORKFLOW.parent.glob("*.yml"):
            text = path.read_text()
            assert "discord.com/api/webhooks/" not in text, f"{path.name} carries a webhook URL"
            assert "discordapp.com/api/webhooks/" not in text, f"{path.name} carries a webhook URL"


class TestPaperTradingCredentials:
    """Paper-trading account credentials and live-host isolation."""

    def test_both_credentials_reach_the_refresh_step(self, workflow: dict) -> None:
        env = _refresh_step_env(workflow)
        assert "ALPACA_API_KEY_ID" in env
        assert "ALPACA_API_SECRET_KEY" in env

    def test_they_come_from_secrets_and_not_from_literals(self, workflow: dict) -> None:
        env = _refresh_step_env(workflow)
        assert env["ALPACA_API_KEY_ID"].strip() == "${{ secrets.ALPACA_API_KEY_ID }}"
        assert env["ALPACA_API_SECRET_KEY"].strip() == "${{ secrets.ALPACA_API_SECRET_KEY }}"

    def test_no_workflow_sets_an_alpaca_endpoint(self) -> None:
        for path in WORKFLOW.parent.glob("*.yml"):
            text = path.read_text()
            for forbidden in ("ALPACA_BASE_URL", "ALPACA_ENDPOINT", "ALPACA_API_BASE"):
                assert forbidden not in text, (
                    f"{path.name} sets {forbidden}; the paper host must stay a module "
                    f"constant in execution.alpaca so no environment can reach live trading"
                )

    def test_no_workflow_names_the_live_trading_host(self) -> None:
        for path in WORKFLOW.parent.glob("*.yml"):
            text = path.read_text().replace("paper-api.alpaca.markets", "")
            assert "api.alpaca.markets" not in text, f"{path.name} names the live trading host"
