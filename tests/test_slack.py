from unittest.mock import Mock, call, patch

import pytest
from slack_sdk.errors import SlackApiError

from slapr.main import _apply_emojis_to_channel
from slapr.slack import SlackClient, WebSlackBackend


def test_paginated_history_matches_all_pr_posts() -> None:
    api = Mock()
    api.conversations_history.side_effect = [
        {
            "ok": True,
            "messages": [
                {"type": "message", "text": "<https://github.com/org/repo/pull/42>", "ts": "300"},
                {"type": "message", "text": "<https://github.com/org/repo/pull/420>", "ts": "250"},
            ],
            "response_metadata": {"next_cursor": "page2"},
        },
        {
            "ok": True,
            "messages": [
                {"type": "message", "text": "<https://github.com/org/repo/pull/42>", "ts": "300"},
                {"type": "message", "text": "<https://github.com/org/repo/pull/42/files|PR> "
                 "<https://github.com/org/repo/pull/42>", "ts": "200"},
                {"type": "message", "text": "<https://github.com/org/repo/pull/42?w=1>", "ts": "180"},
                {"type": "message", "text": "<https://github.com/org/repo/pull/42#discussion_r1>", "ts": "160"},
                {"type": "message", "ts": "150"},
            ],
            "response_metadata": {"next_cursor": ""},
        },
    ]
    client = SlackClient(backend=WebSlackBackend(api))
    with patch("slapr.slack.time.time", return_value=4000000):
        assert client.find_timestamps_of_review_requested_messages(
            "https://github.com/org/repo/pull/42", "C1", history_days=7
        ) == ["300", "200", "180", "160"]
    api.conversations_history.assert_has_calls([
        call(channel="C1", oldest="3395200", inclusive=True, limit=200),
        call(channel="C1", oldest="3395200", inclusive=True, limit=200, cursor="page2"),
    ])
    assert api.conversations_history.call_count == 2


def test_default_history_window() -> None:
    api = Mock()
    api.conversations_history.return_value = {"ok": True, "messages": [], "response_metadata": None}
    with patch("slapr.slack.time.time", return_value=4000000):
        assert WebSlackBackend(api).get_latest_messages("C1") == []
    api.conversations_history.assert_called_once_with(
        channel="C1", oldest="1408000", inclusive=True, limit=200
    )


def test_large_history_window_clamps_oldest_to_zero() -> None:
    api = Mock()
    api.conversations_history.return_value = {"ok": True, "messages": []}
    with patch("slapr.slack.time.time", return_value=1000):
        assert WebSlackBackend(api).get_latest_messages("C1", history_days=30) == []
    api.conversations_history.assert_called_once_with(
        channel="C1", oldest="0", inclusive=True, limit=200
    )


@pytest.mark.parametrize("days", [0, -1])
def test_invalid_history_window(days: int) -> None:
    api = Mock()
    with pytest.raises(ValueError, match="positive integer"):
        WebSlackBackend(api).get_latest_messages("C1", history_days=days)
    api.conversations_history.assert_not_called()


def test_reactions_are_reconciled_for_each_message() -> None:
    slack = Mock()
    slack.find_timestamps_of_review_requested_messages.return_value = ["300", "200"]
    slack.get_emojis_for_user.side_effect = [{"old"}, {"approved"}]
    config = Mock(review_map=None, slack_history_days=7, slapr_bot_user_id="BOT")
    config.emojis_by_review_step = lambda emoji: 0
    _apply_emojis_to_channel(config, slack, {"approved"}, "PR", "C1")
    slack.find_timestamps_of_review_requested_messages.assert_called_once_with(
        pr_url="PR", channel_id="C1", history_days=7
    )
    assert slack.get_emojis_for_user.call_count == 2
    slack.add_reaction.assert_called_once_with(timestamp="300", emoji="approved", channel_id="C1")
    slack.remove_reaction.assert_called_once_with(timestamp="300", emoji="old", channel_id="C1")


def test_remove_reaction_ignores_already_removed_reaction() -> None:
    api = Mock()
    response = {"ok": False, "error": "no_reaction"}
    api.reactions_remove.side_effect = SlackApiError("Reaction is already removed", response)

    WebSlackBackend(api).remove_reaction(timestamp="300", emoji="old", channel_id="C1")

    api.reactions_remove.assert_called_once_with(channel="C1", name="old", timestamp="300")


def test_remove_reaction_raises_other_api_errors() -> None:
    api = Mock()
    response = {"ok": False, "error": "internal_error"}
    api.reactions_remove.side_effect = SlackApiError("Slack failed", response)

    with pytest.raises(SlackApiError):
        WebSlackBackend(api).remove_reaction(timestamp="300", emoji="old", channel_id="C1")
