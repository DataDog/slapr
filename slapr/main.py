# Unless explicitly stated otherwise all files in this repository are licensed
# under the Apache License Version 2.0.
# This product includes software developed at Datadog (https://www.datadoghq.com/)
# Copyright 2023-present Datadog, Inc.

from collections import defaultdict
from typing import Dict, List, Set

from . import emojis
from .config import Config
from .github import GithubClient, PullRequest
from .slack import SlackChannelAccessError, SlackClient


def main(config: Config) -> None:
    slack = config.slack_client
    github = config.github_client

    event = github.read_event()

    is_fork: bool = event["pull_request"]["head"]["repo"]["fork"]

    if is_fork:
        print("Fork PRs are not supported.")
        return

    pr_number: int = event["pull_request"]["number"]
    pr = github.get_pr(pr_number=pr_number)
    reviews = github.get_pr_reviews(pr_number=pr_number)
    pr_url: str = event["pull_request"]["html_url"]
    print(f"Event PR: {pr_url} - Is merged: {pr.merged}")

    # Determine target channels (with optional team slug for filtering)
    if config.review_map is not None:
        org_name: str = event["pull_request"]["head"]["repo"]["owner"]["login"]
        requested_teams = github.get_all_requested_teams(org_name, pr_number)
        reviewer_login = event.get("review", {}).get("user", {}).get("login")
        reviewer = github.get_user(reviewer_login) if reviewer_login else None
        target_channels = _resolve_target_channels(config, requested_teams, pr, reviewer)
    else:
        requested_teams = []
        target_channels = {config.slack_channel_id: []}

    for channel_id, teams in target_channels.items():

        review_emojis = emojis.select(
            teams,
            reviews,
            config,
            number_of_approvals_required=config.number_of_approvals_required,
            closed=pr.state == "closed",
        )

        new_emojis = set() if pr.state == "closed" else {config.emoji_review_started}
        new_emojis.update(review_emojis)

        if pr.merged:
            new_emojis.add(config.emoji_merged)
        elif pr.state == "closed":
            new_emojis.add(config.emoji_closed)

        _apply_emojis_to_channel(config, slack, new_emojis, pr_url, channel_id)

    # Broadcast review_started to ALL requested team channels, not just the reviewer's.
    # Only on the first review (len==1) — subsequent reviews already have review_started.
    if config.review_map is not None and not pr.merged and pr.state != "closed" and len(reviews) == 1:
        all_channels = config.review_map.get_channels_for_requested_teams(requested_teams)
        already_processed = set(target_channels.keys())
        for channel_id in all_channels - already_processed:
            print(f"Broadcasting review_started to channel {_channel_label(config, channel_id)}")
            _apply_emojis_to_channel(
                config, slack, {config.emoji_review_started}, pr_url, channel_id
            )


def _resolve_target_channels(
    config: Config, requested_teams: List, pr: PullRequest, reviewer
) -> Dict[str, List]:
    """Determine which Slack channels to target based on the review map.

    Use the Timeline API to get all teams ever requested, since submitted reviews
    are removed from the event payload's requested_teams list.
    When PR is closed (merged or closed), add all requested channels.
    Otherwise add only channels the reviewer belongs to

    Returns a dict of {channel_id: [team objects]}.
    """
    # Review map was already checked as not None by the caller
    review_map = config.review_map

    print(f"Reviewer: {reviewer.login if reviewer else None}")
    print(f"Requested teams (from timeline): {', '.join(t.slug for t in requested_teams)}")

    target_channels = defaultdict(list)
    for team in requested_teams:
        full_team = f"@{team.organization.login}/{team.slug}".lower()
        if full_team not in review_map.team_to_channel:
            print(f"  Team {full_team}: not in review map, use default")
        channel_id = review_map.team_to_channel.get(full_team, config.slack_channel_id)
        if not channel_id:
            print(f"  Team {full_team}: no channel configured, notifications suppressed")
            continue
        if pr.state == "closed":
            target_channels[channel_id].append(team)
        else:
            is_member = reviewer and team.has_in_members(reviewer)
            print(
                f"  Team {full_team}: channel={_channel_label(config, channel_id)}, "
                f"{reviewer.login if reviewer else None} is_member={is_member}"
            )
            if is_member:
                target_channels[channel_id].append(team)

    if target_channels:
        return target_channels
    print(f"No team match, falling back to default channel {_channel_label(config, config.slack_channel_id)}")
    return {config.slack_channel_id: []}


def _channel_label(config: Config, channel_id: str) -> str:
    if config.review_map is not None:
        return config.review_map.format_channel(channel_id)
    return channel_id


def _apply_emojis_to_channel(
    config: Config,
    slack: SlackClient,
    new_emojis: Set[str],
    pr_url: str,
    channel_id: str,
) -> None:
    channel_label = _channel_label(config, channel_id)
    try:
        timestamps = slack.find_timestamps_of_review_requested_messages(
            pr_url=pr_url, channel_id=channel_id, history_days=config.slack_history_days
        )
    except SlackChannelAccessError as e:
        _log_channel_access_error(config, e)
        raise

    print(f"Slack message timestamps for channel {channel_label}: {timestamps}")

    if not timestamps:
        print(f"No message found requesting review for PR: {pr_url} in channel {channel_label}")
        return

    for timestamp in timestamps:
        _apply_emojis_to_message(config, slack, new_emojis, channel_id, timestamp)


def _apply_emojis_to_message(
    config: Config,
    slack: SlackClient,
    new_emojis: Set[str],
    channel_id: str,
    timestamp: str,
) -> None:
    try:
        existing_emojis = slack.get_emojis_for_user(
            timestamp=timestamp, channel_id=channel_id, user_id=config.slapr_bot_user_id
        )
    except SlackChannelAccessError as e:
        _log_channel_access_error(config, e)
        raise

    print(f"[{timestamp}] Existing emojis: {', '.join(existing_emojis)}")

    emojis_to_add, emojis_to_remove = emojis.diff(new_emojis=new_emojis, existing_emojis=existing_emojis)

    sorted_emojis_to_add = sorted(emojis_to_add, key=config.emojis_by_review_step)

    print(f"[{timestamp}] Emojis to add (ordered) : {', '.join(sorted_emojis_to_add)}")
    print(f"[{timestamp}] Emojis to remove        : {', '.join(emojis_to_remove)}")

    for emoji in sorted_emojis_to_add:
        try:
            slack.add_reaction(timestamp=timestamp, emoji=emoji, channel_id=channel_id)
        except SlackChannelAccessError as e:
            _log_channel_access_error(config, e)
            raise

    for emoji in emojis_to_remove:
        try:
            slack.remove_reaction(timestamp=timestamp, emoji=emoji, channel_id=channel_id)
        except SlackChannelAccessError as e:
            _log_channel_access_error(config, e)
            raise


def _log_channel_access_error(config: Config, error: SlackChannelAccessError) -> None:
    channel_label = _channel_label(config, error.channel_id)
    if error.error == "not_in_channel":
        print(
            f"Error: Slapr bot is not installed in channel {channel_label}. "
            "Invite the bot to this channel to enable emoji reactions."
        )
    else:
        print(f"Error: Cannot access channel {channel_label}: {error.error}")
