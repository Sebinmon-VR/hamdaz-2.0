"""Request and response shapes for quote requests.

The field names mirror a Zoho Books estimate on purpose — ``customer_name``,
``reference_number``, ``expiry_date``, items with ``rate`` — so the eventual
integration is a mapping rather than a translation. ``cf_bcd`` and ``cf_portal``
keep Zoho's own custom-field keys.

On top of that sits the *bid pack* — the fields a tender asks for and an
estimate has no room for, plus three lists: the landed-cost build-up, the
compliance matrix and the values to be typed into the buyer's portal. Every
figure derived from them arrives in ``bid``, which is computed on read and
never accepted from a caller. See ``app.quoting.bidpack``.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.comparison.schemas import QuoteIn as SupplierQuoteIn
from app.models.quoting import (
    CommentTarget,
    ComplianceArea,
    ComplianceStatus,
    CostStage,
    QuoteStatus,
    ReviewAction,
    Severity,
)
from app.proposals.schemas import TaskOut

#: What a percentage cost row is charged on.
PercentBasis = Literal["goods", "cif"]


class ItemIn(BaseModel):
    """One priced line. ``rate`` is the unit price, as Zoho calls it."""

    name: str = Field(min_length=1, max_length=500)
    description: str | None = None
    item_code: str | None = Field(default=None, max_length=120)
    brand: str | None = Field(default=None, max_length=120)
    unit: str | None = Field(default=None, max_length=40)
    quantity: Decimal = Field(default=Decimal(1), ge=0)
    rate: Decimal = Field(default=Decimal(0), ge=0)
    discount: Decimal = Field(default=Decimal(0), ge=0)
    #: What the line costs us, so margin is visible during review.
    cost_rate: Decimal | None = Field(default=None, ge=0)
    source_supplier_quote_id: uuid.UUID | None = None
    #: How many of this line's unit make one of the supplier's (1 Rolls =
    #: 1000 Meter → 1000). Null when the line is in the supplier's own unit.
    units_per_supplier_unit: Decimal | None = Field(default=None, gt=0)


class ChargeChange(BaseModel):
    """One change to the landed-cost charges, by its label."""

    action: Literal["add", "update", "remove", "on", "off"]
    #: For ``add``, the new charge's name; otherwise which charge (its label,
    #: or a part of it that names one charge only).
    label: str = Field(min_length=1, max_length=300)
    new_label: str | None = Field(default=None, max_length=300)
    #: A figure, in ``currency`` (the quote's own when not given) ...
    amount: Decimal | None = Field(default=None, ge=0)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    #: ... or a rate: 2 means 2% of the goods (or of the CIF value).
    percent: Decimal | None = Field(default=None, ge=0, le=1000)
    percent_of: PercentBasis | None = None
    #: origin (up to arrival: freight, insurance) or destination (after:
    #: clearance, delivery, installation, bank). Delivery-type by default.
    stage: CostStage | None = None
    #: A charge for one line only (1 is the first line); per unit of it.
    line: int | None = Field(default=None, ge=1)
    per_unit: bool | None = None
    notes: str | None = None


class LineChange(BaseModel):
    """One change to the quote's lines."""

    action: Literal["add", "update", "remove"]
    #: Which line, 1 the first (update, remove).
    line: int | None = Field(default=None, ge=1)
    name: str | None = Field(default=None, max_length=500)
    description: str | None = None
    brand: str | None = Field(default=None, max_length=120)
    item_code: str | None = Field(default=None, max_length=120)
    unit: str | None = Field(default=None, max_length=40)
    quantity: Decimal | None = Field(default=None, ge=0)
    #: What it costs us, each.
    cost_rate: Decimal | None = Field(default=None, ge=0)
    #: A selling price set by hand, each: kept as given, not repriced.
    rate: Decimal | None = Field(default=None, ge=0)


class QuoteChangesIn(BaseModel):
    """Parts of a quote to change; everything not named stays as it is."""

    #: Quote details by field name: title, customer_name, payment_terms,
    #: delivery_terms, expiry_date, notes, terms, reference_number, ...
    details: dict[str, Any] = Field(default_factory=dict)
    #: Reprice every costed line at this margin (a share of the selling price).
    margin_percent: Decimal | None = Field(default=None, ge=0, lt=100)
    charges: list[ChargeChange] = Field(default_factory=list)
    lines: list[LineChange] = Field(default_factory=list)


class CostLineIn(BaseModel):
    """One row of the landed-cost build-up.

    The goods themselves are *not* one of these — they come from the quote's own
    priced lines, so that repricing from another supplier moves the cost with it.
    These are everything on top: haulage, freight, certificates, clearance.

    Duty and financing are not here either. Both are arithmetic on figures the
    request already holds, and are computed on read.
    """

    stage: CostStage = CostStage.ORIGIN
    label: str = Field(min_length=1, max_length=300)
    #: Where the number came from — "supplier quotation (firm)", "our estimate".
    basis: str | None = Field(default=None, max_length=300)
    #: The figure as quoted, in whatever currency it was quoted in.
    amount_source: Decimal | None = None
    source_currency: str | None = Field(default=None, min_length=3, max_length=3)
    #: The same money in the quote's currency. This is what the totals add up.
    amount_base: Decimal = Decimal(0)
    #: Set on the supplier's own goods price, when it is carried as a row rather
    #: than derived. Normally false — the derived goods row is the principal.
    is_principal: bool = False
    #: The supplier or forwarder has committed to it, rather than us guessing.
    is_firm: bool = False
    notes: str | None = None
    #: A rate instead of a figure: 1 means "1% of ``percent_of``". The amount is
    #: derived on read and the amounts above are ignored while this is set.
    percent: Decimal | None = Field(default=None, ge=0, le=1000)
    #: What the rate is charged on: the goods, or the CIF value (goods plus
    #: everything before arrival). Destination rows only may use ``cif``.
    percent_of: PercentBasis | None = None
    #: The priced line this cost belongs to, by its place in ``items`` from
    #: 0; null for the whole bid, shared across the lines by value.
    line_position: int | None = Field(default=None, ge=0)
    #: The amounts are per unit of that line, multiplied by its quantity.
    #: Only meaningful with ``line_position`` set.
    per_unit: bool = False
    #: Counted in the landed cost. Off keeps the row and its rate on the sheet
    #: but adds nothing to the price.
    is_active: bool = True


