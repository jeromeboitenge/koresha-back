"""Seed the database with the marketplace's demo data.

Usage:  python -m app.seed            (refuses to run if users already exist)
        python -m app.seed --reset    (drops and recreates every table first — development only)
        python -m app.seed --samples  (only the labelled sample technicians; safe on a live site)

All timestamps are relative to "now" so dashboards always look current. Demo accounts share
the password in DEMO_PASSWORD.
"""

from __future__ import annotations

import argparse
import base64
import json
import random
import re
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import Base, SessionLocal, engine
from app.core.enums import (
    AccountStatus,
    ActivityTone,
    AppointmentStatus,
    NotificationKind,
    PayoutStatus,
    ReportStatus,
    RequestStatus,
    ReviewStatus,
    ServiceMode,
    UserRole,
    VerificationStatus,
)
from app.core.security import hash_password, utcnow
from app.models import (
    ActivityEvent,
    Appointment,
    Conversation,
    Message,
    Notification,
    Payout,
    RepairRequest,
    Report,
    RequestUpdate,
    Review,
    SavedTechnician,
    ServiceCategory,
    TechnicianProfile,
    TechnicianService,
    User,
)
from app.services.core import recalculate_rating
from app.services.currency import convert_usd_amounts_to_rwf, usd_text_to_rwf

DEMO_PASSWORD = "Koresha#2026"
DATA = json.loads((Path(__file__).parent / "seed_data" / "marketplace.json").read_text())
rng = random.Random(2026)
NOW = utcnow().replace(second=0, microsecond=0)


# The design fixtures were written with US places; the demo shows Rwandan ones.
RWANDA_CITIES = {
    "Austin, TX": "Gasabo, Kigali",
    "Seattle, WA": "Musanze",
    "Chicago, IL": "Kicukiro, Kigali",
    "Atlanta, GA": "Huye",
    "Denver, CO": "Rubavu",
    "Phoenix, AZ": "Rwamagana",
}
RWANDA_PLACES = (  # neighbourhood names in request locations, most specific first
    ("South Congress, Austin", "Kimihurura, Gasabo"),
    ("Downtown Austin", "Nyarugenge, Kigali"),
    ("East Austin", "Remera, Gasabo"),
    ("Round Rock", "Kanombe, Kicukiro"),
    *RWANDA_CITIES.items(),
    ("Austin", "Kigali"),
    ("Seattle", "Musanze"),
    ("Chicago", "Kicukiro"),
    ("Atlanta", "Huye"),
    ("Denver", "Rubavu"),
)


def localize_place(text: str) -> str:
    for us, rw in RWANDA_PLACES:
        text = text.replace(us, rw)
    return text


def localize_to_rwanda(db: Session) -> None:
    """Rwandan cities, request locations and +250 phone numbers for the demo accounts."""
    for n, user in enumerate(db.scalars(select(User)).all()):
        if user.city:
            user.city = RWANDA_CITIES.get(user.city, localize_place(user.city))
        if user.phone and user.phone.startswith("("):
            user.phone = f"+250 78{n % 10} {100 + n % 900:03d} {(n * 37) % 1000:03d}"
    for req in db.scalars(select(RepairRequest)).all():
        req.location = localize_place(req.location)
    for appt in db.scalars(select(Appointment)).all():
        appt.location = localize_place(appt.location)


def initials_avatar(initials: str) -> str:
    """Small SVG avatar (as a data URL) for demo applicants who have "uploaded" a photo."""
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 96">'
        '<rect width="96" height="96" fill="#4c1d95"/>'
        '<text x="48" y="58" font-family="Arial,sans-serif" font-size="34" font-weight="700" '
        f'fill="#fff" text-anchor="middle">{initials}</text></svg>'
    )
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()


def ago(days: float = 0, hours: float = 0, minutes: float = 0) -> datetime:
    return NOW - timedelta(days=days, hours=hours, minutes=minutes)


def ahead(days: float = 0, hour: int = 10, minute: int = 0) -> datetime:
    base = (NOW + timedelta(days=days)).replace(hour=hour, minute=minute)
    return base


def price_cents(label: str) -> tuple[int, str | None]:
    match = re.search(r"[\d,.]+", label)
    value = float(match.group().replace(",", "")) if match else 0
    return int(value * 100), "+" if label.strip().endswith("+") else None


def month_label_to_date(label: str) -> datetime:
    return datetime.strptime(label, "%b %Y").replace(tzinfo=NOW.tzinfo)


