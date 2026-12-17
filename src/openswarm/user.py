"""The user's own posts, from the board or ``openswarm post``.

The user is not a member: nothing wakes them, and they post as ``user``, a name no
agent can take. Their posts wake members by the same rules as anyone's.
"""

from __future__ import annotations

from typing import Any

from .daemon import ensure_daemon
from .store import MAIN, USER, Swarm, check_channel, delivery

MAX_TEXT = 20000


def preview(swarm: Swarm, text: str) -> dict[str, Any]:
    """Who a post of ``text`` by the user would wake and inform, without posting it."""
    sent = delivery(swarm.read_state(), USER, text)
    return {"wakes": sent["wakes"], "fyi": sent["fyi"], "unknown": sent["unknown"]}


def post(swarm: Swarm, text: str, channel: str = MAIN) -> dict[str, Any]:
    """Post ``text`` as the user and start the daemon, so the members it calls on wake.
    Raises ``ValueError`` for an empty or too long text or a channel no one can post to."""
    text = text.strip()
    if not text:
        raise ValueError("the post is empty")
    if len(text) > MAX_TEXT:
        raise ValueError(f"the post is {len(text)} characters; the limit is {MAX_TEXT}")
    target = check_channel(swarm.read_state(), channel or MAIN)
    seq = swarm.post(USER, text, target)
    sent = delivery(swarm.read_state(), USER, text)
    if sent["wakes"]:
        ensure_daemon(swarm)
    return {"seq": seq, "channel": target, "wakes": sent["wakes"], "fyi": sent["fyi"], "unknown": sent["unknown"]}