class CostLineOut(CostLineIn):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    position: int


class ComplianceIn(BaseModel):
    """One RFP requirement against what the supplier actually offered."""

    #: The row's own id, sent back on a save. The list is replaced wholesale
    #: like the line items, and without this the moment a gap was closed would
    #: be rewritten to "now" every time anybody saved anything.
    id: uuid.UUID | None = None
    #: The matrix's short handle — "T4", "C11". What people call it.
    ref: str | None = Field(default=None, max_length=20)
    area: ComplianceArea = ComplianceArea.COMMERCIAL
    requirement: str = Field(min_length=1)
    #: Which clause says so.
    source_clause: str | None = Field(default=None, max_length=120)
    supplier_position: str | None = None
    status: ComplianceStatus = ComplianceStatus.OPEN
    #: Set to put the row on the red-flag list, worst first.
    severity: Severity | None = None
    action: str | None = None
    owner: str | None = Field(default=None, max_length=200)
    #: Whether the gap has been closed. A date is kept, but the caller only says
    #: yes or no — the moment it was ticked is the server's to record.
    resolved: bool = False


class ComplianceOut(ComplianceIn):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    position: int
    resolved_at: datetime | None
    is_open: bool
    #: Unresolved and in a state that ought to stop a submission.
    is_blocking: bool


class SubmissionFieldIn(BaseModel):
    """One value to be typed into the buyer's portal, and where it goes."""

    #: Sent back on a save, so that when the cell was actually typed survives
    #: the replace. See ``ComplianceIn.id``.
    id: uuid.UUID | None = None
    clause: str | None = Field(default=None, max_length=40)
    label: str = Field(min_length=1, max_length=300)
    #: A cell reference, a tab and cell, or a field name — every portal names
    #: its own places, so this is free text.
    destination: str | None = Field(default=None, max_length=120)
    value: str | None = None
    note: str | None = None
    is_mandatory: bool = False
    #: Ticked off by whoever did the typing.
    entered: bool = False


class SubmissionFieldOut(SubmissionFieldIn):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    position: int
    entered_at: datetime | None


class QuoteRequestIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    customer_name: str = Field(min_length=1, max_length=200)
    customer_id: str | None = Field(default=None, max_length=60)
    contact_person: str | None = Field(default=None, max_length=200)
    reference: str | None = Field(default=None, max_length=60)
    #: The customer's own reference — their PO or enquiry number.
    reference_number: str | None = Field(default=None, max_length=120)
    quote_date: date | None = None
    expiry_date: date | None = None
    currency: str = Field(default="AED", min_length=3, max_length=3)
    salesperson_name: str | None = Field(default=None, max_length=200)
    place_of_supply: str | None = Field(default=None, max_length=120)
    payment_terms: str | None = Field(default=None, max_length=200)
    delivery_terms: str | None = Field(default=None, max_length=200)
    #: Bid closing date — Zoho's ``cf_bcd``, the Proposals list's BCD.
    cf_bcd: date | None = None
    cf_portal: str | None = Field(default=None, max_length=120)
    subject: str | None = None
    notes: str | None = None
    terms: str | None = None

    discount: Decimal = Field(default=Decimal(0), ge=0)
    shipping_charge: Decimal = Field(default=Decimal(0), ge=0)
    adjustment: Decimal = Decimal(0)
    #: The tax on the quote, applied once to the total before tax. "VAT" at 5
    #: on a UAE quote; null on one with no tax. Seeded at the house rate when a
    #: supplier is chosen, where nobody has set one.
    tax_name: str | None = Field(default=None, max_length=60)
    tax_percentage: Decimal | None = Field(default=None, ge=0, le=100)

    # ── the bid pack ───────────────────────────────────────────────────
    # All optional. A quote for somebody who rang up and asked for a price fills
    # in none of it and should not be asked to.
    rfp_number: str | None = Field(default=None, max_length=120)
    buying_entity: str | None = Field(default=None, max_length=200)
    #: The RFP's own numbering for the line being bid — "3.13.5 — CLOTH".
    line_item_ref: str | None = Field(default=None, max_length=120)
    manufacturer_name: str | None = Field(default=None, max_length=200)
    manufacturer_part_number: str | None = Field(default=None, max_length=120)
    manufacturer_class_no: str | None = Field(default=None, max_length=120)
    #: The Incoterm the RFP demands, and the place it names.
    incoterm_required: str | None = Field(default=None, max_length=40)
    incoterm_place: str | None = Field(default=None, max_length=200)
    #: Import, export or local — said by a person. Null leaves it to the
    #: documents, and the response says what they were read as.
    trade_direction: Literal["import", "export", "local"] | None = None
    #: The freight form. Charges in ``freight_currency`` (null: the quote's
    #: own); each null means "not entered", and the automatic figure stands.
    freight_currency: str | None = Field(default=None, min_length=3, max_length=3)
    freight_charges: Decimal | None = Field(default=None, ge=0)
    documentation_charges: Decimal | None = Field(default=None, ge=0)
    duty_charges: Decimal | None = Field(default=None, ge=0)
    ship_to: str | None = Field(default=None, max_length=200)
    requested_delivery_date: date | None = None
    #: What we will actually commit to, in calendar days from the PO.
    delivery_days: int | None = Field(default=None, ge=0, le=3650)
    #: ISO 3166 alpha-2, upper-cased. Portals want the code, and defaulting it
    #: to our own country on a specified-brand line is the classic desk error.
    country_of_origin: str | None = Field(default=None, min_length=2, max_length=2)
    mode_of_shipment: str | None = Field(default=None, max_length=60)
    bid_validity_days: int | None = Field(default=None, ge=0, le=3650)
    bid_reference: str | None = Field(default=None, max_length=120)
    technical_verdict: str | None = None
    commercial_verdict: str | None = None

    # The landed-cost inputs. Inputs only — every total is computed on read.
    supplier_currency: str | None = Field(default=None, min_length=3, max_length=3)
    #: One unit of ``currency`` in ``supplier_currency`` — "1 USD = 3.672501
    #: AED" — as Zoho Books states it, which is the rate the estimate will be
    #: converted at.
    fx_rate: Decimal | None = Field(default=None, gt=0)
    customs_duty_percent: Decimal = Field(default=Decimal(0), ge=0, le=100)
    financing_rate_percent: Decimal = Field(default=Decimal(0), ge=0, le=100)
    cash_exposure_days: int = Field(default=0, ge=0, le=3650)
    #: The margin the bid as a whole is built at, as a share of the selling
    #: price: price = landed cost ÷ (1 − margin). The field keeps its old name
    #: on the wire and in the column; the number in it is a margin.
    target_markup_percent: Decimal | None = Field(default=None, ge=0, lt=100)
    #: The rounded price somebody decided on. Held rather than recomputed —
    #: rounding a bid up to a clean figure is a decision, not an accident.
    submission_unit_price: Decimal | None = Field(default=None, ge=0)
    submission_total: Decimal | None = Field(default=None, ge=0)
    #: The RFP makes the principal's own quotation a mandatory attachment, so
    #: the buyer will see what we paid.
    discloses_principal_price: bool = False

    # ── the selling & costing report's own facts ───────────────────────
    supplier_name: str | None = Field(default=None, max_length=200)
    supplier_basis: str | None = Field(default=None, max_length=120)
    supplier_route: str | None = Field(default=None, max_length=200)
    end_user_name: str | None = Field(default=None, max_length=200)
    #: Margin as a share of the selling price. Null reads as the house default.
    walk_away_margin_percent: Decimal | None = Field(default=None, ge=0, lt=100)
    comfortable_margin_percent: Decimal | None = Field(default=None, ge=0, lt=100)
    recommendation: str | None = None
    report_notes: str | None = None

    #: Turn on when several suppliers quoted the same requirement. The comparison
    #: and the "which supplier won" decision only mean anything when it is set.
    multiple_supplier_quotes: bool = False
    items: list[ItemIn] = Field(default_factory=list)
    #: The build-up on top of the goods. Replaced wholesale, like the items.
    cost_lines: list[CostLineIn] = Field(default_factory=list)
    compliance: list[ComplianceIn] = Field(default_factory=list)
    submission_fields: list[SubmissionFieldIn] = Field(default_factory=list)

    @field_validator("country_of_origin", "currency", "supplier_currency", "freight_currency")
    @classmethod
    def _upper(cls, value: str | None) -> str | None:
        """Codes are codes. "gb" and "GB" are the same country and a portal that
        is handed the first will reject it."""
        return value.upper() if value else value