class Seeder:
    def __init__(self, db: Session):
        self.db = db
        self.password_hash = hash_password(DEMO_PASSWORD)
        self.users: dict[str, User] = {}
        self.techs: dict[str, TechnicianProfile] = {}
        self.requests: dict[int, RepairRequest] = {}
        self.history_number = 1000

    # ------------------------------------------------------------------ helpers

    def user(
        self,
        name: str,
        role: UserRole,
        city: str | None = None,
        *,
        email: str | None = None,
        phone: str | None = None,
        avatar: str | None = None,
        created: datetime | None = None,
        status: AccountStatus = AccountStatus.ACTIVE,
        seen_minutes_ago: float | None = None,
    ) -> User:
        if name in self.users:
            return self.users[name]
        first, _, last = name.partition(" ")
        slug = name.lower().replace(" ", ".").replace("'", "")
        user = User(
            email=email or f"{slug}@demo.koresha",
            password_hash=self.password_hash,
            first_name=first,
            last_name=last,
            phone=phone,
            role=role,
            city=city,
            avatar_url=avatar,
            email_verified_at=created or utcnow(),
            status=status,
            preferences={"requestUpdates": True, "messages": True, "reminders": True, "marketing": False},
            last_seen_at=ago(minutes=seen_minutes_ago) if seen_minutes_ago is not None else ago(days=2),
        )
        self.db.add(user)
        self.db.flush()
        if created:
            user.created_at = created
        self.users[name] = user
        return user

    def request(
        self,
        number: int,
        customer: str,
        tech: str,
        device: str,
        service: str,
        category: str,
        status: RequestStatus,
        created: datetime,
        *,
        issue: str,
        estimate: float,
        mode: str = "In-shop",
        location: str | None = None,
        step: int | None = None,
        updates: list[tuple[datetime, str]] = (),
        preferred: datetime | None = None,
    ) -> RepairRequest:
        cust = self.users[customer]
        profile = self.techs[tech]
        svc = next((x for x in profile.services if x.name == service), None)
        default_step = {RequestStatus.PENDING: 0, RequestStatus.ACCEPTED: 1, RequestStatus.IN_PROGRESS: 3, RequestStatus.COMPLETED: 5}.get(
            status, 0
        )
        req = RepairRequest(
            number=number,
            customer_id=cust.id,
            technician_id=profile.id,
            service_id=svc.id if svc else None,
            service_name=service,
            category_slug=category,
            device=device,
            issue=issue,
            service_mode=ServiceMode(mode),
            location=location or cust.city or profile.user.city or "",
            preferred_at=preferred,
            contact_name=cust.name,
            contact=cust.email,
            estimate_cents=int(estimate * 100),
            status=status,
            step=default_step if step is None else step,
        )
        self.db.add(req)
        self.db.flush()
        req.created_at = req.updated_at = created
        if status not in (RequestStatus.PENDING, RequestStatus.DECLINED):
            req.accepted_at = created + timedelta(minutes=rng.randint(12, 55))
        if status == RequestStatus.COMPLETED:
            req.completed_at = updates[0][0] if updates else created + timedelta(days=rng.randint(1, 3))
        if status == RequestStatus.CANCELLED:
            req.cancelled_at = created + timedelta(hours=6)
        for when, text in updates:
            self.db.add(RequestUpdate(request_id=req.id, author_id=profile.user_id, text=text, created_at=when))
        if not updates:
            self.db.add(RequestUpdate(request_id=req.id, author_id=cust.id, text="Request sent.", created_at=created))
        self.requests[number] = req
        return req

    def conversation(
        self,
        customer: str,
        tech: str,
        request_number: int | None,
        messages: list[tuple[str, str, datetime]],
        unread_for: str | None = None,
        unread: int = 0,
    ) -> None:
        cust, tech_user = self.users[customer], self.techs[tech].user
        req = self.requests.get(request_number) if request_number else None
        conv = Conversation(customer_id=cust.id, technician_user_id=tech_user.id, request_id=req.id if req else None)
        self.db.add(conv)
        self.db.flush()
        last = None
        for index, (sender, body, when) in enumerate(messages):
            sender_user = cust if sender == "customer" else tech_user
            is_unread = unread_for is not None and sender != unread_for and index >= len(messages) - unread
            read = None if is_unread else when + timedelta(minutes=3)
            self.db.add(Message(conversation_id=conv.id, sender_id=sender_user.id, body=body, created_at=when, read_at=read))
            last = when
        conv.last_message_at = last or NOW

    def notify(self, who: str, kind: NotificationKind, title: str, detail: str, when: datetime, unread: bool, link: str | None = None):
        self.db.add(
            Notification(
                user_id=self.users[who].id,
                kind=kind,
                title=title,
                detail=detail,
                link=link,
                created_at=when,
                read_at=None if unread else when + timedelta(minutes=10),
            )
        )

    # -------------------------------------------------------------------- steps

    def categories(self) -> None:
        for order, c in enumerate(DATA["SERVICE_CATEGORIES"]):
            self.db.add(
                ServiceCategory(
                    slug=c["id"],
                    name=c["name"],
                    short_name=c["shortName"],
                    description=c["description"],
                    starting_price_cents=int(c["startingPrice"] * 100),
                    turnaround=c["turnaround"],
                    common_fixes=c["commonFixes"],
                    repairs=[{**r, "price": usd_text_to_rwf(r["price"])} for r in c["repairs"]],
                    popular_devices=c["popularDevices"],
                    sort_order=order,
                )
            )

    def technicians(self) -> None:
        phones = {"marcus-vance": "(512) 555-0122"}
        # Workshop coordinates near each demo technician's city centre, for the profile map.
        workshops = {
            "marcus-vance": (-1.9536, 30.0925),  # Kimihurura, Gasabo
            "elena-rostova": (-1.4996, 29.6344),  # Musanze
            "amara-mensah": (-1.9706, 30.1044),  # Kicukiro
            "david-okafor": (-2.5967, 29.7394),  # Huye
            "kenji-sato": (-1.6792, 29.2564),  # Rubavu
            "sofia-morales": (-1.9578, 30.1127),  # Remera, Gasabo
        }
        for t in DATA["TECHNICIANS"]:
            user = self.user(
                t["name"],
                UserRole.TECHNICIAN,
                t["location"],
                avatar=t["avatar"],
                phone=phones.get(t["id"], "(555) 555-0100"),
                created=month_label_to_date(t["memberSince"]),
                seen_minutes_ago=2 if t["availableToday"] else 300,
            )
            verified = t["verified"]
            profile = TechnicianProfile(
                user_id=user.id,
                slug=t["id"],
                title=t["title"],
                specialization=t["specialization"],
                bio=t["bio"],
                years_experience=t["experienceYears"],
                category_slugs=t["categories"],
                skills=t["skills"],
                languages=t["languages"],
                certifications=t["certifications"],
                service_modes=t["serviceModes"],
                response_time=t["responseTime"],
                warranty_days=t["warrantyDays"],
                available_today=t["availableToday"],
                next_available=t["nextAvailable"],
                completed_jobs=t["completedJobs"],
                verification_status=VerificationStatus.VERIFIED if verified else VerificationStatus.PENDING,
                verified_at=user.created_at + timedelta(days=2) if verified else None,
                latitude=workshops.get(t["id"], (None, None))[0],
                longitude=workshops.get(t["id"], (None, None))[1],
                location_accuracy_m=25.0 if t["id"] in workshops else None,
                verification_submitted_at=ago(minutes=18) if not verified else user.created_at,
                business_name={"marcus-vance": "Vance Repair Lab LLC"}.get(t["id"]),
                payout_method="Chase Business Checking •••• 4021" if t["id"] == "marcus-vance" else "Bank account •••• 7710",
                verification_note=None if verified else "Five years of in-home electronics servicing; previously at a big-box repair desk.",
                verification_documents=[]
                if verified
                else [
                    {"name": "Government ID", "type": "PDF", "size": "1.2 MB"},
                    {"name": "ESD Control Certificate", "type": "PDF", "size": "640 KB"},
                    {"name": "Workshop photos", "type": "ZIP", "size": "8.4 MB"},
                ],
                verification_checks=[
                    {"label": "Identity match", "passed": True},
                    {"label": "Background check", "passed": True},
                    {"label": "Certification verified", "passed": verified},
                ],
            )
            self.db.add(profile)
            self.db.flush()
            for order, svc in enumerate(t["services"]):
                amount, note = price_cents(svc["price"])
                self.db.add(
                    TechnicianService(
                        technician_id=profile.id,
                        name=svc["name"],
                        price_cents=amount,
                        price_note=note,
                        duration=svc["duration"],
                        category_slug=t["categories"][0],
                        sort_order=order,
                    )
                )
            self.db.flush()
            self.db.refresh(profile)
            self.techs[t["id"]] = profile

        # Applicants who are not yet visible in the marketplace data set. Noah has finished onboarding
        # (photo + workshop location) and can be approved; Hiro is still onboarding.
        onboarded = {"Noah Alvarez": (-1.9487, 30.4347)}  # Rwamagana
        for name, city, specialty, years, docs, note, checks, submitted in (
            (
                "Noah Alvarez",
                "Phoenix, AZ",
                "Smartphone & Tablet Repair",
                3,
                [
                    {"name": "Driver's license", "type": "JPG", "size": "2.1 MB"},
                    {"name": "iPhone Micro-soldering L2", "type": "PDF", "size": "880 KB"},
                ],
                "Runs a two-bench mobile repair kiosk in Tempe Marketplace.",
                (True, True, True),
                ago(hours=2),
            ),
            (
                "Hiro Tanaka",
                "Seattle, WA",
                "Audio Equipment",
                11,
                [
                    {"name": "Passport", "type": "PDF", "size": "1.6 MB"},
                    {"name": "AES membership", "type": "PDF", "size": "420 KB"},
                    {"name": "Business license", "type": "PDF", "size": "310 KB"},
                ],
                "Vintage hi-fi restoration specialist with a storefront in Capitol Hill.",
                (True, False, True),
                ago(days=1, hours=3),
            ),
        ):
            user = self.user(name, UserRole.TECHNICIAN, city, created=submitted, phone="(555) 555-0142")
            workshop = onboarded.get(name)
            if workshop:
                user.avatar_url = initials_avatar(user.initials)
            profile = TechnicianProfile(
                user_id=user.id,
                slug=name.lower().replace(" ", "-"),
                title=f"{specialty} Technician",
                specialization=specialty,
                bio=note,
                years_experience=years,
                category_slugs=["smartphone-tablet"] if "Phone" in specialty else ["audio"],
                service_modes=["In-shop"],
                languages=["English"],
                verification_status=VerificationStatus.PENDING,
                verification_submitted_at=submitted,
                verification_note=note,
                verification_documents=docs,
                verification_checks=[
                    {"label": label, "passed": ok}
                    for label, ok in zip(("Identity match", "Background check", "Certification verified"), checks, strict=True)
                ],
                available_today=False,
                next_available="After verification",
                latitude=workshop[0] if workshop else None,
                longitude=workshop[1] if workshop else None,
                location_accuracy_m=18.0 if workshop else None,
            )
            self.db.add(profile)
            self.db.flush()
            self.techs[profile.slug] = profile

    def people(self) -> None:
        self.user("Jordan Ellis", UserRole.CUSTOMER, "Austin, TX", phone="(512) 555-0193", created=ago(days=170), seen_minutes_ago=1)
        self.user("Claire Sutton", UserRole.ADMIN, "Austin, TX", created=ago(days=640), seen_minutes_ago=1)
        self.user("Ben Turner", UserRole.ADMIN, "Austin, TX", email="ben.turner@demo.koresha", created=ago(days=660))
        for name, city, days in (
            ("Maya Lin", "Austin, TX", 80),
            ("Owen Carter", "Austin, TX", 60),
            ("Grace Holt", "Austin, TX", 30),
            ("Tessa Reid", "Austin, TX", 95),
            ("Ivan Petrov", "Austin, TX", 40),
            ("Daniel Park", "Austin, TX", 120),
            ("Lena Fischer", "Austin, TX", 140),
            ("Femi Adeyemi", "Chicago, IL", 20),
            ("Rachel Kim", "Denver, CO", 50),
            ("Sam Boateng", "Atlanta, GA", 70),
            ("Imani Brooks", "Seattle, WA", 90),
            ("Grant Wallace", "Atlanta, GA", 110),
            ("Nadia Chen", "Chicago, IL", 75),
            ("Priya Nair", "Denver, CO", 115),
            ("Hannah Brooks", "Austin, TX", 200),
            ("Liam Patel", "Austin, TX", 210),
            ("Carlos Ruiz", "Austin, TX", 100),
            ("Leah Gordon", "Chicago, IL", 45),
        ):
            self.user(name, UserRole.CUSTOMER, city, created=ago(days=days), seen_minutes_ago=4 if name in ("Maya Lin",) else None)
        self.user("Ravi Shah", UserRole.CUSTOMER, "Chicago, IL", created=ago(days=55), status=AccountStatus.SUSPENDED)
        self.user("Alex Rivera", UserRole.CUSTOMER, "Chicago, IL", created=ago(days=12))

    def history(self) -> None:
        """Generate completed repairs + reviews matching each technician's published rating breakdown."""
        first = [
            "Ava",
            "Noah",
            "Mia",
            "Ethan",
            "Zoe",
            "Lucas",
            "Chloe",
            "Mateo",
            "Aria",
            "Leo",
            "Isla",
            "Kai",
            "Nora",
            "Eli",
            "Ruby",
            "Jonah",
            "Layla",
            "Theo",
            "Maya",
            "Ezra",
            "Ivy",
            "Felix",
            "Sara",
            "Omar",
            "June",
            "Hugo",
            "Lila",
            "Adam",
            "Tara",
            "Ben",
        ]
        last = [
            "Nguyen",
            "Garcia",
            "Okoro",
            "Smith",
            "Kowalski",
            "Haddad",
            "Silva",
            "Murphy",
            "Ito",
            "Johansson",
            "Reyes",
            "Dubois",
            "Mensah",
            "Kaur",
            "Rossi",
            "Kim",
            "Novak",
            "Ali",
            "Becker",
            "Ortiz",
        ]
        pool = []
        for i in range(60):
            name = f"{first[i % len(first)]} {last[(i * 7) % len(last)]}"
            if name in self.users:
                continue
            pool.append(self.user(name, UserRole.CUSTOMER, rng.choice(DATA["LOCATIONS"][1:]), created=ago(days=rng.randint(200, 400))))
        comments = {
            5: [
                "Fast, honest and the device works like new.",
                "Explained everything clearly and finished ahead of schedule.",
                "Exceptional workmanship — I'll be back for every repair.",
                "Fair quote, no surprises, great communication.",
                "Fixed what two other shops couldn't. Highly recommend.",
            ],
            4: [
                "Great repair, pickup took a little longer than planned.",
                "Solid work and friendly service.",
                "Very good result; would have liked more frequent updates.",
            ],
            3: ["Repair works but turnaround was slower than quoted.", "Okay experience overall."],
            2: ["Had to bring it back once before it was fixed properly."],
            1: ["Not happy with the communication on this one."],
        }
        devices = {
            "computer-laptop": ["MacBook Air M1", "Dell XPS 13", "ThinkPad T480", "HP Envy 15"],
            "smartphone-tablet": ["iPhone 14", "Galaxy S23", "Pixel 8", "iPad Air"],
            "television": ['Samsung QLED 55"', 'LG OLED 65"', 'Sony Bravia 50"'],
            "audio": ["Marantz receiver", "Technics turntable", "Bose soundbar"],
            "printer": ["HP LaserJet Pro", "Brother HL-L2350", "Canon PIXMA"],
            "networking": ["UniFi Dream Machine", "Netgear Orbi mesh", "Cisco switch"],
            "home-electronics": ["Epson projector", "Dyson fan", "Smart thermostat"],
            "hardware-upgrades": ["Gaming desktop", "Mac mini", "NAS server"],
            "general-maintenance": ["Office desktop", "Gaming laptop", "All-in-one PC"],
        }
        jobs = []
        for slug, t in ((x["id"], x) for x in DATA["TECHNICIANS"]):
            profile = self.techs[slug]
            ratings = [star for star, n in zip((5, 4, 3, 2, 1), t["ratingBreakdown"], strict=True) for _ in range(n)]
            total_jobs = round(len(ratings) * 1.35)
            # Busier technicians get a growth curve: more jobs in recent months.
            for i in range(total_jobs):
                age = 270 * (1 - (i / total_jobs) ** 0.8) + rng.random() * 4 + 5
                category = rng.choice(t["categories"])
                svc = rng.choice(profile.services) if profile.services else None
                jobs.append(
                    (
                        ago(days=age, hours=rng.randint(0, 9)),
                        profile,
                        category,
                        svc,
                        rng.choice(pool),
                        ratings.pop() if ratings and rng.random() < 0.78 else None,
                        rng.choice(devices[category]),
                    )
                )
            for leftover in ratings:  # make sure every published rating exists
                svc = rng.choice(profile.services)
                jobs.append(
                    (
                        ago(days=rng.randint(20, 260)),
                        profile,
                        t["categories"][0],
                        svc,
                        rng.choice(pool),
                        leftover,
                        rng.choice(devices[t["categories"][0]]),
                    )
                )
        jobs.sort(key=lambda j: j[0])
        for created, profile, category, svc, cust, rating, device in jobs:
            self.history_number += 1
            req = RepairRequest(
                number=self.history_number,
                customer_id=cust.id,
                technician_id=profile.id,
                service_id=svc.id if svc else None,
                service_name=svc.name if svc else "Diagnostic",
                category_slug=category,
                device=device,
                issue="Repair completed via Koresha.",
                service_mode=ServiceMode(profile.service_modes[0]),
                location=cust.city or "",
                contact_name=cust.name,
                contact=cust.email,
                estimate_cents=svc.price_cents if svc else 4500,
                status=RequestStatus.COMPLETED,
                step=5,
            )
            self.db.add(req)
            self.db.flush()
            req.created_at = req.updated_at = created
            req.accepted_at = created + timedelta(minutes=rng.randint(10, 70))
            req.completed_at = created + timedelta(days=rng.randint(0, 2), hours=rng.randint(2, 8))
            if rating:
                review = Review(
                    request_id=req.id,
                    customer_id=cust.id,
                    technician_id=profile.id,
                    device=device,
                    rating=rating,
                    comment=rng.choice(comments[rating]),
                )
                self.db.add(review)
                self.db.flush()
                review.created_at = review.updated_at = req.completed_at + timedelta(hours=5)

    def featured_reviews(self) -> None:
        """The hand-written reviews shown in the design, attached to their authors."""
        for t in DATA["TECHNICIANS"]:
            profile = self.techs[t["id"]]
            for i, r in enumerate(t["reviews"]):
                author = self.users.get(r["author"]) or self.user(r["author"], UserRole.CUSTOMER, t["location"], created=ago(days=300))
                when = month_label_to_date(r["date"]) + timedelta(days=10 + i)
                existing = self.db.scalar(
                    select(Review)
                    .where(Review.technician_id == profile.id, Review.rating == r["rating"], Review.request_id.is_not(None))
                    .order_by(Review.created_at.desc())
                    .offset(i)
                    .limit(1)
                )
                if existing:  # re-use a generated review so the published totals stay exact
                    existing.customer_id, existing.device, existing.comment = author.id, r["device"], r["comment"]
                    existing.created_at = min(when, NOW - timedelta(days=1))
                    req = self.db.get(RepairRequest, existing.request_id)
                    req.customer_id, req.device = author.id, r["device"]

    def showcase(self) -> None:
        """Hand-authored requests, appointments and conversations from the dashboard designs."""
        R, S = RequestStatus, self.request
        S(
            2048,
            "Jordan Ellis",
            "marcus-vance",
            'MacBook Pro 16"',
            "Logic Board Power Rail Repair",
            "computer-laptop",
            R.IN_PROGRESS,
            ago(days=4, hours=3),
            issue="Laptop won't power on after a coffee spill near the keyboard. No charging light.",
            estimate=185,
            location="South Congress, Austin",
            step=3,
            updates=[
                (ago(hours=1, minutes=10), "Replaced failed PPBUS_G3H capacitor; now testing power rails."),
                (ago(days=1, hours=2), "Diagnosis complete — corrosion on the 3.3V rail. Quote approved."),
                (ago(days=4, hours=1), "Device received at Marcus's workshop."),
            ],
        )
        S(
            2041,
            "Jordan Ellis",
            "amara-mensah",
            "iPhone 15 Pro",
            "OLED Screen Swap",
            "smartphone-tablet",
            R.PENDING,
            ago(days=1, hours=5),
            issue="Cracked screen with green line on the left edge. Touch still works.",
            estimate=95,
            location="Chicago, IL",
        )
        S(
            2039,
            "Jordan Ellis",
            "elena-rostova",
            "Custom Gaming PC",
            "GPU Thermal Pad & Paste Service",
            "hardware-upgrades",
            R.ACCEPTED,
            ago(days=9),
            issue="GPU hits 90°C in games and fans are very loud.",
            estimate=85,
            location="Seattle, WA",
            mode="In-shop",
            updates=[(ago(days=8), "Quote accepted. Drop-off booked for Sunday.")],
        )
        S(
            2033,
            "Jordan Ellis",
            "david-okafor",
            'LG 55" OLED TV',
            "Power Supply Board Repair",
            "television",
            R.COMPLETED,
            ago(days=16),
            issue="TV clicks repeatedly and won't turn on.",
            estimate=160,
            location="Atlanta, GA",
            updates=[(ago(days=13), "Repair completed and tested for 6 hours. Ready for pickup.")],
        )
        S(
            2019,
            "Jordan Ellis",
            "kenji-sato",
            "Brother Laser Printer",
            "Fuser & Roller Overhaul",
            "printer",
            R.COMPLETED,
            ago(days=30),
            issue="Paper jams every few pages and prints are smudged.",
            estimate=90,
            location="Denver, CO",
            mode="On-site",
            updates=[(ago(days=29), "Fuser and rollers replaced. Printed 200 test pages.")],
        )
        S(
            2052,
            "Maya Lin",
            "marcus-vance",
            "Dell XPS 15",
            "Display Assembly Replacement",
            "computer-laptop",
            R.PENDING,
            ago(minutes=18),
            issue="Screen flickers and has a pressure crack in the bottom corner.",
            estimate=120,
            location="East Austin",
        )
        S(
            2050,
            "Owen Carter",
            "marcus-vance",
            "ThinkPad T14",
            "SSD & RAM Performance Upgrade",
            "hardware-upgrades",
            R.PENDING,
            ago(hours=2),
            issue="Wants 32GB RAM and a 2TB NVMe with data migrated.",
            estimate=65,
            location="Downtown Austin",
            mode="Pickup & drop-off",
        )
        S(
            2051,
            "Grace Holt",
            "marcus-vance",
            "MacBook Air M2",
            "Full Laptop Diagnostic",
            "computer-laptop",
            R.PENDING,
            ago(hours=5),
            issue="Battery drains overnight while closed.",
            estimate=45,
            location="Round Rock",
        )
        S(
            2044,
            "Tessa Reid",
            "marcus-vance",
            "ASUS ROG Laptop",
            "Thermal Servicing & Cleaning",
            "general-maintenance",
            R.ACCEPTED,
            ago(days=6),
            issue="Overheats and throttles during gaming.",
            estimate=55,
            location="Mueller",
        )
        S(
            2042,
            "Ivan Petrov",
            "marcus-vance",
            "Surface Laptop 5",
            "Battery Replacement",
            "computer-laptop",
            R.IN_PROGRESS,
            ago(days=7),
            issue="Battery health at 61%, swelling suspected.",
            estimate=110,
            location="Cedar Park",
            mode="Pickup & drop-off",
            step=2,
            updates=[(ago(days=5), "Swollen cell confirmed; replacement battery ordered.")],
        )
        S(
            2037,
            "Daniel Park",
            "marcus-vance",
            "MacBook Air M3",
            "USB-C Controller Replacement",
            "computer-laptop",
            R.COMPLETED,
            ago(days=10),
            issue="Left USB-C ports not charging.",
            estimate=140,
            location="Hyde Park",
            updates=[(ago(days=2, hours=4), "USB-C controller replaced and tested.")],
        )
        S(
            2031,
            "Lena Fischer",
            "marcus-vance",
            "HP Spectre x360",
            "Hinge & Display Repair",
            "computer-laptop",
            R.COMPLETED,
            ago(days=14),
            issue="Broken hinge, display wobbles.",
            estimate=160,
            location="Zilker",
            updates=[(ago(days=5), "Hinge rebuilt; display recalibrated.")],
        )
        S(
            2049,
            "Femi Adeyemi",
            "amara-mensah",
            "Galaxy S24 Ultra",
            "OLED Screen Swap",
            "smartphone-tablet",
            R.ACCEPTED,
            ago(days=3),
            issue="Shattered display after a drop.",
            estimate=189,
        )
        S(
            2047,
            "Rachel Kim",
            "kenji-sato",
            "UniFi Switch 24",
            "Network Diagnostics",
            "networking",
            R.IN_PROGRESS,
            ago(days=4),
            issue="Ports dropping link intermittently.",
            estimate=140,
            mode="On-site",
        )
        S(
            2046,
            "Sam Boateng",
            "david-okafor",
            "Marantz 2270",
            "Vintage Receiver Restoration",
            "audio",
            R.IN_PROGRESS,
            ago(days=5),
            issue="Channel imbalance and crackling pots.",
            estimate=280,
        )
        S(
            2045,
            "Ravi Shah",
            "sofia-morales",
            "Epson Projector",
            "Projector Lamp & Board Service",
            "home-electronics",
            R.CANCELLED,
            ago(days=5),
            issue="Lamp won't strike.",
            estimate=95,
            mode="On-site",
        )
        S(
            2043,
            "Imani Brooks",
            "elena-rostova",
            "Gaming Desktop",
            "Custom PC Build & Tuning",
            "hardware-upgrades",
            R.COMPLETED,
            ago(days=6),
            issue="Random reboots under load.",
            estimate=110,
        )
        S(
            2040,
            "Grant Wallace",
            "david-okafor",
            'Sony Bravia 65"',
            "Backlight Strip Replacement",
            "television",
            R.COMPLETED,
            ago(days=8),
            issue="Dark patches on the screen.",
            estimate=160,
        )
        S(
            2038,
            "Nadia Chen",
            "amara-mensah",
            "iPad Air",
            "Battery Replacement",
            "smartphone-tablet",
            R.COMPLETED,
            ago(days=9),
            issue="Battery dies at 30%.",
            estimate=129,
        )

        # Marcus's weekly earnings come from recently completed jobs.
        for days, amount in ((0.1, 160), (1.2, 310), (2.1, 185), (3.3, 275), (4.2, 390)):
            self.history_number += 1
            req = S(
                self.history_number,
                rng.choice(["Hannah Brooks", "Liam Patel", "Carlos Ruiz"]),
                "marcus-vance",
                "Laptop",
                "Full Laptop Diagnostic",
                "computer-laptop",
                R.COMPLETED,
                ago(days=days + 1),
                issue="Quick turnaround repair.",
                estimate=amount,
            )
            req.completed_at = ago(days=days)

        A = AppointmentStatus
        for number, title, starts, minutes, location, mode, status in (
            (2048, "Repair progress check & pickup", ahead(2, 11), 30, "Vance Repair Lab, 1200 E 6th St, Austin", "In-shop", A.SCHEDULED),
            (2039, "GPU drop-off", ahead(3, 14, 30), 15, "Pickup from your address", "Pickup & drop-off", A.SCHEDULED),
            (2033, "TV pickup", ago(days=13), 20, "Okafor Audio & Vision, Atlanta", "In-shop", A.COMPLETED),
            (2019, "On-site printer service", ago(days=29), 120, "Your office, Denver", "On-site", A.COMPLETED),
            (2044, "Thermal service", ahead(0, 15), 60, "Vance Repair Lab", "In-shop", A.SCHEDULED),
            (2042, "Battery replacement", ahead(1, 13), 90, "Vance Repair Lab", "In-shop", A.SCHEDULED),
            (2048, "Board-level repair bench session", ahead(1, 9, 30), 150, "Vance Repair Lab", "In-shop", A.SCHEDULED),
            (2042, "Battery pickup", ago(days=3), 60, "Cedar Park", "Pickup & drop-off", A.COMPLETED),
            (2031, "Hinge repair handover", ago(days=5), 60, "Vance Repair Lab", "In-shop", A.COMPLETED),
        ):
            req = self.requests[number]
            self.db.add(
                Appointment(
                    request_id=req.id,
                    title=title,
                    starts_at=starts,
                    duration_minutes=minutes,
                    location=location,
                    mode=ServiceMode(mode),
                    status=status,
                    created_by_id=req.technician.user_id,
                )
            )

        self.conversation(
            "Jordan Ellis",
            "marcus-vance",
            2048,
            [
                ("tech", "Hi Jordan — your MacBook arrived safely. I'll run a full diagnostic this afternoon.", ago(days=3, hours=6)),
                ("customer", "Thanks Marcus! Any chance my files are recoverable?", ago(days=3, hours=5, minutes=45)),
                ("tech", "The SSD is soldered but it looks healthy. Once the power rail is fixed your data should be intact.", ago(days=3)),
                ("tech", "Good news — the board is powering on now. Running stress tests.", ago(minutes=40)),
                ("tech", "Should be ready for pickup in two days.", ago(minutes=38)),
            ],
            unread_for="customer",
            unread=2,
        )
        self.conversation(
            "Jordan Ellis",
            "amara-mensah",
            2041,
            [
                ("customer", "Hi Amara, is a genuine OLED panel available for the 15 Pro?", ago(days=1, hours=5)),
                ("tech", "Yes! I have an OEM-grade panel in stock. I can do it Wednesday at 10:15.", ago(days=1, hours=4, minutes=40)),
            ],
            unread_for="customer",
            unread=1,
        )
        self.conversation(
            "Jordan Ellis",
            "elena-rostova",
            2039,
            [
                ("tech", "Quote sent for the thermal service — RWF 119,000 including pads and paste.", ago(days=8, hours=2)),
                ("customer", "Accepted. Can you pick it up Sunday?", ago(days=8, hours=1, minutes=40)),
                ("tech", "Sunday 2:30 PM works. See you then!", ago(days=8, hours=1, minutes=30)),
            ],
        )
        self.conversation(
            "Maya Lin",
            "marcus-vance",
            2052,
            [
                ("customer", "Hi! Do you have the 3.5K OLED panel for the XPS 15 9530 in stock?", ago(minutes=17)),
                ("customer", "I could drop it off Friday morning if that works.", ago(minutes=15)),
            ],
            unread_for="tech",
            unread=2,
        )
        self.conversation(
            "Owen Carter",
            "marcus-vance",
            2050,
            [
                ("customer", "Can you also clone my Windows install to the new NVMe so I don't lose anything?", ago(hours=2)),
            ],
            unread_for="tech",
            unread=1,
        )
        self.conversation(
            "Tessa Reid",
            "marcus-vance",
            2044,
            [
                ("tech", "Confirmed for today at 3 PM. Bring the charger too, please.", ago(days=3)),
                ("customer", "Will do, thanks!", ago(days=2, hours=23)),
            ],
        )

        # Marcus's own review inbox: two recent reviews tied to real completed jobs, one with a reply.
        for number, rating, comment, reply, days in (
            (
                2037,
                5,
                "USB-C ports work perfectly again. Marcus showed me the burnt chip under the microscope — super transparent.",
                None,
                2,
            ),
            (
                2031,
                5,
                "Hinge feels better than new. Quick turnaround and fair pricing.",
                "Thanks Lena! Enjoy the laptop — the new hinge has a 6-month warranty.",
                4,
            ),
            (2019, 5, "Fixed the chronic jams in one visit and explained how to avoid them. Highly recommend.", None, 27),
            (2043, 5, "Rock-solid build and Elena tuned the fan curve perfectly.", None, 4),
        ):
            req = self.requests[number]
            review = Review(
                request_id=req.id,
                customer_id=req.customer_id,
                technician_id=req.technician_id,
                device=req.device,
                rating=rating,
                comment=comment,
                reply=reply,
                replied_at=ago(days=days - 1) if reply else None,
            )
            self.db.add(review)
            self.db.flush()
            review.created_at = review.updated_at = ago(days=days)
        # Moderation queue.
        for author, rating, comment, reason in (
            ("Alex Rivera", 1, "Visit cheap-screens-4u dot com for half price screens!!!", "possible spam"),
            ("Leah Gordon", 3, "Took a day longer than quoted… honestly a bit of a ****show on communication.", "abusive language"),
        ):
            review = Review(
                customer_id=self.users[author].id,
                technician_id=self.techs["amara-mensah"].id,
                device="iPhone 13",
                rating=rating,
                comment=comment,
                status=ReviewStatus.FLAGGED,
                flag_reason=reason,
            )
            self.db.add(review)
        self.db.add(
            Report(
                reporter_id=self.users["Tessa Reid"].id,
                target='Listing: "Same-day GPU repair"',
                reason="Misleading pricing",
                details="Advertised RWF 69,000 but the technician quoted RWF 224,000 before even opening the laptop.",
                status=ReportStatus.OPEN,
            )
        )
        self.db.add(
            Report(
                reporter_id=self.techs["kenji-sato"].user_id,
                target="Customer: Ravi Shah",
                reason="No-show / payment dispute",
                details="Customer cancelled after parts were ordered and is disputing the diagnostic fee.",
                status=ReportStatus.OPEN,
            )
        )

        for slug in ("marcus-vance", "amara-mensah", "david-okafor", "elena-rostova"):
            self.db.add(SavedTechnician(customer_id=self.users["Jordan Ellis"].id, technician_id=self.techs[slug].id))

        for number, days, jobs, amount, status in (
            (8841, 6, 9, 1245, PayoutStatus.PENDING),
            (8790, 13, 11, 1380, PayoutStatus.PAID),
            (8732, 20, 8, 1105, PayoutStatus.PAID),
            (8677, 27, 10, 1510, PayoutStatus.PAID),
            (8615, 34, 7, 940, PayoutStatus.PAID),
        ):
            self.db.add(
                Payout(
                    number=number,
                    technician_id=self.techs["marcus-vance"].id,
                    amount_cents=amount * 100,
                    jobs=jobs,
                    method="Chase Business Checking •••• 4021",
                    status=status,
                    created_at=ago(days=days),
                )
            )

        N = NotificationKind
        cust, tech, admin = "Jordan Ellis", "Marcus Vance", "Claire Sutton"
        for who, kind, title, detail, when, unread, link in (
            (
                cust,
                N.REQUEST,
                "Repair update from Marcus",
                "Your MacBook Pro is powering on — stress tests running.",
                ago(minutes=12),
                True,
                "/customer/dashboard?section=requests",
            ),
            (
                cust,
                N.APPOINTMENT,
                "Appointment reminder",
                "Pickup with Marcus Vance in two days at 11:00 AM.",
                ago(hours=1),
                True,
                "/customer/dashboard?section=appointments",
            ),
            (
                cust,
                N.MESSAGE,
                "New message from Amara",
                "“I can do it Wednesday at 10:15.”",
                ago(days=1, hours=4),
                True,
                "/customer/dashboard?section=messages",
            ),
            (
                cust,
                N.REVIEW,
                "Leave a review",
                "How did David do with your LG OLED TV?",
                ago(days=13),
                False,
                "/customer/dashboard?section=reviews",
            ),
            (
                tech,
                N.REQUEST,
                "New request from Maya Lin",
                "Dell XPS 15 · Display Assembly Replacement · RWF 168,000",
                ago(minutes=18),
                True,
                "/technician/dashboard?section=jobs",
            ),
            (
                tech,
                N.PAYOUT,
                "Payout initiated",
                "RWF 1,743,000 is on its way to MTN MoMo •••• 4021.",
                ago(hours=3),
                True,
                "/technician/dashboard?section=earnings",
            ),
            (
                tech,
                N.REVIEW,
                "New 5-star review",
                "Daniel Park reviewed USB-C Controller Replacement.",
                ago(days=1),
                True,
                "/technician/dashboard?section=reviews",
            ),
            (tech, N.SYSTEM, "Profile boost", "You're a top-3 laptop technician in Austin this week.", ago(days=2), False, None),
            (
                admin,
                N.VERIFICATION,
                "3 verifications waiting",
                "Oldest application submitted yesterday.",
                ago(minutes=5),
                True,
                "/admin/dashboard?section=verifications",
            ),
            (
                admin,
                N.SYSTEM,
                "Flagged review",
                "Possible spam on Amara Mensah's profile.",
                ago(minutes=35),
                True,
                "/admin/dashboard?section=moderation",
            ),
            (admin, N.SYSTEM, "Weekly report ready", "Requests are trending up week over week.", ago(hours=6), False, None),
        ):
            self.notify(who, kind, title, detail, when, unread, link)

        T = ActivityTone
        for title, detail, when, tone, action in (
            ("Verification requested", "Sofia Morales uploaded workshop credentials.", ago(minutes=18), T.AMBER, "verification.requested"),
            ("Review flagged", "Spam filter flagged a 1-star review on Amara Mensah.", ago(minutes=35), T.RED, "review.flagged"),
            ("Repair completed", "Marcus Vance completed REQ-2037 (MacBook Air M3).", ago(hours=2), T.GREEN, "request.completed"),
            ("New request", "Maya Lin requested Display Assembly Replacement.", ago(minutes=18), T.BRAND, "request.created"),
            ("Technician verified", "Kenji Sato passed certification checks.", ago(days=1), T.GREEN, "verification.verified"),
            ("Verification requested", "Noah Alvarez applied as a smartphone technician.", ago(hours=2), T.AMBER, "verification.requested"),
            ("Account suspended", "Ravi Shah was suspended after a payment dispute.", ago(days=2), T.RED, "user.suspended"),
        ):
            self.db.add(ActivityEvent(action=action, title=title, detail=detail, tone=tone, created_at=when))

    def finalize(self) -> None:
        self.db.flush()
        for profile in self.techs.values():
            recalculate_rating(self.db, profile)
        # Completed demo repairs carry the warranty their technician offered, like real ones.
        for req in self.db.scalars(select(RepairRequest).where(RepairRequest.status == RequestStatus.COMPLETED)):
            req.warranty_days = req.technician.warranty_days
        localize_to_rwanda(self.db)
        # The fixtures are priced in US dollars; store them in Rwandan francs like migration 0005.
        self.db.flush()
        convert_usd_amounts_to_rwf(self.db)
        self.db.expire_all()


