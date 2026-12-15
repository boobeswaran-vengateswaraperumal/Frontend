from __future__ import annotations

import json
import re
import secrets
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import qrcode
from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import desc, text
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile as StarletteUploadFile

from database import Base, engine, get_db
from models import (
    CampusFile,
    CostEstimate,
    Document,
    Feedback,
    PrintOrder,
    PrintSetting,
    QRPass,
    RecentActivity,
    Student,
    TemporaryVault,
)

# ---------------------------------------------------------------------------
# Application and folders
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Automation for Amenities API",
    description="Student printing, document vault, QR collection and campus file API",
    version="2.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5500",
        "http://127.0.0.1:5500",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "https://demo-nine-black-11.vercel.app",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = Path(__file__).resolve().parent
# Expected layout:
# project/
#   frontend files (auto.html, css, js, ...)
#   backend/
#       main.py
#       models.py
#       database.py
FRONTEND_DIR = BASE_DIR.parent

UPLOAD_DIR = BASE_DIR / "uploads"
VAULT_DIR = UPLOAD_DIR / "vault"
CAMPUS_DIR = UPLOAD_DIR / "campus"
QR_DIR = UPLOAD_DIR / "qr"
PREVIEW_DIR = UPLOAD_DIR / "previews"

for folder in (UPLOAD_DIR, VAULT_DIR, CAMPUS_DIR, QR_DIR, PREVIEW_DIR):
    folder.mkdir(parents=True, exist_ok=True)

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
VAULT_HOURS = 3
CAMPUS_FILE_HOURS = 3
BLACK_WHITE_RATE = 2.00
COLOUR_RATE = 10.00

ALLOWED_EXTENSIONS = {
    ".pdf", ".doc", ".docx", ".ppt", ".pptx", ".txt",
    ".png", ".jpg", ".jpeg",
}


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------

@app.on_event("startup")
def startup():
    # create_all creates missing tables. It does not alter existing columns.
    Base.metadata.create_all(bind=engine)


# ---------------------------------------------------------------------------
# Common helpers
# ---------------------------------------------------------------------------

def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def success(message: str, data=None):
    return {"success": True, "message": message, "data": data}


def safe_filename(filename: str) -> str:
    name = Path(filename or "upload").name
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    return name[:200] or "upload"


def get_student_or_404(db: Session, student_id: int) -> Student:
    student = db.query(Student).filter(Student.student_id == student_id).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")
    return student


def save_activity(
    db: Session,
    student_id: int,
    title: str,
    description: str = "",
    order_id: Optional[int] = None,
):
    activity = RecentActivity(
        student_id=student_id,
        order_id=order_id,
        activity_title=title[:150],
        activity_description=description,
    )
    db.add(activity)


def save_upload(upload: UploadFile, destination: Path) -> tuple[str, int]:
    """Save an UploadFile in chunks and enforce the 50 MB limit."""
    filename = safe_filename(upload.filename or "upload")
    extension = Path(filename).suffix.lower()

    if extension not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail="Unsupported file type. Upload PDF, DOC, DOCX, PPT, PPTX, TXT or an image.",
        )

    destination.mkdir(parents=True, exist_ok=True)
    stored_name = f"{secrets.token_hex(12)}_{filename}"
    target = destination / stored_name
    total = 0

    try:
        with target.open("wb") as output:
            while True:
                chunk = upload.file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="File exceeds the 50 MB upload limit.",
                    )
                output.write(chunk)
    except Exception:
        target.unlink(missing_ok=True)
        raise

    if total == 0:
        target.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="The uploaded file is empty.")

    return stored_name, total


def file_path_or_404(path_value: str) -> Path:
    path = Path(path_value).resolve()
    allowed_roots = [VAULT_DIR.resolve(), CAMPUS_DIR.resolve()]
    if not any(root == path or root in path.parents for root in allowed_roots):
        raise HTTPException(status_code=400, detail="Invalid file path")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return path


def clean_expired_vault_files(db: Session):
    now = utc_now()
    expired = db.query(TemporaryVault).filter(TemporaryVault.expires_at <= now).all()
    for item in expired:
        try:
            Path(item.file_path).unlink(missing_ok=True)
        except OSError:
            pass
        db.delete(item)


