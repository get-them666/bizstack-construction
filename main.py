"""Main FastAPI application for Real-Time Quote Engine & Scheduling."""
from __future__ import annotations

import hmac
import inspect
import json
import math
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Optional, List
from urllib.parse import urlsplit
from xml.sax.saxutils import escape as xml_escape

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

# Load local environment files only when run directly (`python main.py`).
# Importing the module (uvicorn, Docker env_file, pytest) uses the caller's
# environment and must not mutate it with unrelated construction settings.
if __name__ == "__main__":
    _PROJECT_ROOT = Path(__file__).resolve().parent
    load_dotenv(_PROJECT_ROOT / ".env")
    load_dotenv(_PROJECT_ROOT / "quote-engine.env")

from models import (
    Quote, Photo, VisionAnalysis, ScheduledAppointment, PricingRule,
    CustomerReview, MarketingPost,
    init_db, get_sessionmaker, get_engine,
    QuoteStatus, ConstructionProjectType, FinishTier, CleaningServiceType,
)
from schemas import (
    VisionAnalysisRequest, VisionAnalysisResponse,
    PricingRequest, PricingResponse,
)
from services import vision_analyzer, pricing_engine
from services.pricing_engine import DEFAULT_PRICING_RULES
from services import email_service
from services.quote_uploads import quote_photo_storage_filename
from services.quote_access import (
    create_quote_access_token,
    quote_id_from_access_token,
    quote_access_secret_configured,
    verify_quote_access_token,
)
from services.webhook_auth import verify_hmac_sha256_signature
from services.local_seo import CITY_PAGES, get_city_page, get_all_city_slugs, build_json_ld_schema

# ─── Configuration ───────────────────────────────────────────────────────────

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./quote_engine.db")
UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", "./uploads/quotes"))
MAX_PHOTOS_PER_QUOTE = 10
MAX_PHOTO_BYTES = 10 * 1024 * 1024
TEMPLATE_DIR = Path(__file__).parent / "templates"

# Cal.com configuration
CALCOM_CONSTRUCTION_SLUG = os.getenv("CALCOM_CONSTRUCTION_EVENT_SLUG", "bizstack/free-walkthrough")
CALCOM_BROOM_SLUG = os.getenv("CALCOM_BROOM_EVENT_SLUG", "broom-service/str-cleaning")
CALCOM_WEBHOOK_SECRET = os.getenv("CALCOM_WEBHOOK_SECRET", "")

# Payment configuration
def _configured_payment_value(name: str, default: str = "") -> str:
    value = os.getenv(name, default).strip()
    if not value or set(value) <= {"0"} or "CHANGE_ME" in value.upper():
        return ""
    return value


ZELLE_HANDLE = _configured_payment_value("ZELLE_HANDLE", "hello@bizstackperks.com")
ACH_ROUTING = _configured_payment_value("ACH_ROUTING", "")
ACH_ACCOUNT = _configured_payment_value("ACH_ACCOUNT", "")
BANK_NAME = os.getenv("BANK_NAME", "BizStack Perks LLC")

# Review platform URLs
GOOGLE_REVIEW_URL = os.getenv("GOOGLE_REVIEW_URL", "https://g.page/broom-service-chesapeake/review")
FACEBOOK_REVIEW_URL = os.getenv("FACEBOOK_REVIEW_URL", "https://www.facebook.com/buildstackconstruction/reviews/")
YELP_REVIEW_URL = os.getenv("YELP_REVIEW_URL", "https://www.yelp.com/biz/broom-service-chesapeake")

# Base URL for email links
BASE_URL = os.getenv("BASE_URL", "https://bizstackperks.com")
CONSTRUCTION_BASE_URL = os.getenv(
    "CONSTRUCTION_BASE_URL", "https://construction.bizstackperks.com"
)

# Create upload directory (do not fail import when a container-oriented path
# such as /app/uploads/quotes is not writable in a local shell).
try:
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass

# Initialize database
engine = get_engine(DATABASE_URL)
init_db(DATABASE_URL)
SessionLocal = get_sessionmaker(engine)

# ─── FastAPI App ─────────────────────────────────────────────────────────────

app = FastAPI(title="Real-Time Quote Engine & Scheduling")

# Mount static files
static_dir = TEMPLATE_DIR / "static"
static_dir.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

# Jinja2 templates
templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
admin_security = HTTPBasic(auto_error=False)
_TEMPLATE_RESPONSE_HAS_REQUEST = (
    "request" in inspect.signature(templates.TemplateResponse).parameters
)


def render_template(request: Request, name: str, context: dict):
    context = {**context, "request": request}
    if _TEMPLATE_RESPONSE_HAS_REQUEST:
        return templates.TemplateResponse(
            request=request,
            name=name,
            context=context,
        )
    return templates.TemplateResponse(name, context)


def require_admin(
    request: Request,
    credentials: Optional[HTTPBasicCredentials] = Depends(admin_security),
):
    username = os.getenv("QUOTE_ENGINE_ADMIN_USERNAME", "").strip()
    password = os.getenv("QUOTE_ENGINE_ADMIN_PASSWORD", "")
    if not username or not password:
        raise HTTPException(status_code=503, detail="Quote-engine admin auth is not configured")
    if (
        credentials is None
        or not hmac.compare_digest(
            credentials.username.encode("utf-8"), username.encode("utf-8")
        )
        or not hmac.compare_digest(
            credentials.password.encode("utf-8"), password.encode("utf-8")
        )
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid admin credentials",
            headers={"WWW-Authenticate": "Basic"},
        )
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        origin = request.headers.get("origin")
        host = request.headers.get("host", "").casefold()
        if origin and urlsplit(origin).netloc.casefold() != host:
            raise HTTPException(status_code=403, detail="Cross-origin admin request denied")