class ItemOut(ItemIn):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    position: int
    #: Quantity × rate, less the line's discount: the taxable amount. The tax
    #: is on the quote's total, not on the line.
    line_total: Decimal
    #: Null unless a cost is known for the line.
    margin: Decimal | None
    #: The line's price on the supplier's own document, in their currency —
    #: what a markup is applied to before converting, Zoho's way. Null on a
    #: line typed by hand. Set by the router, not read off the row.
    supplier_unit_price: Decimal | None = None
    supplier_currency: str | None = None
    #: The supplier's own row, as they wrote it — their unit ("Rolls"), how
    #: many they quoted, their price for one — and that price in the quote's
    #: currency, unrounded, for the editor to divide by a units conversion.
    #: Set whenever the line pairs with a row, even when ``supplier_unit_price``
    #: is withheld because the units differ and no conversion is given.
    supplier_unit: str | None = None
    supplier_quantity: Decimal | None = None
    supplier_pack_price: Decimal | None = None
    supplier_pack_cost: Decimal | None = None
    #: Zoho's rate for the quote's currency in AED ("3.672501") when this line
    #: is priced in Zoho's order — bought in AED on a quote in another
    #: currency; null otherwise. See ``service.zoho_price``.
    zoho_fx: Decimal | None = None


class ReviewOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    action: ReviewAction
    note: str | None
    #: Which round it was written in, so an old note is visibly old.
    revision: int
    reviewer_name: str | None = None
    selected_supplier_quote_id: uuid.UUID | None
    created_at: datetime


class CommentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    target_type: CommentTarget
    #: A field name, a line id, or a supplier quote id. Null for the whole quote.
    target_ref: str | None
    body: str
    revision: int
    author_name: str | None = None
    created_at: datetime
    resolved_at: datetime | None
    is_open: bool


class RevisionOut(BaseModel):
    """A round that ended, exactly as it stood when it did."""

    model_config = ConfigDict(from_attributes=True)

    revision: int
    #: What ended it: approved, rejected, rework, or superseded when an approver
    #: repriced the quote from a different supplier.
    outcome: str
    #: The form, its lines, its totals, the supplier it was priced from and the
    #: win probability it carried. Denormalised, because the point of it is to
    #: show what was true then rather than what is true now.
    snapshot: dict[str, Any]
    created_at: datetime


class CostElementOut(BaseModel):
    """One row of the build-up as it is read, typed rows and derived rows alike.

    ``computed`` is shown rather than hidden: somebody checking a landed cost
    needs to know which figures they can argue with and which ones follow from
    the figures above them.
    """

    ref: int
    stage: CostStage
    label: str
    basis: str | None
    amount_source: Decimal | None
    source_currency: str | None
    amount_base: Decimal
    is_principal: bool
    is_firm: bool
    computed: bool
    notes: str | None
    #: Null on the derived goods, duty and financing rows — there is nothing
    #: to edit on a row that is arithmetic.
    id: str | None = None
    #: Set on a row stated as a rate; the amount is then worked out.
    percent: Decimal | None = None
    percent_of: str | None = None
    #: The line a stored row is charged to; null when the whole bid shares it.
    line_position: int | None = None
    #: Stated per unit: the amounts above are then the line's total, over
    #: ``quantity`` units.
    per_unit: bool = False
    quantity: Decimal | None = None
    #: False on a row switched off — listed in ``switched_off``, never counted.
    is_active: bool = True


class LinePartOut(BaseModel):
    """One element's share of one line, per unit."""

    label: str
    basis: str | None
    each: Decimal
    #: Charged to this line alone, rather than shared out across the bid.
    own: bool


class LineLandedOut(BaseModel):
    """What one priced line costs landed. Lines are priced on ``each``."""

    #: The line's place in ``items``, from 0.
    position: int
    quantity: Decimal
    goods: Decimal
    total: Decimal
    each: Decimal | None
    #: This line's landed ÷ its goods; null on a line with no cost.
    uplift: Decimal | None
    parts: list[LinePartOut]


