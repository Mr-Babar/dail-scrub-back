from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.settings import api_settings


def user_authentication_rule(user) -> bool:
    """A user may use the API only when active AND (no branch OR branch active)."""
    if user is None or user.is_deactivated:
        return False
    if user.branch_id and not user.branch.is_active:
        return False
    return True


class BranchAwareJWTAuthentication(JWTAuthentication):
    """
    Loads the user (with its branch, ONE query) on every request, so a user who
    was deactivated a second ago is rejected immediately. Role and branch are
    always read from the database, never trusted from the token.
    """

    def get_user(self, validated_token):
        try:
            user_id = validated_token[api_settings.USER_ID_CLAIM]
        except KeyError:
            raise AuthenticationFailed("Token has no user id.", code="token_not_valid")

        user = self.user_model.objects.select_related("branch").filter(pk=user_id).first()
        if user is None or not user_authentication_rule(user):
            raise AuthenticationFailed("User not found or inactive.", code="user_inactive")
        return user
