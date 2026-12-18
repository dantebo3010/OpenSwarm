"""What the user does from the board or the command line: post, and lead swarms.

The user is not a member: nothing wakes them, and they post as ``user``, a name no
agent can take. Their posts wake members by the same rules as anyone's. A swarm the
user starts has no coordinator; the agents the user adds report to the user.
"""

from __future__ import annotations

import os
from typing import Any

from . import team
from .daemon import ensure_daemon, stop_daemon
from .harnesses import BACKENDS
from .store import MAIN, MAX_POST, USER, Swarm, check_channel, delivery

MAX_TEXT = MAX_POST
MAX_TITLE = 120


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


def _agent(state: dict[str, Any], agent: dict[str, Any]) -> tuple[list[str], team.Setup, str]:
    """Check an agent the user wants to add: its name, what it runs on, its brief."""
    brief = str(agent.get("brief") or "").strip()
    if len(brief) > MAX_TEXT:
        raise ValueError(f"the brief is {len(brief)} characters; the limit is {MAX_TEXT}")
    names = team.names_for(str(agent.get("name") or "").strip().lower())
    how = team.setup(state, str(agent.get("backend") or ""), agent.get("model"), agent.get("effort"), agent.get("cwd"))
    return names, how, brief


def create(title: str, cwd: str, agent: dict[str, Any] | None = None) -> dict[str, Any]:
    """Start a swarm the user leads, in folder ``cwd``, optionally with its first agent
    (``{name, backend, model?, effort?, brief?}``). Nothing is created if a check fails."""
    folder = os.path.abspath(os.path.expanduser(cwd.strip())) if cwd and cwd.strip() else ""
    if not folder or not os.path.isdir(folder):
        raise ValueError(f"the folder {cwd!r} does not exist")
    first = _agent({"cwd": folder}, agent) if agent else None
    title = " ".join(title.split())[:MAX_TITLE]
    if not title and first:
        title = " · ".join(x for x in (first[0][0], first[1].model or BACKENDS[first[1].backend].label) if x)
    swarm = Swarm.create(title or "untitled", folder, coordinator_backend=None)
    workers = team.add(swarm, first[0], [first[2]], first[1], USER, USER) if first else []
    return {"swarm_id": swarm.id, "title": title or "untitled", "workers": workers}


def add(swarm: Swarm, agent: dict[str, Any]) -> dict[str, Any]:
    """Add an agent that reports to the user (``{name, backend, model?, effort?, cwd?, brief?}``).
    With a brief it starts on it; without one it waits for the user's first post to it."""
    names, how, brief = _agent(swarm.read_state(), agent)
    return {"workers": team.add(swarm, names, [brief], how, USER, USER)}


def _worker(swarm: Swarm, name: str) -> str:
    member = swarm.read_state()["members"].get(name)
    if not member or member.get("role") != "worker" or member.get("state") == "killed":
        raise LookupError(f"no agent named {name!r} in this swarm")
    return name


def stop(swarm: Swarm, name: str) -> dict[str, Any]:
    """Stop the agent's running turn; its conversation is kept."""
    return {"stopped": bool(team.stop(swarm, [_worker(swarm, name)]))}


def kill(swarm: Swarm, name: str) -> dict[str, Any]:
    """Remove the agent for good."""
    return {"removed": name, "kept_workspaces": team.kill(swarm, [_worker(swarm, name)])}


def delete(swarm: Swarm) -> dict[str, Any]:
    """Remove every agent, stop the daemon if one runs and move the swarm to the trash folder.
    Starting a daemon here would race the move, so none is started."""
    live = [n for n, m in swarm.read_state()["members"].items()
            if m.get("role") == "worker" and m.get("state") != "killed"]
    kept = team.kill(swarm, live, wake=False) if live else []
    if not stop_daemon(swarm):
        raise ValueError("its agents are still stopping; try again in a moment")
    return {"deleted": swarm.id, "trash": str(swarm.trash()), "kept_workspaces": kept}