class LandedCostOut(BaseModel):
    currency: str
    elements: list[CostElementOut]
    #: Everything up to arrival. What duty is charged on.
    cif_subtotal: Decimal
    customs_duty: Decimal
    financing_cost: Decimal
    destination_subtotal: Decimal
    total: Decimal
    quantity: Decimal | None
    per_unit: Decimal | None
    #: Why there is no per-unit figure, when there is not.
    per_unit_note: str | None
    #: The share the supplier or forwarder has committed to. The rest is our
    #: estimate, and every point of it that comes in high costs us margin.
    firm_percent: Decimal
    #: Landed cost ÷ goods cost, to eight places, for the bid as a whole. Not
    #: what a line is priced on once a cost belongs to one line — see ``lines``.
    uplift: Decimal
    principal_value: Decimal
    #: Each line's landed cost, in line order. A line's selling price is its
    #: ``each`` ÷ (1 − margin).
    lines: list[LineLandedOut] = Field(default_factory=list)
    #: Rows switched off: what each would add, shown so it can be switched back
    #: on, and in none of the figures above.
    switched_off: list[CostElementOut] = Field(default_factory=list)


class MarkupScenarioOut(BaseModel):
    """One rung of the ladder: the landed cost priced at one margin."""

    #: The markup on cost this rung amounts to — what was added, as a share of
    #: the cost. Shown beside the margin because a buyer reading our price
    #: against the supplier's sees this number, not the margin.
    markup_percent: Decimal
    unit_sell: Decimal | None
    total_sell: Decimal
    #: The rung itself: the margin, as a share of the selling price.
    margin_percent: Decimal
    is_target: bool


class DisclosureOut(BaseModel):
    """What the buyer will make of our price if they are shown the supplier's."""

    principal_value: Decimal
    bid_value: Decimal
    apparent_uplift_percent: Decimal | None
    #: The part of the uplift that is genuine landed cost rather than margin.
    recoverable_cost: Decimal
    true_margin_percent: Decimal | None
    disclosed: bool


class RedFlagOut(BaseModel):
    id: str
    ref: str | None
    severity: Severity
    status: str
    issue: str
    action: str | None
    owner: str | None
    resolved: bool


class BidPackOut(BaseModel):
    """Everything derived from the bid inputs. Computed on read, never stored.

    A saved total and the inputs it came from disagree the first time anybody
    edits one, and the one people believe is always the wrong one. So there is
    no saved total — only the parts, and ``app.quoting.bidpack``.
    """

    landed: LandedCostOut
    scenarios: list[MarkupScenarioOut]
    #: The rung the bid is actually built at, when a markup is set.
    target: MarkupScenarioOut | None
    bid_unit_price: Decimal | None
    bid_total: Decimal
    #: True when the total is the ladder's answer rather than somebody's
    #: decision, so a screen can say which it is showing.
    bid_total_is_suggested: bool
    gross_margin: Decimal
    gross_margin_percent: Decimal | None
    disclosure: DisclosureOut
    #: The compliance rows carrying a severity, worst first.
    red_flags: list[RedFlagOut]
    #: What somebody should be told before this goes anywhere. Advisory: it is
    #: said plainly and it takes no button away.
    warnings: list[str]


class QuoteDocumentOut(BaseModel):
    """One document uploaded against this quote, and where it was filed.

    Read off the ``quote_documents`` rows. A supplier quotation attached before
    that table existed has no row, and is listed from its comparison row
    instead, with no id — it can still be opened, not deleted.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID | None = None
    kind: str
    #: Defaulted so a row validates straight off the ORM object, which has no
    #: such attribute; the router fills it in from the kind.
    kind_label: str = ""
    file_name: str | None
    content_type: str | None = None
    size: int | None = None
    #: Where it was filed in the shared library, when filing is on and worked.
    #: Opening it uses the viewer's own SharePoint access, never this app's.
    drive_url: str | None
    drive_path: str | None = None
    uploaded_by_name: str | None = None
    created_at: datetime | None = None
    notes: str | None = None
    #: For a supplier quotation: the comparison row it was read into.
    supplier_quote_id: uuid.UUID | None = None
    supplier_name: str | None = None
    #: True for the offer this quote is actually priced from.
    is_selected: bool = False
    #: For the costing report: the pass it was rendered at.
    revision: int | None = None
    #: What the reader for this kind proposes for the quote's fields, each
    #: marked applied or not. See ``app/quoting/reading.py``.
    suggestions: dict[str, Any] | None = None
    #: For a supplier email: who sent it, when, the subject and the text.
    #: See ``app/quoting/supplier_mail.py``.
    email: dict[str, Any] | None = None


class ApprovalSettingsIn(BaseModel):
    """Who is emailed when a quote is sent for approval."""

    notify_team_approvers: bool = True
    notify_team_managers: bool = True
    notify_managers: bool = True
    notify_ceo: bool = False
    notify_super_admins: bool = False
    extra_emails: list[str] = Field(default_factory=list, max_length=20)
    #: The named approvers, as the whole list. Omitted (None) leaves them as
    #: they are, so a save from a screen that does not know about them cannot
    #: quietly remove everybody.
    named_approver_ids: list[uuid.UUID] | None = Field(default=None, max_length=50)


class NamedApproverOut(BaseModel):
    user_id: uuid.UUID
    name: str
    email: str


class ApprovalRecipientsOut(BaseModel):
    """Who a team's approval request would go to, with these settings, now."""

    team_id: uuid.UUID
    team_name: str
    recipients: list[str]


class AgentSettingsIn(BaseModel):
    """The quote agent on the quote page, on or off for everyone. Either or both."""

    enabled: bool | None = None
    #: Typed messages understood by a text model.
    ai_enabled: bool | None = None


class AgentSettingsOut(BaseModel):
    enabled: bool
    ai_enabled: bool = False
    updated_at: datetime | None = None
    updated_by_name: str | None = None
    #: Whether the person asking may switch it (super admins).
    may_change: bool = False


class AgentTurnIn(BaseModel):
    role: Literal["user", "assistant"]
    text: str = Field(max_length=4000)


class AgentChatIn(BaseModel):
    """The conversation so far, the person's message last, and what was noted in it."""

    messages: list[AgentTurnIn] = Field(min_length=1, max_length=40)
    notes: list[str] = Field(default_factory=list, max_length=30)


class AgentActionOut(BaseModel):
    kind: str
    value: float | str | None = None
    label: str | None = None
    amount: float | None = None
    stage: str | None = None