def generate_order_code(db: Session) -> str:
    for _ in range(20):
        value = f"AFA-ORD-{secrets.token_hex(4).upper()}"
        exists = db.query(PrintOrder).filter(PrintOrder.order_code == value).first()
        if not exists:
            return value
    raise HTTPException(status_code=500, detail="Could not generate a unique order ID")


def generate_collection_code(db: Session) -> str:
    # QRPass.pass_token stores the unique six-digit collection code.
    for _ in range(100):
        value = f"{secrets.randbelow(1_000_000):06d}"
        exists = db.query(QRPass).filter(QRPass.pass_token == value).first()
        if not exists:
            return value
    raise HTTPException(status_code=500, detail="Could not generate a collection code")


def generate_qr_png(payload: str, file_name: str) -> Path:
    target = QR_DIR / file_name
    image = qrcode.make(payload)
    image.save(target)
    return target


def serialize_print_settings(order: PrintOrder):
    return {
        "printType": order.print_type,
        "copies": order.copies,
        "pages": order.pages,
        "selectedPages": order.selected_pages or [],
        "printSides": order.print_sides,
        "orientation": order.orientation,
        "paperSize": order.paper_size,
        "pagesPerSheet": order.pages_per_sheet,
        "margins": order.margins,
        "scale": order.scale,
        "scalePercent": order.scale_percent,
        "headersFooters": order.headers_footers,
        "backgroundGraphics": order.background_graphics,
        "printQuality": order.print_quality,
        "collateCopies": order.collate_copies,
        "stapling": order.stapling,
        "binding": order.binding,
        "notes": order.notes or "",
    }


def get_order_response(order: PrintOrder):
    qr_pass = order.qr_pass
    estimate = order.cost_estimate
    return {
        "orderId": order.order_id,
        "orderCode": order.order_code,
        "trackingId": order.tracking_id,
        "studentId": order.student_id,
        "documentId": order.document_id,
        "documentName": order.document.file_name if order.document else None,
        "printSettings": serialize_print_settings(order),
        "status": order.status,
        "createdAt": order.created_at.isoformat() if order.created_at else None,
        "estimate": float(estimate.total_cost) if estimate else None,
        "costPerPage": float(estimate.cost_per_page) if estimate else None,
        "collectionCode": qr_pass.pass_token if qr_pass else None,
        "qrValue": qr_pass.qr_payload if qr_pass else None,
        "qrImagePath": f"/orders/{order.order_id}/qr.png" if qr_pass else None,
    }


