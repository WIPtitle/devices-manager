import re

_CREDENTIALS = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*)://[^/\s]*@")


def mask_credentials(text: str) -> str:
    return _CREDENTIALS.sub(r"\1://***@", text)
