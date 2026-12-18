""""*" lets in full members only, checked against users.info and cached.

"*" admitted every user id in the workspace: guests (single- and
multi-channel), Slack Connect users Slack names as strangers, deleted
users and bots. Each of them could talk to Freyja as an allowlisted user.
"""

from __future__ import annotations

from typing import Any

from bridge.gateway.config import SlackConfig
from bridge.gateway.platforms.slack import SlackAdapter

OWNER = "U0OWNER"


class _Client:
    def __init__(self, profile: dict[str, Any]) -> None:
        self.profile = profile
        self.lookups = 0

    async def users_info(self, *, user: str) -> dict[str, Any]:
        self.lookups += 1
        return {"ok": True, "user": {"id": user, "team_id": "T1", **self.profile}}


def _adapter(client: _Client) -> SlackAdapter:
    a = SlackAdapter(slack_config=SlackConfig(
        allowed_user_ids={"T1": ["*"]}, owner_user_ids={"T1": OWNER},
    ))
    a._team_clients = {"T1": client}  # type: ignore[assignment]
    return a


async def test_star_does_not_let_in_guests_externals_deleted_users_or_bots():
    for profile in (
        {"is_restricted": True}, {"is_ultra_restricted": True}, {"is_stranger": True},
        {"team_id": "T9"}, {"deleted": True}, {"is_bot": True},
    ):
        assert not await _adapter(_Client(profile))._allowed("T1", "U0SOMEONE", None), profile


async def test_star_lets_in_a_full_member_and_asks_slack_once():
    client = _Client({})
    a = _adapter(client)
    assert await a._allowed("T1", "U0MEMBER", None)
    assert await a._allowed("T1", "U0MEMBER", None)
    assert client.lookups == 1
    # The owner needs no lookup.
    assert await a._allowed("T1", OWNER, None)
    assert client.lookups == 1
