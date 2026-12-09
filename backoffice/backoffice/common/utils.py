import logging
from json import JSONDecodeError

from django.conf import settings
from django.shortcuts import get_object_or_404
from django_opensearch_dsl.registries import registry
from rest_framework.response import Response

from backoffice.common import airflow_utils
from backoffice.common.constants import WORKFLOW_DAGS


logger = logging.getLogger(__name__)


def render_validation_error_response(validation_errors):
    validation_errors_messages = [
        {
            "message": error.message,
            "path": list(error.path),
        }
        for error in validation_errors
    ]
    return validation_errors_messages


def remove_null_characters(value):
    """PostgreSQL ``jsonb`` can't store NUL characters, so strip them."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {
            remove_null_characters(key): remove_null_characters(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [remove_null_characters(item) for item in value]
    return value


def handle_request_exception(error_text, exception, *args, response_text=None):
    """
    Handle exceptions raised during request processing and log the error.
    Args:
        error_text (str): The error message template to log.
        exception (Exception): The exception that was raised.
        *args: Additional arguments to format the error message.
        response_text (str, optional): A custom response text to return in the response.
    Returns:
        Response: A DRF Response object with the error message and status code.
    """
    try:
        error_msg = exception.response.json()
    except (ValueError, JSONDecodeError, AttributeError):
        error_msg = (
            exception.response.text
            if getattr(exception, "response", None) and exception.response.text
            else str(exception)
        )
    formatted_log_text = error_text % args if args else error_text
    logger.error("%s: %s", formatted_log_text, error_msg)

    if response_text:
        formatted_response = response_text % args
    else:
        formatted_response = formatted_log_text
    return Response(
        {"error": f"{formatted_response}"},
        status=getattr(exception.response, "status_code", 502),
    )


def add_decision(decision_serializer_class, workflow_id, user, action, value=None):
    """Store a decision for a workflow, unless one with this action exists.

    The decision model is taken from ``decision_serializer_class.Meta.model``.
    Returns the serialized decision, new or existing.
    """
    decision_model = decision_serializer_class.Meta.model
    existing = decision_model.objects.filter(
        workflow_id=workflow_id, action=action
    ).first()
    if existing:
        logger.info(
            "Decision already exists for workflow %s with action %s, skipping",
            workflow_id,
            action,
        )
        return decision_serializer_class(existing).data

    data = {"workflow": workflow_id, "user": user, "action": action}
    if value is not None:
        data["value"] = value

    serializer = decision_serializer_class(data=data)
    serializer.is_valid(raise_exception=True)
    serializer.save()
    return serializer.data


def resolve_workflow(
    decision_serializer_class,
    resolutions,
    status_choices,
    workflow_id,
    user,
    action,
    value=None,
):
    """Store the decision, clear its Airflow task and set the workflow running.

    The workflow model is the one the decision's ``workflow`` field points to.
    ``resolutions`` maps each action to the label of the task to clear.
    """
    logger.info(
        "Restarting workflow DAG Run %s after choice: %s",
        workflow_id,
        action,
    )
    add_decision(decision_serializer_class, workflow_id, user, action, value)

    workflow_model = decision_serializer_class.Meta.model.workflow.field.related_model
    workflow = get_object_or_404(workflow_model, pk=workflow_id)
    task_to_restart = resolutions[action].label
    if task_to_restart:
        airflow_utils.clear_airflow_dag_tasks(
            WORKFLOW_DAGS[workflow.workflow_type],
            workflow_id,
            tasks=[task_to_restart],
        )

    workflow.status = status_choices.RUNNING
    workflow.save()
    return workflow


def get_index_for_document(document_key):
    """
    Return the OpenSearch index object for the given document_key,
    or None if no index with that name exists.
    """
    target_name = settings.OPENSEARCH_INDEX_NAMES[document_key]
    return next(
        (idx for idx in registry.get_indices() if idx._name == target_name), None
    )
