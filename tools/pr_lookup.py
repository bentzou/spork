"""Resolve the latest PR for reclaim and sync-time status decoration."""
import json
import re
import subprocess
import sys

from lifecycle import Refused, require


def current_pr(slug, branch):
    number = re.fullmatch(r"pr-([0-9]+)", branch)
    fields = "number,state,headRefOid,headRefName,isCrossRepository,closedAt"
    if number:
        query = ["view", number[1]]
    else:
        query = ["list", "--head", branch, "--state", "all", "--limit", "100"]
    try:
        raw = subprocess.check_output(["gh", "pr", *query, "--repo", slug, "--json", fields],
                                      stderr=subprocess.PIPE, timeout=20)
        rows = json.loads(raw)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise Refused("PR verification unavailable")
    if number:
        require(rows["number"] == int(number[1]), "wrong PR number")
        return rows
    require(isinstance(rows, list) and len(rows) < 100, "incomplete PR history")
    if not rows:
        return None
    for row in rows:
        require(row["headRefName"] == branch and row["isCrossRepository"] is False
                and type(row["number"]) is int, "ambiguous PR branch")
    # Never select a historical merge over a newer use of the same name.
    return max(rows, key=lambda row: (row["state"] == "OPEN", row["number"]))


if __name__ == "__main__":
    slug, *branches = sys.argv[1:]
    for branch in branches:
        try:
            pr = current_pr(slug, branch)
            if pr:
                print(branch, pr["number"], pr["state"].lower(), pr["headRefOid"],
                      pr.get("closedAt") or "", sep="\t")
        except (Refused, KeyError, TypeError, AttributeError):
            # Decoration is best effort. Never use this cache to authorize a mutation.
            continue
