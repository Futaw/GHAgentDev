"""Compare the saved Viewer revision with the last successfully fetched Commit."""

from typing import Literal

from sqlalchemy import case, or_

from backend.app.generation.models import ViewerModel
from backend.app.repositories.models import RepositoryModel

Freshness = Literal["current", "outdated", "unknown"]


def freshness_expression():
    latest = RepositoryModel.latest_commit_sha
    generated = ViewerModel.commit_sha
    return case(
        (
            or_(
                latest.is_(None),
                ~latest.regexp_match(r"^[0-9a-f]{40}$"),
                generated.is_(None),
                ~generated.regexp_match(r"^[0-9a-f]{40}$"),
            ),
            "unknown",
        ),
        (latest == generated, "current"),
        else_="outdated",
    )