class AgentChatOut(BaseModel):
    reply: str
    actions: list[AgentActionOut] = Field(default_factory=list)
    #: Which model answered: "groq:openai/gpt-oss-120b", "anthropic:claude-haiku-5-5".
    who: str | None = None


class ApprovalSettingsOut(ApprovalSettingsIn):
    updated_at: datetime | None = None
    updated_by_name: str | None = None
    #: Per team, because the team's own approvers and managers differ.
    preview: list[ApprovalRecipientsOut] = Field(default_factory=list)
    #: Specific people who may open and decide any team's quote.
    named_approvers: list[NamedApproverOut] = Field(default_factory=list)


class SupplierDetailsOut(BaseModel):
    """One offer's supplier: what is confirmed, what the documents offer, and
    what is still blank. See ``app/comparison/supplier_details.py``."""

    supplier_quote_id: uuid.UUID
    supplier_name: str
    #: The offer this quote is priced from.
    is_selected: bool = False
    details: dict[str, Any]
    #: ``{field: {value, source}}``, for blank or different fields only.
    suggestions: dict[str, dict[str, Any]] = Field(default_factory=dict)
    #: Labels of the blank fields, in the form's order.
    missing: list[str] = Field(default_factory=list)
    may_edit: bool = False
    #: When the details were last read by the model, and what it dropped.
    read_by: str | None = None
    read_at: str | None = None
    read_dropped: list[str] = Field(default_factory=list)


class SupplierDetailsFormOut(BaseModel):
    """The form itself, so the screen and the server agree on the fields."""

    groups: list[dict[str, Any]]
    supplier_types: list[str]
    suppliers: list[SupplierDetailsOut]


class MailboxMessageOut(BaseModel):
    """One message in the requester's own mailbox, as the picker lists it."""

    id: str
    subject: str
    from_name: str | None = None
    from_address: str | None = None
    received: str | None = None
    preview: str = ""
    has_attachments: bool = False


class SupplierEmailIn(BaseModel):
    """Which message to attach, by the id the picker listed."""

    message_id: str = Field(min_length=1, max_length=400)
    notes: str | None = Field(default=None, max_length=2000)


class SupplierQuoteLineOut(BaseModel):
    """One stored line of a supplier quote. Unconstrained on the way out: a
    line read badly must still show, so it can be corrected."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    position: int
    description: str | None = None
    part_number: str | None = None
    brand: str | None = None
    unit: str | None = None
    quantity: Decimal | None = None
    unit_price: Decimal | None = None
    line_total: Decimal | None = None
    lead_time: str | None = None


class SupplierQuoteRowOut(BaseModel):
    """A supplier quote as stored, every field — what the editor opens on."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    supplier_name: str
    quote_number: str | None = None
    quote_date: str | None = None
    currency: str
    fx_rate: Decimal
    validity: str | None = None
    delivery_time: str | None = None
    payment_terms: str | None = None
    warranty: str | None = None
    incoterms: str | None = None
    contact: str | None = None
    notes: str | None = None
    discount: Decimal | None = None
    freight: Decimal | None = None
    tax: Decimal | None = None
    quoted_total: Decimal | None = None
    charges: list[dict[str, Any]] | None = None
    source: str
    file_name: str | None = None
    extraction_note: str | None = None
    items: list[SupplierQuoteLineOut] = Field(default_factory=list)


class DocumentEditIn(BaseModel):
    """A filed document's notes and kind, put right after it was uploaded.
    A field left out is not changed."""

    notes: str | None = Field(default=None, max_length=4000)
    kind: str | None = Field(default=None, max_length=40)


class ApplySuggestionsIn(BaseModel):
    """Which of a document's suggestions to write onto the quote."""

    fields: list[str] = Field(min_length=1)
    #: Write over a field somebody already typed. Off by default: a suggestion
    #: fills blanks, and replacing a person's answer is a decision they make.
    overwrite: bool = False


class QuoteRequestOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    reference: str | None
    title: str
    status: QuoteStatus
    revision: int

    customer_name: str
    customer_id: str | None
    contact_person: str | None
    reference_number: str | None
    quote_date: datetime | None
    expiry_date: datetime | None
    currency: str
    salesperson_name: str | None
    place_of_supply: str | None
    payment_terms: str | None
    delivery_terms: str | None
    cf_bcd: datetime | None
    cf_portal: str | None
    subject: str | None
    notes: str | None
    terms: str | None

    discount: Decimal
    shipping_charge: Decimal
    adjustment: Decimal
    #: The tax on the quote, applied once to the total before tax.
    tax_name: str | None
    tax_percentage: Decimal | None
    sub_total: Decimal
    #: Before tax, and the tax on its own — a customer reads all three numbers.
    total_excl_tax: Decimal
    tax_total: Decimal
    #: Computed here, never accepted from the caller. Tax included.
    total: Decimal

    # ── the bid pack, as stored ────────────────────────────────────────
    rfp_number: str | None = None
    buying_entity: str | None = None
    line_item_ref: str | None = None
    manufacturer_name: str | None = None
    manufacturer_part_number: str | None = None
    manufacturer_class_no: str | None = None
    incoterm_required: str | None = None
    incoterm_place: str | None = None
    #: What a person said, if anything. The column as stored.
    trade_direction: str | None = None
    #: What the documents say — the chosen offer's Incoterm, the route, the
    #: basis — and in a sentence, why. Null when they say nothing either way.
    #: Filled on read, never stored; see ``app.quoting.costing.detect_direction``.
    trade_direction_detected: str | None = None
    trade_direction_reason: str | None = None
    #: The one the costing actually uses: the person's word, else the reading.
    trade_direction_effective: str | None = None
    freight_currency: str | None = None
    freight_charges: Decimal | None = None
    documentation_charges: Decimal | None = None
    duty_charges: Decimal | None = None
    ship_to: str | None = None
    requested_delivery_date: datetime | None = None
    delivery_days: int | None = None
    country_of_origin: str | None = None
    mode_of_shipment: str | None = None
    bid_validity_days: int | None = None
    bid_reference: str | None = None
    technical_verdict: str | None = None
    commercial_verdict: str | None = None
    supplier_currency: str | None = None
    fx_rate: Decimal | None = None
    customs_duty_percent: Decimal = Decimal(0)
    financing_rate_percent: Decimal = Decimal(0)
    cash_exposure_days: int = 0
    target_markup_percent: Decimal | None = None
    submission_unit_price: Decimal | None = None
    submission_total: Decimal | None = None
    discloses_principal_price: bool = False
    supplier_name: str | None = None
    supplier_basis: str | None = None
    supplier_route: str | None = None
    end_user_name: str | None = None
    walk_away_margin_percent: Decimal | None = None
    comfortable_margin_percent: Decimal | None = None
    recommendation: str | None = None
    report_notes: str | None = None

    multiple_supplier_quotes: bool
    comparison_id: uuid.UUID | None
    selected_supplier_quote_id: uuid.UUID | None
    #: 0..1. Read ``win_basis`` before trusting it — a probability without its
    #: sample size invites more confidence than it has earned.
    win_probability: Decimal | None
    win_basis: dict[str, Any] | None

    #: The Proposals row this was raised from, when it was raised from one.
    source_task_id: str | None = None
    source_task_url: str | None = None

    team_id: uuid.UUID
    team_name: str | None = None
    created_by_name: str | None = None
    assigned_to_name: str | None = None
    submitted_at: datetime | None
    decided_at: datetime | None
    #: When the approvers were emailed about this, and what stopped it if they
    #: were not. A quote can be waiting for approval that nobody was told about,
    #: and the person who sent it should be able to see that.
    approvers_notified_at: datetime | None = None
    notify_error: str | None = None
    #: The folder in the shared library this quote's documents are filed in,
    #: once one has been. ``filing_error`` is what the last failed filing
    #: said — a report that could not be filed on submit lands here rather
    #: than stopping the submission.
    drive_folder: str | None = None
    drive_folder_url: str | None = None
    filing_error: str | None = None
    created_at: datetime
    updated_at: datetime

    items: list[ItemOut]
    reviews: list[ReviewOut]
    comments: list[CommentOut]
    #: The build-up on top of the goods. The goods themselves are not here —
    #: they come from the priced lines, and appear in ``bid.landed.elements``.
    cost_lines: list[CostLineOut] = Field(default_factory=list)
    compliance: list[ComplianceOut] = Field(default_factory=list)
    submission_fields: list[SubmissionFieldOut] = Field(default_factory=list)
    #: Everything derived: the landed cost, the margin ladder, the price the
    #: buyer will read against the principal's, and what is still outstanding.
    #: Filled in by the router from ``app.quoting.bidpack``.
    bid: BidPackOut | None = None
    #: Every round that has ended, oldest first. What a negotiation is argued
    #: over: the prices that were quoted before, beside the ones being quoted
    #: now, with the win probability each round carried.
    revisions: list[RevisionOut] = Field(default_factory=list)

    #: The comparison of the supplier quotes behind this one, when there is one.
    comparison: dict[str, Any] | None = None
    #: Each supplier quote as stored — every field and line — so it can be
    #: opened and corrected. ``comparison`` is what was concluded from them.
    supplier_quotes: list[SupplierQuoteRowOut] = Field(default_factory=list)
    #: The documents people uploaded, and where each was filed. Kept apart from
    #: ``comparison`` because that is a computation and these are files.
    documents: list[QuoteDocumentOut] = Field(default_factory=list)
    #: On an upload's answer only: the files that were not added, and why —
    #: ``{"file_name", "error"}``. Empty on every other read.
    failed: list[dict[str, str]] = Field(default_factory=list)
    #: Every sum on the quote, written out in the order it runs. See
    #: ``app.quoting.calculation``.
    calculation: list[CalcStepOut] = Field(default_factory=list)
    #: Whether the caller may edit, may send it for approval, and may decide.
    may_edit: bool = False
    #: Whether the caller may set the currency — which, unlike everything else,
    #: is not frozen by submitting. It is a label on figures that are already
    #: what they are, and nothing here converts, so it stays correctable for as
    #: long as the quote is the caller's. Told apart from ``may_edit`` because
    #: that one answers about the whole document and goes false the moment a
    #: quote goes up.
    may_set_currency: bool = False
    #: Whether the caller may file more supporting documents. Stays true after
    #: the quote is sent, unlike ``may_edit``. See ``service.may_add_documents``.
    may_add_documents: bool = False
    #: Set once it is priced from a supplier and has lines. ``submit_reason``
    #: says what is missing while it is not, so a form can say why the button is
    #: off instead of only finding out when it is pressed.
    may_submit: bool = False
    submit_reason: str | None = None
    may_approve: bool = False
    approve_reason: str | None = None
    #: Super admin only. A quote carries an approval history that is appended
    #: and never edited, so removing one is not the author's to do.
    may_delete: bool = False

    @field_validator("comparison", mode="before")
    @classmethod
    def _the_analysis_not_the_row(cls, value: Any) -> dict[str, Any] | None:
        """Read from the ORM, ``comparison`` is the whole comparison record.

        What a caller wants from it is what it concluded, so the conversion
        belongs here rather than in each of the several routes that build this
        body — one of which forgot, which is how a saved comparison turned an
        attached quote into a 500.
        """
        if value is None or isinstance(value, dict):
            return value
        analysis = getattr(value, "analysis", None)
        if not analysis:
            return analysis
        # Each offer carries the id a line is picked by. An analysis stored
        # before it did is given it here, found by the row it describes.
        rows = {
            str(q.id): sorted(q.items, key=lambda i: i.position or 0)
            for q in getattr(value, "quotes", None) or []
        }
        groups = []
        for group in analysis.get("groups") or []:
            offers = []
            for offer in group.get("offers") or []:
                if "item_id" not in offer:
                    mine = rows.get(str(offer.get("quote_id")), [])
                    index = next(
                        (
                            n
                            for n, row in enumerate(mine)
                            if row.description == offer.get("description")
                            and (row.part_number or None) == (offer.get("part_number") or None)
                        ),
                        None,
                    )
                    if index is not None:
                        offer = {**offer, "item_id": f"{offer.get('quote_id')}-i{index}"}
                offers.append(offer)
            groups.append({**group, "offers": offers})
        return {**analysis, "groups": groups}


