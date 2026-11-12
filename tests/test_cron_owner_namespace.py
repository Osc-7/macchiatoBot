from agent_core.bash_os_user import memory_owner_key
from system.kernel.core_pool import _resolve_core_owner


def test_full_cli_cron_owner_has_no_date_colon():
    """cron:<job>:<date> must not leak the date separator into user_id."""
    source, user_id = _resolve_core_owner(
        "cron:magi_40gpu_watchdog:2026-11-12", "cli", "root"
    )
    assert source == "cron"
    assert user_id == "magi_40gpu_watchdog_2026-11-12"
    # Linux tenant mapping rejects ':'/'/' in either component.
    assert memory_owner_key(source, user_id) == "cron:magi_40gpu_watchdog_2026-11-12"


def test_non_cli_cron_explicit_owner_is_unchanged():
    source, user_id = _resolve_core_owner(
        "cron:magi_40gpu_watchdog:2026-11-12", "feishu", "ou_test"
    )
    assert (source, user_id) == ("feishu", "ou_test")
