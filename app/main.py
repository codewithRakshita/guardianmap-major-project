from datetime import datetime
from pathlib import Path
import json
import re
import time

from fastapi import (
    FastAPI,
    Depends,
    HTTPException,
    UploadFile,
    File,
    Form,
)
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session

from app.core.database import Base, engine, get_db
from app.core.security import (
    hash_password,
    verify_password,
    create_access_token,
)
from app.api.deps import current_user
from app.models.models import (
    User,
    TrustedContact,
    SavedPlace,
    SafetyReport,
    Trip,
)
from app.schemas.schemas import (
    RegisterIn,
    LoginIn,
    ContactIn,
    PlaceIn,
    ReportIn,
    RouteIn,
    TripIn,
    SettingsIn,
)
from app.services.navigation import (
    real_routes,
    score_route,
    distance_to_route_km,
)
from app.services.safety_ml import load_model
from app.services.infrastructure_safety import assess_route_infrastructure
from app.services.ai import answer


BASE = Path(__file__).resolve().parent

app = FastAPI(
    title="GuardianMap Major Project",
    version="1.0.0",
)

app.mount(
    "/static",
    StaticFiles(directory=BASE / "static"),
    name="static",
)


@app.on_event("startup")
def startup():
    """Prepare database and preload the ML model before serving requests."""
    Base.metadata.create_all(bind=engine)

    model_started = time.perf_counter()
    try:
        load_model()
        print(
            "[DYUTA STARTUP] Safety ML model preloaded in "
            f"{time.perf_counter() - model_started:.3f} seconds"
        )
    except Exception as error:
        print("[DYUTA STARTUP] Safety ML model preload failed:", repr(error))


@app.get("/", response_class=HTMLResponse)
async def home():
    return (BASE / "templates" / "index.html").read_text(encoding="utf-8")


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "project": "GuardianMap Major Project",
        "time": datetime.utcnow().isoformat(),
    }


# -------------------------------------------------------------------
# Authentication
# -------------------------------------------------------------------

