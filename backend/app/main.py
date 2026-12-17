import logging
import pathlib
import socket
import uuid

from microsoft.opentelemetry import use_microsoft_opentelemetry
from opentelemetry import trace
from opentelemetry import metrics
from opentelemetry.metrics import Observation

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.services.openai_service import openai_service
from app.config import settings
from app.logging_config import LOGGER_NAME, logger

# Enable Azure Monitor export using the connection string environment variable.
use_microsoft_opentelemetry(
    enable_azure_monitor=True,
    azure_monitor_connection_string=settings.azure_monitor_connection_string,
    logger_name=LOGGER_NAME,
)

# Configure OpenTelemetry tracing
tracer = trace.get_tracer(LOGGER_NAME)

# Configure OpenTelemetry metrics
total_requests = 0
def observe_total_requests(options) -> Observation:
    global total_requests
    yield Observation(value=total_requests)

meter = metrics.get_meter(LOGGER_NAME)
meter.create_observable_gauge(
    name="image_analysis_requests",
    description="Total number of image analysis requests",
    callbacks=[observe_total_requests]
)


# Configure console logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

app = FastAPI(title="Image Analyzer API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

ALLOWED_TYPES = {"image/jpeg", "image/png"}
MAX_FILE_SIZE_BYTES = 10 * 1024 * 1024


@app.post("/api/analyze")
async def analyze_image(image: UploadFile = File(...)) -> dict:
    # Start a new trace span for the analyze_image request
    with tracer.start_as_current_span("analyze_image"):
        return await _analyze_image(image)


async def _analyze_image(image: UploadFile) -> dict:
    request_id = str(uuid.uuid4())
    logger.info("analysis request started request_id=%s filename=%s", request_id, image.filename)

    # Send `customEvent` telemetry using a special `microsoft` attribute key through logging
    logger.info(
        "Image analysis request",
        extra={
            "microsoft.custom_event.name": "image-analysis-request",
            "image.filename": image.filename,
            "request_id": request_id,
        },
    )

    # Increment the request counter
    global total_requests
    total_requests += 1

    if image.content_type not in ALLOWED_TYPES:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "INVALID_IMAGE_TYPE",
                "message": "Only JPG and PNG files are supported."
            },
        )

    # Nested span for reading the image file
    with tracer.start_as_current_span("read_image"):
        image_bytes = await image.read()
    if len(image_bytes) > MAX_FILE_SIZE_BYTES:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "FILE_TOO_LARGE",
                "message": "Image must be 10 MB or smaller."
            },
        )

    if not image_bytes:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "EMPTY_FILE",
                "message": "Uploaded file is empty."
            },
        )

    try:
        with tracer.start_as_current_span("call_openai"):
            analysis_markdown = openai_service.analyze_image(image_bytes, image.content_type)
        logger.info("analysis request completed request_id=%s", request_id)
        return {
            "requestId": request_id,
            "analysisMarkdown": analysis_markdown,
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("analysis request failed request_id=%s", request_id)
        raise HTTPException(
            status_code=500,
            detail={
                "code": "ANALYSIS_FAILED",
                "message": str(exc),
            },
        ) from exc


@app.get("/api/health")
async def health() -> dict:
    logger.info("health check requested")
    return {
        "status": "ok",
        "serverHostname": socket.gethostname(),
    }


FRONTEND_DIST = pathlib.Path(__file__).resolve().parents[2] / "frontend" / "dist"
if FRONTEND_DIST.exists():
    app.mount("/", StaticFiles(directory=FRONTEND_DIST, html=True), name="frontend")
