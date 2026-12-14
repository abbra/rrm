"""Multi-source ingestors for Git, mailing lists, forums/issues, and submissions."""

from .forum_ingestor import ingest_forum_source
from .git_ingestor import ingest_git_repo
from .ml_ingestor import ingest_hyperkitty_json, ingest_maildir, ingest_mbox
from .submission_parser import (
    extract_diff_files,
    parse_diff_submission,
    parse_format_patch,
    parse_git_range_submission,
    parse_github_pr,
)

__all__ = [
    "extract_diff_files",
    "ingest_forum_source",
    "ingest_git_repo",
    "ingest_hyperkitty_json",
    "ingest_maildir",
    "ingest_mbox",
    "parse_diff_submission",
    "parse_format_patch",
    "parse_git_range_submission",
    "parse_github_pr",
]
