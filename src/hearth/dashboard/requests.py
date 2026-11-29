"""The bodies the dashboard's buttons send."""

from __future__ import annotations

from pydantic import BaseModel


class KillIn(BaseModel):
    reason: str = "stopped from the dashboard"


class ResumeIn(BaseModel):
    reason: str = ""


class RuleIn(BaseModel):
    approval_id: str | None = None  # make a rule from a payment waiting for approval
    payee: str | None = None
    max: str | None = None
    within: int = 25
    days: int = 365
    basis: str | None = None  # the amount the household was looking at


class BatchIn(BaseModel):
    ids: list[str]


class AnswerIn(BaseModel):
    answer: str


class FollowUpIn(BaseModel):
    as_of: str | None = None


class UploadIn(BaseModel):
    name: str
    data_b64: str


class ApproveIn(BaseModel):
    amount: str | None = None  # big payments: the amount, retyped


UPLOAD_SUFFIXES = {".eml", ".html", ".htm", ".txt", ".csv", ".json", ".md", ".ics", ".pdf"}


MAX_UPLOAD = 5 * 1024 * 1024
