from datetime import datetime
from typing import List, TypedDict

from fastapi import FastAPI, HTTPException

from app.async_task_executor import AsyncTaskExecutor
from app.database import Session, engine
from app.hubspot_client import HubSpotClient
from app.models import Base, Contact, PushJob

# Create tables
Base.metadata.create_all(bind=engine)

app = FastAPI(title="CRM Push API")
hubspot = HubSpotClient()

task_executor = AsyncTaskExecutor()
task_executor.add_task(
    "process_push_job",
    lambda job_id: process_push_job(job_id),
)


class Profile(TypedDict):
    first_name: str = None
    last_name: str = None
    email: str = None
    linkedin_id: str = None
    phone: str = None
    company: str = None


class PushRequest(TypedDict):
    profiles: List[Profile]


def process_push_job(job_id: str):
    with Session.begin() as session:
        push_job = session.query(PushJob).filter(PushJob.id == int(job_id)).first()
        if not push_job:
            raise HTTPException(status_code=404, detail="Job not found")

        db = Session()

        # Retrieve profiles from the database for this job
        job_contacts = db.query(Contact).filter(Contact.job_id == int(job_id)).all()

        # Step 1: Pull all contacts from HubSpot
        hubspot_contacts = hubspot.get_all_contacts()

        # Step 2: Match profiles to existing contacts
        matched_contacts = []
        new_profiles = []

        for profile_contact in job_contacts:
            matched = False
            matched_hubspot_contact = None

            for hubspot_contact in hubspot_contacts:
                if matched:
                    break

                # 1. Try to match by LinkedIn ID
                elif (
                    not matched
                    and profile_contact.linkedin_id
                    and hubspot_contact["properties"].get("linkedin_id")
                    == profile_contact.linkedin_id
                ):
                    matched_hubspot_contact = hubspot_contact
                    matched = True
                # 2. Try to match by email
                elif (
                    not matched
                    and profile_contact.email
                    and hubspot_contact["properties"].get("email")
                    == profile_contact.email
                ):
                    matched_hubspot_contact = hubspot_contact
                    matched = True
                # 3. Try to match by first_name + last_name
                elif (
                    not matched
                    and profile_contact.first_name
                    and profile_contact.last_name
                ):
                    hubspot_first = (
                        hubspot_contact["properties"].get("firstname", "").lower()
                    )
                    hubspot_last = (
                        hubspot_contact["properties"].get("lastname", "").lower()
                    )
                    if (
                        hubspot_first == profile_contact.first_name.lower()
                        and hubspot_last == profile_contact.last_name.lower()
                    ):
                        matched_hubspot_contact = hubspot_contact
                        matched = True

            # Process the match if found
            if matched and matched_hubspot_contact:
                # Store the matched hubspot contact for later upsert
                matched_contacts.append((profile_contact, matched_hubspot_contact))
            else:
                new_profiles.append(profile_contact)

        # Step 4: Update existing contacts in HubSpot
        updated_count = 0
        for profile_contact, matched_hubspot_contact in matched_contacts:
            contact_data = {
                "first_name": profile_contact.first_name
                or matched_hubspot_contact["properties"].get("firstname"),
                "last_name": profile_contact.last_name
                or matched_hubspot_contact["properties"].get("lastname"),
                "email": profile_contact.email
                or matched_hubspot_contact["properties"].get("email"),
                "linkedin_id": profile_contact.linkedin_id
                or matched_hubspot_contact["properties"].get("linkedin_id"),
                "phone": profile_contact.phone
                or matched_hubspot_contact["properties"].get("phone"),
                "company": profile_contact.company
                or matched_hubspot_contact["properties"].get("company"),
            }

            hubspot_id = matched_hubspot_contact["id"]
            # Update in HubSpot
            hubspot.update_contact(hubspot_id, contact_data)

            # Update profile_contact with hubspot_id and mark as completed
            profile_contact.hubspot_id = hubspot_id
            profile_contact.first_name = contact_data["first_name"]
            profile_contact.last_name = contact_data["last_name"]
            profile_contact.email = contact_data["email"]
            profile_contact.linkedin_id = contact_data["linkedin_id"]
            profile_contact.phone = contact_data["phone"]
            profile_contact.company = contact_data["company"]
            profile_contact.status = "completed"
            db.commit()
            updated_count += 1

        # Step 5: Create new contacts in HubSpot
        created_count = 0
        for profile_contact in new_profiles:
            contact_data = {
                "first_name": profile_contact.first_name,
                "last_name": profile_contact.last_name,
                "email": profile_contact.email,
                "linkedin_id": profile_contact.linkedin_id,
                "phone": profile_contact.phone,
                "company": profile_contact.company,
            }

            # Create in HubSpot
            hubspot_contact = hubspot.create_contact(contact_data)

            # Update the existing contact record with hubspot_id and mark as completed
            profile_contact.hubspot_id = hubspot_contact["id"]
            profile_contact.first_name = contact_data["first_name"]
            profile_contact.last_name = contact_data["last_name"]
            profile_contact.email = contact_data["email"]
            profile_contact.linkedin_id = contact_data["linkedin_id"]
            profile_contact.phone = contact_data["phone"]
            profile_contact.company = contact_data["company"]
            profile_contact.status = "completed"
            db.commit()
            db.refresh(profile_contact)
            created_count += 1

        # Ensure all upserted contacts are marked as completed
        all_upserted_contacts = (
            db.query(Contact)
            .filter(Contact.job_id == int(job_id), Contact.hubspot_id.isnot(None))
            .all()
        )
        for contact in all_upserted_contacts:
            contact.status = "completed"

        # Update push job status to completed
        push_job.status = "completed"
        push_job.created_count = created_count
        push_job.updated_count = updated_count
        push_job.updated_at = datetime.now()

        db.commit()
        db.close()


@app.post("/push")
async def push_profiles(request: dict):
    """
    Main endpoint: takes a list of profiles and starts a push job.
    This is intentionally messy code - job tracking in memory, no proper queue.
    """
    request_data = PushRequest(**request)
    with Session.begin() as session:
        push_job = PushJob(status="pending")
        session.add(push_job)
        session.flush()

        job_id = str(push_job.id)

        profiles = request_data.get("profiles", [])
        for profile in profiles:
            contact = Contact(
                job_id=push_job.id,
                first_name=profile.get("first_name"),
                last_name=profile.get("last_name"),
                email=profile.get("email"),
                linkedin_id=profile.get("linkedin_id"),
                phone=profile.get("phone"),
                company=profile.get("company"),
            )
            session.add(contact)

    task_executor.execute("process_push_job", job_id)
    return {"job_id": job_id}


@app.get("/push/{job_id}")
async def get_push_status(job_id: str):
    """Get the status of a push job"""
    with Session() as session:
        job_id_int = int(job_id)
        job = session.query(PushJob).filter(PushJob.id == job_id_int).first()

        if not job:
            raise HTTPException(status_code=404, detail="Job not found")

        response = {
            "job_id": job_id,
            "status": job.status,
            "created_at": job.created_at.isoformat() if job.created_at else None,
            "updated_at": job.updated_at.isoformat() if job.updated_at else None,
        }

        if job.status == "completed":
            response["created"] = job.created_count or 0
            response["updated"] = job.updated_count or 0
        elif job.status == "failed":
            response["error"] = job.error or "Unknown error"

        return response


@app.get("/health")
async def health():
    return {"status": "ok"}
