"""Подключение к DynamoDB (реальный AWS или DynamoDB Local/LocalStack)."""

from __future__ import annotations

import boto3
from boto3.resources.base import ServiceResource

from .config import get_settings


def get_dynamodb_resource() -> ServiceResource:
    """Создаёт ресурс DynamoDB с параметрами из настроек.

    Ресурс не кэшируется намеренно: так тесты с moto и смена окружения
    работают предсказуемо.
    """

    settings = get_settings()
    kwargs: dict[str, object] = {
        "region_name": settings.aws_region,
        "aws_access_key_id": settings.aws_access_key_id,
        "aws_secret_access_key": settings.aws_secret_access_key,
    }
    if settings.dynamodb_endpoint_url:
        kwargs["endpoint_url"] = settings.dynamodb_endpoint_url
    return boto3.resource("dynamodb", **kwargs)


def products_table():
    return get_dynamodb_resource().Table(get_settings().products_table)


def shifts_table():
    return get_dynamodb_resource().Table(get_settings().shifts_table)


def users_table():
    return get_dynamodb_resource().Table(get_settings().users_table)


def sales_table():
    return get_dynamodb_resource().Table(get_settings().sales_table)


def approvals_table():
    return get_dynamodb_resource().Table(get_settings().approvals_table)


def sale_drafts_table():
    return get_dynamodb_resource().Table(get_settings().sale_drafts_table)


def login_attempts_table():
    return get_dynamodb_resource().Table(get_settings().login_attempts_table)


def notifications_table():
    return get_dynamodb_resource().Table(get_settings().notifications_table)


def category_rules_table():
    return get_dynamodb_resource().Table(get_settings().category_rules_table)


def get_dynamodb_client():
    settings = get_settings()
    kwargs: dict[str, object] = {
        "region_name": settings.aws_region,
        "aws_access_key_id": settings.aws_access_key_id,
        "aws_secret_access_key": settings.aws_secret_access_key,
    }
    if settings.dynamodb_endpoint_url:
        kwargs["endpoint_url"] = settings.dynamodb_endpoint_url
    return boto3.client("dynamodb", **kwargs)