def get_order_by_id(db: Session, order_id: int) -> PrintOrder:
    order = db.query(PrintOrder).filter(PrintOrder.order_id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return order


def convert_to_pdf(source: Path, output_dir: Path) -> Path:
    """Convert DOC/DOCX/PPT/PPTX to PDF using LibreOffice if installed."""
    candidates = [
        shutil.which("soffice"),
        shutil.which("libreoffice"),
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
    ]
    executable = next(
        (candidate for candidate in candidates if candidate and Path(candidate).is_file()),
        None,
    )
    if not executable:
        raise HTTPException(
            status_code=503,
            detail=(
                "LibreOffice was not found by the FastAPI process. Install LibreOffice "
                "or set the executable path in convert_to_pdf(). Checked PATH and the "
                "standard Windows installation folders."
            ),
        )

    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(
            [
                executable,
                "--headless",
                "--convert-to",
                "pdf",
                "--outdir",
                str(output_dir),
                str(source),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=90,
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Document conversion timed out.")
    except subprocess.CalledProcessError as error:
        detail = error.stderr.decode(errors="ignore")[-1000:]
        raise HTTPException(status_code=500, detail=f"Document conversion failed: {detail}")

    converted = output_dir / f"{source.stem}.pdf"
    if not converted.exists():
        raise HTTPException(status_code=500, detail="PDF preview could not be generated.")
    return converted


# ---------------------------------------------------------------------------
# Root and health
# ---------------------------------------------------------------------------

@app.get("/")
def home():
    frontend_file = FRONTEND_DIR / "auto.html"
    if frontend_file.exists():
        return FileResponse(frontend_file)
    return {
        "success": True,
        "message": "Automation for Amenities API is running",
        "docs": "/docs",
    }


@app.get("/health")
def health_check(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
        return {"success": True, "database": "PostgreSQL connected", "status": "healthy"}
    except Exception as error:
        raise HTTPException(status_code=503, detail=f"Database connection failed: {error}")


# ---------------------------------------------------------------------------
# Student login
# ---------------------------------------------------------------------------

class LoginRequest(BaseModel):
    student_name: str = Field(min_length=1, max_length=150)
    roll_number: str = Field(min_length=1, max_length=50)
    department: str = Field(min_length=1, max_length=100)


@app.post("/login")
def login(payload: LoginRequest, db: Session = Depends(get_db)):
    name = payload.student_name.strip()
    roll = payload.roll_number.strip().upper()
    department = payload.department.strip()

    if not name or not roll or not department:
        raise HTTPException(status_code=400, detail="All login fields are required.")

    student = (
        db.query(Student)
        .filter(
            Student.roll_number == roll,
            Student.department == department,
        )
        .first()
    )

    if student:
        student.student_name = name
    else:
        student = Student(
            student_name=name,
            roll_number=roll,
            department=department,
        )
        db.add(student)
        db.flush()

    save_activity(db, student.student_id, "Logged in", "Student logged in successfully.")
    db.commit()
    db.refresh(student)

    return success(
        "Login successful",
        {
            "student_id": student.student_id,
            "student_name": student.student_name,
            "roll_number": student.roll_number,
            "department": student.department,
        },
    )


# ---------------------------------------------------------------------------
# Temporary Vault
# ---------------------------------------------------------------------------

@app.post("/vault/upload")
async def upload_vault_file(
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Accepts single or multiple file uploads via multipart/form-data:
      student_id / studentId / studentID / id
      files / file / document / upload
    """
    try:
        form = await request.form()
    except Exception as error:
        raise HTTPException(
            status_code=400,
            detail=f"Could not read upload form. Make sure the request uses multipart/form-data. {error}",
        )

    raw_student_id = (
        form.get("student_id")
        or form.get("studentId")
        or form.get("studentID")
        or form.get("id")
    )

    if raw_student_id is None:
        raise HTTPException(
            status_code=422,
            detail={
                "message": "Missing student ID in upload form.",
                "accepted_fields": ["student_id", "studentId", "studentID"],
                "received_fields": list(form.keys()),
            },
        )

    try:
        student_id = int(str(raw_student_id))
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="Student ID must be a valid number.")

    uploads: list[UploadFile] = []
    for field_name in ("files", "file", "document", "upload"):
        for val in form.getlist(field_name):
            if isinstance(val, (UploadFile, StarletteUploadFile)):
                uploads.append(val)

    if not uploads:
        raise HTTPException(
            status_code=422,
            detail={
                "message": "Missing uploaded file(s).",
                "accepted_fields": ["files", "file", "document", "upload"],
                "received_fields": list(form.keys()),
            },
        )

    student = get_student_or_404(db, student_id)
    clean_expired_vault_files(db)

    now = utc_now()
    saved_items: list[tuple[TemporaryVault, Path]] = []

    try:
        for upload in uploads:
            stored_name, size = save_upload(upload, VAULT_DIR)
            path = VAULT_DIR / stored_name
            item = TemporaryVault(
                student_id=student.student_id,
                file_name=safe_filename(upload.filename or stored_name),
                file_path=str(path),
                file_size=size,
                saved_at=now,
                expires_at=now + timedelta(hours=VAULT_HOURS),
            )
            db.add(item)
            saved_items.append((item, path))

        db.flush()
        for item, _ in saved_items:
            save_activity(db, student_id, "File uploaded", item.file_name)

        db.commit()
        for item, _ in saved_items:
            db.refresh(item)
    except Exception:
        db.rollback()
        for _, path in saved_items:
            path.unlink(missing_ok=True)
        raise

    serialized_files = [
        {
            "vault_id": item.vault_id,
            "student_id": item.student_id,
            "file_name": item.file_name,
            "file_size": item.file_size,
            "expires_at": item.expires_at.isoformat(),
            "download_url": f"/vault/{item.vault_id}/download?student_id={student_id}",
            "preview_url": f"/vault/{item.vault_id}/preview?student_id={student_id}",
        }
        for item, _ in saved_items
    ]

    msg = (
        "File uploaded to Temporary Vault"
        if len(serialized_files) == 1
        else f"{len(serialized_files)} files uploaded to Temporary Vault"
    )
    return success(msg, {"files": serialized_files})


@app.get("/vault/{student_id}")
def list_vault_files(student_id: int, db: Session = Depends(get_db)):
    get_student_or_404(db, student_id)
    clean_expired_vault_files(db)
    db.commit()

    items = (
        db.query(TemporaryVault)
        .filter(TemporaryVault.student_id == student_id)
        .order_by(desc(TemporaryVault.saved_at))
        .all()
    )
    return success(
        "Vault files retrieved",
        [
            {
                "vault_id": item.vault_id,
                "file_name": item.file_name,
                "file_size": item.file_size,
                "saved_at": item.saved_at.isoformat() if item.saved_at else None,
                "expires_at": item.expires_at.isoformat(),
                "download_url": f"/vault/{item.vault_id}/download?student_id={student_id}",
                "preview_url": f"/vault/{item.vault_id}/preview?student_id={student_id}",
            }
            for item in items
        ],
    )


@app.get("/vault/file/{vault_id}")
def get_original_vault_file(
    vault_id: int,
    student_id: int = Query(...),
    db: Session = Depends(get_db),
):
    """Stream the original file so the browser can render DOCX/PPTX itself."""
    item = (
        db.query(TemporaryVault)
        .filter(
            TemporaryVault.vault_id == vault_id,
            TemporaryVault.student_id == student_id,
        )
        .first()
    )
    if not item:
        raise HTTPException(status_code=404, detail="Vault file not found")
    if item.expires_at <= utc_now():
        Path(item.file_path).unlink(missing_ok=True)
        db.delete(item)
        db.commit()
        raise HTTPException(status_code=410, detail="This vault file has expired")

    source = file_path_or_404(item.file_path)
    import mimetypes
    media_type = mimetypes.guess_type(item.file_name)[0] or "application/octet-stream"
    return FileResponse(
        source,
        media_type=media_type,
        filename=item.file_name,
        content_disposition_type="inline",
    )


@app.get("/vault/{vault_id}/download")
def download_vault_file(
    vault_id: int,
    student_id: int = Query(...),
    db: Session = Depends(get_db),
):
    item = (
        db.query(TemporaryVault)
        .filter(
            TemporaryVault.vault_id == vault_id,
            TemporaryVault.student_id == student_id,
        )
        .first()
    )
    if not item:
        raise HTTPException(status_code=404, detail="Vault file not found")
    if item.expires_at <= utc_now():
        Path(item.file_path).unlink(missing_ok=True)
        db.delete(item)
        db.commit()
        raise HTTPException(status_code=410, detail="This vault file has expired")

    path = file_path_or_404(item.file_path)
    return FileResponse(path, filename=item.file_name)


@app.get("/vault/{vault_id}/preview")
def preview_vault_file(
    vault_id: int,
    student_id: int = Query(...),
    db: Session = Depends(get_db),
):
    item = (
        db.query(TemporaryVault)
        .filter(
            TemporaryVault.vault_id == vault_id,
            TemporaryVault.student_id == student_id,
        )
        .first()
    )
    if not item:
        raise HTTPException(status_code=404, detail="Vault file not found")
    if item.expires_at <= utc_now():
        Path(item.file_path).unlink(missing_ok=True)
        db.delete(item)
        db.commit()
        raise HTTPException(status_code=410, detail="This vault file has expired")

    source = file_path_or_404(item.file_path)
    extension = source.suffix.lower()

    if extension == ".pdf":
        return FileResponse(source, media_type="application/pdf", filename=item.file_name)

    if extension in {".doc", ".docx", ".ppt", ".pptx"}:
        cache_name = f"vault_{item.vault_id}_{int(source.stat().st_mtime)}"
        cache_dir = PREVIEW_DIR / cache_name
        pdf_path = cache_dir / f"{source.stem}.pdf"
        if not pdf_path.exists():
            pdf_path = convert_to_pdf(source, cache_dir)
        return FileResponse(
            pdf_path,
            media_type="application/pdf",
            filename=f"{source.stem}.pdf",
        )

    if extension == ".txt":
        try:
            content = source.read_text(encoding="utf-8", errors="replace")
        except OSError:
            raise HTTPException(status_code=500, detail="Could not read text file")
        html = (
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>Document Preview</title></head>"
            "<body style='font-family:Arial;padding:24px'>"
            f"<pre style='white-space:pre-wrap;overflow-wrap:anywhere'>{content.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')}</pre>"
            "</body></html>"
        )
        return Response(content=html, media_type="text/html")

    if extension in {".png", ".jpg", ".jpeg"}:
        return FileResponse(source)

    raise HTTPException(status_code=415, detail="Preview is not available for this file type")


@app.delete("/vault/{vault_id}")
def delete_vault_file(
    vault_id: int,
    student_id: int = Query(...),
    db: Session = Depends(get_db),
):
    item = (
        db.query(TemporaryVault)
        .filter(
            TemporaryVault.vault_id == vault_id,
            TemporaryVault.student_id == student_id,
        )
        .first()
    )
    if not item:
        raise HTTPException(status_code=404, detail="Vault file not found")

    Path(item.file_path).unlink(missing_ok=True)
    db.delete(item)
    save_activity(db, student_id, "Vault file deleted", item.file_name)
    db.commit()
    return success("Vault file deleted")


# ---------------------------------------------------------------------------
# Printing and order creation
# ---------------------------------------------------------------------------

class OrderRequest(BaseModel):
    student_id: int
    vault_id: int
    print_type: str
    copies: int = Field(default=1, ge=1, le=500)
    pages: int = Field(default=1, ge=1, le=10000)
    selected_pages: list[int] = Field(default_factory=list)
    print_sides: str = "Single-sided"
    orientation: str = "Portrait"
    paper_size: str = "A4"
    pages_per_sheet: int = Field(default=1, ge=1, le=16)
    margins: str = "Default"
    scale: str = "Default"
    scale_percent: int = Field(default=100, ge=10, le=200)
    headers_footers: bool = True
    background_graphics: bool = False
    print_quality: str = "Standard"
    collate_copies: bool = True
    stapling: str = "None"
    binding: str = "None"
    tracking_id: str = Field(min_length=8, max_length=50)
    notes: str = ""


@app.post("/orders")
def create_print_order(payload: OrderRequest, db: Session = Depends(get_db)):
    student = get_student_or_404(db, payload.student_id)

    vault_item = (
        db.query(TemporaryVault)
        .filter(
            TemporaryVault.vault_id == payload.vault_id,
            TemporaryVault.student_id == payload.student_id,
        )
        .first()
    )
    if not vault_item:
        raise HTTPException(status_code=404, detail="File not found in this student's vault")
    if vault_item.expires_at <= utc_now():
        Path(vault_item.file_path).unlink(missing_ok=True)
        db.delete(vault_item)
        db.commit()
        raise HTTPException(status_code=410, detail="Vault file has expired")

    if payload.print_type.strip().lower() in {"colour", "color", "colored", "colour print"}:
        print_type = "Colour"
        rate = COLOUR_RATE
    elif payload.print_type.strip().lower() in {"bw", "b&w", "black and white", "black & white", "black-white"}:
        print_type = "Black & White"
        rate = BLACK_WHITE_RATE
    else:
        raise HTTPException(status_code=400, detail="Print type must be Black & White or Colour")

    tracking_id = payload.tracking_id.strip().upper()
    if not re.fullmatch(r"AFA-\d{6}-[A-Z0-9]{5}", tracking_id):
        raise HTTPException(
            status_code=400,
            detail="Tracking ID format must be AFA-123456-ABCDE",
        )

    if db.query(PrintOrder).filter(PrintOrder.tracking_id == tracking_id).first():
        raise HTTPException(status_code=409, detail="Tracking ID already exists. Generate another one.")

    selected_pages = sorted(set(payload.selected_pages))
    if not selected_pages:
        selected_pages = list(range(1, payload.pages + 1))
    if any(page < 1 or page > payload.pages for page in selected_pages):
        raise HTTPException(status_code=400, detail="Selected pages must be within the document page count")

    document = Document(
        student_id=student.student_id,
        file_name=vault_item.file_name,
        file_path=vault_item.file_path,
        file_type=Path(vault_item.file_name).suffix.lower().lstrip("."),
        file_size=vault_item.file_size,
        page_count=payload.pages,
        document_status="Order Placed",
    )
    db.add(document)
    db.flush()

    order = PrintOrder(
        order_code=generate_order_code(db),
        tracking_id=tracking_id,
        student_id=student.student_id,
        document_id=document.document_id,
        print_type=print_type,
        copies=payload.copies,
        selected_pages=selected_pages,
        pages=len(selected_pages),
        print_sides=payload.print_sides,
        orientation=payload.orientation,
        paper_size=payload.paper_size,
        pages_per_sheet=payload.pages_per_sheet,
        margins=payload.margins,
        scale=payload.scale,
        scale_percent=payload.scale_percent,
        headers_footers=payload.headers_footers,
        background_graphics=payload.background_graphics,
        print_quality=payload.print_quality,
        collate_copies=payload.collate_copies,
        stapling=payload.stapling,
        binding=payload.binding,
        notes=payload.notes,
        status="Order Placed",
    )
    db.add(order)
    db.flush()

    setting = PrintSetting(
        tracking_id=tracking_id,
        order_id=order.order_id,
        print_type=print_type,
        copies=payload.copies,
        pages=len(selected_pages),
        selected_pages=selected_pages,
        print_sides=payload.print_sides,
        orientation=payload.orientation,
        paper_size=payload.paper_size,
        pages_per_sheet=payload.pages_per_sheet,
        margins=payload.margins,
        scale=payload.scale,
        scale_percent=payload.scale_percent,
        headers_footers=payload.headers_footers,
        background_graphics=payload.background_graphics,
        print_quality=payload.print_quality,
        collate_copies=payload.collate_copies,
        stapling=payload.stapling,
        binding=payload.binding,
        notes=payload.notes,
    )
    db.add(setting)

    total_cost = rate * len(selected_pages) * payload.copies
    estimate = CostEstimate(
        order_id=order.order_id,
        cost_per_page=rate,
        total_pages=len(selected_pages),
        copies=payload.copies,
        total_cost=total_cost,
    )
    db.add(estimate)

    collection_code = generate_collection_code(db)
    qr_payload = json.dumps(
        {
            "type": "AFA_COLLECTION_PASS",
            "version": 1,
            "order_id": order.order_id,
            "order_code": order.order_code,
            "tracking_id": tracking_id,
            "collection_code": collection_code,
        },
        separators=(",", ":"),
    )
    qr_file = f"order_{order.order_id}.png"
    qr_path = generate_qr_png(qr_payload, qr_file)

    qr_pass = QRPass(
        order_id=order.order_id,
        pass_token=collection_code,
        qr_payload=qr_payload,
        qr_image_path=str(qr_path),
        pass_status="Active",
    )
    db.add(qr_pass)

    save_activity(
        db,
        student.student_id,
        "Print order placed",
        f"Tracking ID: {tracking_id}",
        order.order_id,
    )

    try:
        db.commit()
    except Exception:
        db.rollback()
        qr_path.unlink(missing_ok=True)
        raise

    db.refresh(order)
    return success("Print order created successfully", get_order_response(order))


@app.get("/orders/{order_id}/qr.png")
def get_order_qr(
    order_id: int,
    student_id: int = Query(...),
    db: Session = Depends(get_db),
):
    order = get_order_by_id(db, order_id)
    if order.student_id != student_id:
        raise HTTPException(status_code=403, detail="You cannot access another student's QR pass")
    if not order.qr_pass:
        raise HTTPException(status_code=404, detail="QR pass not found")

    path = Path(order.qr_pass.qr_image_path or "")
    if not path.is_file():
        path = generate_qr_png(order.qr_pass.qr_payload, f"order_{order.order_id}.png")
    return FileResponse(path, media_type="image/png", filename=f"{order.tracking_id}.png")


@app.get("/orders/track/{tracking_id}")
def track_order(tracking_id: str, db: Session = Depends(get_db)):
    order = (
        db.query(PrintOrder)
        .filter(PrintOrder.tracking_id == tracking_id.strip().upper())
        .first()
    )
    if not order:
        raise HTTPException(status_code=404, detail="No order found for this tracking ID")
    return success("Order found", get_order_response(order))


@app.get("/students/{student_id}/orders")
def get_student_orders(student_id: int, db: Session = Depends(get_db)):
    get_student_or_404(db, student_id)
    orders = (
        db.query(PrintOrder)
        .filter(PrintOrder.student_id == student_id)
        .order_by(desc(PrintOrder.created_at))
        .all()
    )
    return success("Student orders retrieved", [get_order_response(order) for order in orders])


class StatusUpdate(BaseModel):
    status: str = Field(min_length=1, max_length=50)


@app.patch("/orders/{order_id}/status")
def update_order_status(
    order_id: int,
    payload: StatusUpdate,
    db: Session = Depends(get_db),
):
    allowed_statuses = {
        "Order Placed",
        "Confirmed",
        "Processing",
        "Ready",
        "Completed",
        "Cancelled",
    }
    if payload.status not in allowed_statuses:
        raise HTTPException(status_code=400, detail="Invalid order status")

    order = get_order_by_id(db, order_id)
    order.status = payload.status
    if order.document:
        order.document.document_status = payload.status

    if order.qr_pass and payload.status == "Completed":
        order.qr_pass.pass_status = "Used"
    elif order.qr_pass and payload.status == "Cancelled":
        order.qr_pass.pass_status = "Cancelled"

    save_activity(
        db,
        order.student_id,
        "Order status updated",
        f"{order.tracking_id}: {payload.status}",
        order.order_id,
    )
    db.commit()
    db.refresh(order)
    return success("Order status updated", get_order_response(order))


# ---------------------------------------------------------------------------
# Cost estimator
# ---------------------------------------------------------------------------

class CostEstimateRequest(BaseModel):
    print_type: str
    pages: int = Field(ge=1, le=10000)
    copies: int = Field(default=1, ge=1, le=500)


@app.post("/cost-estimate")
def calculate_cost(payload: CostEstimateRequest):
    kind = payload.print_type.strip().lower()
    if kind in {"colour", "color", "colored", "colour print"}:
        rate = COLOUR_RATE
        label = "Colour"
    elif kind in {"bw", "b&w", "black and white", "black & white", "black-white"}:
        rate = BLACK_WHITE_RATE
        label = "Black & White"
    else:
        raise HTTPException(status_code=400, detail="Invalid print type")

    total = rate * payload.pages * payload.copies
    return success(
        "Cost calculated",
        {
            "print_type": label,
            "cost_per_page": rate,
            "pages": payload.pages,
            "copies": payload.copies,
            "total_cost": round(total, 2),
            "currency": "INR",
        },
    )


# ---------------------------------------------------------------------------
# Recent activity
# ---------------------------------------------------------------------------

@app.get("/students/{student_id}/activities")
def get_recent_activities(
    student_id: int,
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    get_student_or_404(db, student_id)
    activities = (
        db.query(RecentActivity)
        .filter(RecentActivity.student_id == student_id)
        .order_by(desc(RecentActivity.created_at))
        .limit(limit)
        .all()
    )
    return success(
        "Recent activities retrieved",
        [
            {
                "activity_id": item.activity_id,
                "title": item.activity_title,
                "description": item.activity_description,
                "order_id": item.order_id,
                "created_at": item.created_at.isoformat() if item.created_at else None,
            }
            for item in activities
        ],
    )


# ---------------------------------------------------------------------------
# Campus file sharing
# ---------------------------------------------------------------------------

@app.post("/campus-files/upload")
async def upload_campus_file(
    student_id: int = Form(...),
    title: str = Form(""),
    subject: str = Form(""),
    description: str = Form(""),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    get_student_or_404(db, student_id)
    stored_name, size = save_upload(file, CAMPUS_DIR)
    path = CAMPUS_DIR / stored_name

    item = CampusFile(
        student_id=student_id,
        file_name=safe_filename(file.filename or stored_name),
        file_path=str(path),
        title=title.strip() or safe_filename(file.filename or stored_name),
        subject=subject.strip() or None,
        description=description.strip() or None,
        file_size=size,
    )
    db.add(item)
    save_activity(db, student_id, "Campus file shared", item.title)
    db.commit()
    db.refresh(item)

    return success(
        "Campus file uploaded",
        {
            "campus_file_id": item.campus_file_id,
            "student_id": item.student_id,
            "file_name": item.file_name,
            "title": item.title,
            "subject": item.subject,
            "description": item.description,
            "file_size": item.file_size,
            "uploaded_at": item.uploaded_at.isoformat() if item.uploaded_at else None,
        },
    )


@app.get("/campus-files")
def list_campus_files(
    student_id: Optional[int] = Query(default=None),
    db: Session = Depends(get_db),
):
    query = db.query(CampusFile)
    if student_id is not None:
        get_student_or_404(db, student_id)
        query = query.filter(CampusFile.student_id == student_id)

    items = query.order_by(desc(CampusFile.uploaded_at)).all()
    return success(
        "Campus files retrieved",
        [
            {
                "campus_file_id": item.campus_file_id,
                "student_id": item.student_id,
                "file_name": item.file_name,
                "title": item.title,
                "subject": item.subject,
                "description": item.description,
                "file_size": item.file_size,
                "uploaded_at": item.uploaded_at.isoformat() if item.uploaded_at else None,
                "download_url": f"/campus-files/{item.campus_file_id}/download",
            }
            for item in items
        ],
    )


@app.get("/campus-files/{campus_file_id}/download")
def download_campus_file(campus_file_id: int, db: Session = Depends(get_db)):
    item = db.query(CampusFile).filter(CampusFile.campus_file_id == campus_file_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Campus file not found")
    path = file_path_or_404(item.file_path)
    return FileResponse(path, filename=item.file_name)


# ---------------------------------------------------------------------------
# Feedback
# ---------------------------------------------------------------------------

class FeedbackRequest(BaseModel):
    student_id: int
    category: str = Field(min_length=1, max_length=100)
    rating: int = Field(ge=1, le=5)
    message: str = Field(min_length=1)


@app.post("/feedback")
def submit_feedback(payload: FeedbackRequest, db: Session = Depends(get_db)):
    get_student_or_404(db, payload.student_id)
    item = Feedback(
        student_id=payload.student_id,
        category=payload.category.strip(),
        rating=payload.rating,
        message=payload.message.strip(),
    )
    db.add(item)
    save_activity(db, payload.student_id, "Feedback submitted", payload.category)
    db.commit()
    db.refresh(item)

    return success(
        "Feedback submitted successfully",
        {
            "feedback_id": item.feedback_id,
            "category": item.category,
            "rating": item.rating,
            "message": item.message,
            "created_at": item.created_at.isoformat() if item.created_at else None,
        },
    )


@app.get("/students/{student_id}/feedback")
def get_student_feedback(student_id: int, db: Session = Depends(get_db)):
    get_student_or_404(db, student_id)
    items = (
        db.query(Feedback)
        .filter(Feedback.student_id == student_id)
        .order_by(desc(Feedback.created_at))
        .all()
    )
    return success(
        "Feedback retrieved",
        [
            {
                "feedback_id": item.feedback_id,
                "category": item.category,
                "rating": item.rating,
                "message": item.message,
                "created_at": item.created_at.isoformat() if item.created_at else None,
            }
            for item in items
        ],
    )


# ---------------------------------------------------------------------------
# Static frontend and uploaded files
# Keep the catch-all frontend mount LAST so it does not intercept API routes.
# ---------------------------------------------------------------------------

if UPLOAD_DIR.exists():
    app.mount("/uploads", StaticFiles(directory=str(UPLOAD_DIR)), name="uploads")

if FRONTEND_DIR.exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")