from pydantic import BaseModel, field_validator
from typing import Optional
import re


def _none_to_list(v):
    """Coerce a null value into an empty list.

    Claude sometimes returns ``null`` for a list field when a CV has no data
    for it (e.g. no Education or Languages section). Pydantic's list defaults
    only apply when the key is ABSENT — an explicit ``null`` is rejected and
    fails validation, which kills the whole job. This keeps the pipeline robust
    by treating ``null`` the same as an empty list.
    """
    return [] if v is None else v


# ── Postmark inbound webhook payload ──────────────────────────────────────────

class PostmarkAttachment(BaseModel):
    Name: str
    Content: str          # base64-encoded file content
    ContentType: str
    ContentLength: int


class PostmarkInboundPayload(BaseModel):
    From: str
    FromName: Optional[str] = None
    OriginalRecipient: str
    Subject: Optional[str] = ""
    TextBody: Optional[str] = ""
    Attachments: list[PostmarkAttachment] = []
    Headers: list[dict] = []

    def original_message_id(self) -> Optional[str]:
        """The original email's RFC Message-ID (from headers), used for reply threading."""
        for h in self.Headers:
            if (h.get("Name") or "").lower() == "message-id":
                return h.get("Value")
        return None

    def agency_username(self) -> str:
        """Extract the username portion of the recipient address, e.g. 'acme' from 'acme@dresscode.com'."""
        return self.OriginalRecipient.split("@")[0].lower().strip()

    def sender_domain(self) -> str:
        """Extract sender domain, e.g. 'acme.co.uk' from 'jane@acme.co.uk'."""
        match = re.search(r"@([\w.\-]+)", self.From)
        return match.group(1).lower() if match else ""

    def first_cv_attachment(self) -> Optional[PostmarkAttachment]:
        """Return the first PDF, Word, ODT or RTF attachment, or None."""
        for att in self.Attachments:
            ct = att.ContentType.lower()
            name = att.Name.lower()
            if (
                "pdf" in ct
                or "word" in ct
                or "openxmlformats" in ct
                or "opendocument" in ct
                or "rtf" in ct
                or name.endswith(".pdf")
                or name.endswith(".docx")
                or name.endswith(".doc")
                or name.endswith(".odt")
                or name.endswith(".rtf")
            ):
                return att
        return None


# ── Claude structured CV response ─────────────────────────────────────────────

class CandidateContact(BaseModel):
    full_name: Optional[str] = None
    credentials: Optional[str] = None   # post-nominals e.g. "FRICS", "MSc MRICS"
    email: Optional[str] = None
    phone: Optional[str] = None
    location: Optional[str] = None
    linkedin: Optional[str] = None


class ConsultantContact(BaseModel):
    """The agency consultant who sent the CV in.

    For builders that print the sender's own contact details on a cover sheet
    (currently Rotate). Populated by the worker from the org_consultants table
    and the job's sender_email — NEVER by Claude, and never inferred from the
    CV or the email body.

    That restriction is the whole point. A consultant who forwards a
    candidate's own email carries the candidate's mobile number in the body,
    and a regex over that body will eventually pick it up. Printing a
    candidate's personal number on a client-facing cover sheet is the exact
    thing suppress_contact_details exists to prevent, so the phone number is
    only ever read from a row an operator put there deliberately.

    email is always set (it is the authenticated sending address). name and
    phone are null when the sender has no org_consultants row; a builder must
    omit the line rather than substitute anything.
    """
    name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None


class ContentBlock(BaseModel):
    """A sub-heading inside a role or section, with the items printed under it.

    Some CVs group a role's bullets under sub-headings ("Strategic Leadership",
    "Stakeholder Management", "Key Achievements"). Before this existed there was
    nowhere to put them, so the parse either dropped them (Steve Cousins, 6 Oct
    2026 — six sub-headings deleted) or promoted them to invented top-level
    sections (Elanor Hodkin, same day — three fabricated sections).

    This is ADDITIVE. The flat responsibilities/items lists stay fully populated
    and unchanged, so every builder that does not know about blocks keeps
    working exactly as before. Only builders that read blocks see the structure.
    """
    heading: Optional[str] = None   # None for items printed before the first sub-heading
    items: list[str] = []

    # Sub-groups nested inside this one. A block three levels deep — employer,
    # then project, then task — puts its projects here, each holding its own
    # tasks in `items`.
    #
    # THIS REPLACED A PARALLEL `item_levels` ARRAY, AND THE REASON MATTERS.
    #
    # That field asked the parser to write the bullets and then, separately,
    # one integer per bullet describing its depth. On Gary Howe's CV
    # (14 Dec 2026) the biggest block came back with 39 items and 41 integers,
    # identically on two runs five days apart. Mapped back onto his CV, every
    # error was a parent bullet that directly followed another parent bullet,
    # and every parent that followed a run of children was correct. It was not
    # miscounting: it was emitting the shape it expected — parent, run of
    # children, parent, run of children — and forcing a list that breaks that
    # rhythm into it. His twelve smaller blocks were all exact, because a list
    # of four needs no shape imposing on it.
    #
    # A tree cannot express that mistake. Run lengths are not estimated: the
    # array length IS the count. Two childless groups in a row are just two
    # sibling blocks with empty `items`, which is unremarkable — whereas in a
    # flat level sequence they are `0, 0` adjacent, which is the exact thing
    # the parser would not write.
    blocks: list["ContentBlock"] = []

    _coerce_items = field_validator("items", mode="before")(_none_to_list)
    _coerce_blocks = field_validator("blocks", mode="before")(_none_to_list)


