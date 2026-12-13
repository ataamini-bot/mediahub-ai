from datetime import datetime
import re

from pydantic import (
    BaseModel,
    Field,
    field_validator,
)

from app.models.download_job import (
    DownloadJobStatus,
)
from app.services.media_formats import normalize_output_format


# ============================================================
# Download create
# ============================================================

class DownloadCreate(
    BaseModel
):
    telegram_id: int = Field(
        gt=0,
    )
    cache_only: bool = False

    source_url: str = Field(
        min_length=5,
        max_length=2048,
    )

    format_id: (
        str
        | None
    ) = None

    quality: (
        str
        | None
    ) = None

    media_type: (
        str
        | None
    ) = None

    output_format: (
        str
        | None
    ) = None

    estimated_size_bytes: (
        int
        | None
    ) = Field(
        default=None,
        ge=0,
    )

    # --------------------------------------------------------
    # Multi-video / playlist entry
    #
    # Single media:
    #   None
    #
    # Multi-video:
    #   1, 2, 3, ...
    # --------------------------------------------------------

    playlist_index: (
        int
        | None
    ) = Field(
        default=None,
        ge=1,
    )

    @field_validator(
        "source_url",
        mode="before",
    )
    @classmethod
    def normalize_source_url(
        cls,
        value: str,
    ) -> str:

        if not isinstance(
            value,
            str,
        ):
            return value

        value = (
            value.strip()
        )

        markdown_urls = re.findall(
            r"\]\((https?://[^)\s]+)\)",
            value,
        )

        if markdown_urls:

            return (
                markdown_urls[-1]
            )

        raw_urls = re.findall(
            r"https?://[^\s<>\[\]()]+",
            value,
        )

        if raw_urls:

            return (
                raw_urls[-1]
            )

        return value

    @field_validator(
        "output_format",
        mode="before",
    )
    @classmethod
    def validate_output_format(
        cls,
        value: object,
    ) -> str | None:
        if value is None or str(value).strip() == "":
            return None
        normalized = normalize_output_format(value)
        if normalized is None:
            raise ValueError(
                "Unsupported output format."
            )
        return normalized


class DownloadEntitlementResponse(BaseModel):
    plan_id: int | None
    plan_name: str
    forced_join_required: bool
    is_admin_bypass: bool


# ============================================================
# Download response
# ============================================================

class DownloadResponse(
    BaseModel
):
    id: int
    telegram_file_id: str | None = None
    telegram_file_kind: str | None = None
    telegram_filename: str | None = None
    delivery_started_at: datetime | None = None
    delivery_kind: str = "document"
    source_url: str

    plan_id: (
        int
        | None
    )

    plan_name_snapshot: (
        str
        | None
    )

    plan_limits_snapshot: (
        dict
        | None
    )

    format_id: (
        str
        | None
    )

    quality: (
        str
        | None
    )

    media_type: (
        str
        | None
    )

    output_format: (
        str
        | None
    )

    playlist_index: (
        int
        | None
    )

    status: DownloadJobStatus
    progress: int

    downloaded_bytes: (
        int
        | None
    )

    total_bytes: (
        int
        | None
    )

    speed: (
        float
        | None
    )

    eta: (
        int
        | None
    )

    file_path: (
        str
        | None
    )

    file_size: (
        int
        | None
    )

    error_message: (
        str
        | None
    )

    started_at: (
        datetime
        | None
    )

    completed_at: (
        datetime
        | None
    )

    delivered_at: (
        datetime
        | None
    )

    paused_at: (
        datetime
        | None
    )

    cancelled_at: (
        datetime
        | None
    )

    expired_at: (
        datetime
        | None
    )

    celery_task_id: (
        str
        | None
    )

    model_config = {
        "from_attributes":
            True,
    }


# ============================================================
# Media format
# ============================================================

class MediaFormat(
    BaseModel
):
    format_id: str

    extension: (
        str
        | None
    ) = None

    resolution: (
        str
        | None
    ) = None

    filesize: (
        int
        | None
    ) = None

    has_video: bool = False
    has_audio: bool = False
    preferred_for_quality: bool = False

    video_codec: (
        str
        | None
    ) = None

    audio_codec: (
        str
        | None
    ) = None

    # Frames per second is optional because some extractors do not expose it.
    # Keeping it in the public media-info response lets the Bot describe the
    # selected output accurately without guessing from a quality label.
    fps: (
        float
        | None
    ) = None


# ============================================================
# Media entry
#
# Used by:
# X multi-video posts
# Instagram carousel
# Other playlist/multi-media extractors
# ============================================================

class MediaEntry(
    BaseModel
):
    index: int = Field(
        ge=1,
    )

    id: (
        str
        | None
    ) = None

    title: (
        str
        | None
    ) = None

    description: (
        str
        | None
    ) = None

    duration: (
        int
        | None
    ) = None

    thumbnail: (
        str
        | None
    ) = None

    formats: list[
        MediaFormat
    ] = Field(
        default_factory=list
    )

    media_type: (
        str
        | None
    ) = None

    media_url: (
        str
        | None
    ) = None

    extension: (
        str
        | None
    ) = None

    width: (
        int
        | None
    ) = None

    height: (
        int
        | None
    ) = None


# ============================================================
# Media info response
# ============================================================

class MediaInfoResponse(
    BaseModel
):
    source_url: str

    title: (
        str
        | None
    ) = None

    # Caption / post text when the upstream extractor provides it.  It is
    # deliberately separate from ``title`` because many providers use a
    # shortened title while retaining the full post description.
    description: (
        str
        | None
    ) = None

    duration: (
        int
        | None
    ) = None

    thumbnail: (
        str
        | None
    ) = None

    media_type: (
        str
        | None
    ) = None

    media_url: (
        str
        | None
    ) = None

    extension: (
        str
        | None
    ) = None

    width: (
        int
        | None
    ) = None

    height: (
        int
        | None
    ) = None

    # --------------------------------------------------------
    # Single-video formats
    # --------------------------------------------------------

    formats: list[
        MediaFormat
    ] = Field(
        default_factory=list
    )

    # --------------------------------------------------------
    # Multi-video information
    # --------------------------------------------------------

    is_playlist: bool = False

    entry_count: int = 0

    entries: list[
        MediaEntry
    ] = Field(
        default_factory=list
    )
