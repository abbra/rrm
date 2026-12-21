"""Tests for trends, long-term context packs, and stateful review + contributor memory loop."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from rrm.config import RRMConfig
from rrm.context import ContextBuilder
from rrm.ingestors import parse_diff_submission
from rrm.llm import HeuristicClient
from rrm.models import CommitRecord, MailingListMessage
from rrm.reviewer import ReviewEngine
from rrm.storage import StoreBundle
from rrm.topics import TopicClassifier
from rrm.trends import TrendAnalyzer


BAD_DIFF = """\
diff --git a/src/auth/session.py b/src/auth/session.py
--- a/src/auth/session.py
+++ b/src/auth/session.py
@@ -1,2 +1,7 @@
 def load_session(raw):
+    try:
+        return eval(raw)
+    except:
+        return None
"""


def test_trends_context_and_stateful_contributor_loop(tmp_path: Path) -> None:
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    cfg = RRMConfig(data_dir=tmp_path / "rrm", project_id="demo-proj")
    classifier = TopicClassifier()

    with StoreBundle(cfg) as bundle:
        # Seed project history
        bundle.git.upsert_many(
            [
                CommitRecord(
                    sha="c1",
                    author_name="Bob",
                    author_email="bob@example.com",
                    authored_at=now_iso,
                    subject="auth: harden session parsing",
                    files=["src/auth/session.py"],
                    topics=["auth"],
                )
            ]
        )
        bundle.mailing_lists.upsert_many(
            [
                MailingListMessage(
                    message_id="<ml1@example.com>",
                    list_name="security",
                    subject="[auth] Ban eval() in session parsers",
                    sender_name="Carol",
                    sender_email="carol@example.com",
                    sent_at=now_iso,
                    body="All session deserialization must use JSON, never eval().",
                    topics=["auth"],
                )
            ]
        )

        # Compute trends
        pt, tts = TrendAnalyzer(bundle).compute_and_save(window_days=30)
        assert pt.total_commits == 1
        assert pt.total_ml_messages == 1
        assert any(t.topic == "auth" for t in tts)

        # 1st submission by Alice with bare-except, unsafe-eval-exec, missing-tests
        sub1 = parse_diff_submission(
            BAD_DIFF,
            classifier,
            title="auth: add session loader",
            author_name="Alice",
            author_email="alice@example.com",
        )
        engine = ReviewEngine(bundle, HeuristicClient())
        rec1 = engine.review(sub1, mode="hybrid")
        assert rec1.verdict == "request_changes"
        pattern_keys = {f.pattern_key for f in rec1.findings}
        assert {"bare-except", "unsafe-eval-exec", "missing-tests"} <= pattern_keys

        # Contributor memory must now record Alice's recurring patterns
        prof = bundle.contributors.get_profile("alice@example.com")
        assert prof is not None
        assert prof.total_submissions == 1
        note_keys = {n.pattern_key for n in prof.notes}
        assert {"bare-except", "unsafe-eval-exec", "missing-tests"} <= note_keys

        # 2nd submission by Alice: ContextBuilder should now surface her previous notes & topic trends!
        sub2 = parse_diff_submission(
            BAD_DIFF,
            classifier,
            title="auth: tweak session loader",
            author_name="Alice",
            author_email="alice@example.com",
            submission_id="sub-2",
        )
        md = ContextBuilder(bundle).build_markdown(sub2)
        assert "Contributor Focus Notes" in md
        assert "unsafe-eval-exec" in md
        assert "bare-except" in md
        assert "Topic: `auth`" in md
        assert "Ban eval() in session parsers" in md

        # Run 2nd review in 'tools' mode (exercises tool call loop in HeuristicClient)
        rec2 = engine.review(sub2, mode="tools")
        assert rec2.verdict == "request_changes"
        prof2 = bundle.contributors.get_profile("alice@example.com")
        assert prof2 is not None
        assert prof2.total_submissions == 2
        eval_note = next(n for n in prof2.notes if n.pattern_key == "unsafe-eval-exec")
        assert eval_note.occurrences == 2


def test_re_review_of_same_submission_is_idempotent_for_totals(tmp_path: Path) -> None:
    cfg = RRMConfig(data_dir=tmp_path / "rrm", project_id="demo-proj")
    sub = parse_diff_submission(
        BAD_DIFF,
        TopicClassifier(),
        title="auth: add session loader",
        author_name="Alice",
        author_email="alice@example.com",
        submission_id="pr-same",
    )
    with StoreBundle(cfg) as bundle:
        engine = ReviewEngine(bundle, HeuristicClient())
        engine.review(sub, mode="hybrid")
        first = bundle.contributors.get_profile("alice@example.com")
        engine.review(sub, mode="hybrid")
        again = bundle.contributors.get_profile("alice@example.com")
        assert first is not None and again is not None
        assert again.total_submissions == first.total_submissions == 1
        assert again.total_findings == first.total_findings
