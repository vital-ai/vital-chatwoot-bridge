"""Images with a reply (planning_starsign.ai 75 §4 A2-A3): checked before anything goes to Chatwoot."""

import base64

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from vital_chatwoot_bridge.api.chatwoot_management_routes import ConversationMessageIn, ReplyImageIn, _images


def _img(raw: bytes = b"\x89PNG....", **over) -> dict:
    return {"filename": "chart.png", "content_type": "image/png", "data": base64.b64encode(raw).decode(), **over}


def test_a_png_becomes_an_upload():
    (a,) = _images(ConversationMessageIn(content="Your chart", attachments=[_img()]).attachments)
    assert a.filename == "chart.png" and a.content_type == "image/png" and a.file_bytes.startswith(b"\x89PNG")


@pytest.mark.parametrize("over, status", [({"content_type": "image/svg+xml"}, 422), ({"data": "not base64!"}, 422)])
def test_only_png_or_jpeg_in_base64(over, status):
    with pytest.raises(HTTPException) as e:
        _images([ReplyImageIn(**_img(**over))])
    assert e.value.status_code == status


def test_names_count_and_size_are_bounded():
    with pytest.raises(ValidationError):
        ReplyImageIn(**_img(filename="../etc/passwd"))
    with pytest.raises(ValidationError):
        ConversationMessageIn(content="x", attachments=[_img()] * 5)
    with pytest.raises(HTTPException) as e:
        _images([ReplyImageIn(**_img(b"x" * (5 * 1024 * 1024 + 1)))])
    assert e.value.status_code == 413
