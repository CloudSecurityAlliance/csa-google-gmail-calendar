"""`_tools/_schemas.py` helpers, exercised directly rather than only through the mail tools
that call them - `ensure_fwd_prefix`'s double-prefix guard, `attachment_ref_out`'s plain
conversion, and `draft_preview_out`'s three edge cases (no matching body part, an unparseable
`raw`, and a body long enough to need truncation) are all easy to miss when only reached
through a full `list_drafts`/`get_draft` round trip."""
import base64

from csa_google_gmail_calendar.mail import AttachmentRef
from csa_google_gmail_calendar.mcp._tools import _schemas


def test_ensure_fwd_prefix_does_not_double_an_existing_fwd_prefix():
    assert _schemas.ensure_fwd_prefix("Fwd: budget") == "Fwd: budget"


def test_ensure_fwd_prefix_recognises_the_short_fw_variant_too():
    assert _schemas.ensure_fwd_prefix("FW: budget") == "FW: budget"


def test_ensure_fwd_prefix_adds_the_prefix_when_absent():
    assert _schemas.ensure_fwd_prefix("budget") == "Fwd: budget"


def test_attachment_ref_out_converts_the_four_fields():
    ref = AttachmentRef(attachment_id="att-1", filename="report.pdf",
                        mime_type="application/pdf", size_bytes=4096)
    assert _schemas.attachment_ref_out(ref) == {
        "attachment_id": "att-1", "filename": "report.pdf",
        "mime_type": "application/pdf", "size_bytes": 4096,
    }


def _b64(raw_bytes: bytes) -> str:
    return base64.urlsafe_b64encode(raw_bytes).decode("ascii").rstrip("=")
