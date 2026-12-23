"""
Emergency Dispatch Exchange -- FastAPI gateway with inbound call handling.

Full call flow:
1. /webhooks/twilio/inbound: Twilio receives call → register with Retell → dial SIP URI
2. Retell's agent handles triage over SIP
3. /webhooks/twilio/post-triage: SIP leg ends → check if a lead matched
4. If matched: dial contractor → /webhooks/twilio/whisper for keypress bridge
5. /webhooks/twilio/contractor-complete: Call ends → settle billing

Run:
    pip install -r requirements.txt
    cp .env.example .env   # fill in real values
    uvicorn main:app --reload
"""

from __future__ import annotations
import os
import sys
import json
import uuid
import logging
import asyncio
from datetime import date
from typing import Optional

sys.path.insert(0, '/app')

from fastapi import FastAPI, HTTPException, Request, Depends, BackgroundTasks, Header
from fastapi.responses import HTMLResponse, FileResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from config import load_config
from auth import AdminAuthValidator, make_admin_dependency
from partner_auth import (
    PartnerTokenService, hash_password, verify_password, bearer_token,
)
from db.session import make_engine, make_session_factory, init_db, get_db_dependency
from db.models import ContractorDB, LeadDB, CallSessionDB, WebhookEventDB
from core.engine import (
    Contractor, LeadRequest, DispatchEngine, Trade, UrgencyLevel, LeadStatus,
    CallSettlement, settle_call, compute_lead_fee, contractor_whisper,
    MIN_BILLABLE_DURATION_SECONDS,
)
from integrations import stripe_onboarding
from integrations.twilio_telephony import (
    make_twilio_client, verify_twilio_signature, twiml_caller_hold, twiml_whisper_and_bridge,
    twiml_bridge_confirmed, twiml_decline_or_timeout, twiml_apology_and_hangup, conference_name_for_lead,
    twiml_safety_escalation, send_lead_notification_sms,
)
from integrations.retell_calls import register_phone_call, RetellApiError
from integrations.retell_security import verify_retell_signature, RetellVerificationError

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("dispatch")

# In production the interactive API docs (/docs, /redoc) and the raw OpenAPI
# schema are turned off so the API surface isn't publicly browsable. The owner
# uses the dedicated /admin console instead; developers can still run the docs
# locally (any non-production APP_ENV).
_PROD = os.getenv("APP_ENV") == "production"
app = FastAPI(
    title="Emergency Dispatch Routing & Settlement Engine",
    version="0.3.0",
    docs_url=None if _PROD else "/docs",
    redoc_url=None if _PROD else "/redoc",
    openapi_url=None if _PROD else "/openapi.json",
)

# ---------------------------------------------------------------------------
# Startup: load config, initialize DB, set up providers and auth.
# ---------------------------------------------------------------------------
_STRICT = _PROD
try:
    cfg = load_config(require_all=_STRICT)
except Exception as e:
    if _STRICT:
        raise
    logger.warning(f"Starting in degraded mode -- {e}")
    cfg = load_config(require_all=False)

db_engine = make_engine(cfg.database_url)
SessionLocal = make_session_factory(db_engine)
init_db(db_engine)
get_db = get_db_dependency(SessionLocal)

if cfg.stripe.secret_key:
    stripe_onboarding.init_stripe(cfg.stripe)

_twilio_client = make_twilio_client(cfg.twilio) if cfg.twilio.account_sid else None

# Contractor (partner) session tokens. Distinct from admin auth: this gates the
# self-service portal, and every route that uses it is scoped to the caller's
# own contractor row -- a contractor can never read another contractor's data
# or any network-wide aggregate through these endpoints.
_partner_tokens = PartnerTokenService(cfg.session_secret)


def require_contractor(
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
) -> ContractorDB:
    """
    Resolve a partner Bearer token to the ContractorDB row it belongs to.
    Raises 401 on a missing/invalid/expired token or an unknown contractor.
    The returned row is the ONLY contractor a partner route may act on.
    """
    token = bearer_token(authorization)
    contractor_id = _partner_tokens.verify(token) if token else None
    if not contractor_id:
        raise HTTPException(status_code=401, detail="Sign in to continue.")
    contractor = db.query(ContractorDB).filter_by(id=contractor_id).first()
    if not contractor or contractor.is_deleted:
        raise HTTPException(status_code=401, detail="Sign in to continue.")
    return contractor


_admin_auth = AdminAuthValidator(cfg.admin_auth_token)
if cfg.admin_auth_token:
    require_admin = make_admin_dependency(_admin_auth)
else:
    # Dev mode: no-op dependency if admin token not set.
    # Must stay a bare callable (like the make_admin_dependency branch above) --
    # the routes below already wrap it with Depends(require_admin). Wrapping it
    # here too produced Depends(Depends(...)), which FastAPI rejects at import.
    async def require_admin():
        logger.warning("Admin endpoints are unprotected (ADMIN_AUTH_TOKEN not set)")
        return None


def _credentials_current(c, today: Optional[date] = None) -> bool:
    """A contractor's credentials are 'current' unless a recorded license or
    insurance expiration date has already passed. Missing dates are treated as
    current (not every trade requires a dated license), so this only ever pulls
    someone once a date you entered has actually lapsed."""
    today = today or date.today()
    for expires in (getattr(c, "license_expires", None), getattr(c, "insurance_expires", None)):
        if expires is not None and expires < today:
            return False
    return True


def _norm_phone(p: Optional[str]) -> str:
    """Last 10 digits of a phone number, for loose duplicate detection. Ignores
    formatting and the US country code so '+1 (346) 555-0199' and '3465550199'
    compare equal. Returns '' when there aren't enough digits to compare."""
    digits = "".join(ch for ch in (p or "") if ch.isdigit())
    return digits[-10:] if len(digits) >= 10 else ""


def _to_e164(p: Optional[str]) -> Optional[str]:
    """Normalize a US phone number to E.164 (+1XXXXXXXXXX) so the warm-transfer
    dialer can reliably reach it -- a bare 10-digit number is ambiguous to the
    SIP/Twilio layer and can fail to dial. Already-+ numbers (any country) and
    anything we can't confidently read are returned stripped but unchanged."""
    if not p:
        return p
    s = p.strip()
    if s.startswith("+"):
        return s  # already E.164
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) == 10:
        return "+1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    return s  # unrecognized shape -- leave as entered rather than mangle it


def _load_engine_from_db(db: Session) -> DispatchEngine:
    # Soft-deleted contractors are never loaded, so they can't be matched.
    rows = db.query(ContractorDB).filter(ContractorDB.is_deleted.isnot(True)).all()
    # How many leads each contractor has already been sent -- used to rotate
    # prospects fairly (fewest-first) so one doesn't take every call.
    lead_counts = dict(
        db.query(LeadDB.contractor_id, func.count(LeadDB.id))
        .filter(LeadDB.contractor_id.isnot(None))
        .group_by(LeadDB.contractor_id).all()
    )
    contractors = [
        Contractor(
            id=r.id, name=r.name, phone_number=r.phone_number, trade=Trade(r.trade),
            coverage_zips=set(r.coverage_zips or []), is_active=r.is_active, base_bid=r.base_bid,
            stripe_customer_id=r.stripe_customer_id or "", reputation_score=r.reputation_score,
            has_valid_billing_mandate=r.has_valid_billing_mandate,
            # An expired license/insurance auto-drops a contractor from matching
            # without an operator having to touch anything -- fold it into the
            # approval flag the engine already gates on.
            approved=bool(r.approved) and _credentials_current(r),
            is_prospect=bool(r.is_prospect),
            free_leads_remaining=r.free_leads_remaining or 0,
            leads_received=int(lead_counts.get(r.id, 0)),
            consecutive_no_answers=r.consecutive_no_answers,
            max_consecutive_no_answers=r.max_consecutive_no_answers,
        )
        for r in rows
    ]
    return DispatchEngine(contractors)


def _require_provider(name: str, configured: bool):
    if not configured:
        raise HTTPException(status_code=503, detail=f"{name} is not configured on this deployment yet.")


class TwiMLResponse(Response):
    """Twilio expects raw XML. A route that just returns a str is JSON-encoded
    by FastAPI (Content-Type: application/json), which Twilio can't parse --
    causing "an application error has occurred". Setting this as the route's
    response_class sends the TwiML string as application/xml instead."""
    media_type = "application/xml"


def _twilio_signature_ok(request: Request, params: dict, signature: str) -> bool:
    """
    Twilio signs the exact public URL it POSTed to. Behind Railway's TLS proxy,
    request.url can surface as http:// or an internal host that won't match the
    https URL Twilio signed. Verify against several candidate forms -- the
    configured public base (PUBLIC_BASE_URL, which is where the webhooks point),
    the raw request URL, and an https-forced variant -- and accept if any match.
    """
    q = ("?" + request.url.query) if request.url.query else ""
    candidates = []
    # Most reliable: the Host header is the exact domain Twilio dialed, and
    # Twilio always uses https -- so https://{host}{path} is the URL it signed,
    # regardless of what PUBLIC_BASE_URL is set to or how the proxy rewrote the
    # scheme/host on the way in.
    host = request.headers.get("host")
    if host:
        candidates.append(f"https://{host}{request.url.path}{q}")
    if cfg.base_url:
        candidates.append(f"{cfg.base_url.rstrip('/')}{request.url.path}{q}")
    raw = str(request.url)
    candidates.append(raw)
    if raw.startswith("http://"):
        candidates.append("https://" + raw[len("http://"):])
    return any(
        verify_twilio_signature(cfg.twilio.auth_token, url, params, signature)
        for url in candidates
    )