class QuoteSummaryOut(BaseModel):
    """A list row — no items, reviews or comparison."""

    id: uuid.UUID
    reference: str | None
    title: str
    customer_name: str
    status: QuoteStatus
    revision: int
    currency: str
    total: Decimal
    win_probability: Decimal | None
    multiple_supplier_quotes: bool
    created_by_name: str | None
    assigned_to_name: str | None
    open_comments: int
    #: Unresolved compliance rows that ought to stop a submission. On a list of
    #: bids this is the column people scan — a total tells you what a bid is
    #: worth, this tells you whether it can be sent.
    blocking_issues: int = 0
    #: The buyer's own event number, when there is one.
    rfp_number: str | None = None
    #: The deadline the work is actually timed against.
    cf_bcd: datetime | None = None
    #: Super admin only, and the server's answer rather than a role check done
    #: on the screen. Identical for every row of a given caller, but carried per
    #: row so the list asks exactly the question the quote itself does.
    may_delete: bool = False
    created_at: datetime


class QuotableTaskOut(TaskOut):
    """A Proposals row of the caller's, and the quote already raised from it.

    The task itself is the Proposals module's own shape, inherited rather than
    copied: the quoting page shows the same enquiry the proposals page does, and
    two definitions of one row would drift the first time a column is added.

    The quote fields are what this adds. Without them the list offers to raise a
    second quote against an enquiry that already has one, and the person
    choosing has no way of knowing — which is two quotes for somebody
    downstream and an argument for somebody else.
    """

    quote_request_id: uuid.UUID | None = None
    quote_reference: str | None = None
    quote_status: QuoteStatus | None = None
    #: Where it is, in words, for a list that has to be readable at a glance.
    quote_title: str | None = None

    @classmethod
    def of(cls, task: Any, quote: Any | None) -> QuotableTaskOut:
        return cls(
            **TaskOut.from_domain(task).model_dump(),
            quote_request_id=quote.id if quote else None,
            quote_reference=quote.reference if quote else None,
            quote_status=quote.status if quote else None,
            quote_title=quote.title if quote else None,
        )


class QuotableTasksOut(BaseModel):
    """The caller's tasks, and enough context to read an empty list correctly.

    ``in_sharepoint`` is the difference between "you have nothing outstanding"
    and "we cannot see your work at all", which are not the same message.
    """

    email: str
    in_sharepoint: bool
    #: Everything assigned to them, before the scope is applied.
    total: int
    #: Not finished, closed bids included.
    open_count: int
    #: Not finished and the bid has not closed — what can still be quoted for.
    live_count: int
    #: How many already have a quote raised against them.
    quoted_count: int
    tasks: list[QuotableTaskOut]


class TaskQuoteIn(BaseModel):
    """Which of the caller's Proposals tasks to raise a quote for."""

    task_id: str = Field(min_length=1, max_length=120)


class FxQuoteOut(BaseModel):
    """Zoho Books' rate between two currencies, with its working."""

    model_config = ConfigDict(from_attributes=True)

    quote_currency: str
    supplier_currency: str
    #: One unit of the quote's currency in the supplier's — "1 USD = 3.672501
    #: AED" is 3.672501 — the shape of ``fx_rate``, written in unchanged.
    rate: Decimal
    base_currency: str
    quote_in_base: Decimal
    supplier_in_base: Decimal
    effective_date: date | None
    source: str


class CalcStepOut(BaseModel):
    """One line of the working behind a quote's figures."""

    model_config = ConfigDict(from_attributes=True)

    group: str
    label: str
    working: str
    result: Decimal
    currency: str | None


class CurrencyIn(BaseModel):
    """The currency a quote is stated in.

    Its own body, and its own route, because it is the one field allowed to move
    on a quote that is otherwise frozen — and because switching it converts
    every figure at Zoho's rate, which is not a field edit.
    """

    currency: str = Field(min_length=3, max_length=3)

    @field_validator("currency")
    @classmethod
    def _upper(cls, value: str) -> str:
        return value.upper()


class NegotiationIn(BaseModel):
    """What the customer came back with."""

    note: str = Field(min_length=1)


class SupplierChoiceIn(BaseModel):
    """Which supplier's offer this quote is priced from."""

    supplier_quote_id: uuid.UUID
    #: The margin each line keeps, as a share of its selling price: the rate is
    #: the supplier's cost ÷ (1 − this). 0 prices the job at cost, which is a
    #: real answer and a visible one — every rate can be edited line by line
    #: afterwards. Under 100, since a price that is all margin has no cost in
    #: it. Named ``markup_percent`` on the wire for the clients already sending
    #: it; the number is a margin.
    markup_percent: Decimal = Field(default=Decimal(0), ge=0, lt=100)


class LineChoiceIn(BaseModel):
    """Which supplier's row each line is priced from, line by line."""

    #: The comparison's item ids (``"<supplier quote id>-i<n>"``), one per line,
    #: in the order the lines should be.
    picks: list[str] = Field(min_length=1, max_length=500)
    #: The margin, as on :class:`SupplierChoiceIn`.
    markup_percent: Decimal = Field(default=Decimal(0), ge=0, lt=100)


class ReviewIn(BaseModel):
    action: ReviewAction
    #: Required for a rejection or a rework — a refusal that does not say why is
    #: the thing people complain about.
    note: str | None = None
    #: Required when approving a quote with several supplier offers: choosing the
    #: supplier is the decision being approved.
    selected_supplier_quote_id: uuid.UUID | None = None


class TypedSupplierQuotesIn(BaseModel):
    """Supplier quotes typed in rather than uploaded.

    For the offer that arrived as a photograph, a screenshot of a web shop's
    basket, or a price read out over the phone — anything the document reader
    cannot read. The same shape the comparison module takes, so what was typed
    and what was read are compared by one piece of code.
    """

    quotes: list[SupplierQuoteIn] = Field(min_length=1, max_length=12)


# ── the selling & costing report ───────────────────────────────────────
# Computed on read from the quote — see ``app/quoting/report.py`` — and
# rendered three ways from this one shape: the screen, the PDF, the mail.


class FigureOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    amount: Decimal
    #: In the base currency, when the report has a rate. Null otherwise.
    base: Decimal | None


class ReportLineOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    position: int
    part_number: str | None
    description: str
    quantity: Decimal
    unit: str | None
    supplier_amount: Decimal | None
    supplier_currency: str | None
    landed: FigureOut | None
    selling: FigureOut
    margin: FigureOut | None
    #: Of the selling price.
    margin_percent: Decimal | None
    #: Who the line is bought from, when the quote is priced from several.
    supplier: str | None = None


class ReportCostRowOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    label: str
    amount: FigureOut
    is_estimate: bool
    computed: bool


class WalkAwayRungOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    margin_percent: Decimal
    price: FigureOut
    max_discount_percent: Decimal | None


class NegotiationStepOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    discount_percent: Decimal
    total_incl_tax: FigureOut
    selling: FigureOut
    margin: FigureOut
    margin_percent: Decimal | None
    #: comfortable, acceptable, needs_approval or loss — decided from the
    #: walk-away and comfortable margins, never typed.
    status: str


class ReportCustomerOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    name: str
    end_user: str | None
    reference: str | None
    portal: str | None
    place_of_supply: str | None
    valid_from: date | None
    valid_until: date | None


class ReportSupplierOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    name: str | None
    basis: str | None
    route: str | None
    currency: str | None
    quote_number: str | None
    creator: str | None
    #: ``[label, value]`` pairs from the supplier details, bank left out.
    details: list[tuple[str, str]] = Field(default_factory=list)
    #: Labels of what is still blank.
    missing: list[str] = Field(default_factory=list)
    #: The report's line numbers priced from this supplier, when several are.
    lines: list[int] = Field(default_factory=list)


class FiledReportOut(BaseModel):
    """The costing sheet PDF, as filed in the task's folder."""

    file_name: str
    #: The file in the library; the reader's own access decides if it opens.
    web_url: str
    item_id: str
    #: The GUID in the file's eTag: the id Teams wants for a file in a chat.
    attachment_id: str | None = None
    folder_url: str | None = None


class CostingReportOut(BaseModel):
    """The selling & costing report, as the screen draws it and the PDF prints it."""

    model_config = ConfigDict(from_attributes=True)

    reference: str
    title: str
    prepared_on: date
    prepared_by: str | None
    #: From the review trail: who last decided, and who approved. Null until
    #: somebody has.
    reviewed_by: str | None
    approved_by: str | None
    currency: str
    base_currency: str
    base_rate: Decimal | None
    rate_source: str | None

    customer: ReportCustomerOut
    supplier: ReportSupplierOut
    #: Every supplier the lines are priced from, ``supplier`` first. One entry
    #: when a single supplier quoted it.
    suppliers: list[ReportSupplierOut] = Field(default_factory=list)

    quoted_price: FigureOut
    landed_total: FigureOut
    gross_margin: FigureOut
    gross_margin_percent: Decimal | None
    walk_away_margin_percent: Decimal
    comfortable_margin_percent: Decimal
    walk_away_price: FigureOut

    lines: list[ReportLineOut]
    total_quantity: Decimal
    total_supplier_amount: Decimal | None
    supplier_currency: str | None

    cost_rows: list[ReportCostRowOut]

    tax_label: str
    sub_total: FigureOut
    tax_total: FigureOut
    total_incl_tax: FigureOut

    walk_away_ladder: list[WalkAwayRungOut]
    negotiation: list[NegotiationStepOut]

    recommendation: str
    notes: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class CommentIn(BaseModel):
    body: str = Field(min_length=1)
    target_type: CommentTarget = CommentTarget.QUOTE
    #: A field name, a line id, or a supplier quote id.
    target_ref: str | None = Field(default=None, max_length=120)


class AICallOut(BaseModel):
    """One model call made while reading a quote's documents."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    created_at: datetime
    #: The quote it was for, to link to.
    request_id: uuid.UUID
    quote_title: str | None = None
    quote_reference: str | None = None
    #: supplier_quote or document.
    purpose: str
    #: What was read: "Supplier quote · Hamdaz-Wolfvision Quote.pdf".
    label: str | None
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal
    #: False when the answer was unusable and the next provider was asked.
    used: bool
    #: Who uploaded the document.
    user_name: str | None = None


class AIModelTotalOut(BaseModel):
    """One model's share of the period."""

    provider: str
    model: str
    calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal


class AIUsageOut(BaseModel):
    """Model calls made reading quote documents, newest first, and what they
    came to. For super admins: Admin → AI usage."""

    #: The first day counted; null for all time.
    since: date | None = None
    #: True when there were more calls than the list carries; the totals still
    #: count every one.
    truncated: bool = False
    calls: list[AICallOut]
    by_model: list[AIModelTotalOut]
    total_cost_usd: Decimal
    input_tokens: int
    output_tokens: int
    #: Calls Claude answered, which are billed, and calls the free tiers did.
    paid_calls: int
    free_calls: int


# ── the second check ────────────────────────────────────────────────────


class VerificationCheckOut(BaseModel):
    key: str
    label: str
    #: pass, warn, fail, skip.
    status: str
    detail: str


class VerificationFindingOut(BaseModel):
    #: error (a mistake), warn (to check), info (a note).
    severity: str
    title: str
    detail: str
    line: int | None = None
    #: system: our recalculation; ai: the second model's reading.
    source: str = "system"


class VerificationOut(BaseModel):
    """One check of the cost sheet against the supplier quotes, as stored."""

    id: uuid.UUID
    created_at: datetime
    revision: int
    #: ok, check, problem.
    verdict: str
    summary: str
    checks: list[VerificationCheckOut]
    findings: list[VerificationFindingOut]
    #: The cost sheet as it was read: totals and a row per line, money as
    #: decimal strings — see ``verification._figures``.
    figures: dict[str, Any]
    ai_summary: str | None = None
    ai_model: str | None = None
    ai_note: str | None = None
    cost_usd: Decimal
    checked_by: str | None = None
    #: The quote's figures are still the ones checked.
    current: bool
    errors: int
    #: Margin gaps: the margin shown is not the margin on the supplier's
    #: prices, and the cost sheet doesn't say why. Explained on sending.
    gaps: int = 0
    warnings: int
    sent_anyway_by: str | None = None
    sent_anyway_at: datetime | None = None
    emailed_at: datetime | None = None
    emailed_to: str | None = None


class VerificationStateOut(BaseModel):
    latest: VerificationOut | None = None
    #: Whether this person may run the check or email the report.
    may_run: bool
    #: Whether the second model is configured; our recalculation always runs.
    ai_enabled: bool
    ai_model: str


class SubmitIn(BaseModel):
    """Send for approval. ``send_anyway`` acknowledges mistakes the check found;
    ``explanation`` answers its margin gaps, and goes to the approvers."""

    send_anyway: bool = False
    explanation: str | None = Field(default=None, max_length=2000)
