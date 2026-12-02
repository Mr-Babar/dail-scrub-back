from rest_framework import status
from rest_framework.exceptions import APIException, PermissionDenied


class PermissionMissing(PermissionDenied):
    """403 that also tells the client WHICH permission codes are missing."""

    default_code = "permission_denied"
    default_detail = "You do not have permission to perform this action."

    def __init__(self, missing, detail=None, code=None):
        super().__init__(detail=detail, code=code)
        self.extra_details = {"missing": sorted(missing)}


class FeatureNotPermitted(PermissionMissing):
    """Plan 02: the user ticked a scrub feature they don't have."""

    default_code = "feature_not_permitted"
    default_detail = "You do not have one or more of the selected features."


class RoleInUse(APIException):
    """409: a role cannot be deleted while users still have it."""

    status_code = status.HTTP_409_CONFLICT
    default_code = "role_in_use"
    default_detail = "This role is still given to users. Take it away from them first."

    def __init__(self, user_count):
        super().__init__()
        self.extra_details = {"user_count": user_count}