def _send_contractor_sms(phone: str, lead_details: dict):
    """Background task: send SMS to contractor notifying them of incoming lead."""
    try:
        twilio_client = make_twilio_client(cfg.twilio)
        send_lead_notification_sms(twilio_client, cfg.twilio.from_number, phone, lead_details)
    except Exception as e:
        logger.error(f"Failed to send contractor SMS to {phone}: {e}")


def _charge_contractor(customer_id: str, payment_method_id: str, amount_cents: int, lead_id: str):
    """Background task: run the Stripe off-session lead-fee charge and log the
    outcome (or the failure) so both test-mode and live charges are observable.
    The Stripe API key (test vs live) decides which environment the charge hits."""
    try:
        result = stripe_onboarding.charge_off_session(customer_id, payment_method_id, amount_cents, lead_id)
        logger.info(f"[stripe] charge for lead {lead_id}: ${amount_cents/100:.2f} -> {result}")
    except Exception as e:
        logger.error(f"[stripe] charge FAILED for lead {lead_id} (${amount_cents/100:.2f}): {e!r}")


async def _dial_next_contractor(lead: LeadDB, session: CallSessionDB, db: Session) -> tuple[bool, str]:
    """
    Attempts to dial the next contractor in the failover queue.
    Returns (success, twiml_response).
    """
    if not lead.failover_queue:
        return False, twiml_apology_and_hangup("Unfortunately, all available contractors in your area are unavailable.")
    
    next_contractor_id = lead.failover_queue.pop(0)
    next_contractor = db.query(ContractorDB).filter_by(id=next_contractor_id).first()
    
    if not next_contractor:
        # Recursively try next if this one was deleted
        db.commit()
        return await _dial_next_contractor(lead, session, db)
    
    twilio_client = make_twilio_client(cfg.twilio)
    try:
        contractor_call = twilio_client.calls.create(
            to=next_contractor.phone_number,
            from_=cfg.twilio.from_number,
            url=f"{cfg.base_url}/webhooks/twilio/whisper?lead_id={lead.id}",
            status_callback=f"{cfg.base_url}/webhooks/twilio/contractor-complete?lead_id={lead.id}",
            status_callback_event=["completed"],
            status_callback_method="POST",
            timeout=15,
        )
        session.contractor_call_sid = contractor_call.sid
        lead.contractor_id = next_contractor_id
        db.commit()
        
        # Send SMS to this contractor too
        asyncio.create_task(
            asyncio.to_thread(
                _send_contractor_sms,
                next_contractor.phone_number,
                {"trade": lead.trade, "zip_code": lead.zip_code, "urgency": lead.urgency, "lead_fee": lead.lead_fee}
            )
        )
        return True, ""  # empty string means "caller stays on hold"
    except Exception as e:
        logger.error(f"Failed to dial failover contractor {next_contractor_id}: {e}")
        db.commit()
        return await _dial_next_contractor(lead, session, db)


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class LeadRequestApi(BaseModel):
    caller_phone: str
    trade: Trade
    zip_code: str = Field(..., min_length=5, max_length=5)
    urgency: UrgencyLevel
    street_address: str
    disclosure_acknowledged: bool = False  # no longer a gate; kept for auditing
    safety_flag_text: str = ""


class NextContractorApi(BaseModel):
    lead_id: str


class ContractorOnboardApi(BaseModel):
    id: str
    name: str
    phone_number: str
    trade: Trade
    coverage_zips: list[str]
    base_bid: float
    reputation_score: float = 4.0
    # Prospect = a local pro added without signing up: no Stripe card, matched
    # only as a fallback, gets a limited number of FREE connected leads, never
    # charged. When True, base_bid is ignored (prospects don't bid) and no
    # Stripe customer / card-setup link is created.
    is_prospect: bool = False
    free_leads: int = 2  # free connected leads granted to a new prospect
    # Credentials the operator verified before adding this contractor.
    license_number: Optional[str] = None
    license_state: Optional[str] = None
    license_expires: Optional[date] = None
    insurance_carrier: Optional[str] = None
    insurance_policy: Optional[str] = None
    insurance_expires: Optional[date] = None
    # Operator attestations (see ContractorDB). For a prospect, license_verified
    # should mean "I confirmed it active on the state board's public search".
    license_verified: bool = False
    insurance_verified: bool = False


class ContractorAdminUpdateApi(BaseModel):
    """Owner-only edits to a contractor. All fields optional -- only what's sent
    is changed."""
    is_active: Optional[bool] = None
    base_bid: Optional[float] = None
    # Change the contractor's handle/ID (the primary key). When set and different
    # from the current id, the row is re-keyed and any lead history is re-pointed.
    new_id: Optional[str] = None
    # Core profile edits (fix a mistyped phone, add/adjust coverage ZIPs, correct
    # the name or trade). For a prospect, free_leads_remaining can be topped up.
    name: Optional[str] = None
    phone_number: Optional[str] = None
    trade: Optional[Trade] = None
    coverage_zips: Optional[list[str]] = None
    reputation_score: Optional[float] = None
    free_leads_remaining: Optional[int] = None
    # Vetting: flip `approved` to True once you've verified their license and
    # insurance. An unapproved contractor is never matched to a caller.
    approved: Optional[bool] = None
    license_number: Optional[str] = None
    license_state: Optional[str] = None
    license_expires: Optional[date] = None
    insurance_carrier: Optional[str] = None
    insurance_policy: Optional[str] = None
    insurance_expires: Optional[date] = None
    # Flip these as you confirm a prospect's credentials after the fact (e.g.
    # once they send an insurance certificate).
    license_verified: Optional[bool] = None
    insurance_verified: Optional[bool] = None


# --- Partner (contractor self-service) schemas ---

class PartnerSignupApi(BaseModel):
    business_name: str = Field(..., min_length=1)
    owner_name: str = Field("", max_length=120)
    email: str = Field(..., min_length=3)
    password: str = Field(..., min_length=8)
    phone_number: str = Field(..., min_length=7)
    trade: Trade
    coverage_zips: list[str] = Field(default_factory=list)
    base_bid: float = Field(65.0, ge=0)
    sms_opt_in: bool = True


class PartnerLoginApi(BaseModel):
    email: str
    password: str


class PartnerProfileUpdateApi(BaseModel):
    """Every field optional -- a contractor edits only what they change. All
    changes apply to the authenticated contractor only. Email (the login
    identity) is intentionally not editable here."""
    business_name: Optional[str] = Field(None, min_length=1)
    owner_name: Optional[str] = None
    phone_number: Optional[str] = None
    trade: Optional[Trade] = None
    coverage_zips: Optional[list[str]] = None
    base_bid: Optional[float] = Field(None, ge=0)
    is_active: Optional[bool] = None  # the on-call switch
    sms_opt_in: Optional[bool] = None


# ---------------------------------------------------------------------------
# INBOUND CALL FLOW
# ---------------------------------------------------------------------------

@app.post("/webhooks/twilio/inbound", response_class=TwiMLResponse)
async def twilio_inbound_call(request: Request, db: Session = Depends(get_db)):
    """
    Twilio webhook for inbound calls. Immediately registers the call with
    Retell to get a SIP URI, returns TwiML that dials that URI.
    
    Expected Twilio config on your phone number's Voice Configuration:
      Webhook URL: POST https://<PUBLIC_BASE_URL>/webhooks/twilio/inbound
    """
    _require_provider("Twilio", bool(cfg.twilio.auth_token))
    _require_provider("Retell", bool(cfg.retell.api_key and cfg.retell.agent_id and cfg.retell.sip_domain))
    
    form = await request.form()
    params = dict(form)
    signature = request.headers.get("x-twilio-signature", "")

    if not _twilio_signature_ok(request, params, signature):
        raise HTTPException(status_code=401, detail="Invalid Twilio signature.")

    twilio_call_sid = params.get("CallSid")
    caller_phone = params.get("From", "")

    try:
        registered = register_phone_call(
            api_key=cfg.retell.api_key,
            agent_id=cfg.retell.agent_id,
            from_number=caller_phone,
            to_number=params.get("To", cfg.twilio.from_number),
            sip_domain=cfg.retell.sip_domain,
            direction="inbound",
            metadata={"twilio_call_sid": twilio_call_sid},
        )
    except RetellApiError as e:
        logger.error(f"Failed to register call with Retell: {e}")
        from twilio.twiml.voice_response import VoiceResponse
        vr = VoiceResponse()
        vr.say("We're experiencing technical difficulties. Please try again later.")
        vr.hangup()
        return str(vr)

    session = CallSessionDB(twilio_call_sid=twilio_call_sid, retell_call_id=registered.call_id, caller_phone=caller_phone)
    db.add(session)
    db.commit()

    from twilio.twiml.voice_response import VoiceResponse, Dial
    vr = VoiceResponse()
    vr.say("Thanks for calling Dialpatch. We're connecting you with an AI agent to help with your emergency. Please stand by.")
    dial = Dial(action=f"{cfg.base_url}/webhooks/twilio/post-triage?twilio_call_sid={twilio_call_sid}")
    dial.sip(registered.sip_uri)
    vr.append(dial)
    return str(vr)


