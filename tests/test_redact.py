import pytest

from app.utils.redact import mask_credentials


@pytest.mark.parametrize("text,expected", [
    ("rtsp://user:pass@192.0.2.10:554/s", "rtsp://***@192.0.2.10:554/s"),
    ("rtsp://user:pa/ss@192.0.2.10:554/s", "rtsp://***@192.0.2.10:554/s"),
    ("rtsp://user:p@ss@192.0.2.10:554/s", "rtsp://***@192.0.2.10:554/s"),
    ("rtsp://u:p/a@b/c@192.0.2.10/s failed", "rtsp://***@192.0.2.10/s failed"),
    ("Error opening input rtsp://u:p@h/x: refused", "Error opening input rtsp://***@h/x: refused"),
    ("rtsp://192.0.2.10:554/s mail a@b.c", "rtsp://192.0.2.10:554/s mail a@b.c"),
    ("no url here", "no url here"),
])
def test_mask_credentials(text, expected):
    assert mask_credentials(text) == expected
