from fastapi import Request

from app.exceptions.authentication_exception import AuthenticationException
from app.exceptions.authorization_exception import AuthorizationException


async def require_login(auth_client, request: Request):
    token = request.headers.get("Authorization")
    user = await auth_client.get_authenticated_user(token)
    if user is None:
        raise AuthorizationException("Not authorized")
    return user


async def require_login_stream(auth_client, request: Request):
    token = request.headers.get("Authorization")
    if not token and request.query_params.get("auth_token"):
        token = f"Bearer {request.query_params['auth_token']}"
    user = await auth_client.get_authenticated_user(token) if token else None
    if user is None:
        raise AuthenticationException("Not authenticated")
    return user


async def require_login_or_internal(auth_client, request: Request):
    if "x-forwarded-for" not in request.headers:
        return None
    return await require_login(auth_client, request)
