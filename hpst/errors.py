"""Failures the job tells apart. The exit status says which one stopped the run."""


class JobError(Exception):
    exit_code = 1


class ConfigError(JobError):
    """A setting is missing or malformed - nothing is fetched or written."""

    exit_code = 2


class AuthRequired(JobError):
    """Amazon needs a person (sign-in, OTP, CAPTCHA). Run --login by hand."""

    exit_code = 3


class ReportError(JobError):
    """The report page, the download or the file's contents are not usable."""


class SchemaError(JobError):
    """The database table does not have the shape this job writes."""
