from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from models import (
    Base,
    Quote,
    QuoteStatus,
    ScheduledAppointment,
    VisionAnalysis,
)


def test_quote_analysis_and_appointment_relationships_are_unambiguous():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)

    with Session(engine) as db:
        now = datetime(2026, 1, 1, 9)
        quote = Quote(
            brand="construction",
            status=QuoteStatus.DRAFT,
            customer_name="Test Customer",
            customer_email="customer@example.com",
            customer_phone="+15555550100",
            property_address="123 Main St",
            zip_code="12345",
            created_at=now,
            updated_at=now,
        )
        db.add(quote)
        db.commit()

        analysis = VisionAnalysis(
            quote_id=quote.id,
            provider="test",
            model="test",
            extracted_data={},
            processed_at=now,
        )
        db.add(analysis)
        db.flush()
        quote.vision_analysis_id = analysis.id
        quote.updated_at = now + timedelta(seconds=1)

        appointment = ScheduledAppointment(
            quote_id=quote.id,
            appointment_type="consultation",
            start_time=datetime(2026, 1, 1, 10),
            end_time=datetime(2026, 1, 1, 11),
            duration_minutes=60,
            location_type="on_site",
            customer_name=quote.customer_name,
            customer_email=quote.customer_email,
            customer_phone=quote.customer_phone,
            provider="cal_com",
            created_at=now,
            updated_at=now,
        )
        db.add(appointment)
        db.flush()
        quote.appointment_id = appointment.id
        quote.updated_at = now + timedelta(seconds=2)
        db.commit()
        db.refresh(quote)

        assert quote.vision_analysis_id == analysis.id
        assert quote.vision_analysis.id == analysis.id
        assert analysis.quote.id == quote.id
        assert quote.appointment_id == appointment.id
        assert quote.appointment.id == appointment.id
        assert appointment.quote.id == quote.id