@app.post("/webhooks/twilio/post-triage", response_class=TwiMLResponse)
async def twilio_post_triage(request: Request, bg_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """
    Fires once Retell's SIP leg (triage) ends. Checks if a lead was matched;
    if so, dials the contractor and sends them an SMS alert. If not, apologizes.
    """
    _require_provider("Twilio", bool(cfg.twilio.auth_token))
    
    form = await request.form()
    params = dict(form)
    signature = request.headers.get("x-twilio-signature", "")

    if not _twilio_signature_ok(request, params, signature):
        raise HTTPException(status_code=401, detail="Invalid Twilio signature.")

    twilio_call_sid = request.query_params.get("twilio_call_sid")
    session = db.query(CallSessionDB).filter_by(twilio_call_sid=twilio_call_sid).first()
    
    if not session:
        from twilio.twiml.voice_response import VoiceResponse
        vr = VoiceResponse()
        vr.say("We encountered an error. Goodbye.")
        vr.hangup()
        return str(vr)

    dial_status = params.get("DialCallStatus", "")
    if dial_status != "completed":
        logger.warning(f"SIP dial to Retell failed: {dial_status}")
        from twilio.twiml.voice_response import VoiceResponse
        vr = VoiceResponse()
        vr.say("We're experiencing technical difficulties. Please try again later.")
        vr.hangup()
        return str(vr)

    lead = db.query(LeadDB).filter_by(id=session.lead_id).first() if session.lead_id else None
    
    if not lead or lead.status != LeadStatus.MATCHED.value:
        from twilio.twiml.voice_response import VoiceResponse
        vr = VoiceResponse()
        vr.say("Unfortunately, we don't have an available contractor for your area right now. We recommend searching online or calling 911 if this is urgent.")
        vr.hangup()
        return str(vr)

    contractor = db.query(ContractorDB).filter_by(id=lead.contractor_id).first()
    if not contractor:
        from twilio.twiml.voice_response import VoiceResponse
        vr = VoiceResponse()
        vr.say("We're experiencing technical difficulties. Please try again later.")
        vr.hangup()
        return str(vr)

    twilio_client = make_twilio_client(cfg.twilio)
    try:
        contractor_call = twilio_client.calls.create(
            to=contractor.phone_number,
            from_=cfg.twilio.from_number,
            url=f"{cfg.base_url}/webhooks/twilio/whisper?lead_id={lead.id}",
            status_callback=f"{cfg.base_url}/webhooks/twilio/contractor-complete?lead_id={lead.id}",
            status_callback_event=["completed"],
            status_callback_method="POST",
            timeout=15,
        )
        session.contractor_call_sid = contractor_call.sid
        db.commit()
        
        # Send SMS notification to contractor
        bg_tasks.add_task(
            _send_contractor_sms,
            contractor.phone_number,
            {"trade": lead.trade, "zip_code": lead.zip_code, "urgency": lead.urgency, "lead_fee": lead.lead_fee}
        )
    except Exception as e:
        logger.error(f"Failed to dial contractor: {e}")
        from twilio.twiml.voice_response import VoiceResponse
        vr = VoiceResponse()
        vr.say("We're connecting you now. Please stay on the line.")
        vr.hangup()
        return str(vr)

    return twiml_caller_hold(lead.id, hold_music_url="")


@app.post("/webhooks/twilio/whisper", response_class=TwiMLResponse)
async def twilio_whisper(request: Request, db: Session = Depends(get_db)):
    """
    Played to the contractor once they answer. Whispers the job details and
    asks them to press 1 to accept. Returned as the TwiML URL for the
    outbound contractor call from /webhooks/twilio/post-triage.
    """
    _require_provider("Twilio", bool(cfg.twilio.auth_token))
    
    form = await request.form()
    params = dict(form)
    signature = request.headers.get("x-twilio-signature", "")

    if not _twilio_signature_ok(request, params, signature):
        raise HTTPException(status_code=401, detail="Invalid Twilio signature.")

    lead_id = request.query_params.get("lead_id")
    lead = db.query(LeadDB).filter_by(id=lead_id).first()
    
    if not lead:
        return twiml_decline_or_timeout()

    return twiml_whisper_and_bridge(
        lead.id,
        lead.whisper_text or f"Emergency {lead.trade} lead in {lead.zip_code}. Urgency: {lead.urgency}. Lead fee: ${lead.lead_fee:.2f}. Press 1 to connect.",
        f"{cfg.base_url}/webhooks/twilio/gather-bridge?lead_id={lead_id}",
    )


@app.post("/webhooks/twilio/gather-bridge", response_class=TwiMLResponse)
async def twilio_gather_bridge(request: Request, db: Session = Depends(get_db)):
    """
    Handles the contractor's DTMF keypress (1 = accept, anything else = decline).
    If accepted, bridges both legs into a conference.
    If declined, triggers failover to next contractor in queue.
    """
    _require_provider("Twilio", bool(cfg.twilio.auth_token))
    
    form = await request.form()
    params = dict(form)
    signature = request.headers.get("x-twilio-signature", "")

    if not _twilio_signature_ok(request, params, signature):
        raise HTTPException(status_code=401, detail="Invalid Twilio signature.")

    lead_id = request.query_params.get("lead_id")
    digit_pressed = params.get("Digits", "")
    lead = db.query(LeadDB).filter_by(id=lead_id).first()
    
    if not lead:
        return twiml_decline_or_timeout()

    if digit_pressed == "1":
        # Contractor accepted - bridge
        lead.status = LeadStatus.BRIDGED.value
        db.commit()
        return twiml_bridge_confirmed(lead.id)
    
    # Contractor declined - try failover
    logger.info(f"Contractor {lead.contractor_id} declined lead {lead_id}. Attempting failover...")
    
    # Find the call session for this lead
    session = db.query(CallSessionDB).filter_by(lead_id=lead_id).first()
    if not session:
        return twiml_decline_or_timeout()
    
    if not lead.failover_queue:
        # No more contractors
        from twilio.twiml.voice_response import VoiceResponse
        vr = VoiceResponse()
        vr.say("Unfortunately, we don't have any more available contractors. We recommend searching online or calling 911 if this is urgent.")
        vr.hangup()
        return str(vr)
    
    next_contractor_id = lead.failover_queue.pop(0)
    next_contractor = db.query(ContractorDB).filter_by(id=next_contractor_id).first()
    
    if not next_contractor:
        db.commit()
        # Recursively try next if this one was deleted
        return twiml_decline_or_timeout()
    
    twilio_client = make_twilio_client(cfg.twilio)
    try:
        contractor_call = twilio_client.calls.create(
            to=next_contractor.phone_number,
            from_=cfg.twilio.from_number,
            url=f"{cfg.base_url}/webhooks/twilio/whisper?lead_id={lead.id}",
            status_callback=f"{cfg.base_url}/webhooks/twilio/contractor-complete?lead_id={lead.id}",
            status_callback_event=["completed"],
            status_callback_method="POST",
            timeout=15,
        )
        session.contractor_call_sid = contractor_call.sid
        lead.contractor_id = next_contractor_id
        db.commit()
        
        logger.info(f"Failover: dialing contractor {next_contractor_id} for lead {lead_id}")
        return twiml_caller_hold(lead.id, hold_music_url="")
    except Exception as e:
        logger.error(f"Failover failed to dial contractor {next_contractor_id}: {e}")
        db.commit()
        from twilio.twiml.voice_response import VoiceResponse
        vr = VoiceResponse()
        vr.say("We're having trouble reaching contractors. Please try again later.")
        vr.hangup()
        return str(vr)


@app.post("/webhooks/twilio/contractor-complete")
async def twilio_contractor_complete(request: Request, bg_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """
    Fires when the contractor's call ends. Settles billing based on the
    combined duration of both the triage (Retell SIP) leg and the bridged
    conversation leg.
    
    Triggered by status_callback in /webhooks/twilio/post-triage.
    """
    _require_provider("Twilio", bool(cfg.twilio.auth_token))
    
    form = await request.form()
    params = dict(form)
    signature = request.headers.get("x-twilio-signature", "")

    if not _twilio_signature_ok(request, params, signature):
        raise HTTPException(status_code=401, detail="Invalid Twilio signature.")

    lead_id = request.query_params.get("lead_id")
    lead = db.query(LeadDB).filter_by(id=lead_id).first()
    
    if not lead or not lead.contractor_id:
        return {"status": "error", "reason": "Lead or contractor not found."}

    event_id = f"twilio:{params.get('CallSid')}:completed"
    if db.query(WebhookEventDB).filter_by(id=event_id).first():
        return {"status": "duplicate_ignored"}
    db.add(WebhookEventDB(id=event_id, provider="twilio"))

    duration = int(params.get("CallDuration", 0) or 0)
    settlement = CallSettlement(lead_id=lead.id, contractor_id=lead.contractor_id,
                                 call_duration_seconds=duration, call_status="completed")
    
    contractor = db.query(ContractorDB).filter_by(id=lead.contractor_id).first()

    def charge_fn(amount_cents: int):
        if not contractor or not contractor.has_valid_billing_mandate:
            logger.error(f"Refusing to charge contractor {lead.contractor_id}: no valid billing mandate.")
            return
        if not (contractor.stripe_customer_id and contractor.stripe_payment_method_id):
            logger.error(
                f"Refusing to charge contractor {lead.contractor_id}: "
                f"no Stripe customer/payment method on file."
            )
            return
        # Charge whether the Stripe keys are test or live -- the key itself
        # decides the environment. In test mode this makes a real TEST charge
        # (a payment lands in the Stripe test dashboard), so the money-moving
        # code path is exercised and verified BEFORE it ever runs on live keys.
        mode = "LIVE" if cfg.stripe.is_live else "TEST"
        logger.info(f"[{mode}] Charging ${amount_cents/100:.2f} to contractor {lead.contractor_id}")
        bg_tasks.add_task(
            _charge_contractor,
            contractor.stripe_customer_id, contractor.stripe_payment_method_id,
            amount_cents, lead.id,
        )

    outcome = settle_call(settlement, lead.lead_fee or 0.0, charge_fn)
    lead.call_duration_seconds = duration
    lead.call_status = "completed"
    lead.billed = outcome.charged
    lead.billed_amount_cents = outcome.amount_cents
    if outcome.charged:
        lead.status = LeadStatus.BILLED.value
    db.commit()

    return {"status": "settlement_processed" if outcome.charged else "not_billed", "reason": outcome.reason}


# ---------------------------------------------------------------------------
# DISPATCH MATCHING (called by Retell's function/tool during triage)
# ---------------------------------------------------------------------------

@app.post("/api/v1/dispatch/match")
async def match_lead(request: Request, lead: LeadRequestApi, bg_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Called by Retell's tool/function once triage slots are filled."""
    if cfg.retell.api_key:
        raw = await request.body()
        sig = request.headers.get("x-retell-signature", "")
        try:
            if not verify_retell_signature(raw, sig, cfg.retell.api_key):
                raise HTTPException(status_code=401, detail="Invalid Retell signature.")
        except RetellVerificationError as e:
            raise HTTPException(status_code=401, detail=str(e))

    live_engine = _load_engine_from_db(db)
    domain_lead = LeadRequest(
        caller_phone=lead.caller_phone, trade=lead.trade, zip_code=lead.zip_code,
        urgency=lead.urgency, street_address=lead.street_address,
        disclosure_acknowledged=lead.disclosure_acknowledged,
    )
    result = live_engine.match(domain_lead, safety_flag_text=lead.safety_flag_text)

    lead_row = LeadDB(
        id=result.lead_id, caller_phone=lead.caller_phone, trade=lead.trade.value,
        zip_code=lead.zip_code, urgency=lead.urgency.value, street_address=lead.street_address,
        status=result.status.value, disclosure_acknowledged=lead.disclosure_acknowledged,
        safety_flag_text=lead.safety_flag_text,
        contractor_id=result.contractor.id if result.contractor else None,
        lead_fee=result.lead_fee,
        whisper_text=result.whisper_message,
        failover_queue=[c.id for c in result.candidate_queue] if result.candidate_queue else [],
    )
    db.add(lead_row)
    db.commit()

    if result.status == LeadStatus.FLAGGED_SAFETY:
        return {"status": "safety_escalation", "message": "Please hang up and call 911 immediately."}
    if result.status == LeadStatus.NO_MATCH:
        near = _near_miss_contractors(db, lead.trade.value, lead.zip_code)
        if near:
            logger.warning(
                f"[near-miss] no_match lead {result.lead_id} ({lead.trade.value} ZIP {lead.zip_code}, "
                f"{lead.urgency.value}) -- {len(near)} contractor(s) cover it but aren't matchable: "
                + "; ".join(f"{c.name} ({', '.join(reasons)})" for c, reasons in near)
            )
        raise HTTPException(status_code=404, detail=result.reason)

    # Text the matched contractor the lead details (best-effort, in the
    # background). Requires the Twilio number's messaging to be verified
    # (toll-free A2P); if it isn't, this logs and is otherwise harmless.
    if cfg.twilio.account_sid and result.contractor:
        bg_tasks.add_task(
            _send_contractor_sms,
            result.contractor.phone_number,
            {"trade": lead.trade.value, "zip_code": lead.zip_code,
             "urgency": lead.urgency.value, "lead_fee": result.lead_fee},
        )

    return {
        "status": "match_found",
        "lead_id": result.lead_id,
        "contractor_name": result.contractor.name,
        "contractor_phone": result.contractor.phone_number,
        "whisper_message": result.whisper_message,
    }


def _contractor_eligible(c: ContractorDB) -> bool:
    """Same eligibility gate the engine applies -- used to skip contractors in
    the failover queue who've since gone off-call or lost their mandate. Covers
    both registered contractors and prospects (fallback supply with free leads)."""
    if c.is_deleted or not c.is_active \
            or (c.consecutive_no_answers or 0) >= (c.max_consecutive_no_answers or 3):
        return False
    if c.is_prospect:
        return (c.free_leads_remaining or 0) > 0
    return bool(c.approved and _credentials_current(c) and c.has_valid_billing_mandate)


def _near_miss_contractors(db: Session, trade: str, zip_code: str):
    """Contractors that DO cover this trade + ZIP but couldn't be matched because
    they haven't finished onboarding -- the 'we had the supply and still lost the
    job' case. Returns [(ContractorDB, [reasons])]. Empty means no recoverable
    supply existed (genuinely uncovered area)."""
    rows = (db.query(ContractorDB)
            .filter(ContractorDB.is_deleted.isnot(True), ContractorDB.trade == trade)
            .all())
    out = []
    for c in rows:
        if zip_code not in (c.coverage_zips or []):
            continue
        # Prospects are matched as a fallback WITHOUT a card, so one covering this
        # ZIP means the job is not actually lost -- the next call connects to them.
        # Flagging a prospect as "no card on file / finish onboarding" is wrong,
        # so they never count as a near-miss.
        if c.is_prospect:
            continue
        reasons = []
        if not c.approved:
            reasons.append("not approved")
        if not c.has_valid_billing_mandate:
            reasons.append("no card on file")
        if not c.is_active:
            reasons.append("off-call")
        if reasons:
            out.append((c, reasons))
    return out


@app.post("/api/v1/dispatch/next-contractor")
async def next_contractor(request: Request, body: NextContractorApi,
                          bg_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """
    Called by the Retell agent when a transfer fails / the contractor didn't
    answer. Rolls the lead to the NEXT-highest bidder in the stored failover
    queue and returns their number + whisper. Returns 404 when the queue is
    exhausted so the agent can read the no-availability line.
    """
    if cfg.retell.api_key:
        raw = await request.body()
        sig = request.headers.get("x-retell-signature", "")
        try:
            if not verify_retell_signature(raw, sig, cfg.retell.api_key):
                raise HTTPException(status_code=401, detail="Invalid Retell signature.")
        except RetellVerificationError as e:
            raise HTTPException(status_code=401, detail=str(e))

    lead = db.query(LeadDB).filter_by(id=body.lead_id).first()
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found.")

    # The contractor we were just on didn't answer -- count it against them
    # (and auto-pause them if they've now missed too many in a row).
    prev = db.query(ContractorDB).filter_by(id=lead.contractor_id).first() if lead.contractor_id else None
    if prev:
        prev.consecutive_no_answers = (prev.consecutive_no_answers or 0) + 1
        if prev.consecutive_no_answers >= (prev.max_consecutive_no_answers or 3):
            prev.is_active = False

    # Pop the next still-eligible contractor off the ranked (highest-bid-first)
    # failover queue.
    queue = list(lead.failover_queue or [])
    next_contractor_row = None
    while queue:
        cand = db.query(ContractorDB).filter_by(id=queue.pop(0)).first()
        if cand and _contractor_eligible(cand):
            next_contractor_row = cand
            break
    lead.failover_queue = queue  # persist what's left

    if not next_contractor_row:
        lead.status = LeadStatus.FAILED_ALL_CONTRACTORS.value
        db.commit()
        raise HTTPException(status_code=404, detail="No more available contractors for this lead.")

    fee = compute_lead_fee(next_contractor_row.base_bid)
    whisper = contractor_whisper(lead.trade, lead.zip_code, lead.urgency, fee)
    lead.contractor_id = next_contractor_row.id
    lead.lead_fee = fee
    lead.whisper_text = whisper
    db.commit()

    if cfg.twilio.account_sid:
        bg_tasks.add_task(
            _send_contractor_sms,
            next_contractor_row.phone_number,
            {"trade": lead.trade, "zip_code": lead.zip_code,
             "urgency": lead.urgency, "lead_fee": fee},
        )

    return {
        "status": "match_found",
        "lead_id": lead.id,
        "contractor_name": next_contractor_row.name,
        "contractor_phone": next_contractor_row.phone_number,
        "whisper_message": whisper,
    }


@app.post("/webhooks/retell/call")
async def retell_call_webhook(request: Request, bg_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """
    Retell posts here on call lifecycle events. Under the SIP-trunk architecture
    Retell owns the call end-to-end (inbound + warm transfer to the contractor),
    so this -- not a Twilio status callback -- is where billing settles once a
    transferred call ends with enough talk time.

    Configure this URL as the agent's/workspace's webhook in Retell.

    Known follow-up: duration here is the whole Retell call (triage + transfer),
    so a long triage on a call the contractor never actually joined could still
    cross the threshold. Tighten to "bill only on a successful transfer" once we
    can read transfer status from Retell's payload.
    """
    raw = await request.body()
    if cfg.retell.api_key:
        sig = request.headers.get("x-retell-signature", "")
        try:
            if not verify_retell_signature(raw, sig, cfg.retell.api_key):
                raise HTTPException(status_code=401, detail="Invalid Retell signature.")
        except RetellVerificationError as e:
            raise HTTPException(status_code=401, detail=str(e))

    try:
        payload = json.loads(raw or b"{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")

    event = payload.get("event")
    call = payload.get("call", {}) or {}
    # DIAGNOSTIC: surface exactly what Retell sends so we can see why a call
    # doesn't settle (which branch/linkage fails). Logs keys only, not the
    # transcript/PII payload. Safe to keep -- no secrets, no card data.
    logger.info(
        f"[retell-webhook] event={event!r} call_id={call.get('call_id')!r} "
        f"call_keys={sorted(call.keys())}"
    )
    if event != "call_ended":
        return {"status": "ignored", "event": event}

    call_id = call.get("call_id", "")
    dedupe_id = f"retell:{call_id}:ended"
    if call_id and db.query(WebhookEventDB).filter_by(id=dedupe_id).first():
        return {"status": "duplicate_ignored"}

    # Total call duration in seconds (Retell gives ms, or start/end timestamps).
    duration_ms = call.get("duration_ms")
    if duration_ms is None:
        start, end = call.get("start_timestamp"), call.get("end_timestamp")
        duration_ms = (end - start) if (start and end) else 0
    duration = int((duration_ms or 0) / 1000)

    # Link the call to its lead. Prefer the exact lead_id the agent stored as a
    # dynamic variable (match_and_transfer_contractor -> Store Fields -> lead_id)
    # -- reliable, and means billing works WITHOUT wiring caller_phone to
    # {{from_number}}. Fall back to the caller's number if lead_id isn't present.
    #
    # IMPORTANT: variables COLLECTED mid-call via Retell "Store Fields as
    # Variables" arrive in `collected_dynamic_variables`. The older field
    # `retell_llm_dynamic_variables` only carries call-START variables (SIP
    # headers like diversion / twilio-callsid), so lead_id is NOT there.
    # Check the collected bucket first, then the start bucket, then metadata.
    collected = call.get("collected_dynamic_variables", {}) or {}
    dynvars = call.get("retell_llm_dynamic_variables", {}) or {}
    metadata = call.get("metadata", {}) or {}
    lead_id = (
        collected.get("lead_id")
        or dynvars.get("lead_id")
        or metadata.get("lead_id")
    )
    caller = call.get("from_number", "")
    logger.info(
        f"[retell-webhook] linkage: collected_keys={sorted(collected.keys())} "
        f"dynvar_keys={sorted(dynvars.keys())} "
        f"lead_id={lead_id!r} from_number={caller!r} duration={duration}s"
    )
    lead = None
    if lead_id:
        cand = db.query(LeadDB).filter_by(id=lead_id).first()
        if cand and cand.contractor_id and not cand.billed:
            lead = cand
    if not lead and caller:
        # Fallback: match the caller's number, tolerating formatting differences
        # (spaces, dashes, parens) by comparing digits only.
        caller_digits = "".join(ch for ch in caller if ch.isdigit())
        recent = (
            db.query(LeadDB)
            .filter(LeadDB.contractor_id.isnot(None),
                    LeadDB.billed == False)  # noqa: E712
            .order_by(LeadDB.created_at.desc())
            .limit(50)
            .all()
        )
        for cand in recent:
            cand_digits = "".join(ch for ch in (cand.caller_phone or "") if ch.isdigit())
            if cand_digits and cand_digits == caller_digits:
                lead = cand
                break
    if not lead:
        logger.warning(
            f"[retell-webhook] NO MATCHING LEAD (lead_id={lead_id!r}, caller={caller!r}). "
            f"Nothing billed."
        )
        return {"status": "no_matching_lead"}
    logger.info(f"[retell-webhook] linked to lead={lead.id} status={lead.status} fee={lead.lead_fee}")

    if call_id:
        db.add(WebhookEventDB(id=dedupe_id, provider="retell"))

    contractor = db.query(ContractorDB).filter_by(id=lead.contractor_id).first()

    # Prospects get a FREE connected lead -- never charged. If the call actually
    # connected (completed + over the billable threshold), spend one of their
    # free leads; the whisper already invited them to sign up for more.
    if contractor and contractor.is_prospect:
        connected = duration >= MIN_BILLABLE_DURATION_SECONDS
        lead.call_duration_seconds = duration
        lead.call_status = "completed"
        lead.lead_fee = 0.0
        lead.billed = False
        lead.billed_amount_cents = 0
        if connected and (contractor.free_leads_remaining or 0) > 0:
            contractor.free_leads_remaining = (contractor.free_leads_remaining or 0) - 1
            lead.status = LeadStatus.CONNECTED_FREE.value
        db.commit()
        logger.info(
            f"[retell-webhook] prospect free lead: contractor={contractor.id} "
            f"connected={connected} free_leads_remaining={contractor.free_leads_remaining}"
        )
        return {"status": "prospect_free_lead", "connected": connected,
                "free_leads_remaining": contractor.free_leads_remaining}

    def charge_fn(amount_cents: int):
        if not contractor or not contractor.has_valid_billing_mandate:
            logger.error(f"Refusing to charge contractor {lead.contractor_id}: no valid billing mandate.")
            return
        if not (contractor.stripe_customer_id and contractor.stripe_payment_method_id):
            logger.error(
                f"Refusing to charge contractor {lead.contractor_id}: "
                f"no Stripe customer/payment method on file."
            )
            return
        # Charge whether the Stripe keys are test or live -- the key itself
        # decides the environment. In test mode this makes a real TEST charge
        # (a payment lands in the Stripe test dashboard), so the money-moving
        # code path is exercised and verified BEFORE it ever runs on live keys.
        mode = "LIVE" if cfg.stripe.is_live else "TEST"
        logger.info(f"[{mode}] Charging ${amount_cents/100:.2f} to contractor {lead.contractor_id}")
        bg_tasks.add_task(
            _charge_contractor,
            contractor.stripe_customer_id, contractor.stripe_payment_method_id,
            amount_cents, lead.id,
        )

    settlement = CallSettlement(lead_id=lead.id, contractor_id=lead.contractor_id,
                                 call_duration_seconds=duration, call_status="completed")
    outcome = settle_call(settlement, lead.lead_fee or 0.0, charge_fn)
    lead.call_duration_seconds = duration
    lead.call_status = "completed"
    lead.billed = outcome.charged
    lead.billed_amount_cents = outcome.amount_cents
    if outcome.charged:
        lead.status = LeadStatus.BILLED.value
    db.commit()

    logger.info(
        f"[retell-webhook] settlement: charged={outcome.charged} "
        f"amount_cents={outcome.amount_cents} reason={outcome.reason!r}"
    )
    return {"status": "settlement_processed" if outcome.charged else "not_billed", "reason": outcome.reason}


# ---------------------------------------------------------------------------
# PARTNER PORTAL (contractor self-service)
#
# Boundary rule for this whole section: signup/login are public; every other
# route depends on require_contractor and touches ONLY that contractor's own
# row. No endpoint here returns another contractor's data or any network-wide
# aggregate -- those live under /api/v1/admin/* behind admin auth.
# ---------------------------------------------------------------------------

def _contractor_profile(c: ContractorDB) -> dict:
    """The contractor's own account view. Deliberately excludes anything about
    the wider marketplace. `stripe_payment_method_id` is an opaque Stripe token,
    never card data."""
    return {
        "id": c.id,
        "business_name": c.name,
        "owner_name": c.owner_name or "",
        "owner_email": c.email,
        "trade": c.trade,
        "phone_number": c.phone_number,
        "coverage_zips": c.coverage_zips or [],
        "base_bid": c.base_bid,
        "on_call": c.is_active,
        "sms_opt_in": bool(c.sms_opt_in),
        "reputation_score": c.reputation_score,
        "billing_active": c.has_valid_billing_mandate,
        # Vetting status, so the portal can tell a new signup they're under
        # review and won't be matched to callers until an operator approves them.
        # (Contractors start unapproved; admin-onboarded ones start approved.)
        "approved": bool(c.approved),
    }


@app.post("/api/v1/partner/signup")
async def partner_signup(body: PartnerSignupApi, db: Session = Depends(get_db)):
    """Public. Creates a contractor account with login credentials, and (if
    Stripe is configured) a hosted checkout link to add a card on file. Returns
    a session token so the new partner is signed in immediately."""
    email = body.email.strip().lower()
    if db.query(ContractorDB).filter_by(email=email).first():
        raise HTTPException(status_code=409, detail="An account with this email already exists.")

    contractor_id = f"ct_{uuid.uuid4().hex[:12]}"
    stripe_customer_id = None
    if cfg.stripe.secret_key:
        stripe_customer_id = stripe_onboarding.create_or_get_stripe_customer(
            contractor_id, body.business_name, body.phone_number
        )

    row = ContractorDB(
        id=contractor_id,
        name=body.business_name.strip(),
        phone_number=_to_e164(body.phone_number),
        trade=body.trade.value,
        coverage_zips=[z.strip() for z in body.coverage_zips if z.strip()],
        is_active=False,  # off-call until they finish setup and choose to go live
        base_bid=body.base_bid,
        email=email,
        owner_name=body.owner_name.strip() or None,
        password_hash=hash_password(body.password),
        sms_opt_in=body.sms_opt_in,
        stripe_customer_id=stripe_customer_id,
        has_valid_billing_mandate=False,
        reputation_score=4.0,
    )
    db.add(row)
    db.commit()

    checkout_url = None
    if cfg.stripe.secret_key:
        link = stripe_onboarding.create_onboarding_checkout_session(
            contractor_id=contractor_id,
            stripe_customer_id=stripe_customer_id,
            success_url=f"{cfg.base_url}/onboarding/success?contractor_id={contractor_id}",
            cancel_url=f"{cfg.base_url}/onboarding/cancelled?contractor_id={contractor_id}",
        )
        checkout_url = link.checkout_url

    return {
        "token": _partner_tokens.issue(contractor_id),
        "contractor": _contractor_profile(row),
        "checkout_url": checkout_url,
    }


@app.post("/api/v1/partner/login")
async def partner_login(body: PartnerLoginApi, db: Session = Depends(get_db)):
    """Public. Returns a session token on valid credentials."""
    email = body.email.strip().lower()
    contractor = db.query(ContractorDB).filter_by(email=email).first()
    # One generic error for unknown-email and wrong-password so the endpoint
    # can't be used to enumerate which emails have accounts.
    if not contractor or not verify_password(body.password, contractor.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    return {
        "token": _partner_tokens.issue(contractor.id),
        "contractor": _contractor_profile(contractor),
    }


@app.get("/api/v1/partner/me")
async def partner_me(me: ContractorDB = Depends(require_contractor)):
    return _contractor_profile(me)


@app.patch("/api/v1/partner/me")
async def partner_update_me(
    body: PartnerProfileUpdateApi,
    me: ContractorDB = Depends(require_contractor),
    db: Session = Depends(get_db),
):
    """Update the caller's own profile / availability. Includes the on-call
    switch (`is_active`). Only ever mutates the authenticated contractor."""
    if body.business_name is not None:
        me.name = body.business_name.strip()
    if body.owner_name is not None:
        me.owner_name = body.owner_name.strip() or None
    if body.phone_number is not None:
        me.phone_number = body.phone_number.strip()
    if body.trade is not None:
        me.trade = body.trade.value
    if body.coverage_zips is not None:
        me.coverage_zips = [z.strip() for z in body.coverage_zips if z.strip()]
    if body.base_bid is not None:
        me.base_bid = body.base_bid
    if body.is_active is not None:
        me.is_active = body.is_active
    if body.sms_opt_in is not None:
        me.sms_opt_in = body.sms_opt_in
    db.commit()
    return _contractor_profile(me)


@app.get("/api/v1/partner/leads")
async def partner_leads(me: ContractorDB = Depends(require_contractor), db: Session = Depends(get_db)):
    """The caller's OWN lead history only -- the audit trail behind their bills."""
    rows = (
        db.query(LeadDB)
        .filter(LeadDB.contractor_id == me.id)
        .order_by(LeadDB.created_at.desc())
        .limit(100)
        .all()
    )
    return [
        {
            "id": r.id,
            "trade": r.trade,
            "zip_code": r.zip_code,
            "urgency": r.urgency,
            "status": r.status,
            "lead_fee": r.lead_fee,
            "call_duration_seconds": r.call_duration_seconds,
            "billed": r.billed,
            "billed_amount_cents": r.billed_amount_cents,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


@app.get("/api/v1/partner/billing")
async def partner_billing(me: ContractorDB = Depends(require_contractor), db: Session = Depends(get_db)):
    """The caller's own card-on-file status and charge history. No card data."""
    charges = (
        db.query(LeadDB)
        .filter(LeadDB.contractor_id == me.id, LeadDB.billed.is_(True))
        .order_by(LeadDB.created_at.desc())
        .limit(100)
        .all()
    )
    return {
        "billing_active": me.has_valid_billing_mandate,
        "has_payment_method": bool(me.stripe_payment_method_id),
        "total_charged_cents": sum(c.billed_amount_cents or 0 for c in charges),
        "charges": [
            {
                "lead_id": c.id,
                "zip_code": c.zip_code,
                "amount_cents": c.billed_amount_cents,
                "created_at": c.created_at.isoformat() if c.created_at else None,
            }
            for c in charges
        ],
    }


@app.post("/api/v1/partner/billing/setup-link")
async def partner_billing_setup_link(
    me: ContractorDB = Depends(require_contractor), db: Session = Depends(get_db)
):
    """Fresh Stripe hosted-checkout link so the contractor can add or replace
    their card. Card details are entered on Stripe -- never sent to this API."""
    _require_provider("Stripe", bool(cfg.stripe.secret_key))
    if not me.stripe_customer_id:
        me.stripe_customer_id = stripe_onboarding.create_or_get_stripe_customer(me.id, me.name, me.phone_number)
        db.commit()
    link = stripe_onboarding.create_onboarding_checkout_session(
        contractor_id=me.id,
        stripe_customer_id=me.stripe_customer_id,
        success_url=f"{cfg.base_url}/onboarding/success?contractor_id={me.id}",
        cancel_url=f"{cfg.base_url}/onboarding/cancelled?contractor_id={me.id}",
    )
    return {"checkout_url": link.checkout_url}


# ---------------------------------------------------------------------------
# CONTRACTOR MANAGEMENT (protected by admin auth)
# ---------------------------------------------------------------------------

@app.post("/api/v1/contractors/onboard")
async def onboard_contractor(c: ContractorOnboardApi, db: Session = Depends(get_db),
                              _admin=Depends(require_admin)):
    if db.query(ContractorDB).filter_by(id=c.id).first():
        raise HTTPException(status_code=409, detail="Contractor ID already exists.")

    # Prospect path: a local pro we're seeding with a free lead and haven't
    # talked to. No Stripe customer, no card-setup link, no bid auction -- they
    # get `free_leads` free connected leads, are never charged, and hear a
    # "sign up for more" whisper. They're matched only as a fallback (see the
    # dispatch engine), so they never displace a registered, paying contractor.
    if c.is_prospect:
        row = ContractorDB(
            id=c.id, name=c.name, phone_number=_to_e164(c.phone_number), trade=c.trade.value,
            coverage_zips=c.coverage_zips, is_active=True, base_bid=c.base_bid,
            stripe_customer_id=None, reputation_score=c.reputation_score,
            has_valid_billing_mandate=False,
            # Approved so the fallback match is allowed, but kept off the paid
            # funnel. We still record any credentials the operator looked up.
            approved=True,
            is_prospect=True,
            free_leads_remaining=max(0, c.free_leads),
            license_number=c.license_number, license_state=c.license_state,
            license_expires=c.license_expires,
            insurance_carrier=c.insurance_carrier, insurance_policy=c.insurance_policy,
            insurance_expires=c.insurance_expires,
            license_verified=c.license_verified, insurance_verified=c.insurance_verified,
        )
        db.add(row)
        db.commit()
        return {
            "status": "prospect_added",
            "contractor_id": c.id,
            "free_leads_remaining": row.free_leads_remaining,
        }

    _require_provider("Stripe", bool(cfg.stripe.secret_key))

    stripe_customer_id = stripe_onboarding.create_or_get_stripe_customer(c.id, c.name, c.phone_number)

    row = ContractorDB(
        id=c.id, name=c.name, phone_number=c.phone_number, trade=c.trade.value,
        coverage_zips=c.coverage_zips, is_active=True, base_bid=c.base_bid,
        stripe_customer_id=stripe_customer_id, reputation_score=c.reputation_score,
        has_valid_billing_mandate=False,
        # An operator creating a contractor directly is vetting them in the act,
        # so they start approved; self-signups (partner portal) start pending.
        approved=True,
        license_number=c.license_number, license_state=c.license_state,
        license_expires=c.license_expires,
        insurance_carrier=c.insurance_carrier, insurance_policy=c.insurance_policy,
        insurance_expires=c.insurance_expires,
        license_verified=c.license_verified, insurance_verified=c.insurance_verified,
    )
    db.add(row)
    db.commit()

    link = stripe_onboarding.create_onboarding_checkout_session(
        contractor_id=c.id,
        stripe_customer_id=stripe_customer_id,
        success_url=f"{cfg.base_url}/onboarding/success?contractor_id={c.id}",
        cancel_url=f"{cfg.base_url}/onboarding/cancelled?contractor_id={c.id}",
    )
    return {
        "status": "pending_card_setup",
        "contractor_id": c.id,
        "checkout_url": link.checkout_url,
    }


def _contractor_admin_dict(r: ContractorDB) -> dict:
    """Owner-facing view of a contractor, including vetting status and the
    credentials the operator checks. Only ever returned behind admin auth."""
    return {
        "id": r.id, "name": r.name, "phone_number": r.phone_number, "trade": r.trade,
        "zips": r.coverage_zips, "base_bid": r.base_bid, "active": r.is_active,
        "approved": bool(r.approved),
        "is_prospect": bool(r.is_prospect),
        "free_leads_remaining": r.free_leads_remaining or 0,
        "billing_mandate": r.has_valid_billing_mandate, "reputation": r.reputation_score,
        "consecutive_no_answers": r.consecutive_no_answers or 0,
        "license_number": r.license_number, "license_state": r.license_state,
        "license_expires": r.license_expires.isoformat() if r.license_expires else None,
        "insurance_carrier": r.insurance_carrier, "insurance_policy": r.insurance_policy,
        "insurance_expires": r.insurance_expires.isoformat() if r.insurance_expires else None,
        "license_verified": bool(r.license_verified),
        "insurance_verified": bool(r.insurance_verified),
        # True unless a recorded license/insurance date has already lapsed; when
        # False the contractor is auto-excluded from matching even if approved.
        "credentials_current": _credentials_current(r),
        # Set by list_contractors for a prospect whose phone matches a registered
        # contractor (i.e. the pro signed up, so the prospect row is now a stale
        # duplicate). {id, name} of that registered contractor, else None.
        "duplicate_of": None,
    }


@app.get("/api/v1/contractors")
async def list_contractors(db: Session = Depends(get_db), _admin=Depends(require_admin)):
    # Pending (unapproved) contractors surface first -- they're what needs the
    # operator's attention before they can be routed any callers.
    rows = (db.query(ContractorDB)
            .filter(ContractorDB.is_deleted.isnot(True))
            .order_by(ContractorDB.approved, ContractorDB.name).all())
    # Flag stale duplicates: if a prospect's phone matches a REGISTERED (non-
    # prospect) contractor, the pro has since signed up and the prospect row is
    # now redundant -- surface it so the operator can retire it in one click.
    registered_by_phone: dict[str, tuple[str, str]] = {}
    for r in rows:
        if not r.is_prospect:
            key = _norm_phone(r.phone_number)
            if key:
                registered_by_phone.setdefault(key, (r.id, r.name))
    out = []
    for r in rows:
        d = _contractor_admin_dict(r)
        if r.is_prospect:
            dup = registered_by_phone.get(_norm_phone(r.phone_number))
            if dup:
                d["duplicate_of"] = {"id": dup[0], "name": dup[1]}
        out.append(d)
    return out


def _rename_contractor(db: Session, row: ContractorDB, new_id: str) -> ContractorDB:
    """Re-key a contractor to a new id (the primary key). Because leads reference
    contractor_id (as a FK and inside failover queues), we can't just mutate the
    PK: we copy the row under the new id, re-point every referencing lead, then
    delete the old row -- all in the caller's transaction. Returns the new row."""
    new_id = (new_id or "").strip()
    if not new_id:
        raise HTTPException(status_code=400, detail="New contractor ID cannot be blank.")
    if any(ch.isspace() for ch in new_id):
        raise HTTPException(status_code=400, detail="Contractor ID cannot contain spaces.")
    old_id = row.id
    if new_id == old_id:
        return row
    if db.query(ContractorDB).filter_by(id=new_id).first():
        raise HTTPException(status_code=409, detail="That contractor ID is already taken.")

    cols = [c.name for c in ContractorDB.__table__.columns]
    data = {name: getattr(row, name) for name in cols}
    data["id"] = new_id
    new_row = ContractorDB(**data)
    db.add(new_row)
    db.flush()  # new parent must exist before we re-point children to it

    # Re-point every lead that references the old id -- as its contractor, or
    # inside a failover queue -- updating the in-session objects so relationship
    # state stays consistent for the delete below.
    for lead in db.query(LeadDB).all():
        if lead.contractor_id == old_id:
            lead.contractor_id = new_id
        q = lead.failover_queue or []
        if old_id in q:
            lead.failover_queue = [new_id if x == old_id else x for x in q]
    db.flush()

    db.delete(row)
    db.flush()
    return new_row


@app.patch("/api/v1/contractors/{contractor_id}")
async def update_contractor_admin(contractor_id: str, body: ContractorAdminUpdateApi,
                                  db: Session = Depends(get_db), _admin=Depends(require_admin)):
    """Owner controls for a single contractor: approve/reject after vetting,
    record verified license/insurance, pause/resume (is_active), rename the id,
    or adjust the per-lead bid. Only the fields provided are changed."""
    row = db.query(ContractorDB).filter_by(id=contractor_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Contractor not found.")
    # Re-key first (if requested), so the rest of the edits land on the new row.
    if body.new_id is not None and body.new_id.strip() and body.new_id.strip() != row.id:
        row = _rename_contractor(db, row, body.new_id)
    if body.is_active is not None:
        row.is_active = body.is_active
        if body.is_active:
            row.consecutive_no_answers = 0  # resuming clears the auto-pause counter
    if body.base_bid is not None:
        row.base_bid = body.base_bid
    if body.name is not None:
        row.name = body.name
    if body.phone_number is not None:
        row.phone_number = _to_e164(body.phone_number)
    if body.trade is not None:
        row.trade = body.trade.value
    if body.coverage_zips is not None:
        row.coverage_zips = [z.strip() for z in body.coverage_zips if z.strip()]
    if body.reputation_score is not None:
        row.reputation_score = body.reputation_score
    if body.free_leads_remaining is not None:
        row.free_leads_remaining = max(0, body.free_leads_remaining)
    if body.approved is not None:
        row.approved = body.approved
    if body.license_number is not None:
        row.license_number = body.license_number
    if body.license_state is not None:
        row.license_state = body.license_state
    if body.license_expires is not None:
        row.license_expires = body.license_expires
    if body.insurance_carrier is not None:
        row.insurance_carrier = body.insurance_carrier
    if body.insurance_policy is not None:
        row.insurance_policy = body.insurance_policy
    if body.insurance_expires is not None:
        row.insurance_expires = body.insurance_expires
    if body.license_verified is not None:
        row.license_verified = body.license_verified
    if body.insurance_verified is not None:
        row.insurance_verified = body.insurance_verified
    db.commit()
    return _contractor_admin_dict(row)


@app.delete("/api/v1/contractors/{contractor_id}")
async def delete_contractor(contractor_id: str, db: Session = Depends(get_db),
                            _admin=Depends(require_admin)):
    """Remove a contractor. If they have no lead history, the row is
    hard-deleted (clean for test/spam signups). If they already have leads, the
    row is soft-deleted instead -- flagged so billing/audit history survives --
    and excluded from matching, the roster, and partner login. Admin-only.

    204 on hard delete, 200 (with a note) on soft delete, 404 if the id is
    unknown."""
    row = db.query(ContractorDB).filter_by(id=contractor_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Contractor not found.")
    lead_count = (db.query(func.count(LeadDB.id))
                  .filter(LeadDB.contractor_id == contractor_id).scalar() or 0)
    if lead_count == 0:
        db.delete(row)
        db.commit()
        return Response(status_code=204)
    # Has lead history: keep the row for the audit/billing trail, but retire it.
    row.is_deleted = True
    row.is_active = False
    row.approved = False
    db.commit()
    return {
        "status": "soft_deleted",
        "lead_count": lead_count,
        "detail": (f"Contractor had {lead_count} lead(s); soft-deleted to preserve "
                   f"history. Now excluded from matching, the roster, and partner login."),
    }


@app.post("/api/v1/contractors/{contractor_id}/billing-link")
async def contractor_billing_link(contractor_id: str, db: Session = Depends(get_db),
                                  _admin=Depends(require_admin)):
    """Generate a fresh Stripe card-setup link for a contractor who signed up but
    never added a card -- so an operator can re-send it and un-stall the signup.
    Returns the checkout URL to hand to the contractor. Admin-only."""
    _require_provider("Stripe", bool(cfg.stripe.secret_key))
    row = db.query(ContractorDB).filter_by(id=contractor_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Contractor not found.")
    if not row.stripe_customer_id:
        row.stripe_customer_id = stripe_onboarding.create_or_get_stripe_customer(
            row.id, row.name, row.phone_number)
        db.commit()
    link = stripe_onboarding.create_onboarding_checkout_session(
        contractor_id=row.id,
        stripe_customer_id=row.stripe_customer_id,
        success_url=f"{cfg.base_url}/onboarding/success?contractor_id={row.id}",
        cancel_url=f"{cfg.base_url}/onboarding/cancelled?contractor_id={row.id}",
    )
    return {"contractor_id": row.id, "name": row.name, "checkout_url": link.checkout_url}


@app.get("/api/v1/admin/near-misses")
async def admin_near_misses(db: Session = Depends(get_db), _admin=Depends(require_admin)):
    """Recoverable lost jobs: no_match leads for a trade + ZIP where a contractor
    actually covers the area but couldn't be matched because they haven't finished
    onboarding (not approved / no card / off-call). This is billable demand you're
    losing to stalled signups -- surface it so it can be chased. Owner-only."""
    no_matches = (db.query(LeadDB).filter(LeadDB.status == "no_match")
                  .order_by(LeadDB.created_at.desc()).limit(100).all())
    out = []
    for lead in no_matches:
        for c, reasons in _near_miss_contractors(db, lead.trade, lead.zip_code):
            out.append({
                "lead_id": lead.id,
                "created_at": lead.created_at.isoformat() if lead.created_at else None,
                "trade": lead.trade, "zip_code": lead.zip_code, "urgency": lead.urgency,
                "contractor_id": c.id, "contractor_name": c.name,
                "billing_mandate": c.has_valid_billing_mandate,
                "blocked_by": reasons,
            })
    return out


@app.get("/api/v1/admin/leads")
async def admin_leads(limit: int = 100, db: Session = Depends(get_db), _admin=Depends(require_admin)):
    """The operator's full lead ledger -- every call the system handled, with its
    outcome and whether it billed. Network-wide, owner-only."""
    limit = max(1, min(limit, 500))
    rows = db.query(LeadDB).order_by(LeadDB.created_at.desc()).limit(limit).all()
    names = {c.id: c.name for c in db.query(ContractorDB.id, ContractorDB.name).all()}
    return [
        {"id": r.id, "created_at": r.created_at.isoformat() if r.created_at else None,
         "trade": r.trade, "zip_code": r.zip_code, "urgency": r.urgency, "status": r.status,
         "contractor_id": r.contractor_id, "contractor_name": names.get(r.contractor_id),
         "lead_fee": r.lead_fee, "billed": r.billed, "billed_amount_cents": r.billed_amount_cents,
         "call_duration_seconds": r.call_duration_seconds, "caller_phone": r.caller_phone}
        for r in rows
    ]


@app.delete("/api/v1/admin/leads/{lead_id}")
async def delete_lead(lead_id: str, db: Session = Depends(get_db), _admin=Depends(require_admin)):
    """Remove a single lead from the ledger. Intended for clearing out test/no-match
    rows; a BILLED lead is refused, so real revenue/audit history can't be erased.
    204 on delete, 404 if unknown, 409 if the lead was billed. Admin-only."""
    row = db.query(LeadDB).filter_by(id=lead_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Lead not found.")
    if row.billed:
        raise HTTPException(status_code=409, detail="Refusing to delete a billed lead (audit/billing record).")
    db.delete(row)
    db.commit()
    return Response(status_code=204)


@app.get("/api/v1/admin/analytics")
async def admin_analytics(db: Session = Depends(get_db), _admin=Depends(require_admin)):
    """Marketplace-wide analytics for the operator only. This is exactly the
    network-level data a contractor must never see -- it lives behind admin
    auth, and there is no partner route that returns any of it."""
    total_contractors = db.query(func.count(ContractorDB.id)).scalar() or 0
    on_call = db.query(func.count(ContractorDB.id)).filter(ContractorDB.is_active.is_(True)).scalar() or 0
    total_leads = db.query(func.count(LeadDB.id)).scalar() or 0
    billed_leads = db.query(func.count(LeadDB.id)).filter(LeadDB.billed.is_(True)).scalar() or 0
    gross_cents = db.query(func.coalesce(func.sum(LeadDB.billed_amount_cents), 0)).scalar() or 0
    by_status = dict(
        db.query(LeadDB.status, func.count(LeadDB.id)).group_by(LeadDB.status).all()
    )
    return {
        "contractors_total": total_contractors,
        "contractors_on_call": on_call,
        "leads_total": total_leads,
        "leads_billed": billed_leads,
        "conversion_rate": round(billed_leads / total_leads, 4) if total_leads else 0.0,
        "gross_revenue_cents": int(gross_cents),
        "leads_by_status": by_status,
    }


@app.post("/webhooks/stripe")
async def stripe_webhook(request: Request, db: Session = Depends(get_db)):
    _require_provider("Stripe", bool(cfg.stripe.webhook_signing_secret))
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature", "")

    try:
        event = stripe_onboarding.verify_and_parse_webhook(payload, sig_header, cfg.stripe.webhook_signing_secret)
    except Exception as e:
        logger.warning(f"Rejected Stripe webhook: signature verification failed ({e})")
        raise HTTPException(status_code=400, detail="Invalid signature.")

    if db.query(WebhookEventDB).filter_by(id=event["id"]).first():
        return {"status": "duplicate_ignored"}

    # Handle the event and record it as seen in a SINGLE commit at the end.
    # The "seen" marker must be written only AFTER the side effects succeed:
    # if the handler fails partway (e.g. a transient error retrieving the
    # SetupIntent), nothing commits, so Stripe's automatic retry re-processes
    # the event. The previous order recorded the event first, so a failed first
    # attempt left the marker behind and every retry was skipped as a duplicate
    # -- silently swallowing the card-setup update.
    if event["type"] == "checkout.session.completed":
        session_id = event["data"]["object"]["id"]
        resolved = stripe_onboarding.resolve_completed_setup(session_id)
        contractor = db.query(ContractorDB).filter_by(id=resolved["contractor_id"]).first()
        if contractor and resolved["setup_intent_status"] == "succeeded":
            contractor.stripe_payment_method_id = resolved["payment_method_id"]
            contractor.has_valid_billing_mandate = True
            logger.info(f"Contractor {contractor.id} completed card setup.")

    db.add(WebhookEventDB(id=event["id"], provider="stripe"))
    db.commit()
    return {"status": "processed"}


# ---------------------------------------------------------------------------
# PORTALS (served same-origin so each page can call its own /api/v1/* routes)
#
#   /         and /partner  -> contractor self-service portal (web/partner.html)
#   /admin                  -> owner console (admin_console.html); every action
#                              it performs is a call to an admin-token endpoint,
#                              so the page is inert without the operator's token.
# ---------------------------------------------------------------------------

_APP_DIR = os.path.dirname(os.path.abspath(__file__))
_WEB_DIR = os.path.join(_APP_DIR, "web")


@app.get("/", include_in_schema=False)
async def site_root(request: Request):
    # Host-based split: the marketing site is the apex domain (dialpatch.com /
    # www), the application lives on the app.* subdomain. So dialpatch.com lands
    # on the customer landing page, while app.dialpatch.com lands contractors on
    # their portal (as does any other/unknown host, e.g. the Railway URL).
    host = (request.headers.get("host") or "").split(":")[0].lower()
    is_apex = host in ("dialpatch.com", "www.dialpatch.com")
    if is_apex:
        return FileResponse(os.path.join(_APP_DIR, "landing.html"))
    return FileResponse(os.path.join(_WEB_DIR, "partner.html"))


@app.get("/partner", include_in_schema=False)
async def partner_portal():
    # The contractor portal, always reachable at /partner regardless of host.
    return FileResponse(os.path.join(_WEB_DIR, "partner.html"))


@app.get("/home", include_in_schema=False)
async def landing():
    # The customer landing page, reachable directly for testing/preview on any
    # host (the apex domain also serves it at "/").
    return FileResponse(os.path.join(_APP_DIR, "landing.html"))


@app.get("/admin", include_in_schema=False)
async def admin_console():
    # The owner's dashboard. The HTML holds no secrets; it prompts for the admin
    # token and calls the admin API same-origin. Kept out of web/ (a separate
    # session's lane) and served straight from the app root.
    return FileResponse(os.path.join(_APP_DIR, "admin_console.html"))


@app.get("/privacy", include_in_schema=False)
async def privacy_policy():
    return FileResponse(os.path.join(_APP_DIR, "privacy.html"))


@app.get("/terms", include_in_schema=False)
async def terms_of_use():
    return FileResponse(os.path.join(_APP_DIR, "terms.html"))


# Print-ready leave-behind card PDFs (3.5x2in trim + 1/8" bleed, fonts embedded).
# Public, like the policy pages -- they're marketing material meant to be shared.
_CARD_PDFS = {
    "customer": "dialpatch-card-customer.pdf",
    "contractor": "dialpatch-card-contractor.pdf",
}


@app.get("/cards/{variant}.pdf", include_in_schema=False)
async def card_pdf(variant: str):
    fn = _CARD_PDFS.get(variant)
    if not fn:
        raise HTTPException(status_code=404, detail="Unknown card.")
    return FileResponse(
        os.path.join(_APP_DIR, "cards", fn),
        media_type="application/pdf",
        filename=f"dialpatch-card-{variant}.pdf",  # Content-Disposition -> download
    )


def _stripe_return_page(title: str, message: str, tone: str) -> HTMLResponse:
    color = "#35d99a" if tone == "ok" else "#ffab3d"
    return HTMLResponse(
        f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#080b14;
color:#eaeff9;font-family:system-ui,-apple-system,'Segoe UI',sans-serif}}
.c{{max-width:380px;text-align:center;padding:32px}}
.d{{width:56px;height:56px;border-radius:50%;margin:0 auto 18px;display:grid;place-items:center;
background:rgba(53,217,154,.12);color:{color};font-size:28px}}
h1{{font-size:20px;margin:0 0 8px}}p{{color:#8b96ac;font-size:14px;line-height:1.5}}
a{{display:inline-block;margin-top:20px;background:#5b93ff;color:#fff;text-decoration:none;
font-weight:600;padding:11px 20px;border-radius:11px;font-size:14px}}</style></head>
<body><div class="c"><div class="d">{'✓' if tone == 'ok' else '↩'}</div>
<h1>{title}</h1><p>{message}</p>
<a href="/partner">Return to your dashboard</a></div>
<script>try{{setTimeout(function(){{location.href='/partner?billing='+({str(tone=='ok').lower()}?'done':'cancelled')}},2600)}}catch(e){{}}</script>
</body></html>"""
    )


@app.get("/onboarding/success", include_in_schema=False)
async def onboarding_success():
    return _stripe_return_page(
        "Card on file added",
        "Your billing is now active. You're all set to receive live-transfer leads.",
        "ok",
    )


@app.get("/onboarding/cancelled", include_in_schema=False)
async def onboarding_cancelled():
    return _stripe_return_page(
        "Card setup cancelled",
        "No card was added. You can finish this anytime from the Billing tab.",
        "warn",
    )


@app.get("/healthz")
async def health():
    return {
        "status": "ok",
        "env": cfg.env,
        "stripe_configured": bool(cfg.stripe.secret_key),
        "stripe_live": cfg.stripe.is_live if cfg.stripe.secret_key else None,
        "twilio_configured": bool(cfg.twilio.account_sid),
        "retell_configured": bool(cfg.retell.api_key and cfg.retell.agent_id),
        "database": cfg.database_url.split("://")[0],
        "admin_auth_enabled": bool(cfg.admin_auth_token),
    }