@app.post("/api/auth/register")
def register(data: RegisterIn, db: Session = Depends(get_db)):
    email = data.email.strip().lower()
    existing_user = db.query(User).filter(User.email == email).first()

    if existing_user:
        raise HTTPException(
            status_code=409,
            detail="An account with this email already exists. Please log in.",
        )

    user = User(
        name=data.name.strip(),
        email=email,
        password_hash=hash_password(data.password),
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    token = create_access_token({"sub": str(user.id)})
    return {
        "message": "Account created successfully.",
        "token": token,
        "user": {
            "id": user.id,
            "name": user.name,
            "email": user.email,
            "safety_mode": user.safety_mode,
            "dark_mode": user.dark_mode,
        },
    }


@app.post("/api/auth/login")
def login(data: LoginIn, db: Session = Depends(get_db)):
    email = data.email.strip().lower()

    # bcrypt supports passwords up to 72 bytes.
    if len(data.password.encode("utf-8")) > 72:
        raise HTTPException(
            status_code=400,
            detail="Password must be 72 bytes or fewer.",
        )

    user = db.query(User).filter(User.email == email).first()
    if not user or not verify_password(data.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password.")

    token = create_access_token({"sub": str(user.id)})
    return {
        "message": "Login successful.",
        "token": token,
        "user": {
            "id": user.id,
            "name": user.name,
            "email": user.email,
            "safety_mode": user.safety_mode,
            "dark_mode": user.dark_mode,
        },
    }


@app.get("/api/auth/me")
def me(user: User = Depends(current_user)):
    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "safety_mode": user.safety_mode,
        "dark_mode": user.dark_mode,
    }


# -------------------------------------------------------------------
# Trusted Circle
# -------------------------------------------------------------------

@app.get("/api/contacts")
def list_contacts(
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    contacts = db.query(TrustedContact).filter(TrustedContact.user_id == user.id).all()
    return [
        {
            "id": item.id,
            "name": item.name,
            "relation": item.relation,
            "phone": item.phone,
        }
        for item in contacts
    ]


@app.post("/api/contacts")
def add_contact(
    data: ContactIn,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    try:
        contact = TrustedContact(
            user_id=user.id,
            name=data.name,
            relation=data.relation,
            phone=data.phone,
        )
        db.add(contact)
        db.commit()
        db.refresh(contact)
        return {
            "id": contact.id,
            "name": contact.name,
            "relation": contact.relation,
            "phone": contact.phone,
        }
    except Exception as error:
        db.rollback()
        print("ERROR ADDING CONTACT:", str(error))
        raise HTTPException(
            status_code=500,
            detail="Could not save the trusted contact.",
        )


@app.delete("/api/contacts/{contact_id}")
def delete_contact(
    contact_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    contact = (
        db.query(TrustedContact)
        .filter(
            TrustedContact.id == contact_id,
            TrustedContact.user_id == user.id,
        )
        .first()
    )
    if not contact:
        raise HTTPException(status_code=404, detail="Contact not found.")
    db.delete(contact)
    db.commit()
    return {"ok": True}


# -------------------------------------------------------------------
# Saved Places
# -------------------------------------------------------------------

@app.get("/api/places")
def list_places(
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    places = db.query(SavedPlace).filter(SavedPlace.user_id == user.id).all()
    return [
        {
            "id": place.id,
            "label": place.label,
            "address": place.address,
            "latitude": place.latitude,
            "longitude": place.longitude,
        }
        for place in places
    ]


@app.post("/api/places")
def add_place(
    data: PlaceIn,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    place = SavedPlace(
        user_id=user.id,
        label=data.label,
        address=data.address,
        latitude=data.latitude,
        longitude=data.longitude,
    )
    db.add(place)
    db.commit()
    db.refresh(place)
    return {
        "id": place.id,
        "label": place.label,
        "address": place.address,
        "latitude": place.latitude,
        "longitude": place.longitude,
    }


@app.delete("/api/places/{place_id}")
def delete_place(
    place_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    place = (
        db.query(SavedPlace)
        .filter(
            SavedPlace.id == place_id,
            SavedPlace.user_id == user.id,
        )
        .first()
    )
    if not place:
        raise HTTPException(status_code=404, detail="Saved place not found.")
    db.delete(place)
    db.commit()
    return {"ok": True, "message": "Saved place deleted successfully."}


# -------------------------------------------------------------------
# Safety Reports
# -------------------------------------------------------------------

@app.post("/api/reports/analyze")
def analyze_safety_report(
    payload: dict,
    user: User = Depends(current_user),
):
    description = str(payload.get("description", "")).strip()
    if not description:
        raise HTTPException(status_code=400, detail="Please describe the safety incident.")
    if len(description) < 10:
        raise HTTPException(
            status_code=400,
            detail="Please provide more details about the incident.",
        )

    prompt = f'''
You are Guardian AI, an AI assistant for a personal safety application.

Analyze the following community safety incident.

Incident description:
"{description}"

Classify it into exactly one of these categories:
- Low lighting
- Harassment
- Unsafe road
- Suspicious activity
- Emergency

Choose a severity from 1 to 5:
1 = Low
2 = Mild
3 = Moderate
4 = High
5 = Critical

Choose a risk level:
LOW
MODERATE
HIGH
CRITICAL

Return ONLY valid JSON using exactly this structure:
{{
    "category": "one allowed category",
    "severity": 1,
    "risk_level": "LOW",
    "confidence": 90,
    "reason": "short explanation",
    "recommendation": "short safety recommendation"
}}

Do not include markdown or extra explanation.
'''

    try:
        ai_result = answer(prompt, None)
        if not isinstance(ai_result, dict):
            raise ValueError("Guardian AI returned an invalid response.")

        raw_answer = str(ai_result.get("answer", "")).strip()
        if not raw_answer:
            raise ValueError("Guardian AI returned an empty response.")
        if raw_answer.startswith("Guardian AI could not answer"):
            raise ValueError(raw_answer)

        raw_answer = re.sub(r"^```json\s*", "", raw_answer, flags=re.IGNORECASE)
        raw_answer = re.sub(r"^```\s*", "", raw_answer)
        raw_answer = re.sub(r"\s*```$", "", raw_answer).strip()
        analysis = json.loads(raw_answer)

        allowed_categories = {
            "Low lighting",
            "Harassment",
            "Unsafe road",
            "Suspicious activity",
            "Emergency",
        }
        if analysis.get("category") not in allowed_categories:
            analysis["category"] = "Suspicious activity"

        analysis["severity"] = max(1, min(5, int(analysis.get("severity", 3))))
        allowed_risk_levels = {"LOW", "MODERATE", "HIGH", "CRITICAL"}
        risk_level = str(analysis.get("risk_level", "MODERATE")).upper()
        if risk_level not in allowed_risk_levels:
            risk_level = "MODERATE"
        analysis["risk_level"] = risk_level
        analysis["confidence"] = max(50, min(99, int(analysis.get("confidence", 75))))
        analysis["reason"] = str(
            analysis.get("reason", "Guardian AI analyzed the reported incident.")
        )
        analysis["recommendation"] = str(
            analysis.get("recommendation", "Stay alert and avoid unnecessary risk.")
        )
        return analysis
    except Exception as error:
        print("GUARDIAN AI REPORT ANALYSIS ERROR:", str(error))
        raise HTTPException(
            status_code=500,
            detail="Guardian AI could not analyze the incident.",
        )


@app.post("/api/reports")
async def create_report(
    category: str = Form(...),
    severity: int = Form(...),
    description: str = Form(...),
    latitude: float = Form(...),
    longitude: float = Form(...),
    confidential: bool = Form(False),
    evidence: UploadFile | None = File(None),
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    if severity < 1 or severity > 5:
        raise HTTPException(status_code=400, detail="Severity must be between 1 and 5.")

    evidence_path = None
    evidence_type = None
    if evidence:
        allowed_types = {
            "image/jpeg": "image",
            "image/png": "image",
            "image/webp": "image",
            "video/mp4": "video",
            "video/webm": "video",
            "audio/mpeg": "audio",
            "audio/wav": "audio",
            "audio/webm": "audio",
        }
        if evidence.content_type not in allowed_types:
            raise HTTPException(
                status_code=400,
                detail="Only image, video and audio evidence is allowed.",
            )

        max_file_size = 25 * 1024 * 1024
        file_data = await evidence.read()
        if len(file_data) > max_file_size:
            raise HTTPException(
                status_code=400,
                detail="Evidence file must be smaller than 25 MB.",
            )

        evidence_type = allowed_types[evidence.content_type]
        upload_dir = Path("data/private_evidence")
        upload_dir.mkdir(parents=True, exist_ok=True)
        safe_name = (
            f"{user.id}_"
            f"{datetime.utcnow().strftime('%Y%m%d%H%M%S%f')}_"
            f"{Path(evidence.filename or 'evidence').name}"
        )
        file_path = upload_dir / safe_name
        with file_path.open("wb") as buffer:
            buffer.write(file_data)
        evidence_path = str(file_path)

    report = SafetyReport(
        user_id=user.id,
        category=category,
        severity=severity,
        description=description,
        latitude=latitude,
        longitude=longitude,
        confidential=confidential,
        evidence_path=evidence_path,
        evidence_type=evidence_type,
        review_status="pending",
        status="confidential" if confidential else "active",
    )
    db.add(report)
    db.commit()
    db.refresh(report)
    return {
        "status": "created",
        "report_id": report.id,
        "confidential": confidential,
        "evidence_uploaded": evidence_path is not None,
        "review_status": report.review_status,
        "message": (
            "Your confidential report has been securely submitted for review."
            if confidential
            else "Safety report submitted successfully."
        ),
    }


@app.get("/api/reports")
def reports(db: Session = Depends(get_db)):
    rows = (
        db.query(SafetyReport)
        .filter(
            SafetyReport.status == "active",
            SafetyReport.confidential.is_(False),
        )
        .order_by(SafetyReport.created_at.desc())
        .limit(100)
        .all()
    )
    return [
        {
            "id": report.id,
            "category": report.category,
            "severity": report.severity,
            "description": report.description,
            "latitude": report.latitude,
            "longitude": report.longitude,
            "verified": report.verified,
            "created_at": report.created_at.isoformat(),
        }
        for report in rows
    ]


@app.get("/api/reports/my-confidential")
def my_confidential_reports(
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    rows = (
        db.query(SafetyReport)
        .filter(
            SafetyReport.user_id == user.id,
            SafetyReport.confidential.is_(True),
        )
        .order_by(SafetyReport.created_at.desc())
        .all()
    )
    return [
        {
            "id": report.id,
            "category": report.category,
            "severity": report.severity,
            "description": report.description,
            "review_status": report.review_status,
            "created_at": report.created_at.isoformat(),
            "evidence_uploaded": report.evidence_path is not None,
        }
        for report in rows
    ]


@app.get("/api/admin/confidential-reports")
def confidential_reports(
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    if user.role != "admin":
        raise HTTPException(
            status_code=403,
            detail="You are not authorized to access confidential reports.",
        )

    rows = (
        db.query(SafetyReport)
        .filter(SafetyReport.confidential.is_(True))
        .order_by(SafetyReport.created_at.desc())
        .limit(100)
        .all()
    )
    return [
        {
            "id": report.id,
            "category": report.category,
            "severity": report.severity,
            "description": report.description,
            "latitude": report.latitude,
            "longitude": report.longitude,
            "verified": report.verified,
            "evidence_path": report.evidence_path,
            "evidence_type": report.evidence_type,
            "review_status": report.review_status,
            "reviewed_by": report.reviewed_by,
            "reviewed_at": report.reviewed_at.isoformat() if report.reviewed_at else None,
            "created_at": report.created_at.isoformat(),
        }
        for report in rows
    ]


# -------------------------------------------------------------------
# My Safety Dashboard
# -------------------------------------------------------------------

@app.get("/api/my-safety")
def my_safety(
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    trips = (
        db.query(Trip)
        .filter(Trip.user_id == user.id)
        .order_by(Trip.created_at.desc())
        .all()
    )
    user_reports = db.query(SafetyReport).filter(SafetyReport.user_id == user.id).all()

    total_trips = len(trips)
    average_safety_score = (
        round(sum(trip.safety_score for trip in trips) / total_trips, 1)
        if total_trips
        else 0
    )
    total_distance = round(sum(trip.distance_km for trip in trips), 2)
    total_duration = round(sum(trip.duration_min for trip in trips), 1)
    emergency_reports = sum(
        1 for report in user_reports
        if (report.category or "").lower() == "emergency"
    )
    recent_trips = [
        {
            "id": trip.id,
            "destination": trip.destination_name,
            "safety_score": trip.safety_score,
            "distance_km": trip.distance_km,
            "duration_min": trip.duration_min,
            "status": trip.status,
            "created_at": trip.created_at.isoformat(),
        }
        for trip in trips[:10]
    ]
    return {
        "overall_safety_score": average_safety_score,
        "total_trips": total_trips,
        "total_distance_km": total_distance,
        "total_duration_min": total_duration,
        "total_reports": len(user_reports),
        "emergency_reports": emergency_reports,
        "recent_trips": recent_trips,
    }


# -------------------------------------------------------------------
# Navigation
# -------------------------------------------------------------------

@app.post("/api/navigation/route")
async def navigation(
    data: RouteIn,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    request_started = time.perf_counter()
    route_started = time.perf_counter()

    # Step 1: Retrieve actual road routes.
    try:
        routes = await real_routes(
            data.origin_lat,
            data.origin_lng,
            data.destination_lat,
            data.destination_lng,
            data.mode,
        )
    except HTTPException:
        raise
    except Exception as error:
        print("[DYUTA] Routing provider error:", repr(error))
        raise HTTPException(
            status_code=502,
            detail="The routing provider could not calculate this route.",
        )

    print(
        "[DYUTA PERFORMANCE] Road routing: "
        f"{time.perf_counter() - route_started:.3f} seconds"
    )
    if not routes:
        raise HTTPException(
            status_code=502,
            detail="The routing provider returned no usable routes.",
        )

    # Step 2: Load public community reports.
    report_started = time.perf_counter()
    try:
        community_reports = (
            db.query(SafetyReport)
            .filter(
                SafetyReport.status == "active",
                SafetyReport.confidential.is_(False),
            )
            .order_by(SafetyReport.created_at.desc())
            .limit(1000)
            .all()
        )
    except Exception as error:
        print("[DYUTA] Report query error:", repr(error))
        raise HTTPException(
            status_code=500,
            detail="Could not load community safety reports.",
        )

    print(
        "[DYUTA PERFORMANCE] Loading reports: "
        f"{time.perf_counter() - report_started:.3f} seconds"
    )

    # Private saved places are not public safety infrastructure.
    public_safe_place_count = 0
    route_safety_radius_km = 0.5
    scored_routes = []
    scoring_started = time.perf_counter()

    # Step 3: Assess each actual route.
    for route in routes:
        route_points = route.get("points") or []
        nearby_reports = []

        for report in community_reports:
            if report.latitude is None or report.longitude is None:
                continue

            # IMPORTANT: navigation.distance_to_route_km expects
            # (latitude, longitude, route_points), in that exact order.
            distance_from_route = distance_to_route_km(
                report.latitude,
                report.longitude,
                route_points,
            )

            if (
                distance_from_route is not None
                and distance_from_route <= route_safety_radius_km
            ):
                nearby_reports.append(report)

        # 3B. Existing ML assessment.
        try:
            ml_safety = score_route(
                route=route,
                reports=nearby_reports,
                safe_place_count=public_safe_place_count,
                current_hour=datetime.now().hour,
            )
        except Exception as error:
            print("[DYUTA] ML assessment error:", repr(error))
            ml_safety = {
                "safety_score": None,
                "risk_level": "UNKNOWN",
                "ml_prediction": None,
                "ml_probabilities": {},
                "explanation": "The ML assessment is currently unavailable.",
                "safety_features": [],
            }

        # 3C. Actual mapped infrastructure assessment.
        try:
            infrastructure = await assess_route_infrastructure(route_points)
        except Exception as error:
            print("[DYUTA] Infrastructure assessment error:", repr(error))
            infrastructure = {
                "available": False,
                "coverage": "unavailable",
                "facilities": [],
                "summary": "Infrastructure assessment could not be completed.",
                "limitations": [
                    "The infrastructure service returned an error.",
                    "Missing data must not be interpreted as evidence of safety.",
                ],
            }

        scored_routes.append({
            **route,
            **ml_safety,
            "nearby_report_count": len(nearby_reports),
            "verified_report_count": sum(
                1 for report in nearby_reports if report.verified
            ),
            "unverified_report_count": sum(
                1 for report in nearby_reports if not report.verified
            ),
            "route_safety_radius_km": route_safety_radius_km,
            "infrastructure_assessment": infrastructure,
        })

    print(
        "[DYUTA PERFORMANCE] Route assessment: "
        f"{time.perf_counter() - scoring_started:.3f} seconds"
    )

    if not scored_routes:
        raise HTTPException(status_code=502, detail="No routes could be assessed.")

    # Step 4: Identify fastest route and the route with the highest
    # available ML advisory score.
    fastest_route = min(
        scored_routes,
        key=lambda route: route.get("duration_min", float("inf")),
    )
    model_scored_routes = [
        route for route in scored_routes
        if route.get("safety_score") is not None
    ]
    model_highest_score_route = (
        max(
            model_scored_routes,
            key=lambda route: route.get("safety_score", 0),
        )
        if model_scored_routes
        else None
    )

    total_elapsed = time.perf_counter() - request_started
    print(
        "[DYUTA PERFORMANCE] Total navigation API: "
        f"{total_elapsed:.3f} seconds"
    )

    return {
        **fastest_route,
        "alternatives": scored_routes,
        "fastest_route_id": fastest_route["route_id"],
        "safest_route_id": (
            model_highest_score_route["route_id"]
            if model_highest_score_route
            else None
        ),
        "model_highest_score_route_id": (
            model_highest_score_route["route_id"]
            if model_highest_score_route
            else None
        ),
        "alternative_count": len(scored_routes),
        "performance_seconds": round(total_elapsed, 3),
        "safety_assessment_note": (
            "Route assessment combines mapped infrastructure evidence, "
            "community reports and an ML advisory estimate. "
            "Mapped locations are not proof of live availability. "
            "Missing reports or infrastructure data do not mean a route "
            "is safe. No route is guaranteed safe."
        ),
    }


# -------------------------------------------------------------------
# Safe Haven
# -------------------------------------------------------------------

@app.post("/api/navigation/safe-haven")
async def safe_haven(payload: dict):
    # Do not fabricate police stations, hospitals, or public places by
    # offsetting the user's coordinates. Connect a verified POI source first.
    raise HTTPException(
        status_code=503,
        detail=(
            "Verified nearby safe-haven data is not connected yet. "
            "No locations have been fabricated."
        ),
    )


# -------------------------------------------------------------------
# AI
# -------------------------------------------------------------------

@app.post("/api/ai/chat")
def ai_chat(payload: dict):
    question = str(payload.get("question", "")).strip()
    route = payload.get("route")
    if not question:
        raise HTTPException(status_code=400, detail="Ask Guardian AI a question.")
    return answer(question, route)


# -------------------------------------------------------------------
# Trips and Analytics
# -------------------------------------------------------------------

@app.post("/api/trips")
def save_trip(
    data: TripIn,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    trip = Trip(user_id=user.id, **data.model_dump())
    db.add(trip)
    db.commit()
    db.refresh(trip)
    return {"ok": True, "id": trip.id}


@app.get("/api/analytics")
def analytics(
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    trips = db.query(Trip).filter(Trip.user_id == user.id).all()
    total = len(trips)
    average_score = (
        round(sum(trip.safety_score for trip in trips) / total, 1)
        if total
        else 0
    )
    night_trips = sum(
        1 for trip in trips
        if trip.created_at and (trip.created_at.hour >= 20 or trip.created_at.hour < 6)
    )
    emergency_reports = (
        db.query(SafetyReport)
        .filter(
            SafetyReport.user_id == user.id,
            SafetyReport.category == "Emergency",
        )
        .count()
    )
    return {
        "total_trips": total,
        "average_safety_score": average_score,
        "night_trips": night_trips,
        "emergency_reports": emergency_reports,
    }


# -------------------------------------------------------------------
# Settings
# -------------------------------------------------------------------

@app.put("/api/settings")
def settings(
    data: SettingsIn,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    user.safety_mode = data.safety_mode
    user.dark_mode = data.dark_mode
    db.commit()
    db.refresh(user)
    return {
        "ok": True,
        "safety_mode": user.safety_mode,
        "dark_mode": user.dark_mode,
    }
