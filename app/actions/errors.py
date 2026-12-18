"""cmore-specific error classes, kept out of the template-owned
app/services/errors.py so that file stays identical to upstream."""

from app.services.errors import IntegrationError


class IntegrationDependencyNotReadyError(IntegrationError):
    """An attachment whose parent event has not been delivered yet. Classified
    so the activity log shows a labeled, retryable ordering wait instead of an
    unclassified failure with a full traceback."""
    error_type = "dependency_not_ready"
    default_title = "Waiting for a related object to be delivered"


class ErEventTypesRejectedError(IntegrationError):
    """EarthRanger refused one or more of the event types a run tried to
    write. The rest of the run finished; the message names each refused type
    with what EarthRanger said, so the operator can see what to fix. Raise it
    with the 4xx EarthRanger answered: a bad_response without a status is
    judged retryable, and a retry sends the same refused payload again."""
    error_type = "bad_response"
    default_title = "EarthRanger rejected an event type"


class ErEventTypesRunBusyError(IntegrationError):
    """A queued run found another attempt already at work on the same
    integration. Nothing is wrong and nothing was touched; the message
    should come back later. "rate_limit" is the template's one category that
    means "try again later" whatever else the error carries, which is what
    makes the runner ask PubSub to redeliver."""
    error_type = "rate_limit"
    default_title = "Another run is still creating event types"