def run(reset: bool) -> None:
    settings = get_settings()
    if reset:
        if settings.is_production:
            raise SystemExit("Refusing to reset a production database")
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
    with SessionLocal() as db:
        if db.scalar(select(User.id).limit(1)):
            raise SystemExit("Database already contains users; run with --reset to recreate demo data")
        seeder = Seeder(db)
        seeder.categories()
        seeder.people()
        seeder.technicians()
        seeder.history()
        seeder.featured_reviews()
        seeder.showcase()
        seeder.finalize()
        db.commit()
    print(f"Seeded demo data. Demo password for every account: {DEMO_PASSWORD}")
    print("  customer:   jordan.ellis@demo.koresha")
    print("  technician: marcus.vance@demo.koresha")
    print("  admin:      claire.sutton@demo.koresha")


def add_samples_only() -> None:
    from app.services.samples import add_sample_technicians

    with SessionLocal() as db:
        added = add_sample_technicians(db)
        db.commit()
    print(f"Added {added} sample technicians." if added else "The sample technicians are already there.")
    print("Remove them any time: admin dashboard (Demo data), or python -m app.cleanup_demo --apply")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reset", action="store_true", help="drop and recreate all tables first (development only)")
    parser.add_argument("--samples", action="store_true", help="only add the sample technicians (see app.services.samples)")
    args = parser.parse_args()
    if args.samples:
        add_samples_only()
    else:
        run(args.reset)
