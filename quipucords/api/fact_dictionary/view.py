"""View serving the facts data dictionary bundled with this release."""

from pathlib import Path

from django.conf import settings
from django.http import HttpResponse
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework.decorators import api_view
from rest_framework.exceptions import NotFound

from quipucords.release import infer_version

FACT_DICTIONARY_PATH: Path = settings.BASE_DIR.parent / "docs" / "fact-dictionary.md"

MISSING_MESSAGE = (
    "The fact dictionary is not available. It is generated from the code and "
    "committed to the repository; run 'make generate-fact-dictionary' to "
    "create docs/fact-dictionary.md. If you are running a built image, this "
    "is a packaging bug."
)


@extend_schema(
    responses={
        200: OpenApiResponse(
            description=(
                "The facts data dictionary for this release, as Markdown. "
                "The version it describes is stated in the document itself "
                "and in the Content-Disposition filename."
            )
        ),
        404: OpenApiResponse(description="The document is not bundled in this build."),
    }
)
@api_view(["GET"])
def fact_dictionary(_request) -> HttpResponse:
    """Return the facts data dictionary for the running Discovery release.

    The document is generated from the code at build time by
    ``scripts/generate_fact_dictionary.py`` and shipped in the image, so what
    is served always matches the facts this server actually collects.
    """
    if not FACT_DICTIONARY_PATH.is_file():
        # In a built image this file always exists, so its absence is a
        # packaging bug worth reporting plainly rather than papering over by
        # generating on the fly. Running from a source checkout it just means
        # nobody has generated it yet, so name the command that does.
        raise NotFound(MISSING_MESSAGE)

    response = HttpResponse(
        FACT_DICTIONARY_PATH.read_text(),
        content_type="text/markdown; charset=utf-8",
    )
    response["Content-Disposition"] = (
        f'inline; filename="fact-dictionary-{infer_version()}.md"'
    )
    return response
