"""API endpoints for obtaining, listing and revoking API tokens."""

from django.contrib.auth import authenticate
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import serializers, status
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from django.conf import settings

from . import api_tokens, two_factor
from .login_protection import audit_blocked_attempt, client_ip, is_locked, lockout_message, register_failure
from .models import ApiToken, LoginChallenge
from .serializers import ErrorSerializer as ERROR



class TokenRequestSerializer(serializers.Serializer):
    username = serializers.CharField()
    password = serializers.CharField(style={"input_type": "password"}, trim_whitespace=False)
    name = serializers.CharField(
        required=False,
        max_length=100,
        help_text="Label for this client, shown to the user (e.g. 'Chapify mobile').",
    )


class CodeSentSerializer(serializers.Serializer):
    challenge = serializers.CharField(help_text="Send it with the emailed code to /api/auth/token/verify/.")
    detail = serializers.CharField()
    expires_at = serializers.DateTimeField()


class CodeSerializer(serializers.Serializer):
    challenge = serializers.CharField(max_length=64)
    code = serializers.CharField(max_length=12, help_text="The 6-digit code from the email.")


class IssuedTokenSerializer(serializers.Serializer):
    token = serializers.CharField(help_text="Shown only once. Send it as 'Authorization: Token <token>'.")
    token_type = serializers.CharField()
    id = serializers.IntegerField()
    name = serializers.CharField()
    expires_at = serializers.DateTimeField()


class ApiTokenSerializer(serializers.ModelSerializer):
    current = serializers.SerializerMethodField(help_text="True for the token used to make this request.")

    class Meta:
        model = ApiToken
        fields = ["id", "name", "key_prefix", "created_at", "expires_at", "last_used_at", "current"]

    def get_current(self, obj) -> bool:
        auth = self.context.get("auth")
        return isinstance(auth, ApiToken) and auth.pk == obj.pk


@extend_schema(
    tags=["Authentication"],
    summary="Log in, step 1: password",
    description=(
        "Checks the username and password and emails a 6-digit login code to the account "
        "(two-factor authentication). Send the returned challenge and the code to "
        "/api/auth/token/verify/ to get the token. Repeated failed attempts lock the "
        "username for this IP address."
    ),
    request=TokenRequestSerializer,
    responses={
        202: CodeSentSerializer,
        400: OpenApiResponse(ERROR, description="Wrong username or password, a disabled account, or no email address."),
        429: OpenApiResponse(ERROR, description="Too many failed attempts or too many codes."),
        503: OpenApiResponse(ERROR, description="The login code could not be emailed."),
    },
    auth=[],
)
@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
def obtain_token(request):
    serializer = TokenRequestSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    username = serializer.validated_data["username"]
    ip = client_ip(request)

    if is_locked(username, ip):
        audit_blocked_attempt(username, ip)
        return Response({"detail": lockout_message()}, status=status.HTTP_429_TOO_MANY_REQUESTS)

    user = authenticate(request, username=username, password=serializer.validated_data["password"])

    if user is None or not user.is_active:
        register_failure(username, ip)
        return Response(
            {"detail": "Unable to log in with the provided credentials."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        challenge = two_factor.send_code(
            user,
            LoginChallenge.PURPOSE_API,
            ip=ip,
            token_name=serializer.validated_data.get("name") or "API client",
        )
    except two_factor.TwoFactorError as error:
        if "Too many" in str(error):
            code = status.HTTP_429_TOO_MANY_REQUESTS
        elif "could not be emailed" in str(error):
            code = status.HTTP_503_SERVICE_UNAVAILABLE
        else:
            code = status.HTTP_400_BAD_REQUEST
        return Response({"detail": str(error)}, status=code)

    return Response(
        {
            "challenge": challenge.public_id,
            "detail": (
                "Demo account: no email was sent; use the demo login code."
                if two_factor.uses_demo_code(user)
                else f"A login code was sent to {two_factor.mask_email(challenge.email)}. "
                f"It is valid for {settings.LOGIN_CODE_TTL_MINUTES} minutes."
            ),
            "expires_at": challenge.expires_at,
        },
        status=status.HTTP_202_ACCEPTED,
    )


@extend_schema(
    tags=["Authentication"],
    summary="Log in, step 2: emailed code",
    description=(
        "Exchanges the challenge from step 1 and the emailed code for a new API token. "
        "The token expires after the configured lifetime (7 days by default) and can be revoked. "
        f"A challenge allows {settings.LOGIN_CODE_MAX_ATTEMPTS} wrong codes and can be used once."
    ),
    request=CodeSerializer,
    responses={
        201: IssuedTokenSerializer,
        400: OpenApiResponse(ERROR, description="Wrong, expired or used code."),
        429: OpenApiResponse(ERROR, description="Too many failed attempts."),
    },
    auth=[],
)
@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
def verify_token_code(request):
    serializer = CodeSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    ip = client_ip(request)
    challenge = two_factor.open_challenge(serializer.validated_data["challenge"], LoginChallenge.PURPOSE_API)

    if challenge is None:
        return Response({"detail": "Unknown login challenge. Please log in again."}, status=status.HTTP_400_BAD_REQUEST)

    if is_locked(challenge.user.username, ip):
        audit_blocked_attempt(challenge.user.username, ip)
        return Response({"detail": lockout_message()}, status=status.HTTP_429_TOO_MANY_REQUESTS)

    try:
        user = two_factor.check_code(challenge, serializer.validated_data["code"], ip=ip)
    except two_factor.TwoFactorError as error:
        return Response({"detail": str(error)}, status=status.HTTP_400_BAD_REQUEST)

    token, raw_token = api_tokens.issue_token(user, challenge.token_name or "API client")

    return Response(
        {
            "token": raw_token,
            "token_type": "Token",
            "id": token.id,
            "name": token.name,
            "expires_at": token.expires_at,
        },
        status=status.HTTP_201_CREATED,
    )


@extend_schema(
    tags=["Authentication"],
    summary="Log out this client",
    description="Revokes the token used to authenticate this request.",
    request=None,
    responses={204: None, 400: OpenApiResponse(ERROR, description="The request was not made with a token.")},
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def revoke_current_token(request):
    if not isinstance(request.auth, ApiToken):
        return Response(
            {"detail": "This request was not authenticated with an API token."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    api_tokens.revoke_token(request.auth, request.user, "logged out by the client")
    return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema(
    tags=["Authentication"],
    summary="List my active API tokens",
    responses={200: ApiTokenSerializer(many=True)},
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def list_tokens(request):
    tokens = api_tokens.active_tokens(request.user)
    return Response(ApiTokenSerializer(tokens, many=True, context={"auth": request.auth}).data)


@extend_schema(
    tags=["Authentication"],
    summary="Revoke one of my API tokens",
    request=None,
    responses={204: None, 404: OpenApiResponse(ERROR, description="No such active token.")},
)
@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def delete_token(request, token_id):
    token = api_tokens.active_tokens(request.user).filter(pk=token_id).first()

    if token is None:
        return Response({"detail": "No such active token."}, status=status.HTTP_404_NOT_FOUND)

    api_tokens.revoke_token(token, request.user, "revoked by the user")
    return Response(status=status.HTTP_204_NO_CONTENT)