def require_quote_access(quote_id: int, token: Optional[str]) -> None:
    if not quote_access_secret_configured():
        raise HTTPException(status_code=503, detail="Quote access is not configured")
    if not verify_quote_access_token(token or "", quote_id):
        raise HTTPException(status_code=403, detail="Quote access denied")


def get_db():
    """Dependency to get database session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


_ALLOWED_BRANDS = {"construction", "broom"}
_ZIP_RE = re.compile(r"^\d{5}(?:-\d{4})?$")
MAX_PHOTO_BYTES = 15 * 1024 * 1024
MAX_PHOTOS_PER_UPLOAD = 15
MAX_PHOTOS_PER_QUOTE = 30


def _clean_text(value, max_length: int) -> str:
    return str(value or "").strip()[:max_length]


def _valid_email(value: str) -> bool:
    value = (value or "").strip()
    if not value or len(value) > 254 or any(ch.isspace() for ch in value):
        return False
    if value.count("@") != 1:
        return False
    local, domain = value.split("@", 1)
    return bool(local) and "." in domain and not domain.startswith(".") and not domain.endswith(".")


def _normalize_brand(value: str) -> str:
    brand = _clean_text(value, 20).lower()
    if brand not in _ALLOWED_BRANDS:
        raise HTTPException(status_code=400, detail="brand must be 'construction' or 'broom'")
    return brand


# ─── Quote Submission Routes ─────────────────────────────────────────────────

@app.get("/instant-quote", response_class=HTMLResponse)
async def quote_form_page(request: Request, brand: str = "construction"):
    """Display the quote submission form."""
    if brand not in {"construction", "broom"}:
        brand = "construction"
    return render_template(request, "quote_form.html", {"brand": brand})


@app.post("/api/quote/submit")
async def submit_quote(
    customer_name: str = Form(...),
    customer_email: str = Form(...),
    customer_phone: str = Form(...),
    property_address: str = Form(...),
    zip_code: str = Form(...),
    square_footage: float = Form(...),
    brand: str = Form(...),
    # Construction-specific
    project_type: Optional[str] = Form(None),
    finish_tier: Optional[str] = Form(None),
    # Cleaning-specific
    bedrooms: Optional[int] = Form(None),
    bathrooms: Optional[int] = Form(None),
    service_type: Optional[str] = Form(None),
    add_ons: Optional[List[str]] = Form(None),
    # Notes
    customer_notes: Optional[str] = Form(None),
    db: Session = Depends(get_db),
):
    """Submit a new quote request."""
    if not quote_access_secret_configured():
        raise HTTPException(status_code=503, detail="Quote access is not configured")

    brand = _normalize_brand(brand)
    customer_name = _clean_text(customer_name, 255)
    customer_email = _clean_text(customer_email, 254).lower()
    customer_phone = _clean_text(customer_phone, 50)
    property_address = _clean_text(property_address, 500)
    zip_code = _clean_text(zip_code, 10)
    customer_notes = _clean_text(customer_notes, 4000) or None
    project_type = _clean_text(project_type, 100) or None
    finish_tier = _clean_text(finish_tier, 50) or None
    service_type = _clean_text(service_type, 50) or None

    if not customer_name:
        raise HTTPException(status_code=400, detail="Customer name is required")
    if not _valid_email(customer_email):
        raise HTTPException(status_code=400, detail="A valid email address is required")
    phone_digits = "".join(ch for ch in customer_phone if ch.isdigit())
    if not (7 <= len(phone_digits) <= 15):
        raise HTTPException(status_code=400, detail="A valid phone number is required")
    if not property_address:
        raise HTTPException(status_code=400, detail="Property address is required")
    if not _ZIP_RE.match(zip_code):
        raise HTTPException(status_code=400, detail="ZIP code must be 5 digits (ZIP+4 allowed)")
    if not math.isfinite(square_footage) or not (100 <= square_footage <= 50_000):
        raise HTTPException(status_code=400, detail="Square footage must be between 100 and 50,000")
    if bedrooms is not None and not (0 <= bedrooms <= 100):
        raise HTTPException(status_code=400, detail="Bedrooms must be between 0 and 100")
    if bathrooms is not None and not (0 <= bathrooms <= 100):
        raise HTTPException(status_code=400, detail="Bathrooms must be between 0 and 100")
    if brand == "construction":
        if project_type and project_type not in {item.value for item in ConstructionProjectType}:
            raise HTTPException(status_code=400, detail="Invalid project_type")
        if finish_tier and finish_tier not in {item.value for item in FinishTier}:
            raise HTTPException(status_code=400, detail="Invalid finish_tier")
    elif service_type and service_type not in {item.value for item in CleaningServiceType}:
        raise HTTPException(status_code=400, detail="Invalid service_type")
    parsed_add_ons = []
    for add_on in add_ons or []:
        if add_on.lstrip().startswith("["):
            try:
                decoded_add_ons = json.loads(add_on)
            except json.JSONDecodeError:
                raise HTTPException(status_code=400, detail="add_ons must be a list of strings")
            if not isinstance(decoded_add_ons, list) or any(
                not isinstance(item, str) for item in decoded_add_ons
            ):
                raise HTTPException(status_code=400, detail="add_ons must be a list of strings")
            parsed_add_ons.extend(decoded_add_ons)
        else:
            parsed_add_ons.append(add_on)
    parsed_add_ons = [
        cleaned for cleaned in (_clean_text(item, 100) for item in parsed_add_ons) if cleaned
    ]
    if len(parsed_add_ons) > 50:
        raise HTTPException(status_code=400, detail="Too many add-ons")
    parsed_add_ons = list(dict.fromkeys(parsed_add_ons)) or None

    # Create quote record
    quote = Quote(
        brand=brand,
        status=QuoteStatus.DRAFT,
        customer_name=customer_name,
        customer_email=customer_email,
        customer_phone=customer_phone,
        property_address=property_address,
        zip_code=zip_code,
        square_footage=square_footage,
        customer_notes=customer_notes,
        # Construction-specific
        project_type=project_type,
        finish_tier=finish_tier,
        # Cleaning-specific
        bedrooms=bedrooms,
        bathrooms=bathrooms,
        service_type=service_type,
        add_ons=parsed_add_ons,
    )
    db.add(quote)
    db.commit()
    db.refresh(quote)
    access_token = create_quote_access_token(quote.id)
    
    return JSONResponse({
        "success": True,
        "quote_id": quote.id,
        "access_token": access_token,
        "message": "Quote submitted. Please upload photos next.",
    })


@app.post("/api/quote/{quote_id}/photos")
async def upload_photos(
    quote_id: int,
    photos: List[UploadFile] = File(...),
    access_token: Optional[str] = Header(None, alias="X-Quote-Access-Token"),
    db: Session = Depends(get_db),
):
    """Upload photos for quote analysis."""
    require_quote_access(quote_id, access_token)
    
    # Verify quote exists
    quote = db.query(Quote).filter(Quote.id == quote_id).first()
    if not quote:
        raise HTTPException(status_code=404, detail="Quote not found")
    if not photos:
        raise HTTPException(status_code=400, detail="No photos were uploaded")
    if len(photos) > MAX_PHOTOS_PER_UPLOAD:
        raise HTTPException(status_code=413, detail="Too many photos in one upload")
    existing_count = db.query(Photo).filter(Photo.quote_id == quote_id).count()
    if existing_count + len(photos) > MAX_PHOTOS_PER_QUOTE:
        raise HTTPException(status_code=413, detail="Too many photos for this quote")

    # Save photos. Read in bounded chunks so an oversized upload cannot exhaust memory.
    photo_paths = []
    written_files: list[Path] = []
    try:
        for photo in photos:
            content_type = (photo.content_type or "").strip().lower()[:100]
            if content_type and not (
                content_type.startswith("image/") or content_type == "application/octet-stream"
            ):
                raise HTTPException(status_code=400, detail="Only image uploads are accepted")
            filename = quote_photo_storage_filename(photo.filename)
            file_path = UPLOAD_DIR / str(quote_id) / filename
            file_path.parent.mkdir(parents=True, exist_ok=True)
            written_files.append(file_path)

            size = 0
            with open(file_path, "wb") as f:
                while True:
                    chunk = await photo.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_PHOTO_BYTES:
                        raise HTTPException(status_code=413, detail="Photo is too large (15 MB max)")
                    f.write(chunk)
            if size == 0:
                raise HTTPException(status_code=400, detail="Uploaded photo is empty")

            # Create photo record
            photo_record = Photo(
                quote_id=quote_id,
                filename=filename,
                file_path=str(file_path),
                file_size=size,
                mime_type=content_type or "image/jpeg",
            )
            db.add(photo_record)
            photo_paths.append(str(file_path))

        db.commit()
    except HTTPException:
        db.rollback()
        for path in written_files:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    except Exception:
        db.rollback()
        for path in written_files:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        raise

    return JSONResponse({
        "success": True,
        "photos_uploaded": len(photo_paths),
        "message": "Photos uploaded. Starting AI analysis...",
    })


@app.post("/api/quote/{quote_id}/analyze")
async def analyze_quote(
    quote_id: int,
    provider: str = "gemini",
    access_token: Optional[str] = Header(None, alias="X-Quote-Access-Token"),
    db: Session = Depends(get_db),
):
    """Run AI vision analysis on uploaded photos."""
    require_quote_access(quote_id, access_token)
    if provider not in {"gemini", "openai"}:
        raise HTTPException(status_code=400, detail="provider must be gemini or openai")
    
    # Get quote and photos
    quote = db.query(Quote).filter(Quote.id == quote_id).first()
    if not quote:
        raise HTTPException(status_code=404, detail="Quote not found")
    
    photos = db.query(Photo).filter(Photo.quote_id == quote_id).all()
    if not photos:
        raise HTTPException(status_code=400, detail="No photos uploaded")
    
    photo_paths = [str(p.file_path) for p in photos]
    
    # Create vision analysis request
    request = VisionAnalysisRequest(
        quote_id=quote_id,
        brand=quote.brand,
        photo_paths=photo_paths,
        project_type=quote.project_type if hasattr(quote, 'project_type') else None,
        square_footage=quote.square_footage,
    )
    
    # Run analysis
    result = await vision_analyzer.analyze_photos(request, provider=provider)
    
    if result.success:
        # Save analysis to database. VisionAnalysis.quote_id is unique, so a
        # re-analysis updates the existing row instead of failing on insert.
        actual_provider = result.provider or provider
        actual_model = result.model or (
            vision_analyzer.GEMINI_MODEL if actual_provider == "gemini"
            else vision_analyzer.OPENAI_MODEL
        )
        analysis = db.query(VisionAnalysis).filter(
            VisionAnalysis.quote_id == quote_id
        ).first()
        if analysis is None:
            analysis = VisionAnalysis(quote_id=quote_id)
            db.add(analysis)
        analysis.provider = actual_provider
        analysis.model = actual_model
        analysis.extracted_data = result.analysis
        analysis.raw_response = result.raw_response
        analysis.confidence_score = result.confidence_score
        analysis.red_flags = result.red_flags
        analysis.processing_time_seconds = result.processing_time_seconds
        analysis.processed_at = datetime.utcnow()
        db.flush()
        
        # Update quote
        quote.vision_analysis_id = analysis.id
        quote.status = QuoteStatus.AI_ANALYZED
        db.commit()
        
        # Calculate pricing
        # Reconstruct vision analysis as Pydantic object for pricing engine
        from schemas import ConstructionVisionSchema, CleaningVisionSchema
        
        vision_obj = None
        if quote.brand == "construction":
            try:
                vision_obj = ConstructionVisionSchema.model_validate(result.analysis)
            except Exception:
                pass
        else:
            try:
                vision_obj = CleaningVisionSchema.model_validate(result.analysis)
            except Exception:
                pass
        
        try:
            pricing_request = PricingRequest(
                quote_id=quote_id,
                brand=quote.brand,
                square_footage=quote.square_footage,
                zip_code=quote.zip_code,
                project_type=quote.project_type,
                finish_tier=quote.finish_tier,
                vision_analysis=vision_obj if quote.brand == "construction" else None,
                bedrooms=quote.bedrooms,
                bathrooms=quote.bathrooms,
                service_type=quote.service_type,
                add_ons=quote.add_ons,
                cleaning_vision_analysis=vision_obj if quote.brand == "broom" else None,
            )
        except Exception as exc:
            return JSONResponse({
                "success": False,
                "error": f"Quote data is not valid for pricing: {exc}",
            }, status_code=400)
        
        if quote.brand == "construction":
            pricing_result = pricing_engine.calculate_construction_price(pricing_request, db)
        else:
            pricing_result = pricing_engine.calculate_cleaning_price(pricing_request, db)
        
        # Update quote with pricing
        quote.base_price = pricing_result.base_price
        quote.final_price = pricing_result.final_price
        quote.adjustments = [item.model_dump() for item in pricing_result.adjustments]
        quote.status = QuoteStatus.APPROVED
        
        db.commit()
        
        return JSONResponse({
            "success": True,
            "analysis": result.model_dump(),
            "pricing": pricing_result.model_dump(),
        })
    else:
        message = result.error_message or "Vision analysis failed"
        status_code = 503 if "not configured" in message.lower() else 502
        return JSONResponse({
            "success": False,
            "error": message,
        }, status_code=status_code)


# ─── Scheduling Routes ───────────────────────────────────────────────────────

@app.post("/webhooks/cal")
async def cal_webhook(request: Request, db: Session = Depends(get_db)):
    """Receive signed booking webhooks from Cal.com."""
    raw_body = await request.body()
    if len(raw_body) > 1_048_576:
        raise HTTPException(status_code=413, detail="Webhook body is too large")
    if not CALCOM_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Cal.com webhook is not configured")
    if not verify_hmac_sha256_signature(
        CALCOM_WEBHOOK_SECRET,
        raw_body,
        request.headers.get("X-Cal-Signature-256", ""),
    ):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")
    try:
        payload = json.loads(raw_body)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Webhook body must be valid JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Webhook body must be an object")

    event_type = payload.get("triggerEvent") or payload.get("type")
    if event_type != "BOOKING_CREATED":
        return JSONResponse({"status": "ignored"})

    booking = payload.get("payload")
    if not isinstance(booking, dict):
        raise HTTPException(status_code=400, detail="Booking payload is missing")
    if isinstance(booking.get("event"), dict):
        booking = booking["event"]

    if not booking.get("startTime") or not booking.get("endTime"):
        raise HTTPException(status_code=400, detail="Booking start and end times are required")
    try:
        start_time = datetime.fromisoformat(str(booking["startTime"]).replace("Z", "+00:00"))
        end_time = datetime.fromisoformat(str(booking["endTime"]).replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail="Booking times must be ISO-8601")
    if end_time <= start_time:
        raise HTTPException(status_code=400, detail="Booking end must follow start")

    responses = booking.get("responses")
    responses = responses if isinstance(responses, dict) else {}

    def response_value(name):
        value = responses.get(name)
        return value.get("value", "") if isinstance(value, dict) else ""

    if not quote_access_secret_configured():
        raise HTTPException(status_code=503, detail="Quote access is not configured")
    notes = response_value("notes") or booking.get("additionalNotes", "")
    access_token = ""
    if isinstance(notes, str):
        for field in notes.split():
            if field.startswith("QREF:"):
                access_token = field[len("QREF:"):]
                break
    quote_id = quote_id_from_access_token(access_token)
    if quote_id is None:
        raise HTTPException(status_code=400, detail="Booking must include a valid quote reference")

    external_id = booking.get("uid")
    external_id = str(external_id) if external_id not in (None, "") else None
    if not external_id:
        raise HTTPException(status_code=400, detail="Booking uid is required")
    if external_id and db.query(ScheduledAppointment).filter(
        ScheduledAppointment.external_id == external_id
    ).first():
        return JSONResponse({"status": "duplicate"})

    quote = db.query(Quote).filter(Quote.id == quote_id).first()
    if not quote:
        raise HTTPException(status_code=404, detail="Quote not found")

    attendees = booking.get("attendees")
    attendee = attendees[0] if isinstance(attendees, list) and attendees and isinstance(attendees[0], dict) else {}

    video_call_data = booking.get("videoCallData")
    video_call_data = video_call_data if isinstance(video_call_data, dict) else {}
    try:
        duration = int(booking.get("duration") or booking.get("length") or 60)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid booking duration")
    if duration < 1 or duration > 1440:
        raise HTTPException(status_code=400, detail="Invalid booking duration")
    appointment = ScheduledAppointment(
        quote_id=quote_id,
        appointment_type=str(booking.get("title") or "Consultation"),
        start_time=start_time,
        end_time=end_time,
        duration_minutes=duration,
        location_type="on_site",
        address=quote.property_address,
        customer_name=booking.get("name") or attendee.get("name") or response_value("name"),
        customer_email=booking.get("email") or attendee.get("email") or response_value("email"),
        customer_phone=booking.get("phone") or response_value("attendeePhoneNumber"),
        provider="cal_com",
        external_id=external_id,
        external_url=video_call_data.get("url"),
    )
    
    db.add(appointment)
    db.flush()
    
    # Update quote status
    if quote:
        quote.appointment_id = appointment.id
        quote.status = QuoteStatus.BOOKED
    
    db.commit()
    
    return JSONResponse({"status": "success"})


# ─── Admin Routes ────────────────────────────────────────────────────────────

@app.get(
    "/admin/quotes",
    response_class=HTMLResponse,
    dependencies=[Depends(require_admin)],
)
async def admin_quotes_page(request: Request, db: Session = Depends(get_db)):
    """Admin page to view all quotes."""
    quotes = db.query(Quote).order_by(Quote.created_at.desc()).all()
    return render_template(request, "admin/quotes.html", {"quotes": quotes})


@app.get(
    "/admin/pricing-rules",
    response_class=HTMLResponse,
    dependencies=[Depends(require_admin)],
)
async def admin_pricing_rules_page(request: Request, db: Session = Depends(get_db)):
    """Admin page to edit pricing rules."""
    rules = db.query(PricingRule).order_by(PricingRule.brand, PricingRule.category).all()
    return render_template(request, "admin/pricing_rules.html", {"rules": rules})


@app.post("/admin/pricing-rules", dependencies=[Depends(require_admin)])
async def update_pricing_rule(
    rule_id: Optional[int] = Form(None),
    brand: Optional[str] = Form(None),
    category: Optional[str] = Form(None),
    name: Optional[str] = Form(None),
    base_amount: float = Form(...),
    multiplier: Optional[float] = Form(None),
    is_active: bool = Form(True),
    project_type: Optional[str] = Form(None),
    finish_tier: Optional[str] = Form(None),
    zone: Optional[str] = Form(None),
    db: Session = Depends(get_db),
):
    """Create a pricing rule (no rule_id) or update an existing one."""
    if not math.isfinite(base_amount) or base_amount < 0:
        raise HTTPException(status_code=400, detail="base_amount must be a non-negative number")
    if multiplier is not None and (not math.isfinite(multiplier) or multiplier <= 0):
        raise HTTPException(status_code=400, detail="multiplier must be greater than zero")

    def _clean(value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        return value or None

    if rule_id is None:
        brand = _clean(brand)
        category = _clean(category)
        name = _clean(name)
        if not brand or brand not in {"construction", "broom"}:
            raise HTTPException(status_code=400, detail="brand must be construction or broom")
        if not category or not name:
            raise HTTPException(status_code=400, detail="category and name are required")
        rule = PricingRule(
            brand=brand,
            category=category,
            name=name,
            base_amount=base_amount,
            multiplier=multiplier if multiplier is not None else 1.0,
            project_type=_clean(project_type),
            finish_tier=_clean(finish_tier),
            zone=_clean(zone),
            is_active=is_active,
        )
        db.add(rule)
        db.commit()
        db.refresh(rule)
        return JSONResponse({
            "success": True,
            "message": "Pricing rule created",
            "rule_id": rule.id,
        })
    rule = db.query(PricingRule).filter(PricingRule.id == rule_id).first()
    if not rule:
        raise HTTPException(status_code=404, detail="Rule not found")
    
    rule.base_amount = base_amount
    if multiplier is not None:
        rule.multiplier = multiplier
    clean_name = _clean(name)
    if clean_name:
        rule.name = clean_name
    if project_type is not None:
        rule.project_type = _clean(project_type)
    if finish_tier is not None:
        rule.finish_tier = _clean(finish_tier)
    if zone is not None:
        rule.zone = _clean(zone)
    rule.is_active = is_active
    rule.updated_at = datetime.utcnow()
    
    db.commit()
    
    return JSONResponse({
        "success": True,
        "message": "Pricing rule updated",
        "rule_id": rule.id,
    })


# ─── Quote Detail & Photo Serving ─────────────────────────────────────────────

@app.get("/api/quote/{quote_id}/detail", dependencies=[Depends(require_admin)])
async def get_quote_detail(quote_id: int, db: Session = Depends(get_db)):
    """Get full quote details including photos and analysis."""
    quote = db.query(Quote).filter(Quote.id == quote_id).first()
    if not quote:
        raise HTTPException(status_code=404, detail="Quote not found")
    
    photos = db.query(Photo).filter(Photo.quote_id == quote_id).order_by(Photo.photo_order).all()
    vision_analysis = db.query(VisionAnalysis).filter(VisionAnalysis.quote_id == quote_id).first()
    
    return JSONResponse({
        "quote": {
            "id": quote.id,
            "brand": quote.brand,
            "status": quote.status.value,
            "customer_name": quote.customer_name,
            "customer_email": quote.customer_email,
            "customer_phone": quote.customer_phone,
            "property_address": quote.property_address,
            "zip_code": quote.zip_code,
            "square_footage": quote.square_footage,
            "project_type": quote.project_type,
            "finish_tier": quote.finish_tier,
            "bedrooms": quote.bedrooms,
            "bathrooms": quote.bathrooms,
            "service_type": quote.service_type,
            "add_ons": quote.add_ons,
            "base_price": quote.base_price,
            "final_price": quote.final_price,
            "adjustments": quote.adjustments or [],
            "customer_notes": quote.customer_notes,
            "admin_notes": quote.admin_notes,
            "created_at": quote.created_at.isoformat() if quote.created_at else None,
        },
        "photos": [
            {
                "id": p.id,
                "filename": p.filename,
                "file_size": p.file_size,
                "mime_type": p.mime_type,
                "room_type": p.room_type,
                "created_at": p.created_at.isoformat() if p.created_at else None,
            }
            for p in photos
        ],
        "vision_analysis": {
            "id": vision_analysis.id,
            "provider": vision_analysis.provider,
            "model": vision_analysis.model,
            "extracted_data": vision_analysis.extracted_data,
            "confidence_score": vision_analysis.confidence_score,
            "red_flags": vision_analysis.red_flags,
            "processing_time_seconds": vision_analysis.processing_time_seconds,
            "processed_at": vision_analysis.processed_at.isoformat() if vision_analysis.processed_at else None,
        } if vision_analysis else None,
    })


@app.get("/api/photo/{photo_id}", dependencies=[Depends(require_admin)])
async def serve_photo(photo_id: int, db: Session = Depends(get_db)):
    """Serve an uploaded photo file."""
    from fastapi.responses import FileResponse
    
    photo = db.query(Photo).filter(Photo.id == photo_id).first()
    if not photo:
        raise HTTPException(status_code=404, detail="Photo not found")
    
    file_path = Path(photo.file_path)
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Photo file not found on disk")
    
    return FileResponse(
        path=str(file_path),
        media_type=photo.mime_type,
        filename=photo.filename,
    )


@app.post("/admin/quotes/{quote_id}/approve", dependencies=[Depends(require_admin)])
async def approve_quote(quote_id: int, db: Session = Depends(get_db)):
    """Admin approves a quote for sending."""
    quote = db.query(Quote).filter(Quote.id == quote_id).first()
    if not quote:
        raise HTTPException(status_code=404, detail="Quote not found")
    
    quote.status = QuoteStatus.SENT
    db.commit()
    
    return JSONResponse({"success": True, "message": f"Quote #{quote_id} approved and marked as sent"})


# ─── Schedule & Deposit Routes ───────────────────────────────────────────────

@app.get("/schedule", response_class=HTMLResponse)
async def schedule_page(
    request: Request,
    brand: str = "construction",
    quote_id: Optional[int] = None,
    access_token: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Display Cal.com scheduling widget."""
    context = {
        "request": request,
        "brand": brand,
        "calcom_construction_slug": CALCOM_CONSTRUCTION_SLUG,
        "calcom_broom_slug": CALCOM_BROOM_SLUG,
    }
    if not quote_id or quote_id < 1:
        raise HTTPException(status_code=400, detail="A quote is required to book")
    require_quote_access(quote_id, access_token)
    quote = db.query(Quote).filter(Quote.id == quote_id).first()
    if not quote:
        raise HTTPException(status_code=404, detail="Quote not found")
    if quote.final_price is None:
        raise HTTPException(status_code=409, detail="Quote is not ready for scheduling")
    context["brand"] = quote.brand
    notes_parts = [
        f"Quote #{quote.id}",
        f"QREF:{access_token}",
        (quote.property_address or "").replace("\n", ", "),
        f"ZIP: {quote.zip_code or ''}",
        f"{quote.square_footage or 0:.0f} sqft",
    ]
    if quote.brand == "construction":
        notes_parts.extend([
            f"Project: {quote.project_type or 'N/A'}",
            f"Tier: {quote.finish_tier or 'standard'}",
        ])
    else:
        notes_parts.extend([
            f"{quote.bedrooms or 0}BR/{quote.bathrooms or 0}BA",
            f"Service: {quote.service_type or 'turnover'}",
        ])
    context.update({
        "access_token": access_token,
        "quote_id": quote.id,
        "customer_name": quote.customer_name,
        "customer_email": quote.customer_email,
        "property_address": quote.property_address,
        "zip_code": quote.zip_code,
        "square_footage": quote.square_footage,
        "project_type": quote.project_type,
        "finish_tier": quote.finish_tier,
        "bedrooms": quote.bedrooms,
        "bathrooms": quote.bathrooms,
        "service_type": quote.service_type,
        "final_price": quote.final_price,
        "quote_type": "conditional_fixed" if quote.brand == "construction" else "instant_guaranteed",
        "calcom_prefill": {
            "name": quote.customer_name or "",
            "email": quote.customer_email or "",
            "notes": " | ".join(part for part in notes_parts if part),
        },
    })
    
    response = render_template(request, "schedule.html", context)
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.get("/deposit-instructions/{quote_id}", response_class=HTMLResponse)
async def deposit_instructions_page(
    quote_id: int,
    request: Request,
    access_token: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Display Zelle/ACH deposit instructions after quote acceptance."""
    require_quote_access(quote_id, access_token)
    quote = db.query(Quote).filter(Quote.id == quote_id).first()
    if not quote:
        raise HTTPException(status_code=404, detail="Quote not found")
    if quote.final_price is None:
        raise HTTPException(status_code=409, detail="Quote is not ready for payment")
    
    # Calculate deposit amount
    if quote.brand == "construction":
        deposit_amount = (quote.final_price or 0) * 0.30  # 30% deposit
    else:
        deposit_amount = quote.final_price or 0  # Full payment for cleaning
    
    # Get adjustments for itemized display
    adjustments = []
    if isinstance(quote.adjustments, list):
        adjustments = [
            item for item in quote.adjustments
            if isinstance(item, dict)
            and item.get("description") is not None
            and isinstance(item.get("line_total"), (int, float))
        ]
    
    response = render_template(request, "deposit_instructions.html", {
        "quote": quote,
        "access_token": access_token,
        "deposit_amount": deposit_amount,
        "adjustments": adjustments,
        "zelle_handle": ZELLE_HANDLE,
        "ach_routing": ACH_ROUTING,
        "ach_account": ACH_ACCOUNT,
        "bank_name": BANK_NAME,
    })
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.post("/api/quotes/{quote_id}/accept")
async def accept_quote(
    quote_id: int,
    request: Request,
    access_token: Optional[str] = Header(None, alias="X-Quote-Access-Token"),
    db: Session = Depends(get_db),
):
    """Customer accepts a quote — trigger deposit instructions + email."""
    require_quote_access(quote_id, access_token or request.query_params.get("access_token"))
    quote = db.query(Quote).filter(Quote.id == quote_id).first()
    if not quote:
        raise HTTPException(status_code=404, detail="Quote not found")
    if quote.final_price is None:
        raise HTTPException(status_code=409, detail="Quote is not ready for acceptance")
    
    # Calculate deposit
    if quote.brand == "construction":
        deposit_amount = (quote.final_price or 0) * 0.30
    else:
        deposit_amount = quote.final_price or 0
    
    # Build scope description
    if quote.brand == "construction":
        scope_desc = (
            f"{(quote.project_type or 'project').replace('_', ' ').title()} — "
            f"{quote.square_footage or 0:,.0f} sq ft at {quote.finish_tier or 'standard'} tier\n"
            f"Location: {quote.property_address} (ZIP {quote.zip_code})"
        )
    else:
        scope_desc = (
            f"{(quote.service_type or 'cleaning').replace('_', ' ').title()} — "
            f"{quote.bedrooms or 0}BR / {quote.bathrooms or 0}BA, {quote.square_footage or 0:,.0f} sq ft\n"
            f"Location: {quote.property_address} (ZIP {quote.zip_code})"
        )
        if quote.add_ons:
            scope_desc += f"\nAdd-ons: {', '.join(quote.add_ons)}"
    
    # Update quote status
    quote.status = QuoteStatus.APPROVED
    db.commit()
    
    # Send deposit instructions email
    access_token = create_quote_access_token(quote.id)
    base_url = (
        CONSTRUCTION_BASE_URL
        if quote.brand == "construction"
        else BASE_URL
    ).rstrip("/")
    schedule_url = (
        f"{base_url}/schedule?brand={quote.brand}&quote_id={quote.id}"
        f"&access_token={access_token}"
    )
    
    await email_service.send_deposit_instructions(
        customer_name=quote.customer_name,
        customer_email=quote.customer_email,
        quote_id=quote.id,
        brand=quote.brand,
        scope_description=scope_desc,
        deposit_amount=deposit_amount,
        final_price=quote.final_price or 0,
        schedule_url=schedule_url,
    )
    
    return JSONResponse({
        "success": True,
        "redirect_url": f"/deposit-instructions/{quote.id}?access_token={access_token}",
        "deposit_amount": deposit_amount,
    })


# ─── Review Funnel Routes ───────────────────────────────────────────────────

@app.get("/review", response_class=HTMLResponse)
async def review_gate_page(request: Request):
    """Display the 5-star review gate."""
    return render_template(request, "review_gate.html", {
        "google_review_url": GOOGLE_REVIEW_URL,
        "facebook_review_url": FACEBOOK_REVIEW_URL,
        "yelp_review_url": YELP_REVIEW_URL,
    })


@app.post("/api/reviews/submit")
async def submit_review(
    customer_name: str = Form(...),
    customer_email: str = Form(...),
    rating: int = Form(...),
    feedback: str = Form(""),
    brand: str = Form("broom"),
    db: Session = Depends(get_db),
):
    """Submit a review — routes positive to public sites, negative to owner."""
    brand = _normalize_brand(brand)
    customer_name = _clean_text(customer_name, 255)
    customer_email = _clean_text(customer_email, 254).lower()
    feedback = _clean_text(feedback, 4000)
    if not customer_name:
        raise HTTPException(status_code=400, detail="Customer name is required")
    if not _valid_email(customer_email):
        raise HTTPException(status_code=400, detail="A valid email address is required")
    if not (1 <= rating <= 5):
        raise HTTPException(status_code=400, detail="Rating must be between 1 and 5")

    review = CustomerReview(
        customer_name=customer_name,
        customer_email=customer_email,
        rating=rating,
        feedback_text=feedback,
        brand=brand,
        routed_to_public=(rating >= 4),
        routed_to_owner=(rating <= 3),
    )
    db.add(review)
    db.commit()
    
    # If negative, email owner immediately
    if rating <= 3:
        try:
            await email_service.send_negative_feedback_alert(
                customer_name=customer_name,
                customer_email=customer_email,
                rating=rating,
                feedback=feedback,
                brand=brand,
            )
        except Exception as exc:
            print(f"[review] negative feedback alert failed: {exc}", flush=True)
    
    return JSONResponse({
        "success": True,
        "routed_to_public": rating >= 4,
        "routed_to_owner": rating <= 3,
        "message": "Thank you for your feedback!",
    })


# ─── Local SEO: City Landing Pages, Sitemap, Robots ─────────────────────────

@app.get("/areas/{city_slug}", response_class=HTMLResponse)
async def city_landing_page(city_slug: str, request: Request):
    """Programmatic city landing page for local SEO."""
    city_data = get_city_page(city_slug)
    if not city_data:
        raise HTTPException(status_code=404, detail="Area not found")
    
    schema = build_json_ld_schema(city_data)
    
    return render_template(request, "city_landing.html", {
        "city": city_data,
        "schema": schema,
        "all_cities": CITY_PAGES,
    })


@app.get("/sitemap.xml")
async def sitemap():
    """Dynamic XML sitemap for SEO."""
    from fastapi.responses import Response
    
    base_url = BASE_URL
    city_slugs = get_all_city_slugs()
    
    xml = '<?xml version="1.0" encoding="UTF-8"?>\n'
    xml += '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    
    # Static pages that return 200 (the app mounts on the main domain root
    # behind the reverse proxy, so there is no standalone "/" route here).
    static_pages = [
        "/instant-quote?brand=broom",
        "/instant-quote?brand=construction",
        "/review",
    ]
    
    for page in static_pages:
        loc = xml_escape(f"{base_url}{page}")
        xml += f"  <url>\n    <loc>{loc}</loc>\n    <changefreq>weekly</changefreq>\n    <priority>0.8</priority>\n  </url>\n"
    
    # City landing pages
    for slug in city_slugs:
        loc = xml_escape(f"{base_url}/areas/{slug}")
        xml += f"  <url>\n    <loc>{loc}</loc>\n    <changefreq>monthly</changefreq>\n    <priority>0.7</priority>\n  </url>\n"
    
    xml += "</urlset>"
    
    return Response(content=xml, media_type="application/xml")


@app.get("/robots.txt")
async def robots_txt():
    """Robots.txt for search engine crawlers."""
    from fastapi.responses import Response
    
    content = """User-agent: *
Allow: /
Disallow: /admin/
Disallow: /api/
Disallow: /static/

Sitemap: {}/sitemap.xml
""".format(BASE_URL)
    
    return Response(content=content, media_type="text/plain")


# ─── Admin Marketing Routes ─────────────────────────────────────────────────

@app.get(
    "/admin/marketing",
    response_class=HTMLResponse,
    dependencies=[Depends(require_admin)],
)
async def admin_marketing_page(request: Request, db: Session = Depends(get_db)):
    """Admin marketing dashboard — social media post generator."""
    posts = db.query(MarketingPost).order_by(MarketingPost.created_at.desc()).limit(50).all()
    return render_template(request, "admin/marketing.html", {
        "posts": posts,
    })


@app.get(
    "/admin/marketing/completed-photos",
    dependencies=[Depends(require_admin)],
)
async def get_completed_photos(db: Session = Depends(get_db)):
    """Get photos from completed/booked quotes for marketing use."""
    completed_quotes = db.query(Quote).filter(
        Quote.status.in_([QuoteStatus.COMPLETED, QuoteStatus.BOOKED, QuoteStatus.APPROVED])
    ).all()
    
    photo_list = []
    for quote in completed_quotes:
        for photo in quote.photos:
            photo_list.append({
                "id": photo.id,
                "quote_id": quote.id,
                "filename": photo.filename,
                "brand": quote.brand,
            })
    
    return JSONResponse({"photos": photo_list})


@app.post("/admin/marketing/post", dependencies=[Depends(require_admin)])
async def create_marketing_post(request: Request, db: Session = Depends(get_db)):
    """Create a marketing post draft from completed-job photos.

    Automatic publishing to Google Business Profile / Facebook is not
    implemented yet, so this never claims a post went out: it records the
    draft and reports ``published: False``.
    """
    try:
        body = await request.json()
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Request body must be valid JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")

    brand = _normalize_brand(body.get("brand") or "broom")
    caption = _clean_text(body.get("caption"), 5000)
    if not caption:
        raise HTTPException(status_code=400, detail="Caption is required")
    hashtags = _clean_text(body.get("hashtags"), 500)
    city_slug = _clean_text(body.get("city_slug"), 100) or None
    platform = _clean_text(body.get("platform"), 20).lower() or None
    if platform not in (None, "google", "facebook"):
        raise HTTPException(status_code=400, detail="Unsupported publishing platform")
    raw_photo_ids = body.get("photo_ids") or []
    if not isinstance(raw_photo_ids, list) or any(
        not isinstance(pid, int) or isinstance(pid, bool) for pid in raw_photo_ids
    ):
        raise HTTPException(status_code=400, detail="photo_ids must be a list of integers")
    photo_ids = raw_photo_ids[:30]

    post = MarketingPost(
        brand=brand,
        caption=caption,
        hashtags=hashtags,
        city_slug=city_slug,
        photo_ids=photo_ids,
        status="draft",
    )

    # Platform publishing requires provider credentials/API wiring that is not
    # configured in this service. Save the post as a draft and say so instead
    # of marking it published and claiming a post went live.
    if platform:
        db.add(post)
        db.commit()
        db.refresh(post)
        return JSONResponse({
            "success": False,
            "post_id": post.id,
            "published": False,
            "message": f"Saved as draft — {platform} publishing is not configured",
            "error": f"{platform} publishing is not configured",
        })

    db.add(post)
    db.commit()
    db.refresh(post)

    return JSONResponse({
        "success": True,
        "published": False,
        "post_id": post.id,
        "message": "Marketing post saved as draft",
    })


# ─── Health Check ────────────────────────────────────────────────────────────

@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {"status": "ok", "timestamp": datetime.utcnow().isoformat()}


# ─── Startup ─────────────────────────────────────────────────────────────────

@app.on_event("startup")
async def startup_event():
    """Initialize database and seed default pricing rules."""
    
    # Seed default pricing rules if none exist
    db = SessionLocal()
    existing_rules = db.query(PricingRule).count()
    
    if existing_rules == 0:
        # Seed construction rules
        for project_type, rate in DEFAULT_PRICING_RULES["construction"]["base_rate"].items():
            db.add(PricingRule(
                brand="construction",
                category="base_rate",
                name=f"{project_type} per sqft",
                base_amount=rate,
                project_type=project_type,
            ))
        
        # Seed cleaning rules
        db.add(PricingRule(
            brand="broom",
            category="base_rate",
            name="Base cleaning fee",
            base_amount=DEFAULT_PRICING_RULES["broom"]["base_rate"],
        ))
        db.add(PricingRule(
            brand="broom",
            category="per_bedroom",
            name="Per bedroom",
            base_amount=DEFAULT_PRICING_RULES["broom"]["per_bedroom"],
        ))
        db.add(PricingRule(
            brand="broom",
            category="per_bathroom",
            name="Per bathroom",
            base_amount=DEFAULT_PRICING_RULES["broom"]["per_bathroom"],
        ))
        
        db.commit()
    
    db.close()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
