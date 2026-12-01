from drf_spectacular.extensions import OpenApiAuthenticationExtension


class BranchAwareJWTScheme(OpenApiAuthenticationExtension):
    """Shows the "Authorize: Bearer <token>" button in Swagger UI."""

    target_class = "apps.accounts.authentication.BranchAwareJWTAuthentication"
    name = "jwtAuth"

    def get_security_definition(self, auto_schema):
        return {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}
