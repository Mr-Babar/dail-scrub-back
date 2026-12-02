from rest_framework import status
from rest_framework.exceptions import APIException


class InvalidFile(APIException):
    status_code = status.HTTP_400_BAD_REQUEST
    default_code = "invalid_file"
    default_detail = "The file is not valid."


class InvalidPhone(APIException):
    status_code = status.HTTP_400_BAD_REQUEST
    default_code = "invalid_phone"
    default_detail = "This is not a valid 10-digit phone number."

    def __init__(self, reason: str):
        super().__init__()
        self.extra_details = {"reason": reason}


class FeatureNotAvailable(APIException):
    status_code = status.HTTP_400_BAD_REQUEST
    default_code = "feature_not_available"
    default_detail = "This feature is not available yet."

    def __init__(self, codes):
        super().__init__()
        self.extra_details = {"features": sorted(codes)}


class JobNotCancellable(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = "job_not_cancellable"
    default_detail = "This job has already finished."


class ResultsNotReady(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = "results_not_ready"
    default_detail = "This job has no results to download yet."


class ResultsExpired(APIException):
    status_code = status.HTTP_410_GONE
    default_code = "results_expired"
    default_detail = "The results of this job were removed after the keep period."


class DownloadLinkExpired(APIException):
    status_code = status.HTTP_410_GONE
    default_code = "download_link_expired"
    default_detail = "This download link was already used or has expired."


class CheckerUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_code = "check_unavailable"
    default_detail = "The checking service is not available right now. Please try again."
