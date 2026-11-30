"""View serving the facts data dictionary bundled with this release."""

import json
from pathlib import Path

from django.conf import settings
from django.http import HttpResponse
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework.decorators import api_view, renderer_classes
from rest_framework.exceptions import NotFound
from rest_framework.renderers import BaseRenderer, BrowsableAPIRenderer, JSONRenderer

from quipucords.release import infer_version

DOCS_DIR: Path = settings.BASE_DIR.parent / "docs"

JSON_MEDIA_TYPE = "application/json"
MARKDOWN_MEDIA_TYPE = "text/markdown"

#: Media type -> (file, response content type).
VARIANTS = {
    JSON_MEDIA_TYPE: (
        DOCS_DIR / "fact-dictionary.json",
        JSON_MEDIA_TYPE,
    ),
    MARKDOWN_MEDIA_TYPE: (
        DOCS_DIR / "fact-dictionary.md",
        f"{MARKDOWN_MEDIA_TYPE}; charset=utf-8",
    ),
}

#: Served unless the client explicitly asks for something else.
DEFAULT_MEDIA_TYPE = JSON_MEDIA_TYPE

MISSING_MESSAGE = (
    "The fact dictionary is not available. It is generated from the code and "
    "committed to the repository; run 'make generate-fact-dictionary' to "
    "create docs/fact-dictionary.md and docs/fact-dictionary.json. If you are "
    "running a built image, this is a packaging bug."
)


class MarkdownRenderer(BaseRenderer):
    """Lets DRF negotiate text/markdown.

    Without it, ``Accept: text/markdown`` would be answered with 406 before
    the view runs, because DRF's default renderers only offer JSON and the
    browsable API. The bodies are written by the view, which streams the
    generated files verbatim, so nothing is rendered here.
    """

    media_type = MARKDOWN_MEDIA_TYPE
    format = "md"
    charset = "utf-8"

    def render(self, data, accepted_media_type=None, renderer_context=None):
        """Pass the already-rendered document straight through.

        Error responses are the exception: DRF hands those over as a dict
        (``{"detail": ...}``), which would otherwise reach the client as a
        Python repr. Serialise those so the body stays readable.
        """
        if data is None:
            return b""
        if isinstance(data, (str, bytes)):
            return data
        return json.dumps(data, default=str)


@extend_schema(
    responses={
        200: OpenApiResponse(
            description=(
                "The facts data dictionary for this release. Returns the "
                "structured JSON form by default, or the rendered document "
                "for 'Accept: text/markdown'. Both are byte-identical to "
                "docs/fact-dictionary.{json,md} at the matching release tag. "
                "The version described is stated in the document itself and "
                "in the Content-Disposition filename."
            )
        ),
        404: OpenApiResponse(description="The document is not bundled in this build."),
    }
)
@api_view(["GET"])
@renderer_classes([JSONRenderer, MarkdownRenderer, BrowsableAPIRenderer])
def fact_dictionary(request) -> HttpResponse:
    """Return the facts data dictionary for the running Discovery release.

    The documents are generated from the code at build time by
    ``scripts/generate_fact_dictionary.py`` and shipped in the image, so what
    is served always matches the facts this server actually collects. They are
    streamed verbatim rather than re-serialised, so that this endpoint and the
    copies at the release tag cannot disagree.
    """
    # Anything that is not an explicit request for Markdown -- including a
    # browser asking for text/html -- gets the structured JSON.
    media_type = request.accepted_renderer.media_type
    path, content_type = VARIANTS.get(media_type, VARIANTS[DEFAULT_MEDIA_TYPE])

    if not path.is_file():
        # In a built image these files always exist, so an absence is a
        # packaging bug worth reporting plainly rather than papering over by
        # generating on the fly. Running from a source checkout it just means
        # nobody has generated them yet, so name the command that does.
        raise NotFound(MISSING_MESSAGE)

    response = HttpResponse(path.read_text(), content_type=content_type)
    response["Content-Disposition"] = (
        f'inline; filename="fact-dictionary-{infer_version()}{path.suffix}"'
    )
    return response
