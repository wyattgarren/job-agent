from __future__ import annotations

from job_agent.config import load_settings


def test_old_held_sessions_block_is_ignored(tmp_path):
    # held_sessions configured the removed form-prefill browser. A local
    # settings.yaml that still has the block must keep loading.
    config_path = tmp_path / "settings.yaml"
    config_path.write_text("held_sessions:\n  max_concurrent: 5\nscore_threshold: 70\n")

    settings = load_settings(config_path)

    assert settings.score_threshold == 70
    assert not hasattr(settings, "held_sessions")
