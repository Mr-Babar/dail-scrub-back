from django.conf import settings
from django.contrib import admin
from django.urls import include, path

from apps.common.views import HealthView

api_v1 = [
    path("health/", HealthView.as_view(), name="health"),
    path("", include("apps.company.urls")),
    path("", include("apps.accounts.urls")),
    path("", include("apps.branches.urls")),
    path("", include("apps.rbac.urls")),
    path("", include("apps.audit.urls")),
    path("", include("apps.scrub.urls")),
    path("", include("apps.bla.urls")),
    path("", include("apps.tcpa.urls")),
]

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/v1/", include(api_v1)),
]

if settings.DEBUG:
    # OpenAPI schema + Swagger UI, development only.
    from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

    urlpatterns += [
        path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
        path("api/docs/", SpectacularSwaggerView.as_view(url_name="schema"), name="docs"),
    ]