ContentBlock.model_rebuild()


class ExperienceEntry(BaseModel):
    title: Optional[str] = None
    company: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    responsibilities: list[str] = []
    # Populated ONLY when the role's bullets are grouped under sub-headings.
    # Empty is the normal case. responsibilities remains the complete flat list
    # either way — never read one as a substitute for the other.
    responsibility_blocks: list[ContentBlock] = []

    _coerce_responsibilities = field_validator("responsibilities", mode="before")(_none_to_list)
    _coerce_blocks = field_validator("responsibility_blocks", mode="before")(_none_to_list)


class EducationEntry(BaseModel):
    institution: Optional[str] = None
    qualification: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    year: Optional[str] = None
    details: list[str] = []


class ExtraSection(BaseModel):
    title: str
    items: list[str] = []  # paragraphs and bullet points in order
    # Same contract as ExperienceEntry.responsibility_blocks: populated only
    # when this section's items are grouped under sub-headings, and items stays
    # the complete flat list regardless.
    blocks: list[ContentBlock] = []

    _coerce_items = field_validator("items", mode="before")(_none_to_list)
    _coerce_blocks = field_validator("blocks", mode="before")(_none_to_list)


class CoverSheet(BaseModel):
    """The nine rows of Allen & York's page-1 cover sheet table.

    These are NOT read from the CV. They come from what the consultant types
    in the body of the email they attach the CV to, under the same headings
    the table prints. Seven of the nine have no source in any CV at all
    (who submitted it, their internal reference, salary, notice, eligibility),
    which is why the table went out with seven empty rows for the consultant
    to fill in by hand in Word.

    Every field is a string exactly as the consultant typed it. Nothing here
    is inferred, normalised or tidied: a salary is whatever they wrote,
    currency, period and all. Where the email is silent or ambiguous the field
    is None and the builder prints an empty row, which is what it did before.
    """
    submitted_by: Optional[str] = None
    reference: Optional[str] = None
    candidate_name: Optional[str] = None
    work_eligibility: Optional[str] = None
    current_salary: Optional[str] = None
    salary_expectations: Optional[str] = None
    notice_period: Optional[str] = None
    location: Optional[str] = None
    candidate_profile: Optional[str] = None


class ParsedCV(BaseModel):
    # Which build of the parser prompt produced this. Written into
    # parsed_cv_log, so "is the fix deployed?" is answered by reading one
    # field instead of inferring it from whether the output looks right.
    # 14 Dec 2026: three separate debugging rounds were spent unable to tell
    # a prompt that had not shipped from one that had shipped and not worked.
    prompt_version: Optional[str] = None
    candidate: CandidateContact = CandidateContact()
    # Additive, and filled in by the worker after Claude returns. Builders that
    # do not read it are unaffected.
    consultant: ConsultantContact = ConsultantContact()
    # Additive, and filled in by the worker from the email body. Builders that
    # do not read it are unaffected. Only allen_york.js reads it today.
    cover_sheet: CoverSheet = CoverSheet()
    summary: Optional[str] = None
    experience: list[ExperienceEntry] = []
    education: list[EducationEntry] = []
    skills: list[str] = []
    languages: list[str] = []
    extra_sections: list[ExtraSection] = []

    # Claude may return null for any of these when a section is absent; treat
    # null as an empty list so a missing section never fails the whole job.
    _coerce_lists = field_validator(
        "experience", "education", "skills", "languages", "extra_sections",
        mode="before",
    )(_none_to_list)


# ── Internal job record ───────────────────────────────────────────────────────

class JobRecord(BaseModel):
    id: str
    org_id: str
    sender_email: str
    original_filename: Optional[str]
    input_path: str
    output_path: Optional[str]
    status: str
    error_message: Optional[str]


# ── Organisation record ───────────────────────────────────────────────────────

class Organisation(BaseModel):
    id: str
    name: str
    email_username: Optional[str] = None  # kept for reference; not used for lookup
    allowed_domains: list[str]
    tier: str
    cv_limit: Optional[int]
    cv_count: int
    active: bool
    stripe_customer_id: Optional[str] = None  # keys Stripe meter events; None for free/test orgs
    stripe_sub_id: Optional[str] = None
    # Pilot/trial accounts only. When set and in the past, the inbox stops
    # formatting (see limits.check_limits). None on normal paying customers.
    trial_ends_at: Optional[str] = None
