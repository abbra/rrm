"""Stateful pull-request / patch review engine with contributor memory updates."""

from __future__ import annotations

import json
import uuid
from typing import Any

from .context import ContextBuilder
from .llm.base import LLMClient, extract_review_json
from .models import ReviewFinding, ReviewRecord, Submission
from .storage.base import utc_now_iso
from .storage.sync import StoreBundle
from .tools import MemoryToolRegistry

SYSTEM_PROMPT = """\
You are an experienced project maintainer performing a stateful code review.
You have access to long-term project memory (git history, mailing list discussions,
forum/issue tracker threads, past reviews, per-topic trends, and contributor-specific
review notes).

Review guidelines:
1. Check whether the submission aligns with recent project/topic trends and discussions.
2. Pay special attention to the contributor's recurring review notes from earlier
   submissions, but ONLY report an issue if it is genuinely present in this diff.
3. Produce concise, actionable, high-signal findings with stable `pattern_key` identifiers
   (kebab-case, e.g., `missing-error-handling`, `missing-tests`, `sql-string-interpolation`).
4. Return ONLY a JSON object matching this exact schema:
{
  "verdict": "approve" | "comment" | "request_changes",
  "summary": "Brief overall assessment",
  "findings": [
    {
      "severity": "critical" | "high" | "medium" | "low" | "info",
      "category": "correctness" | "security" | "testing" | "style" | "performance" | "maintainability" | "docs" | "architecture",
      "pattern_key": "kebab-case-pattern-id",
      "file_path": "path/to/file",
      "line": null,
      "message": "What is wrong and why",
      "suggestion": "How to fix it",
      "evidence_refs": ["optional commit/thread/review refs"]
    }
  ],
  "contributor_observations": [
    {
      "pattern_key": "optional-recurring-pattern",
      "category": "category",
      "severity": "medium",
      "summary": "Actionable reminder for future reviews of this contributor"
    }
  ]
}
"""


class ReviewEngine:
    """Runs LLM reviews in context, tools, or hybrid mode and persists memory updates."""

    def __init__(self, bundle: StoreBundle, client: LLMClient) -> None:
        self.bundle = bundle
        self.client = client
        self.context_builder = ContextBuilder(bundle)
        self.tool_registry = MemoryToolRegistry(bundle)

    def review(
        self,
        submission: Submission,
        *,
        mode: str = "hybrid",
        window_days: int = 30,
        max_tool_rounds: int = 6,
        persist: bool = True,
    ) -> ReviewRecord:
        if mode not in ("context", "tools", "hybrid"):
            raise ValueError(f"Unsupported review mode: {mode!r} (expected context|tools|hybrid)")

        use_tools = mode in ("tools", "hybrid")
        tools = self.tool_registry.list_tools() if use_tools else None

        user_sections: list[str] = []
        if mode == "context":
            user_sections.append(self.context_builder.build_markdown(submission, window_days=window_days, concise=False))
        elif mode == "hybrid":
            user_sections.append(self.context_builder.build_markdown(submission, window_days=window_days, concise=True))
            user_sections.append(
                "You also have memory tools available to search git history, mailing lists, "
                "forums/issues, past reviews, and contributor notes if you need deeper evidence."
            )
        else:
            user_sections.append(
                f"Submission: {submission.title}\n"
                f"Author: {submission.author_name} <{submission.author_email}>\n"
                f"Topics: {', '.join(submission.topics)}\n"
                f"Files: {', '.join(submission.files_changed)}\n"
                "Use the advertised memory tools to inspect contributor notes, topic trends, "
                "and historical discussions before finalizing your review."
            )

        if submission.description:
            user_sections.append(f"## Submission Description\n{submission.description}")

        diff_excerpt = submission.diff_text
        if len(diff_excerpt) > 32000:
            diff_excerpt = diff_excerpt[:32000] + "\n... (diff truncated) ..."
        user_sections.append(f"## Diff\n```diff\n{diff_excerpt}\n```")

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "\n\n".join(user_sections)},
        ]

        final_text = ""
        for _ in range(max_tool_rounds + 1):
            resp = self.client.chat(messages, tools=tools)
            if resp.tool_calls and use_tools:
                messages.append(
                    {
                        "role": "assistant",
                        "content": resp.content,
                        "tool_calls": [
                            {
                                "id": tc.call_id,
                                "type": "function",
                                "function": {
                                    "name": tc.name,
                                    "arguments": json.dumps(tc.arguments),
                                },
                            }
                            for tc in resp.tool_calls
                        ],
                    }
                )
                for tc in resp.tool_calls:
                    result = self.tool_registry.execute(tc.name, tc.arguments)
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.call_id,
                            "name": tc.name,
                            "content": json.dumps(result),
                        }
                    )
                continue
            final_text = resp.content
            break

        # If the model exhausted tool rounds without a final text response,
        # fall back to the last assistant content so the review is not empty.
        if not final_text.strip():
            for msg in reversed(messages):
                if msg.get("role") == "assistant" and str(msg.get("content", "")).strip():
                    final_text = str(msg["content"])
                    break

        parsed = extract_review_json(final_text)
        review_id = f"rev-{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()

        findings: list[ReviewFinding] = []
        for idx, raw_f in enumerate(parsed.get("findings") or []):
            if not isinstance(raw_f, dict):
                continue
            findings.append(
                ReviewFinding(
                    finding_id=f"{review_id}-f{idx + 1}",
                    submission_id=submission.submission_id,
                    review_id=review_id,
                    severity=str(raw_f.get("severity", "medium")).lower(),
                    category=str(raw_f.get("category", "maintainability")).lower(),
                    pattern_key=str(raw_f.get("pattern_key", "general-issue")).strip().lower(),
                    file_path=str(raw_f.get("file_path", "")),
                    line=raw_f.get("line") if isinstance(raw_f.get("line"), int) else None,
                    message=str(raw_f.get("message", "")),
                    suggestion=str(raw_f.get("suggestion", "")),
                    evidence_refs=[str(e) for e in (raw_f.get("evidence_refs") or [])],
                    status="open",
                    origin_id=self.bundle.config.origin_id,
                )
            )

        verdict = str(parsed.get("verdict", "comment")).lower()
        if verdict not in ("approve", "comment", "request_changes"):
            verdict = "comment"

        record = ReviewRecord(
            review_id=review_id,
            submission_id=submission.submission_id,
            created_at=now,
            model=self.client.model_name,
            mode=mode,
            summary=str(parsed.get("summary", "")),
            verdict=verdict,
            findings=findings,
            contributor_observations=list(parsed.get("contributor_observations") or []),
            raw_response=final_text,
            origin_id=self.bundle.config.origin_id,
        )

        if persist:
            already_reviewed = self.bundle.reviews.has_review_for_submission(submission.submission_id)
            self.bundle.reviews.save_review(submission, record)
            self.bundle.contributors.record_review_outcome(
                author_email=submission.author_email,
                author_name=submission.author_name,
                submission_id=submission.submission_id,
                topics=submission.topics,
                findings=findings,
                observations=record.contributor_observations,
                already_reviewed=already_reviewed,
            )

        return record
